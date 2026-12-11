from base64 import urlsafe_b64encode
from datetime import datetime, timezone
from time import time
from types import SimpleNamespace
from unittest.mock import Mock
from threading import RLock

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from trading_server.order_rpc import OrderRpc, canonical

SUBJECT = "test-operator"
SYMBOL = "BTCUSDT_SWAP_BINANCE.GLOBAL"
G = "BINANCE_PORTFOLIO_LIVE"
A = "PORTFOLIO_USD"
ORDER = dict(gateway=G, account=A, vt_symbol=SYMBOL, direction="LONG", offset="OPEN", order_type="LIMIT",
             price="41515.10", volume="0.001", time_in_force="GTX", post_only=True, reduce_only=False,
             client_order_id="example-1")
SCOPES = ["trading:preview", "trading:submit", "trading:cancel"]


def setup_rpc(path):
    key = Ed25519PrivateKey.generate()
    public_key = path / "operator.pub"
    public_key.write_bytes(key.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo))
    gate = SimpleNamespace(record_lock=RLock(), records={"orders": {}}, uncertain=set(), stream_connected=True,
                           place_prepared_order=Mock(side_effect=TimeoutError), rest_api=Mock())
    entry = {"kind": "binance_portfolio", "enable_trading": True}
    runtime = SimpleNamespace(root=path, policy=SimpleNamespace(allow_trading=True),
                              entry=lambda g: entry, main=SimpleNamespace(gateways={G: gate}))
    cfg = dict(operator_public_key=str(public_key), stop_file=str(path / "stop"), stop_new_orders=False,
               revoke_file=str(path / "revoke"),
               venues={G:dict(account=A, actions=["preview","submit","cancel"], symbols=[SYMBOL], max_volume="1",
                              max_notional="1000", per_minute=2)})
    rpc = OrderRpc(runtime, cfg)
    rpc.prepare = Mock(return_value=(gate, {"symbol": "BTCUSDT"}, {"checks":{"contract_rules":True}}))
    return rpc, gate, key, entry


def signed(rpc, key, order):
    expiry = int(time()) + 60
    message = canonical(["trading-order-v2", SUBJECT, "submit", rpc.normalize(order), expiry]).encode()
    return {"expires": expiry, "signature": urlsafe_b64encode(key.sign(message)).decode()}


def submit(rpc, order, signature, scopes=SCOPES):
    return rpc.call(SUBJECT, scopes, int(time())+60, "submit", order, signature)


def test_permissions_preview_and_revocation(tmp_path):
    rpc, gate, key, entry = setup_rpc(tmp_path)
    good = signed(rpc, key, ORDER)
    assert submit(rpc, ORDER, good, [])["error"] == "INSUFFICIENT_SCOPE"
    entry["enable_trading"] = False
    assert submit(rpc, ORDER, good)["error"] == "TRADING_ACTION_FORBIDDEN"
    entry["enable_trading"] = True
    preview = rpc.call(SUBJECT, SCOPES, int(time())+60, "preview", ORDER)
    assert preview["ok"] and preview["normalized"]["time_in_force"] == "GTX"
    (tmp_path/"revoke").touch()
    assert submit(rpc, ORDER, good)["error"] == "TRADING_ACTION_FORBIDDEN"
    assert gate.place_prepared_order.call_count == 0


def test_durable_conflict_recovery_and_no_resubmit(tmp_path):
    rpc, gate, key, _ = setup_rpc(tmp_path)
    sig = signed(rpc, key, ORDER)
    accepted = submit(rpc, ORDER, sig)
    assert accepted["state"] == "UNKNOWN"
    assert gate.place_prepared_order.call_count == 1
    restored = OrderRpc(rpc.runtime, rpc.cfg)
    assert submit(restored, ORDER, sig)["state"] == "UNKNOWN"
    assert gate.rest_api.query_one.called
    gate.records["orders"][accepted["order_key"]] = dict(status="PARTIALLY_FILLED", orderId=123)
    assert submit(restored, ORDER, sig)["state"] == "PARTIALLY_FILLED"
    assert submit(restored, ORDER | {"price": "41400"}, sig)["error"] == "CONFLICTING_CLIENT_ORDER_ID"
    assert gate.place_prepared_order.call_count == 1


def test_semantics_rejected_without_sending(tmp_path):
    rpc, gate, _, _ = setup_rpc(tmp_path)
    for change, code in [
        ({"order_type":"MARKET"}, "UNSUPPORTED_ORDER_TYPE_OR_TIME_IN_FORCE"),
        ({"time_in_force":"GTC"}, "POST_ONLY_REQUIRES_GTX"),
        ({"offset":"CLOSE"}, "CLOSE_REQUIRES_REDUCE_ONLY"),
        ({"volume":"0"}, "INVALID_DECIMAL"),
        ({"price":"NaN"}, "INVALID_DECIMAL"),
    ]:
        assert submit(rpc, ORDER | change, {})["error"] == code
    assert not gate.place_prepared_order.called


def test_ib_gtc_preview_never_submits(tmp_path):
    from vnpy.trader.constant import Product

    rpc, gate, key, entry = setup_rpc(tmp_path)
    entry["kind"] = "ib"
    symbol = "AAPL-USD-STK.SMART"
    rpc.cfg["venues"][G] = {"account": A, "actions": ["preview", "submit", "cancel"]}
    rpc.runtime.status = SimpleNamespace(snapshot=lambda: {
        G: {"state": "READY", "account_initialized": True, "orders_initialized": True},
    })
    rpc.runtime.snapshots = SimpleNamespace(view=lambda *_: {
        "items": [{"accountid": "SIM_ACCOUNT.USD", "available": 100}],
        "state": "live", "confirmed_at": datetime.now(timezone.utc).isoformat(),
    })
    gate.api = SimpleNamespace(account="SIM_ACCOUNT", contracts={
        symbol: SimpleNamespace(product=Product.EQUITY, vt_symbol=symbol, pricetick=0.01),
    })
    gate.ib_orders = Mock()
    gate.ib_orders.prepare.return_value = (SimpleNamespace(currency="USD"), object())
    del rpc.prepare
    order = ORDER | {"offset": "NONE", "time_in_force": "GTC", "post_only": False,
                     "vt_symbol": symbol, "price": "100.01", "volume": "1"}
    preview = rpc.call(SUBJECT, SCOPES, int(time()) + 60, "preview", order)
    assert preview["ok"] and preview["normalized"]["time_in_force"] == "GTC"
    assert not preview["can_submit"]
    assert gate.ib_orders.prepare.call_args.args[1] == "GTC"
    proof = signed(rpc, key, order)
    assert submit(rpc, order, proof)["error"] == "TRADING_ACTION_FORBIDDEN"
    gate.ib_orders.place_prepared_order.assert_not_called()
    assert submit(rpc, order | {"time_in_force": "GTX"}, proof)["error"] == "UNSUPPORTED_ORDER_TYPE_OR_TIME_IN_FORCE"
