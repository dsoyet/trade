"""Native script orders. No brokerage connections."""

import json
import socket
from uuid import uuid4
from unittest.mock import Mock
from types import SimpleNamespace

import pytest

from trading_server.strategy_orders import StrategyOrders, capabilities
from trading_server.strategy_rpc import StrategyListener
from test_order_rpc import setup_rpc, G


def fixture(folder):
    base, gate, _ = setup_rpc(folder)
    gate.gateway_name = G
    gate.hedged = False
    gate.prepare_order = Mock(return_value={"symbol": "PAIR"})
    gate.place_prepared_order.side_effect = None
    runtime = base.runtime
    snapshot = runtime.status.snapshot
    runtime.status.snapshot = lambda: {G: dict(snapshot()[G], orders_initialized=True)}
    runtime.cfg = {"transactional_rpc": base.cfg}
    runtime.rpc = SimpleNamespace(transaction_guard=object())
    return runtime, gate, StrategyOrders(runtime, base.cfg)


def order():
    return dict(
        vt_symbol="PAIR.GLOBAL",
        direction="LONG",
        offset="OPEN",
        order_type="LIMIT",
        price="1.25",
        volume="12",
        time_in_force="GTX",
        post_only=True,
        reduce_only=False,
    )


def test_script_channel(tmp_path):
    runtime, gate, _ = fixture(tmp_path)
    listener = StrategyListener(
        runtime, dict(host="127.0.0.1", port=0, source="127.0.0.1")
    )
    key = uuid4().hex

    def send(payload, method="send_order", gateway=G):
        with socket.create_connection(listener.server.server_address, timeout=5) as s:
            s.sendall(
                (
                    json.dumps(dict(method=method, args=[key, gateway, payload])) + "\n"
                ).encode()
            )
            return json.loads(s.makefile("rb").readline())

    try:
        assert send(order(), "approve")["state"] == "REJECTED"
        assert send(order(), gateway="OTHER")["state"] == "REJECTED"
        a = send(order())
        assert a["state"] == "PENDING" and a["vt_orderid"].startswith(G + ".")
        assert send(order())["vt_orderid"] == a["vt_orderid"]
        assert send(order() | dict(volume="1"))["code"] == "CONFLICTING_CLIENT_ORDER_ID"
        assert gate.prepare_order.call_args.args[0].extra == {"post_only": True}
        gate.place_prepared_order.assert_called_once()
        runtime.main.get_order = Mock(
            return_value=SimpleNamespace(
                gateway_name=G,
                is_active=lambda: True,
                orderid="manual",
                create_cancel_request=lambda: "native",
            )
        )
        gate.cancel_order = Mock()
        key = uuid4().hex
        assert send({"vt_orderid": G + ".manual"}, "cancel_order")["gateway_received"]
        gate.cancel_order.assert_called_once_with("native")
    finally:
        listener.close()


def test_no_replay_and_native_parameters(tmp_path):
    runtime, gate, orders = fixture(tmp_path)
    gate.place_prepared_order.side_effect = TimeoutError
    key = uuid4().hex
    payload = order() | dict(
        offset="CLOSE",
        reduce_only=True,
        post_only=False,
        time_in_force=None,
        order_type="MARKET",
        price=None,
    )
    assert orders.route("send_order", key, G, payload)["state"] == "UNKNOWN"
    assert (
        StrategyOrders(runtime, orders.cfg).route("send_order", key, G, payload)[
            "state"
        ]
        == "UNKNOWN"
    )
    gate.place_prepared_order.assert_called_once()
    assert gate.prepare_order.call_args.args[0].offset.name == "CLOSE"
    assert capabilities(runtime, G)["reduce_only"]
    gate.hedged = True
    with pytest.raises(ValueError, match="ONE_WAY"):
        orders.route("send_order", uuid4().hex, G, payload)
    orders.route("send_order", uuid4().hex, G, payload | {"reduce_only": False})
    assert gate.prepare_order.call_args.args[0].offset.name == "CLOSE"
    gate.place_prepared_order.reset_mock()
    gate.hedged = False
    gate.prepare_order.side_effect = ValueError("INVALID_PRICE_TICK_OR_RANGE")
    with pytest.raises(ValueError, match="INVALID_PRICE"):
        orders.route("send_order", uuid4().hex, G, order())
    gate.place_prepared_order.assert_not_called()
