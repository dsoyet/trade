"""Stock-account QMT gateway using a loopback CFQuant Lite center."""

import json
import logging
import math
import re
from datetime import datetime, timezone
from decimal import Decimal
from numbers import Real
from pathlib import Path
from socket import create_connection
from threading import Event, RLock, Thread
from time import monotonic
from zoneinfo import ZoneInfo

from vnpy.trader.constant import Direction, Exchange, Interval, Offset, OrderType, Product, Status
from vnpy.trader.gateway import BaseGateway
from vnpy.trader.object import AccountData, BarData, ContractData, OrderData, PositionData, TickData, TradeData

from .snapshots import snapshot_record

CHINA = ZoneInfo("Asia/Shanghai")
MARKETS = {"SH": Exchange.SSE, "SZ": Exchange.SZSE}
SUFFIX = {exchange: suffix for suffix, exchange in MARKETS.items()}
STATES = {
    48: Status.SUBMITTING, 49: Status.SUBMITTING, 50: Status.NOTTRADED,
    51: Status.NOTTRADED, 52: Status.PARTTRADED, 53: Status.CANCELLED,
    54: Status.CANCELLED, 55: Status.PARTTRADED, 56: Status.ALLTRADED, 57: Status.REJECTED,
}
TERMINAL = {Status.CANCELLED, Status.ALLTRADED, Status.REJECTED}


def security(code):
    match = re.fullmatch(r"([0-9]{6})\.(SH|SZ)", str(code))
    if not match:
        raise ValueError("QMT_SECURITY_UNSUPPORTED")
    return match[1], MARKETS[match[2]]


def sides(offset_flag):
    if offset_flag == 48:
        return Direction.LONG, Offset.OPEN
    if offset_flag == 49:
        return Direction.SHORT, Offset.CLOSE
    raise ValueError("QMT_OFFSET_FLAG_UNSUPPORTED")


def source_time(value):
    if isinstance(value, Real) and math.isfinite(value):
        seconds = value / 1000 if value >= 10**12 else value
        if 0 < seconds < 4102444800:
            return datetime.fromtimestamp(seconds, timezone.utc)
    if isinstance(value, str) and value.isdecimal() and len(value) in (8, 14):
        layout = "%Y%m%d" if len(value) == 8 else "%Y%m%d%H%M%S"
        return datetime.strptime(value, layout).replace(tzinfo=CHINA).astimezone(timezone.utc)
    return None


def amount(value):
    if value is None or not math.isfinite(float(value)):
        raise ValueError("QMT_REQUIRED_NUMBER_MISSING")
    return float(value)


class QmtGateway(BaseGateway):
    default_name = "QMT"
    default_setting = {"launch_config": "", "symbols": "", "enable_trading": False}
    exchanges = list(MARKETS.values())

    def __init__(self, event_engine, gateway_name):
        super().__init__(event_engine, gateway_name)
        self.stop_event = Event()
        self.lock = RLock()
        self.worker = None
        self.trader = None
        self.account = None
        self.account_id = None
        self.source_account = None
        self.trading_enabled = False
        self.last_confirmed = 0.0
        self.contracts = {}
        self.orders = {}
        self.trades = set()
        self.wanted = set()
        self.subscriptions = {}
        self.market_online = False
        self.log = logging.getLogger(__name__)
        self.last_error = None

    def connect(self, setting):
        if self.worker is not None and self.worker.is_alive():
            return
        from cfquant import QmtInnerApi, configure, get_client, xtdata
        from cfquant.xttrader import XtQuantTrader, XtQuantTraderCallback
        from cfquant.xttype import StockAccount

        cfg = json.loads(Path(setting["launch_config"]).read_text(encoding="utf-8"))
        identity = cfg["identity"]
        if identity["account_type"] != "STOCK" or not str(identity["account_id"]).isdecimal():
            raise ValueError("QMT_STOCK_ACCOUNT_REQUIRED")
        self.account_id = str(identity["account_id"])
        self.source_account = self.account_id
        self.port = int(cfg["port"])
        if not 0 < self.port < 65536 or not cfg["token"]:
            raise ValueError("QMT_INVALID_BACKEND_CONFIG")
        self.xtdata, self.get_client = xtdata, get_client
        self.account = StockAccount(self.account_id, "STOCK")
        self.trading_enabled = setting.get("enable_trading") is True
        configured = setting.get("symbols", [])
        self.symbols = configured.split() if isinstance(configured, str) else list(configured)
        for code in self.symbols:
            security(code)
        configure(host="127.0.0.1", port=self.port, token=cfg["token"],
                  bridge_id=identity["bridge_id"], transport="center", timeout=8)
        self.inner = QmtInnerApi(account_id=self.account_id, account_type="STOCK")
        gateway = self

        class Callback(XtQuantTraderCallback):
            def on_stock_order(self, order):
                if getattr(self, "owner", None) is gateway.trader:
                    gateway.receive_order(order)

            def on_stock_trade(self, trade):
                if getattr(self, "owner", None) is gateway.trader:
                    gateway.receive_trade(trade)

        def make_trader():
            callback = Callback()
            client = XtQuantTrader("", callback=callback, account=self.account)
            callback.owner = client
            return client

        self.make_trader = make_trader
        self.stop_event.clear()
        self.worker = Thread(target=self.run, name=self.gateway_name + "-qmt", daemon=True)
        self.worker.start()

    def run(self):
        while not self.stop_event.is_set():
            backend = False
            try:
                with create_connection(("127.0.0.1", self.port), timeout=2):
                    backend = True
                if self.trader is None:
                    self.observe_state(state="CONNECTING", network=True, backend_online=True)
                    self.trader = self.make_trader()
                    self.trader.start()
                self.refresh()
                self.sync_subscriptions()
            except Exception as exc:
                self.last_confirmed = 0
                failure = type(exc).__name__
                if failure != self.last_error:
                    self.log.warning("QMT synchronization interrupted (%s)", failure)
                    self.last_error = failure
                if not self.stop_event.is_set():
                    self.observe_state(state="WAITING_MANUAL" if backend else "DISCONNECTED", network=backend,
                                       backend_online=backend, model_online=False, authenticated=False,
                                       account_initialized=False, positions_initialized=False,
                                       orders_initialized=False, trades_initialized=False,
                                       market_data_connected=False, trading_ready=False,
                                       error_code="QMT_MODEL_OR_ACCOUNT_UNAVAILABLE" if backend else "QMT_BACKEND_OFFLINE")
                self.disconnect()
            self.stop_event.wait(4)
        self.disconnect()

    def disconnect(self):
        with self.lock:
            trader, self.trader = self.trader, None
            subscriptions, self.subscriptions = self.subscriptions, {}
            self.market_online = False
        for seq in subscriptions.values():
            try:
                self.xtdata.unsubscribe_quote(seq)
            except Exception:
                pass
        if trader is not None:
            try:
                trader.stop()
            except Exception:
                pass

    def refresh(self):
        assets = self.inner.trade.get_trade_detail_data(self.account_id, "STOCK", "account")
        if not isinstance(assets, list) or len(assets) != 1 or str(assets[0].m_strAccountID) != self.account_id:
            raise ValueError("QMT_ACCOUNT_MISMATCH")
        asset = assets[0]
        positions = self.inner.trade.get_trade_detail_data(self.account_id, "STOCK", "position")
        orders = self.trader.query_stock_orders(self.account)
        trades = self.trader.query_stock_trades(self.account)
        if not all(isinstance(rows, list) for rows in (positions, orders, trades)):
            raise ValueError("QMT_INCOMPLETE_SNAPSHOT")
        if any(str(getattr(row, "m_strAccountID", None) or getattr(row, "account_id", "")) != self.account_id
               for rows in (positions, orders, trades) for row in rows):
            raise ValueError("QMT_ACCOUNT_MISMATCH")
        balance = AccountData(gateway_name=self.gateway_name, accountid=self.account_id,
                              balance=amount(asset.m_dBalance), frozen=amount(asset.m_dFrozenCash))
        balance.available = amount(asset.m_dAvailable)
        balance.source_currency = getattr(asset, "m_strMoneyType", None)
        parsed = [self.position(row) for row in positions if amount(row.m_nVolume)]
        self.observe_state(network=True, backend_online=True, model_online=True, authenticated=True, error_code=None)
        for table, records in (("accounts", [balance]), ("positions", parsed)):
            token = self.snapshots.begin(self.gateway_name, table)
            native = [snapshot_record(item, table) | {"source_account": self.account_id, "source_market": "qmt"}
                      for item in records]
            if not self.snapshots.complete(self.gateway_name, table, token, native):
                raise RuntimeError("QMT_SNAPSHOT_NOT_CURRENT")
        self.on_account(balance)
        for position in parsed:
            self.on_position(position)
        self.complete_positions({position.vt_positionid for position in parsed})
        for row in orders:
            self.receive_order(row)
        for row in trades:
            self.receive_trade(row)
        for code in self.symbols:
            if code not in self.contracts:
                self.load_contract(code)
        if self.symbols and not self.market_online:
            try:
                self.receive_quote(self.xtdata.get_full_tick(self.symbols[:1]), snapshot=True)
            except Exception:
                # A failed market probe must not invalidate fresh account and position snapshots.
                self.observe_state(market_data_connected=False)
        self.last_confirmed = monotonic()
        self.last_error = None
        self.observe_state(account_initialized=True, positions_initialized=True,
                           orders_initialized=True, trades_initialized=True, trading_ready=self.trading_enabled)

    def position(self, row):
        symbol, market = security(f"{row.m_strInstrumentID}.{row.m_strExchangeID}")
        volume, available = amount(row.m_nVolume), amount(row.m_nCanUseVolume)
        if not 0 <= available <= volume:
            raise ValueError("QMT_POSITION_AMOUNTS_INVALID")
        position = PositionData(gateway_name=self.gateway_name, symbol=symbol, exchange=market,
                                direction=Direction.LONG, volume=volume, frozen=volume - available,
                                price=getattr(row, "m_dOpenPrice", None), pnl=getattr(row, "m_dPositionProfit", None),
                                yd_volume=getattr(row, "m_nYesterdayVolume", None))
        position.extra = {"available_status": "native"}
        return position

    def receive_order(self, row):
        try:
            if str(getattr(row, "m_strAccountID", "")) != self.account_id or not row.order_sysid:
                return
            symbol, market = security(row.stock_code)
            side, offset = sides(row.offset_flag)
            status = STATES[row.order_status]
            order = OrderData(gateway_name=self.gateway_name, symbol=symbol, exchange=market,
                              orderid=market.value + ":" + str(row.order_sysid), direction=side, offset=offset,
                              type=OrderType.LIMIT if row.price_type == 11 else None,
                              price=amount(row.price), volume=amount(row.order_volume), traded=amount(row.traded_volume),
                              status=status, datetime=source_time(row.order_time), reference=row.order_remark)
        except (AttributeError, KeyError, TypeError, ValueError):
            return
        with self.lock:
            previous = self.orders.get(order.orderid)
            if previous is not None and (previous == order or previous.status in TERMINAL or previous.traded > order.traded):
                return
            self.orders[order.orderid] = order
        self.on_order(order)

    def receive_trade(self, row):
        try:
            if str(getattr(row, "m_strAccountID", "")) != self.account_id or not row.order_sysid or not row.traded_id:
                return
            symbol, market = security(row.stock_code)
            side, offset = sides(row.offset_flag)
            # Exchange-qualified IDs prevent collisions between Shanghai and Shenzhen executions.
            trade = TradeData(gateway_name=self.gateway_name, symbol=symbol, exchange=market,
                              tradeid=market.value + ":" + str(row.traded_id),
                              orderid=market.value + ":" + str(row.order_sysid),
                              direction=side, offset=offset, price=amount(row.traded_price),
                              volume=amount(row.traded_volume), datetime=source_time(row.traded_time))
        except (AttributeError, KeyError, TypeError, ValueError):
            return
        with self.lock:
            if trade.tradeid in self.trades:
                return
            self.trades.add(trade.tradeid)
        self.on_trade(trade)

    def load_contract(self, code):
        symbol, market = security(code)
        detail = self.xtdata.get_instrument_detail(code)
        if not detail or not detail.get("InstrumentName") or not detail.get("PriceTick"):
            return None
        contract = ContractData(gateway_name=self.gateway_name, symbol=symbol, exchange=market,
                                name=detail["InstrumentName"], product=Product.EQUITY,
                                size=1, pricetick=amount(detail["PriceTick"]), min_volume=1,
                                history_data=True, net_position=True)
        self.contracts[code] = contract
        self.on_contract(contract)
        return contract

    def subscribe(self, req):
        code = req.symbol + "." + SUFFIX[req.exchange]
        security(code)
        with self.lock:
            self.wanted.add(code)

    def unsubscribe(self, req):
        with self.lock:
            self.wanted.discard(req.symbol + "." + SUFFIX[req.exchange])

    def sync_subscriptions(self):
        with self.lock:
            obsolete = self.subscriptions.keys() - self.wanted
            pending = self.wanted - self.subscriptions.keys()
        for code in obsolete:
            self.xtdata.unsubscribe_quote(self.subscriptions.pop(code))
        for code in pending:
            seq = self.xtdata.subscribe_quote(code, period="tick", callback=self.receive_quote)
            if not isinstance(seq, int) or seq < 0:
                raise RuntimeError("QMT_QUOTE_SUBSCRIPTION_FAILED")
            self.subscriptions[code] = seq
            self.receive_quote(self.xtdata.get_full_tick([code]))

    def receive_quote(self, data, *, snapshot=False):
        if not isinstance(data, dict):
            return
        for code, payload in data.items():
            with self.lock:
                if code not in self.wanted and not snapshot:
                    continue
            row = payload[-1] if isinstance(payload, list) and payload else payload
            if not isinstance(row, dict):
                continue
            try:
                timestamp = source_time(row.get("time"))
                if timestamp is None:
                    continue
                symbol, market = security(code)
                fields = {target: amount(row[key]) for key, target in (
                    ("lastPrice", "last_price"), ("volume", "volume"), ("amount", "turnover"),
                    ("open", "open_price"), ("high", "high_price"), ("low", "low_price"),
                    ("lastClose", "pre_close")) if row.get(key) is not None}
                for key, target in (("bidPrice", "bid_price"), ("askPrice", "ask_price"),
                                    ("bidVol", "bid_volume"), ("askVol", "ask_volume")):
                    fields.update({f"{target}_{n}": amount(value)
                                   for n, value in enumerate((row.get(key) or [])[:5], 1) if value is not None})
                self.on_tick(TickData(gateway_name=self.gateway_name, symbol=symbol, exchange=market,
                                      datetime=timestamp, **fields))
                self.market_online = True
                self.observe_state(market_data_connected=True)
            except (ValueError, TypeError):
                continue

    def query_history(self, req):
        periods = {Interval.MINUTE: "1m", Interval.DAILY: "1d"}
        if req.interval not in periods:
            raise ValueError("QMT_HISTORY_INTERVAL_UNSUPPORTED")
        code = req.symbol + "." + SUFFIX[req.exchange]
        start = req.start.astimezone(CHINA).strftime("%Y%m%d%H%M%S")
        end = req.end.astimezone(CHINA).strftime("%Y%m%d%H%M%S") if req.end else ""
        response = self.xtdata.get_market_data_ex([], [code], periods[req.interval], start, end,
                                                  dividend_type="none", fill_data=False)
        table = response.get(code)
        if table is None:
            return []
        bars = []
        for index, row in table.iterrows():
            timestamp = source_time(row.get("time")) or source_time(str(index))
            if timestamp is not None:
                bars.append(BarData(gateway_name=self.gateway_name, symbol=req.symbol, exchange=req.exchange,
                                    interval=req.interval, datetime=timestamp, volume=amount(row["volume"]),
                                    turnover=amount(row["amount"]) if "amount" in row else None,
                                    open_price=amount(row["open"]), high_price=amount(row["high"]),
                                    low_price=amount(row["low"]), close_price=amount(row["close"])))
        return bars

    def prepare_order(self, req):
        if req.type != OrderType.LIMIT or (req.direction, req.offset) not in {
            (Direction.LONG, Offset.OPEN), (Direction.SHORT, Offset.CLOSE),
        }:
            raise ValueError("QMT_CASH_LIMIT_ORDER_REQUIRED")
        code = req.symbol + "." + SUFFIX[req.exchange]
        contract = self.contracts.get(code)
        price, volume = Decimal(str(req.price)), Decimal(str(req.volume))
        if not contract or not price.is_finite() or not volume.is_finite() or price <= 0 or volume <= 0:
            raise ValueError("QMT_INVALID_ORDER")
        if price % Decimal(str(contract.pricetick)) or volume != volume.to_integral_value():
            raise ValueError("QMT_PRICE_OR_SHARE_INCREMENT_INVALID")
        return dict(code=code, side=23 if req.direction == Direction.LONG else 24,
                    price=float(price), volume=int(volume))

    def live_trader(self):
        trader = self.trader
        if not self.trading_enabled or trader is None or not 0 <= monotonic() - self.last_confirmed < 10:
            raise PermissionError("QMT_TRADE_NOT_READY")
        return trader

    def place_prepared_order(self, prepared, identity):
        trader = self.live_trader()
        return trader.order_stock(self.account, prepared["code"], prepared["side"], prepared["volume"],
                                  11, prepared["price"], strategy_name=self.gateway_name, order_remark=identity)

    def reconcile_intent(self, identity, action):
        with self.lock:
            if action == "cancel":
                order = self.orders.get(identity)
                if order is not None and order.status not in TERMINAL:
                    return None
            else:
                order = next((item for item in self.orders.values() if item.reference == identity), None)
        if order is None:
            return None
        states = {Status.NOTTRADED: "ACCEPTED", Status.PARTTRADED: "PARTIALLY_FILLED",
                  Status.ALLTRADED: "FILLED", Status.CANCELLED: "CANCELLED", Status.REJECTED: "REJECTED"}
        if order.status not in states:
            return None
        return states[order.status], order.vt_orderid

    def send_order(self, req):
        from uuid import uuid4
        identity = req.reference if re.fullmatch(r"cq[0-9a-f]{20}", req.reference) else "cq" + uuid4().hex[:20]
        self.place_prepared_order(self.prepare_order(req), identity)
        # The SDK immediate integer can be a client reference. Publish the confirmed broker ID in on_order.
        return ""

    def cancel_order(self, req):
        trader = self.live_trader()
        with self.lock:
            order = self.orders.get(req.orderid)
        if not order or not order.is_active() or order.exchange != req.exchange or order.symbol != req.symbol:
            raise ValueError("QMT_ACTIVE_ORDER_NOT_FOUND")
        sysid = req.orderid.split(":", 1)[1]
        if trader.cancel_order_stock_sysid(self.account, 0 if req.exchange == Exchange.SSE else 1, sysid) != 0:
            raise RuntimeError("QMT_CANCEL_NOT_ACKNOWLEDGED")

    def query_account(self):
        pass  # The synchronizer refreshes full native account and position batches.

    def query_position(self):
        pass

    def close(self):
        self.stop_event.set()
        if self.worker is not None:
            self.worker.join(12)
        if hasattr(self, "inner"):
            self.inner.close()
