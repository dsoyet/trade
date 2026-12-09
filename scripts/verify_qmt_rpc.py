"""Read-only real-environment QMT acceptance, with no balances or identifiers printed."""
import argparse
import json
import os
import time
from datetime import datetime
from zoneinfo import ZoneInfo

def main():
    # Native vn.py RPC pickles enum values in the server's configured language.
    os.environ["LANGUAGE"] = "en_US"
    from vnpy.rpc import RpcClient
    from vnpy.trader.constant import Exchange, Interval
    from vnpy.trader.object import HistoryRequest
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host")
    args = parser.parse_args()
    client = RpcClient()
    client.start(f"tcp://{args.host}:4101", f"tcp://{args.host}:4102")
    gateway = "QMT_JUNZHI_LIVE"
    lease = None
    try:
        status = client.get_server_status(timeout=8000)
        states = {name: row["state"] for name, row in status["gateways"].items()}
        print(json.dumps({"gateways": states, "readonly": status["readonly"]}), flush=True)
        if states.get(gateway) != "READY" or not status["readonly"]:
            return 1
        snapshot = client.get_gateway_snapshot(gateway, timeout=8000)
        views = snapshot["account_positions"]
        counts = {table: len(snapshot[table]) for table in ("accounts", "positions", "orders", "trades", "contracts")}
        print(json.dumps({"counts": counts, "account_view": views["accounts"]["state"],
                          "positions_view": views["positions"]["state"],
                          "capabilities": client.get_gateway_capabilities(gateway, timeout=8000)}), flush=True)
        if not counts["accounts"] or any(views[table]["state"] != "live" for table in ("accounts", "positions")):
            return 1
        contract = next(item for item in snapshot["contracts"] if item.vt_symbol == "600000.SSE")
        lease = client.acquire_market_data(gateway, contract.vt_symbol, True, timeout=8000)["lease_id"]
        for _ in range(16):
            quote = client.get_market_data_state(gateway, contract.vt_symbol, timeout=8000)
            if quote.get("tick"):
                break
            time.sleep(0.5)
        print(json.dumps({"tick_received": bool(quote.get("tick")),
                          "quote_state": quote.get("state"), "age_seconds": quote.get("age_seconds")}), flush=True)
        zone = ZoneInfo("Asia/Shanghai")
        now = datetime.now(zone)
        start = now.replace(hour=9, minute=30, second=0, microsecond=0)
        end = now.replace(hour=15, minute=0, second=0, microsecond=0)
        req = HistoryRequest(contract.symbol, Exchange.SSE, start, end, Interval.MINUTE)
        history = client.query_history(req, gateway, timeout=14000)
        print(json.dumps({"native_minute_bars": len(history) if history is not None else None}), flush=True)
        account = snapshot["accounts"][0].accountid
        preview = client.preview_qmt_intent("submit", {
            "gateway": gateway, "account": account, "symbol": contract.symbol, "exchange": "SSE",
            "direction": "LONG", "offset": "OPEN", "order_type": "LIMIT", "price": "1.01", "volume": "100",
        }, timeout=8000)
        active = snapshot["active_orders"]
        cancel = client.preview_qmt_intent("cancel", {
            "gateway": gateway, "account": account, "vt_orderid": active[0].vt_orderid,
        }, timeout=8000) if active else None
        print(json.dumps({"order_preview_valid": preview["valid"], "submit_enabled": preview["can_submit"],
                          "cancel_preview_valid": cancel["valid"] if cancel else None}), flush=True)
        return 0 if quote.get("tick") and preview["valid"] and not preview["can_submit"] else 1
    finally:
        if lease:
            client.release_market_data(lease, timeout=7000)
        client.stop()
        client.join()


if __name__ == "__main__":
    raise SystemExit(main())
