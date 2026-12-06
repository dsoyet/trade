"""Bounded, read-only localhost IB acceptance; never places/cancels orders."""

import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path


def discover(host="127.0.0.1", port=4001, client_id=31):
    from ibapi.client import EClient
    from ibapi.wrapper import EWrapper

    class Discovery(EWrapper, EClient):
        def __init__(self):
            EClient.__init__(self, self)
            self.ready = threading.Event()
            self.accounts = []
            self.codes = []
            self.events = []
            self.first_version = None
            self.valid_id = threading.Event()
            self.positions_end = threading.Event()
            self.raw_positions = []

        def connectAck(self):
            self.first_version = self.serverVersion()
            self.events.append("connect_ack")

        def connectionClosed(self):
            self.events.append("connection_closed")
            self.ready.set()

        def nextValidId(self, orderId):
            self.events.append("next_valid_id")
            self.valid_id.set()

        def position(self, account, contract, position, avgCost):
            self.raw_positions.append((account, float(position)))

        def positionEnd(self):
            self.positions_end.set()

        def managedAccounts(self, accountsList):
            self.accounts = [v for v in accountsList.split(",") if v]
            self.ready.set()

        def error(
            self, reqId, errorTime, errorCode, errorString, advancedOrderRejectJson=""
        ):
            self.codes.append(errorCode)

        def placeOrder(self, *args, **kwargs):
            raise PermissionError("REAL_TRADING_DISABLED")

        cancelOrder = placeOrder
        reqGlobalCancel = placeOrder
        exerciseOptions = placeOrder

    api = Discovery()
    reader = None
    try:
        api.connect(host, port, client_id)
        reader = threading.Thread(target=api.run, daemon=True)
        reader.start()
        # IB sends managedAccounts during startApi initialization. Do not issue
        # FA-only requests before nextValidId/account initialization completes.
        api.ready.wait(15)
        if api.accounts and api.valid_id.wait(5):
            api.reqPositions()
            api.positions_end.wait(8)
        return api.accounts, dict(
            server_version=api.first_version,
            current_server_version=api.serverVersion(),
            error_codes=list(api.codes),
            events=list(api.events),
            reader_alive=reader.is_alive(),
            connected=api.isConnected(),
            positions_query_complete=api.positions_end.is_set(),
            nonzero_position_rows=sum(v != 0 for _, v in api.raw_positions),
        )
    finally:
        api.disconnect()
        if reader:
            reader.join(3)


def run(root):
    root = Path(root).resolve()
    accounts, discovery = discover()
    report = dict(
        checked_at=datetime.now(timezone.utc).isoformat(),
        host="127.0.0.1",
        port=4001,
        mode="read_only_real_IB",
        discovery=discovery,
        managed_accounts_count=len(accounts),
        real_order_calls=0,
        real_cancel_calls=0,
    )
    if len(accounts) != 1:
        report["state"] = (
            "ACCOUNT_SELECTION_REQUIRED" if accounts else "NO_MANAGED_ACCOUNT_RESPONSE"
        )
        report["account_suffixes"] = ["***" + a[-4:] for a in accounts]
        return report
    secret_dir = root / "secrets"
    secret_dir.mkdir(exist_ok=True)
    settings_path = secret_dir / "ib.json"
    settings = {
        "TWS地址": "127.0.0.1",
        "TWS端口": 4001,
        "客户号": 32,
        "交易账户": accounts[0],
    }
    if settings_path.exists():
        existing = json.loads(settings_path.read_text(encoding="utf-8-sig"))
        if existing != settings:
            settings_path = secret_dir / ("ib-probe-" + str(time.time_ns()) + ".json")
    if not settings_path.exists():
        with settings_path.open("x", encoding="utf-8") as stream:
            json.dump(settings, stream, ensure_ascii=False, indent=2)
    cfg_path = root / "config/server.ib.local.json"
    cfg = dict(
        mode="headless",
        runtime="../runtime/ib-local-check",
        allow_connections=True,
        allow_trading=False,
        trusted_network=False,
        rpc={"rep": "tcp://127.0.0.1:4101", "pub": "tcp://127.0.0.1:4102"},
        gateways=[
            dict(
                name="IB_LIVE",
                kind="ib",
                enabled=True,
                auto_connect=True,
                setting_file=str(settings_path),
            )
        ],
    )
    if (
        cfg_path.exists()
        and json.loads(cfg_path.read_text(encoding="utf-8-sig")) != cfg
    ):
        cfg_path = (
            root / "config" / ("server.ib-" + str(time.time_ns()) + ".local.json")
        )
    if not cfg_path.exists():
        with cfg_path.open("x", encoding="utf-8") as stream:
            json.dump(cfg, stream, ensure_ascii=False, indent=2)
    from .config import load
    from .bootstrap import prepare

    cfg = load(cfg_path)
    prepare(cfg["runtime"])
    from .service import Runtime
    from .gateways import after
    from vnpy.trader.object import SubscribeRequest
    from vnpy.trader.constant import Exchange

    runtime = Runtime(cfg)
    try:
        gateway = runtime.main.gateways["IB_LIVE"]
        codes = []
        market_types = {}
        after(gateway.api, "error", lambda p: codes.append(p["errorCode"]))

        def market_type(p):
            tick = gateway.api.ticks.get(p["reqId"])
            if tick:
                market_types[tick.symbol] = p["marketDataType"]

        after(gateway.api, "marketDataType", market_type)
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            if runtime.status.snapshot()["IB_LIVE"]["state"] == "READY":
                break
            if runtime.status.snapshot()["IB_LIVE"]["state"] in (
                "AUTHENTICATION_FAILED",
                "WAITING_MANUAL",
            ):
                break
            time.sleep(0.2)
        report["initial_status"] = runtime.status.snapshot()["IB_LIVE"]
        if report["initial_status"]["state"] == "READY":
            runtime.main.subscribe(
                SubscribeRequest("AAPL-USD-STK", Exchange.SMART), "IB_LIVE"
            )
            runtime.main.subscribe(
                SubscribeRequest("EUR-USD-CASH", Exchange.IDEALPRO), "IB_LIVE"
            )
            deadline = time.monotonic() + 16
            while time.monotonic() < deadline:
                ticks = runtime.main.get_all_ticks()
                valid = {
                    t.symbol
                    for t in ticks
                    if any(v > 0 for v in (t.last_price, t.bid_price_1, t.ask_price_1))
                }
                state = runtime.status.snapshot()["IB_LIVE"]
                stock_answered = (
                    "AAPL-USD-STK" in valid or 10089 in codes or 354 in codes
                )
                queries_answered = (
                    state["orders_initialized"]
                    and state["trades_initialized"]
                    or 321 in codes
                )
                if "EUR-USD-CASH" in valid and stock_answered and queries_answered:
                    break
                time.sleep(0.2)
            snapshot = runtime.rpc.get_gateway_snapshot("IB_LIVE")
            report.update(
                account_rows=len(snapshot["accounts"]),
                currencies=sorted(
                    {
                        getattr(a, "source_currency", None) or "unknown"
                        for a in snapshot["accounts"]
                    }
                ),
                position_rows=len(snapshot["positions"]),
                nonzero_positions=sum(p.volume != 0 for p in snapshot["positions"]),
                order_rows=len(snapshot["orders"]),
                trade_rows=len(snapshot["trades"]),
                contracts=[
                    dict(
                        symbol=c.symbol,
                        exchange=c.exchange.value,
                        name=c.name,
                        size=c.size,
                        pricetick=c.pricetick,
                    )
                    for c in snapshot["contracts"]
                ],
                ticks=[
                    dict(
                        symbol=t.symbol,
                        last=t.last_price,
                        bid=t.bid_price_1,
                        ask=t.ask_price_1,
                        timestamp=str(t.datetime),
                    )
                    for t in snapshot["ticks"]
                ],
            )
            # Test the real account data through the production RPC extension, not a mock.
            from vnpy.rpc import RpcClient

            client = RpcClient()
            client.callback = lambda *args: None
            client.subscribe_topic("")
            client.start(cfg["rpc"]["rep"], cfg["rpc"]["pub"])
            try:
                remote = client.get_gateway_snapshot("IB_LIVE", timeout=7000)
                report["rpc"] = dict(
                    account_rows=len(remote["accounts"]),
                    position_rows=len(remote["positions"]),
                    original_gateway_preserved=all(
                        a.gateway_name == "IB_LIVE" for a in remote["accounts"]
                    ),
                )
            finally:
                client.wake_clients(timeout=1000)
                client.stop()
                client.join()
        report["final_status"] = runtime.status.snapshot()["IB_LIVE"]
        report["ib_error_codes"] = sorted(set(codes))
        report["market_data_types"] = market_types
        report["config_file"] = str(cfg_path)
        return report
    finally:
        runtime.close()


def main():
    import argparse
    import os
    import sys

    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    args = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    timer = threading.Timer(120, lambda: os._exit(124))
    timer.daemon = True
    timer.start()
    try:
        result = run(args.root)
        target = Path(args.root) / "artifacts/ib-local-live.json"
        payload = json.dumps(result, ensure_ascii=False, indent=2)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        target.with_name("ib-local-live-" + stamp + ".json").write_text(
            payload, encoding="utf-8"
        )
        target.write_text(payload, encoding="utf-8")
        print(json.dumps(result, ensure_ascii=False))
    finally:
        timer.cancel()


if __name__ == "__main__":
    main()
