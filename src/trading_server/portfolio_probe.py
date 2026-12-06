"""Explicit bounded real-account PAPI read-only acceptance, no trading."""

import argparse
import json
import math
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path


def run(root):
    root = Path(root).resolve()
    path = root / "config/server.binance-portfolio.local.json"
    cfg = dict(
        mode="headless",
        runtime="../runtime/binance-portfolio-check",
        allow_connections=True,
        allow_trading=False,
        logging={"console": False, "level": "INFO"},
        rpc={"rep": "tcp://127.0.0.1:4101", "pub": "tcp://127.0.0.1:4102"},
        gateways=[
            dict(
                name="BINANCE_PORTFOLIO_LIVE",
                kind="binance_portfolio",
                enabled=True,
                auto_connect=True,
                setting_file="../secrets/binance.json",
            )
        ],
    )
    if path.exists() and json.loads(path.read_text(encoding="utf-8-sig")) != cfg:
        raise RuntimeError("EXISTING_CONFIG_DIFFERS")
    if not path.exists():
        path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    from .config import load
    from .bootstrap import prepare

    cfg = load(path)
    prepare(cfg["runtime"])
    from .service import Runtime
    from vnpy.rpc import RpcClient
    from vnpy.trader.object import SubscribeRequest
    from vnpy.trader.constant import Exchange

    server = Runtime(cfg)
    name = "BINANCE_PORTFOLIO_LIVE"
    report = dict(checked_at=datetime.now(timezone.utc).isoformat(), read_only=True)
    try:
        deadline = time.monotonic() + 50
        first_account_time = None
        first_positions_time = None
        while time.monotonic() < deadline:
            state = server.status.snapshot()[name]
            if not first_positions_time and state["positions_initialized"]:
                first_positions_time = state.get("positions_initialized_at")
            if not first_account_time and state["account_initialized"]:
                first_account_time = state.get("account_initialized_at")
                contracts = server.main.get_all_contracts()
                symbols = {
                    p.symbol for p in server.main.get_all_positions() if p.volume
                }
                symbols.add("BTCUSDT_SWAP_BINANCE")
                for contract in contracts:
                    if contract.symbol in symbols:
                        server.main.subscribe(
                            SubscribeRequest(contract.symbol, Exchange.GLOBAL), name
                        )
            valid = any(
                t.bid_price_1 > 0 and t.ask_price_1 > 0
                for t in server.main.get_all_ticks()
            )
            if (
                state["state"] == "READY"
                and valid
                and first_account_time
                and state.get("account_initialized_at") != first_account_time
                and first_positions_time
                and state.get("positions_initialized_at") != first_positions_time
            ):
                break
            time.sleep(0.2)
        client = RpcClient()
        client.callback = lambda *args: None
        client.subscribe_topic("")
        client.start(cfg["rpc"]["rep"], cfg["rpc"]["pub"])
        try:
            snap = client.get_gateway_snapshot(name, timeout=7000)
        finally:
            client.wake_clients(timeout=1000)
            client.stop()
            client.join()
        report.update(
            status=snap["status"],
            repeated_account_refresh=bool(
                first_account_time
                and snap["status"].get("account_initialized_at") != first_account_time
            ),
            repeated_positions_refresh=bool(
                first_positions_time
                and snap["status"].get("positions_initialized_at")
                != first_positions_time
            ),
            accounts=[
                dict(
                    currency=a.source_currency,
                    balance=a.balance,
                    available=a.available if math.isfinite(a.available) else None,
                    extra=a.extra,
                )
                for a in snap["accounts"]
            ],
            positions=[
                dict(
                    symbol=p.symbol,
                    direction=p.direction.value,
                    quantity=p.volume,
                    entry_price=p.price,
                    unrealized_pnl=p.pnl,
                    extra=p.extra,
                )
                for p in snap["positions"]
                if p.volume
            ],
            active_orders=len(snap["active_orders"]),
            contracts=len(snap["contracts"]),
            rpc_gateway_preserved=all(
                v.gateway_name == name
                for table in ["accounts", "positions", "orders", "ticks"]
                for v in snap[table]
            ),
            ticks=[
                dict(
                    symbol=t.symbol,
                    bid=t.bid_price_1,
                    ask=t.ask_price_1,
                    timestamp=str(t.datetime),
                )
                for t in snap["ticks"]
            ],
        )
        return report
    finally:
        server.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    args = parser.parse_args()
    import sys

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    timer = threading.Timer(100, lambda: os._exit(124))
    timer.daemon = True
    timer.start()
    try:
        report = run(args.root)
        target = Path(args.root) / "artifacts/binance-portfolio-live.json"
        payload = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)
        target.write_text(payload, encoding="utf-8")
        print(payload)
    finally:
        timer.cancel()


if __name__ == "__main__":
    main()
