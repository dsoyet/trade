"""No broker transport. Use native Portfolio rules, journal, OMS events and generated references."""

from contextlib import closing
from datetime import datetime, timezone
from time import time
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from vnpy.event import EventEngine
from trading_server.binance_portfolio import BinancePortfolioGateway
from trading_server.strategy_grants import approve, revoke
from trading_server.strategy_orders import StrategyOrders, account_hash
from trading_server.strategy_protocol import VERSION, StrategyClient, digest, encode
from test_binance_portfolio import armed_gateway

G = "TEST_PORTFOLIO"
S = "QQQUSDT_SWAP_BINANCE.GLOBAL"
A = "PORTFOLIO_USD"
PEER = "unix:1000:1234"
LIMIT = dict(
    vt_symbol=S,
    direction="LONG",
    offset="OPEN",
    order_type="LIMIT",
    price="600",
    volume="0.02",
    time_in_force="GTC",
    post_only=False,
    reduce_only=False,
)
MARKET = LIMIT | dict(order_type="MARKET", price=None, time_in_force=None)


def grant(engine, rights=None):
    scope = dict(
        gateway=G,
        account=A,
        symbols=[S],
        permissions=rights
        or [
            "market.read",
            "position.read",
            "account.read",
            "order.read",
            "trade.read",
            "submit",
            "cancel",
        ],
        rules={
            S: dict(
                types=["LIMIT", "MARKET"],
                sides=["LONG:OPEN"],
                max_volume="0.03",
                max_total_volume="0.04",
                limit_range=["500", "700"],
            )
        },
    )
    client = StrategyClient(
        engine.cfg,
        dict(
            instance="case",
            run=uuid4().hex,
            version="1" * 64,
            dependencies="2" * 64,
            scope=scope,
        ),
    )
    values = [
        client.review,
        PEER,
        account_hash(engine.runtime.main.gateways[G], "binance_portfolio"),
        int(time()) + 120,
    ]
    with closing(engine.connect()) as db, db:
        approve(db, *values, digest(values))
    return client


def packet(client, action, args, nonce):
    body = dict(run=client.run, binding=digest(client.review), action=action, args=args)
    return [body, client.key.sign(encode([VERSION, nonce, body])).hex()]


def call(engine, client, action, **args):
    nonce = uuid4().hex
    return engine.handle(PEER, nonce, packet(client, action, args, nonce))


@pytest.fixture
def setup(tmp_path):
    gate = armed_gateway(BinancePortfolioGateway(EventEngine(), G))
    gate.hedged = False
    gate.rules["QQQUSDT"]["quoteAsset"] = "USDT"
    gate.rest_api.key = "fixture"
    gate.rest_api.add_request = Mock()
    rows = {}
    gate.on_order = lambda order: rows.update({order.vt_orderid: order})
    status = dict(
        state="READY",
        account_initialized=True,
        authenticated=True,
        orders_initialized=True,
        trades_initialized=True,
    )

    def snapshot(gateway, table):
        item = dict(gateway_name=G, accountid=A, available=999, vt_symbol=S)
        return dict(
            state="live",
            data_at=datetime.now(timezone.utc).isoformat(),
            items=[
                item,
                item
                | dict(accountid="wrong", vt_symbol="X.LOCAL", source_account="other"),
            ],
        )

    runtime = SimpleNamespace(
        root=tmp_path,
        entry=lambda _: dict(kind="binance_portfolio"),
        main=SimpleNamespace(
            gateways={G: gate}, get_tick=lambda _: None, get_order=rows.get
        ),
        status=SimpleNamespace(snapshot=lambda: {G: status}),
        policy=gate.policy,
        snapshots=SimpleNamespace(view=snapshot),
        rpc=SimpleNamespace(
            read_on_event_thread=lambda fn: fn(), table_rows=lambda *a: rows.values()
        ),
    )
    engine = StrategyOrders(
        runtime,
        dict(
            audience="local",
            enabled=True,
            execution_enabled=True,
            stop_file=str(tmp_path / "stop"),
        ),
    )
    return engine, grant(engine), gate


def report(gate, result, status, filled):
    native = gate.records["orders"][result["order_key"]]
    gate.accept_order(
        native | dict(orderId=7, status=status, executedQty=filled), "fixture"
    )


def test_orders(setup):
    engine, c, g = setup
    for table in ("positions", "accounts"):
        assert len(call(engine, c, "read", table=table)["items"]) == 1
    first = call(engine, c, "submit", id="first", order=LIMIT)
    assert first["state"] == "PENDING", first
    assert call(engine, c, "submit", id="first", order=LIMIT) == first
    assert (
        call(engine, c, "submit", id="first", order=MARKET)["error"]
        == "CONFLICTING_CLIENT_ORDER_ID"
    )
    assert g.rest_api.add_request.call_count == 1
    report(g, first, "PARTIALLY_FILLED", "0.01")
    trades = []
    g.on_trade = trades.append
    g.accept_trade(
        dict(
            symbol="QQQUSDT",
            id=42,
            orderId=7,
            side="BUY",
            price="600",
            qty="0.01",
            time=int(time() * 1000),
        ),
        "fixture",
    )
    original = engine.runtime.rpc.table_rows
    engine.runtime.rpc.table_rows = lambda table, gate: (
        trades if table == "trades" else original(table, gate)
    )
    fill = call(engine, c, "read", table="trades")["items"][0]
    assert fill["volume"] == 0.01 and fill["vt_orderid"] == first["vt_orderid"]
    oid = first["vt_orderid"]
    engine = StrategyOrders(engine.runtime, engine.cfg)
    assert call(engine, c, "operation", id="first")["state"] == "PARTIALLY_FILLED"
    assert call(engine, c, "read", table="orders")["items"][0]["traded"] == 0.01
    other = grant(engine)
    cancel = dict(vt_orderid=oid)
    assert (
        call(engine, other, "cancel", id="x", order=cancel)["error"]
        == "OWNERSHIP_UNVERIFIED"
    )
    assert call(engine, other, "operation", id="first")["error"] == "NO_INTENT"
    native = engine.runtime.main.get_order(oid)
    native.source_account = "foreign"
    assert (
        call(engine, c, "cancel", id="bad", order=cancel)["error"] == "OWNER_CONFLICT"
    )
    native.source_account = None
    assert call(engine, c, "cancel", id="own", order=cancel)["state"] == "PENDING"
    assert (
        call(engine, c, "cancel", id="another", order=cancel)["error"]
        == "CANCEL_ALREADY_RECORDED"
    )
    report(g, first, "CANCELED", "0.01")
    assert call(engine, c, "operation", id="own")["state"] == "CANCELLED"
    market = call(engine, c, "submit", id="second", order=MARKET)
    assert market["state"] == "PENDING", market
    params = g.rest_api.add_request.call_args.kwargs["params"]
    assert params["type"] == "MARKET" and "price" not in params
    report(g, market, "FILLED", "0.02")
    assert call(engine, c, "operation", id="second")["state"] == "FILLED"
    assert (
        call(engine, c, "submit", id="over", order=LIMIT)["error"]
        == "TOTAL_VOLUME_LIMIT"
    )
    assert g.rest_api.add_request.call_count == 3
    assert call(engine, c, "retire")["ok"]
    assert call(engine, c, "check")["error"] == "REVOKED"


def test_scope_identity_and_revocation(setup, tmp_path):
    engine, c, g = setup
    req = packet(c, "check", {}, "one")
    assert engine.handle(PEER, "two", req)["error"] == "INVALID_PROOF"
    assert engine.handle("unix:1:1", "one", req)["error"] == "NO_GRANT"
    c.review["version"] = "3" * 64
    assert call(engine, c, "check")["error"] == "BINDING_CHANGED"
    c.review["version"] = "1" * 64
    for change in (
        dict(direction="SHORT"),
        dict(vt_symbol="X.LOCAL"),
        dict(gateway="Y"),
        dict(volume="1"),
        dict(price="800"),
        dict(account="other"),
    ):
        assert "error" in call(engine, c, "submit", id="denied", order=LIMIT | change)
    g.rest_api.key = "different"
    assert call(engine, c, "check")["error"] == "ACCOUNT_NOT_READY"
    g.rest_api.key = "fixture"
    (tmp_path / "stop").touch()
    assert (
        call(engine, c, "submit", id="halted", order=LIMIT)["error"]
        == "TRADING_DISABLED"
    )
    (tmp_path / "stop").unlink()
    engine.cfg["enabled"] = False
    assert call(engine, c, "check")["error"] == "STRATEGY_DISABLED"
    engine.cfg["enabled"] = True
    restricted = grant(engine, ["market.read", "submit"])
    assert call(engine, restricted, "read", table="trades")["error"] == "READ_FORBIDDEN"
    with closing(engine.connect()) as db, db:
        revoke(db, c.run)
        db.execute(
            "UPDATE strategy_grants SET expires=0 WHERE run=?", (restricted.run,)
        )
    assert call(engine, c, "check")["error"] == "REVOKED"
    assert call(engine, restricted, "check")["error"] == "EXPIRED"
    g.rest_api.add_request.assert_not_called()


def test_unknown_never_replayed(setup):
    engine, c, g = setup
    g.rest_api.add_request.side_effect = TimeoutError
    assert call(engine, c, "submit", id="lost", order=LIMIT)["state"] == "UNKNOWN"
    engine = StrategyOrders(engine.runtime, engine.cfg)
    assert call(engine, c, "submit", id="lost", order=LIMIT)["state"] == "UNKNOWN"
    assert (
        call(engine, c, "submit", id="fresh", order=LIMIT)["error"]
        == "UNRESOLVED_INTENT"
    )
    assert g.rest_api.add_request.call_count == 1
    with closing(engine.connect()) as db:
        assert (
            db.execute("SELECT count(*) FROM audit WHERE code='UNKNOWN'").fetchone()[0]
            == 1
        )


def test_ctp_restart_loses_native_session_proof(setup):
    from vnpy.trader.object import OrderRequest
    from vnpy.trader.constant import OrderType, Direction, Exchange, Offset, Status

    engine, _, _ = setup
    runtime = engine.runtime
    runtime.entry = lambda name: dict(kind="ctp")
    runtime.instance_id = "first"
    gate = SimpleNamespace(
        source_account="fixture",
        td_api=SimpleNamespace(userid="fixture", login_status=True),
    )
    runtime.main.gateways[G] = gate
    symbol = "TEST.SHFE"
    req = OrderRequest(
        symbol="TEST",
        exchange=Exchange.SHFE,
        direction=Direction.LONG,
        type=OrderType.LIMIT,
        volume=1,
        price=600,
        offset=Offset.OPEN,
    )
    native = req.create_order_data("1_1_42", G)
    native.status = Status.NOTTRADED
    runtime.main.send_order = Mock(return_value=native.vt_orderid)
    runtime.main.cancel_order = Mock()
    runtime.main.get_order = lambda oid: native
    runtime.rpc.transaction_guard = SimpleNamespace(parse=lambda *a, **kw: (G, req))
    scope = dict(
        gateway=G,
        account="CTP_PRIMARY",
        symbols=[symbol],
        permissions=["market.read", "submit", "cancel"],
        rules={
            symbol: dict(
                types=["LIMIT"],
                sides=["LONG:OPEN"],
                max_volume="1",
                max_total_volume="3",
                limit_range=["500", "700"],
            )
        },
    )
    c = StrategyClient(
        engine.cfg,
        dict(
            instance="case",
            run=uuid4().hex,
            version="1" * 64,
            dependencies="2" * 64,
            scope=scope,
        ),
    )
    values = [c.review, PEER, account_hash(gate, "ctp"), int(time()) + 120]
    with closing(engine.connect()) as db, db:
        approve(db, *values, digest(values))
    order = LIMIT | dict(vt_symbol=symbol, time_in_force="DAY", volume="1")
    assert call(engine, c, "submit", id="first", order=order)["state"] == "ACCEPTED"
    runtime.instance_id = "next"
    assert call(engine, c, "operation", id="first")["state"] == "UNKNOWN"
    assert "error" in call(
        engine, c, "cancel", id="bad", order=dict(vt_orderid=native.vt_orderid)
    )
    assert (
        call(engine, c, "submit", id="again", order=order)["error"]
        == "UNRESOLVED_INTENT"
    )
    runtime.main.send_order.assert_called_once()
    runtime.main.cancel_order.assert_not_called()


def test_disabled_listener_and_mcp_limit_boundary(setup):
    from trading_server.strategy_rpc import StrategyListener
    from trading_server.order_rpc import OrderRpc

    engine, c, g = setup
    with pytest.raises(PermissionError, match="STRATEGY_DISABLED"):
        StrategyListener(engine.runtime, {"enabled": False})
    with pytest.raises(ValueError, match="UNSUPPORTED_ORDER_TYPE"):
        OrderRpc(engine.runtime, engine.cfg).normalize(
            MARKET
            | dict(gateway=G, account=A, client_order_id="test", time_in_force="GTC")
        )
    g.policy.allow_trading = False
    assert (
        call(engine, c, "submit", id="off", order=LIMIT)["error"] == "TRADING_DISABLED"
    )
    g.rest_api.add_request.assert_not_called()


def test_checkpoint_requires_new_grant_and_live_tables(setup):
    engine, old, _ = setup
    new = grant(engine)

    def check(c):
        return call(engine, c, "reconcile", previous_run=old.run)

    assert check(new)["error"] == "PREVIOUS_GRANT_UNVERIFIED"
    assert call(engine, old, "retire")["ok"]
    assert check(grant(engine, ["market.read", "submit"]))["error"] == "READ_FORBIDDEN"
    assert check(new) == dict(positions=1, active_orders=0, trades=0, unsettled=0)
    engine.runtime.status.snapshot()[G]["trades_initialized"] = False
    assert check(new)["error"] == "TABLE_NOT_READY"


@pytest.mark.parametrize("lost", [True, False])
def test_checkpoint_does_not_replay(setup, lost):
    engine, old, g = setup
    if lost:
        g.rest_api.add_request.side_effect = TimeoutError
    order = call(engine, old, "submit", id="first", order=LIMIT)
    if not lost:
        report(g, order, "PARTIALLY_FILLED", "0.01")
    original = engine.runtime.rpc.table_rows
    engine.runtime.rpc.table_rows = lambda table, gate: (
        original(table, gate) if table == "orders" else []
    )
    assert call(engine, old, "retire")["ok"]
    engine = StrategyOrders(engine.runtime, engine.cfg)
    result = call(engine, grant(engine), "reconcile", previous_run=old.run)
    assert result["unsettled"] == 1, result
    if not lost:
        assert result["active_orders"] == 1
    assert g.rest_api.add_request.call_count == 1


def test_execution_switch_independent_of_grants(setup):
    engine, client, gate = setup
    assert call(engine, client, "check")["ok"]
    for flag in (False, None, "true"):
        engine.cfg["execution_enabled"] = flag
        assert (
            call(engine, client, "submit", id="closed", order=LIMIT)["error"]
            == "EXECUTION_DISABLED"
        )
        assert (
            call(engine, client, "cancel", id="cancel", order={"vt_orderid": "TEST.0"})[
                "error"
            ]
            == "EXECUTION_DISABLED"
        )
    gate.rest_api.add_request.assert_not_called()
