from datetime import datetime, timezone
from hashlib import sha256
from threading import RLock
from time import time
from types import SimpleNamespace
from unittest.mock import Mock

from trading_server.order_rpc import OrderRpc, canonical


SUBJECT = "test-operator"
REQUEST = "01" * 16
G = "BINANCE_PORTFOLIO_LIVE"
A = "PORTFOLIO_USD"
ORDER = dict(gateway=G, account=A, symbol="BTCUSDT_SWAP_BINANCE", exchange="GLOBAL",
             direction="LONG", offset="OPEN", order_type="LIMIT", price="41515.10",
             volume="0.001", time_in_force="GTX", post_only=True, reduce_only=False)
SCOPES = ["trading:preview", "trading:submit", "trading:cancel"]


def setup_rpc(root):
    gate = SimpleNamespace(record_lock=RLock(), records={"orders": {}}, uncertain=set(),
                           stream_connected=True, place_prepared_order=Mock(side_effect=TimeoutError), rest_api=Mock())
    entry = {"kind": "binance_portfolio"}
    runtime = SimpleNamespace(root=root, policy=SimpleNamespace(allow_trading=True),
                              entry=lambda _: entry, main=SimpleNamespace(gateways={G: gate}),
                              status=SimpleNamespace(snapshot=lambda: {G: {
                                  "state": "READY", "authenticated": True, "account_initialized": True,
                              }}))
    cfg = {"stop_file": str(root / "stop")}
    rpc = OrderRpc(runtime, cfg)
    rpc.prepare = Mock(return_value=(gate, {"symbol": "BTCUSDT"}, {"checks": {"contract_rules": True}}))
    return rpc, gate, entry


def confirmation(order, expires=None):
    expires = expires if expires is not None else int(time()) + 60
    digest = sha256(canonical(["trading-mcp-approval-v1", REQUEST, SUBJECT, "submit", order, expires]).encode())
    return {"actor": SUBJECT, "expires": expires, "digest": digest.hexdigest()}


def test_permissions_exact_confirmation_and_revocation(tmp_path):
    rpc, gate, _ = setup_rpc(tmp_path)
    assert not rpc.get_trading_permissions(G, A, SUBJECT, [])["actions"]["submit"]
    assert rpc.get_trading_permissions(G, "other", SUBJECT, SCOPES)["error"] == "GATEWAY_OR_ACCOUNT_FORBIDDEN"
    assert rpc.preview_trading_intent("submit", ORDER, SUBJECT)["valid"]
    assert rpc.execute_trading_intent(REQUEST, "submit", ORDER, {"confirm": True})["state"] == "REJECTED"
    assert rpc.execute_trading_intent(REQUEST, "submit", ORDER | {"price": "1"}, confirmation(ORDER))[
        "code"] == "INVALID_CONFIRMATION"
    assert rpc.execute_trading_intent(REQUEST, "submit", ORDER | {"account": "other"}, confirmation(ORDER))[
        "code"] == "INVALID_CONFIRMATION"
    assert rpc.execute_trading_intent(REQUEST, "submit", ORDER, confirmation(ORDER, int(time()) - 1))[
        "code"] == "ACCESS_EXPIRED"
    rpc.runtime.policy.allow_trading = False
    assert rpc.execute_trading_intent(REQUEST, "submit", ORDER, confirmation(ORDER))["code"] == "TRADING_ACTION_FORBIDDEN"
    rpc.runtime.policy.allow_trading = True
    (tmp_path / "stop").touch()
    assert rpc.execute_trading_intent(REQUEST, "submit", ORDER, confirmation(ORDER))["code"] == "TRADING_ACTION_FORBIDDEN"
    gate.place_prepared_order.assert_not_called()


def test_durable_conflict_recovery_and_no_resubmit(tmp_path):
    rpc, gate, _ = setup_rpc(tmp_path)
    accepted = rpc.execute_trading_intent(REQUEST, "submit", ORDER, confirmation(ORDER))
    assert accepted["state"] == "UNKNOWN"
    restored = OrderRpc(rpc.runtime, rpc.cfg)
    assert restored.execute_trading_intent(REQUEST, "submit", ORDER, confirmation(ORDER))["state"] == "UNKNOWN"
    gate.records["orders"][accepted["order_key"]] = dict(status="PARTIALLY_FILLED", orderId=123)
    result = restored.get_trading_operation(REQUEST, SUBJECT)
    assert result["state"] == "ACCEPTED" and result["broker_state"] == "PARTIALLY_FILLED"
    assert restored.get_trading_operation(REQUEST, "other")["state"] == "UNKNOWN"
    changed = ORDER | {"price": "41400"}
    assert restored.execute_trading_intent(REQUEST, "submit", changed, confirmation(changed))[
        "code"] == "CONFLICTING_CLIENT_ORDER_ID"
    gate.place_prepared_order.assert_called_once()


def test_ib_gtc_preview_and_mock_submission(tmp_path):
    rpc, gate, entry = setup_rpc(tmp_path)
    entry["kind"] = "ib"
    rpc.runtime.status = SimpleNamespace(snapshot=lambda: {
        G: {"state": "READY", "authenticated": True, "account_initialized": True,
            "orders_initialized": True, "trades_initialized": True},
    })
    rpc.runtime.snapshots = SimpleNamespace(view=lambda *_: {
        "items": [{"accountid": "SIM_ACCOUNT.USD", "available": 100}],
        "state": "live", "confirmed_at": datetime.now(timezone.utc).isoformat(),
    })
    gate.api = SimpleNamespace(account="SIM_ACCOUNT")
    gate.ib_orders = Mock()
    gate.ib_orders.prepare.return_value = (
        SimpleNamespace(currency="USD", conId=101, multiplier="1"), object(), {"quantity_step": "1"},
    )
    gate.ib_orders.reconcile_intent.return_value = None
    del rpc.prepare
    order = ORDER | {"account": "IB_PRIMARY", "offset": "NONE", "time_in_force": "GTC", "post_only": False,
                     "symbol": "SGOV-USD-STK", "exchange": "SMART", "price": "100.01", "volume": "1"}
    assert rpc.preview_trading_intent("submit", order, SUBJECT)["valid"]
    assert gate.ib_orders.prepare.call_args.args[1] == "GTC"
    gate.ib_orders.place_prepared_order.assert_not_called()
    assert rpc.execute_trading_intent(REQUEST, "submit", order, confirmation(order))["state"] == "PENDING"
    assert rpc.execute_trading_intent(REQUEST, "submit", order, confirmation(order))["state"] == "PENDING"
    gate.ib_orders.place_prepared_order.assert_called_once()
