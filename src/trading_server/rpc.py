"""Official RpcService extension; snapshots run on the existing EventEngine."""

from copy import copy, deepcopy
from concurrent.futures import Future
from math import isfinite
from threading import Timer
from tzlocal import get_localzone

from vnpy.event import Event
from vnpy_rpcservice.rpc_service import RpcServiceApp
from vnpy_rpcservice.rpc_service.engine import RpcEngine
from vnpy.trader.event import EVENT_TIMER
from vnpy.trader.gateway import BaseGateway

from .time_semantics import rpc_record
from .income import MARKET, TYPES, query_ledgers, query_parameters
import sqlite3

CONTROL_EVENT = "eCentralRead"
TABLES = (
    "ticks",
    "contracts",
    "accounts",
    "positions",
    "orders",
    "trades",
    "active_orders",
)


class CentralRpcEngine(RpcEngine):
    def start(self, rep_address, pub_address):
        configured = self.main_engine.runtime.cfg["rpc"]
        if (rep_address, pub_address) != (configured["rep"], configured["pub"]):
            self.write_log("RPC address change requires server config and restart")
            return False
        return super().start(rep_address, pub_address)

    def init_server(self):
        super().init_server()
        self.sequence = 0
        self.local_zone = get_localzone()
        self.event_engine.register(CONTROL_EVENT, self.on_read)
        for name in TABLES:
            getter = "get_all_" + name

            def read(getter=getter):
                return self.read_on_event_thread(
                    lambda: deepcopy([rpc_record(item) for item in self.table_rows(getter.removeprefix("get_all_"))])
                )

            read.__name__ = getter
            self.server.register(read)
        for getter in ("get_tick", "get_order", "get_trade"):
            def read_record(*args, get=getattr(self.main_engine, getter), **kwargs):
                return self.read_on_event_thread(lambda: rpc_record(get(*args, **kwargs)))

            read_record.__name__ = getter
            self.server.register(read_record)
        self.server.register(self.get_gateway_snapshot)
        self.server.register(self.resolve_contract)
        self.server.register(self.get_commission_rate)
        self.server.register(self.get_server_status)
        self.server.register(self.get_income_capability)
        self.server.register(self.get_income_history)
        self.server.register(self.get_income_summary)
        self.server.register(self.get_market_data_state)
        self.server.register(self.acquire_market_data)
        self.server.register(self.release_market_data)
        self.server.register(self.query_history)
        self.server.register(self.get_trade_history_status)
        self.server.register(self.get_gateway_capabilities)
        self.server.register(self.preview_qmt_intent)
        self.server.register(self.track_trade_history)
        self.server.register(self.connect_gateway)
        self.server.register(self.wake_clients)
        self.server.register(self.pub_probe)
        runtime = self.main_engine.runtime
        if "order_rpc" in runtime.cfg:
            for name in ("send_order", "cancel_order", "send_orders", "cancel_orders", "send_quote", "cancel_quote"):
                def reject(*args, **kwargs):
                    raise PermissionError("AUTHENTICATED_ORDER_RPC_REQUIRED")

                reject.__name__ = name
                self.server.register(reject)
        elif "transactional_rpc" in runtime.cfg:
            from trading_mcp.phase1_guard import TradingGuard

            self.transaction_guard = TradingGuard(
                self.main_engine,
                runtime.cfg["transactional_rpc"],
                runtime.root / "mcp-trading-operations.sqlite3",
            )
            self.transaction_guard.install(self.server)

    def load_setting(self):
        # The shared server config is authoritative; never inherit wildcard defaults.
        self.rep_address = self.main_engine.runtime.cfg["rpc"]["rep"]
        self.pub_address = self.main_engine.runtime.cfg["rpc"]["pub"]

    def read_on_event_thread(self, callback):
        future = Future()
        self.event_engine.put(Event(CONTROL_EVENT, (callback, future)))
        return future.result(timeout=5)

    def on_read(self, event):
        callback, future = event.data
        try:
            future.set_result(callback())
        except (ValueError, RuntimeError, NotImplementedError) as exc:
            if str(exc) in {
                "CONTRACT_NOT_AVAILABLE", "MARKET_DISCONNECTED",
                "MARKET_SUBSCRIPTION_NOT_RELEASABLE", "MARKET_SUBSCRIPTION_LIMIT",
            }:
                future.set_exception(exc)
            else:
                future.set_exception(RuntimeError("SNAPSHOT_READ_FAILED"))
        except Exception:
            future.set_exception(RuntimeError("SNAPSHOT_READ_FAILED"))

    def get_gateway_snapshot(self, gateway_name):
        runtime = self.main_engine.runtime
        if gateway_name not in runtime.status.rows:
            raise ValueError("UNKNOWN_GATEWAY")

        def capture():
            status = runtime.snapshot()["gateways"][gateway_name]
            if getattr(runtime, "strategy_rpc", None):
                from .strategy_orders import capabilities
                status["strategy"] = capabilities(runtime, gateway_name)
            return dict(
                instance_id=runtime.instance_id,
                sequence=self.sequence,
                status=status,
                account_positions={
                    table: runtime.snapshots.view(gateway_name, table)
                    for table in ("accounts", "positions")
                },
                **{
                    name: deepcopy(
                        [
                            rpc_record(v)
                            for v in self.table_rows(name, gateway_name)
                        ]
                    )
                    for name in TABLES
                },
            )

        return self.read_on_event_thread(capture)

    def table_rows(self, table, gateway_name=None):
        readers = {name: gate.execution_view for name, gate in self.main_engine.gateways.items()
                   if hasattr(gate, "execution_view") and table in {"orders", "active_orders", "trades"}
                   and (gateway_name is None or name == gateway_name)}
        if gateway_name in readers:
            return readers[gateway_name](table)
        rows = [row for row in getattr(self.main_engine, "get_all_" + table)()
                if row.gateway_name not in readers and (gateway_name is None or row.gateway_name == gateway_name)]
        if table == "active_orders":
            ib = {name: gate.ib_orders for name, gate in self.main_engine.gateways.items()
                  if hasattr(gate, "ib_orders")}
            rows = [row for row in rows if row.gateway_name not in ib or ib[row.gateway_name].active(row)]
        for view in readers.values():
            rows.extend(view(table))
        return rows

    def get_server_status(self):
        return self.main_engine.runtime.snapshot()

    def get_commission_rate(self, gateway, vt_symbol):
        target = self.main_engine.gateways.get(gateway)
        if target is None:
            raise ValueError("UNKNOWN_GATEWAY")
        query = getattr(target, "commission", None)
        if query is None:
            raise NotImplementedError("COMMISSION_UNSUPPORTED")
        return query.fetch(gateway, vt_symbol, self.main_engine.get_contract,
                           self.read_on_event_thread)

    def resolve_contract(self, gateway_name, vt_symbol):
        if not isinstance(vt_symbol, str) or not 1 <= len(vt_symbol) <= 64:
            raise ValueError("INVALID_CONTRACT")
        gateway = self.main_engine.gateways.get(gateway_name)
        if gateway is None:
            return None
        if hasattr(gateway, "resolve_contract"):
            result = gateway.resolve_contract(vt_symbol)
            return self.read_on_event_thread(lambda: rpc_record(result))
        contract = self.read_on_event_thread(lambda: self.main_engine.get_contract(vt_symbol))
        return rpc_record(contract) if contract and contract.gateway_name == gateway_name else None

    def get_gateway_capabilities(self, gateway_name):
        runtime = self.main_engine.runtime
        row = runtime.snapshot()["gateways"].get(gateway_name)
        if row is None:
            raise ValueError("UNKNOWN_GATEWAY")
        if row["kind"] == "ib":
            return {"order_types": ["LIMIT"], "time_in_force": ["DAY", "GTC"],
                    "order_preview": True, "external_open_orders": "poll",
                    "external_cancel": False, "quantity_unit": "shares",
                    "trading_enabled": runtime.policy.allow_trading,
                    "trading_ready": row["state"] == "READY" and row["orders_initialized"]
                    and row["trades_initialized"]}
        if row["kind"] in {"binance_spot", "binance_portfolio", "ctp"}:
            gate = runtime.main.gateways.get(gateway_name)
            ready = row["state"] == "READY" and row["account_initialized"]
            if row["kind"] == "binance_spot":
                ready = ready and bool(gate and gate.spot_orders.can_trade) and row["orders_initialized"]
            return {"order_types": ["LIMIT"], "order_preview": True, "cancel_preview": True,
                    "time_in_force": {"binance_spot": ["GTC"], "binance_portfolio": ["GTC", "GTX"],
                                      "ctp": ["DAY"]}[row["kind"]],
                    "trading_account": row.get("trading_account"),
                    "trading_enabled": runtime.policy.allow_trading,
                    "trading_ready": ready and row.get("trading_ready", True)}
        if row["kind"] != "qmt":
            return {}
        return {"asset_classes": ["stock", "ETF"], "order_types": ["LIMIT"],
                "time_in_force": ["DAY"], "post_only": False, "reduce_only": False,
                "order_preview": True, "cancel_preview": True,
                "trading_enabled": runtime.policy.allow_trading,
                "trading_ready": row.get("trading_ready", False),
                **{f"native_{kind}_events": "observed" if kind in getattr(
                    runtime.main.gateways.get(gateway_name), "native_events", ()
                ) else "available_unverified" for kind in ("order", "trade")},
                "history_intervals": ["1m", "1d"], "quantity_unit": "shares"}

    def preview_qmt_intent(self, action, payload):
        from vnpy.trader.constant import Direction, Exchange, Offset, OrderType
        from vnpy.trader.object import OrderRequest
        from .order_rpc import decimal

        def build():
            runtime = self.main_engine.runtime
            gateway_name = payload["gateway"]
            row = runtime.status.snapshot()[gateway_name]
            gateway = runtime.main.gateways[gateway_name]
            if row["kind"] != "qmt" or row["state"] != "READY" or payload["account"] != gateway.source_account:
                raise PermissionError("QMT_GATEWAY_OR_ACCOUNT_NOT_READY")
            if action == "permissions":
                return {"valid": True, "can_submit": False}
            if action == "cancel":
                order = next((item for item in gateway.execution_view("active_orders")
                              if item.vt_orderid == payload["vt_orderid"]), None)
                if order is None or order.gateway_name != gateway_name or not order.is_active():
                    raise ValueError("ACTIVE_ORDER_NOT_FOUND")
                return {"valid": True, "action": action, "vt_symbol": order.vt_symbol, "can_submit": False}
            if action != "submit" or payload["order_type"] != "LIMIT":
                raise ValueError("QMT_CASH_LIMIT_ORDER_REQUIRED")
            req = OrderRequest(payload["symbol"], Exchange[payload["exchange"]], Direction[payload["direction"]],
                               OrderType.LIMIT, decimal(payload["volume"]), decimal(payload["price"]),
                               Offset[payload["offset"]])
            prepared = gateway.prepare_order(req)
            return {"valid": True, "action": action, "vt_symbol": req.vt_symbol, "can_submit": False,
                    "price": str(req.price), "shares": prepared["volume"],
                    "notional": format(req.price * req.volume, "f"), "currency": "CNY",
                    "unconfirmed": ["broker_acceptance", "fees", "broker_lot_and_price_bands"]}

        try:
            return build()
        except (ValueError, PermissionError, KeyError, TypeError, AttributeError):
            return {"valid": False, "can_submit": False, "error": "QMT_PREVIEW_REJECTED"}

    def get_income_capability(self, gateway):
        row = self.main_engine.runtime.status.rows.get(gateway)
        if row is None:
            raise ValueError("UNKNOWN_GATEWAY")
        kind = row["kind"]
        products, sources = [], []
        if kind == "binance_spot":
            from .binance_income import SOURCES

            sources = [source.name for source in SOURCES]
            products = sorted({product for source in SOURCES for product in source.products})
            types = sorted({income_type for source in SOURCES for income_type in source.types})
        elif kind == "binance_portfolio":
            sources, types = [MARKET], [*TYPES, "INTEREST_EXPENSE", "OTHER", "REBATE"]
        else:
            types = []
        supported = bool(sources)
        return {"supported": supported, "persistent": supported, "historical_query": supported,
                "incremental_sync": supported, "complete_within_confirmed_source_intervals": supported,
                "complete_account_ledger": False, "supported_income_types": types,
                "supported_product_types": products, "sources": sources, "preserves_other_types": supported}

    def get_income_history(self, gateway, filters):
        return self.query_income(gateway, filters)

    def get_income_summary(self, gateway, filters, groups):
        if groups is None:
            groups = []
        return self.query_income(gateway, filters, groups)

    def query_income(self, gateway, filters, groups=None):
        gateways = [gateway] if isinstance(gateway, str) else gateway
        if not isinstance(gateways, list) or not 1 <= len(gateways) <= 8 or not all(
            isinstance(name, str) for name in gateways
        ) or len(set(gateways)) != len(gateways):
            return {"ok": False, "error": "INVALID_INCOME_GATEWAYS"}
        runtime = self.main_engine.runtime
        supported = [name for name in gateways if self.get_income_capability(name)["supported"]]
        if not supported:
            return {"ok": False, "error": "INCOME_UNSUPPORTED", "gateway": gateway}
        ledgers = [ledger for name in supported for ledger in runtime.income_ledgers.get(name, [])]
        missing = [name for name in gateways if not runtime.income_ledgers.get(name)]
        try:
            if ledgers:
                return query_ledgers(ledgers, filters, groups, gateways, missing)
            query_parameters(filters, groups)
        except ValueError as exc:
            return {"ok": False, "error": str(exc) if str(exc).startswith(("INCOME_", "INVALID_"))
                    else "INVALID_INCOME_QUERY", "gateway": gateway}
        except sqlite3.Error:
            pass
        return {"ok": True, "gateway": gateway, "data_state": "unavailable",
                "complete_in_scope": False, "sync_state": "unavailable",
                "sync_error": "INCOME_STORAGE_OR_ACCOUNT_UNAVAILABLE",
                "last_sync_at": None, "coverage_start": None, "coverage_end": None,
                **({"items": [], "next_cursor": None} if groups is None else {"groups": []})}

    def query_history(self, req, gateway_name):
        gateway = self.main_engine.gateways.get(gateway_name)
        if gateway is None:
            raise ValueError("UNKNOWN_OR_DISABLED_GATEWAY")
        if type(gateway).query_history is BaseGateway.query_history:
            raise NotImplementedError("HISTORY_UNSUPPORTED")
        bars = self.main_engine.query_history(req, gateway_name)
        return [rpc_record(bar) for bar in bars] if bars is not None else None

    def get_market_data_state(self, gateway_name, vt_symbol, stale_after_seconds=60):
        runtime = self.main_engine.runtime
        if gateway_name not in runtime.status.rows:
            raise ValueError("UNKNOWN_GATEWAY")
        if (
            type(stale_after_seconds) not in (int, float)
            or not isfinite(stale_after_seconds)
            or not 1 <= stale_after_seconds <= 86400
        ):
            raise ValueError("INVALID_STALE_THRESHOLD")
        return self.read_on_event_thread(
            lambda: runtime.market_data_state(gateway_name, vt_symbol, stale_after_seconds)
        )

    def get_trade_history_status(self, gateway_name, vt_symbol=None):
        row = self.main_engine.runtime.snapshot()["gateways"].get(gateway_name)
        if row is None:
            raise ValueError("UNKNOWN_GATEWAY")
        symbols = row.get("trade_history")
        result = {
            "gateway": gateway_name,
            "connection": row["state"],
            "initialized": row["trades_initialized"],
            "state": row.get("trade_history_state", "coverage_not_reported"),
            "scope": row.get("trade_history_scope"),
            "symbols": symbols,
        }
        if row["kind"] == "qmt":
            result.update(sync_complete=row.get("trade_history_sync_complete", False),
                          trading_day=row.get("trade_history_trading_day"),
                          last_sync_at=row.get("trade_history_synced_at"),
                          native_cross_day_query=False, local_history_persistent=True)
            if vt_symbol is not None:
                result["symbol"] = {"state": result["state"], "synchronized": result["sync_complete"]}
            return result
        if vt_symbol is not None:
            result["symbol"] = (symbols or {}).get(vt_symbol, {
                "state": "not_tracked" if symbols is not None else "coverage_not_reported",
                "synchronized": False,
            })
        return result

    def acquire_market_data(self, gateway_name, vt_symbol, require_release=True):
        runtime = self.main_engine.runtime

        def acquire():
            with runtime.mutex:
                return runtime.market_leases.acquire(gateway_name, vt_symbol, require_release)

        return self.read_on_event_thread(acquire)

    def release_market_data(self, lease_id):
        if not isinstance(lease_id, str) or len(lease_id) != 32:
            raise ValueError("MARKET_LEASE_INVALID")
        runtime = self.main_engine.runtime

        def release():
            with runtime.mutex:
                return runtime.market_leases.release(lease_id)

        return self.read_on_event_thread(release)

    def track_trade_history(self, gateway_name, vt_symbol):
        runtime = self.main_engine.runtime
        if gateway_name not in runtime.status.rows:
            raise ValueError("UNKNOWN_GATEWAY")
        gateway = self.main_engine.gateways.get(gateway_name)
        track = getattr(gateway, "track_trade_history", None)
        if track is None:
            raise NotImplementedError("TRADE_HISTORY_TRACKING_UNSUPPORTED")
        if not runtime.status.snapshot()[gateway_name]["authenticated"]:
            raise RuntimeError("GATEWAY_NOT_AUTHENTICATED")
        contract = self.main_engine.get_contract(vt_symbol)
        if contract is None or contract.gateway_name != gateway_name:
            raise ValueError("CONTRACT_GATEWAY_MISMATCH_OR_NOT_INITIALIZED")
        track(contract)
        return self.get_trade_history_status(gateway_name, vt_symbol)

    def connect_gateway(self, gateway_name):
        # No caller-provided credentials/configuration are accepted by RPC.
        return self.main_engine.runtime.connect_gateway(gateway_name)

    def wake_clients(self):
        def wake():
            if self.server.is_active():
                self.server.publish("", Event("eCentralWake"))

        timer = Timer(0.2, wake)
        timer.daemon = True
        timer.start()
        return True

    def pub_probe(self, nonce):
        if not isinstance(nonce, str) or len(nonce) != 32:
            raise ValueError("INVALID_NONCE")
        self.event_engine.put(Event("eCentralProbe", nonce))
        return True

    def process_event(self, event):
        if (
            event.type in (EVENT_TIMER, CONTROL_EVENT, "eCentralPositionsEnd")
            or not self.server.is_active()
        ):
            return
        outgoing = copy(event)
        outgoing.data = rpc_record(event.data, self.local_zone)
        self.sequence += 1
        outgoing.central_sequence = self.sequence
        outgoing.central_instance = self.main_engine.runtime.instance_id
        self.server.publish("", outgoing)

    def close(self):
        super().close()
        self.event_engine.unregister(CONTROL_EVENT, self.on_read)
        self.event_engine.unregister_general(self.process_event)


class CentralRpcApp(RpcServiceApp):
    engine_class = CentralRpcEngine
