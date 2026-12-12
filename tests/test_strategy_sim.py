"""Local callback fixtures and the real mock Runtime. Never instantiate a live gateway."""

from time import time
from uuid import uuid4

import pytest
from conftest import configuration, wait_for
from trading_server.service import Runtime
from trading_server.strategy_sim import (
    PaperDesk,
    database,
    digest,
    encode,
    instance_key,
    sign,
)
from vnpy.trader.constant import Exchange
from vnpy.trader.object import SubscribeRequest

CONTROL = b"x" * 32
G = "CTP_LIVE"  # existing fixture name, kind=mock
BASE = {"gateway": G, "account": "USD", "symbol": G + "_SYMBOL.LOCAL"}
SCOPE = {
    **BASE,
    "actions": ["buy", "cancel"],
    "seconds": 60,
    "max_price": 105,
    "min_price": 90,
    "max_qty": 1,
    "max_orders": 3,
    "max_exposure": 2,
    "max_notional": 3000,
}


def buy(run, **params):
    return {
        **BASE,
        "run": run,
        "nonce": uuid4().hex,
        "action": "buy",
        "price": 90,
        "qty": 1,
        "deadline": time() + 10,
        **params,
    }


def cancel(run, oid):
    return {
        **BASE,
        "run": run,
        "nonce": uuid4().hex,
        "action": "cancel",
        "oid": oid,
        "deadline": time() + 10,
    }


class Lab:
    def __init__(self, runtime, path):
        self.bindings = {}
        self.path = path
        self.runtime = runtime
        self.restart()

    def restart(self):
        self.desk = PaperDesk(
            self.runtime, self.path, CONTROL, lambda run, _: self.bindings.get(run)
        )

    def enqueue(self, b, key=None):
        with database(self.path) as c:
            return c.execute(
                "INSERT INTO inbox(body,mac) VALUES (?,?)",
                (encode(b), sign(key or instance_key(CONTROL, b["run"]), b)),
            ).lastrowid

    def send(self, b, key=None):
        seq = self.enqueue(b, key)
        self.desk.pump()
        return self.one("SELECT result FROM inbox WHERE seq=?", (seq,))

    def one(self, sql, args=()):
        with database(self.path) as c:
            return c.execute(sql, args).fetchone()[0]

    def proposal(self, **limits):
        run = uuid4().hex
        scope = SCOPE | limits
        self.bindings[run] = {
            "declaration": digest(scope),
            "source": "initial",
            "dependencies": {"vnpy": "4.5.0"},
        }
        return dict(
            action="approve",
            run=run,
            spec=dict(scope=scope, binding=self.bindings[run]),
            deadline=time() + 10,
        )

    def approve(self, **limits):
        b = self.proposal(**limits)
        assert self.send(b, CONTROL) == "APPROVED"
        return b["run"]


@pytest.fixture
def lab(tmp_path):
    server = Runtime(configuration(tmp_path, count=1))
    try:
        wait_for(lambda: server.snapshots.view(G, "accounts")["state"] == "live")
        server.main.subscribe(SubscribeRequest(G + "_SYMBOL", Exchange.LOCAL), G)
        wait_for(
            lambda: server.market_data_state(G, BASE["symbol"], 3)["state"] == "live"
        )
        yield Lab(server, tmp_path / "paper.sqlite")
        gate = server.main.gateways[G]
        assert (
            not gate.requests and not gate.cancels and not server.policy.allow_trading
        )
    finally:
        server.close()


def test_scope_validation_and_control_separation(lab):
    proposal = lab.proposal()
    assert lab.send(proposal) == "SIGNATURE"
    assert lab.send(buy(proposal["run"])) == "NO_GRANT"
    assert lab.send(proposal, CONTROL) == "APPROVED"
    assert lab.send(proposal, CONTROL) == "REUSED_RUN"
    run = proposal["run"]
    for params, reason in [
        ({"gateway": "WRONG"}, "GATEWAY"),
        ({"account": "EUR"}, "ACCOUNT"),
        ({"symbol": "NO.LOCAL"}, "SYMBOL"),
        ({"action": "sell"}, "ACTION"),
        ({"price": 110}, "PRICE"),
        ({"qty": True}, "QUANTITY"),
        ({"qty": 2}, "QUANTITY"),
        ({"qty": 0}, "QUANTITY"),
        ({"override": True}, "FORMAT"),
        ({"deadline": time() - 1}, "DEADLINE"),
    ]:
        assert lab.send(buy(run, **params)) == reason
    assert lab.send(buy(run), instance_key(CONTROL, uuid4().hex)) == "SIGNATURE"
    assert lab.one("SELECT count(*) FROM orders") == 0
    assert lab.one("SELECT count(*) FROM audit WHERE result='SIGNATURE'") == 2


def test_account_revalidated_and_scope_never_inherited(lab, monkeypatch):
    for field in ("source", "dependencies", "declaration"):
        run = lab.approve()
        lab.bindings[run][field] = "changed"
        assert lab.send(buy(run)) == "NOT_ACTIVE"
        assert (
            lab.one("SELECT status FROM grants WHERE run=?", (run,))
            == "INSTANCE_CHANGED"
        )
    run = lab.approve()
    monkeypatch.setattr(
        lab.runtime.snapshots,
        "view",
        lambda *_: {
            "state": "live",
            "gateway_status": "READY",
            "items": [{"accountid": "CHANGED"}],
        },
    )
    assert lab.send(buy(run)) == "NOT_ACTIVE"
    assert lab.one("SELECT status FROM grants WHERE run=?", (run,)) == "ACCOUNT"


def test_expiry_revocation_and_caps(lab, monkeypatch):
    run = lab.approve(seconds=1)
    import trading_server.strategy_sim as sim
    from types import SimpleNamespace

    with monkeypatch.context() as m:
        m.setattr(sim, "time", SimpleNamespace(time=lambda: time() + 2))
        assert lab.send(buy(run)) == "NOT_ACTIVE"
        assert lab.one("SELECT status FROM grants WHERE run=?", (run,)) == "EXPIRED"
    for limits, code in [
        ({"max_notional": 1000}, "NOTIONAL"),
        ({"max_orders": 1}, "ORDERS"),
        ({"max_exposure": 1}, "EXPOSURE"),
    ]:
        run = lab.approve(**limits)
        assert lab.send(buy(run)).startswith(G + ".paper.")
        assert lab.send(buy(run)) == code
    run = lab.approve(actions=["buy"])
    assert lab.send(cancel(run, "unknown")) == "ACTION"
    assert lab.send({"run": run, "action": "revoke"}, CONTROL) == "REVOKED"
    assert lab.send(buy(run)) == "NOT_ACTIVE"


def test_repeated_order_and_ownership(lab):
    a, b = lab.approve(), lab.approve()
    request = buy(a)
    oid = lab.send(request)
    assert lab.send(request) == oid
    assert lab.send(request | {"price": 91}) == "ID_CONFLICT"
    assert lab.one("SELECT count(*) FROM orders") == 1
    wait_for(lambda: lab.runtime.main.get_order(oid))
    assert lab.send(cancel(b, oid)) == "NOT_OWNER"
    native = lab.runtime.main.get_order(oid)
    ref = native.reference
    native.reference = "conflict"
    assert lab.send(cancel(a, oid)) == "OWNERSHIP_CONFLICT"
    native.reference = ref
    command = cancel(a, oid)
    assert lab.send(command) == lab.send(command) == oid
    assert lab.one("SELECT state FROM orders") == "CANCELLED"
    assert lab.send(cancel(a, oid)) == "OWNERSHIP_CONFLICT"
    assert lab.send(buy(a, price=105)).startswith(G + ".paper.")
    wait_for(lambda: lab.runtime.main.get_all_trades())
    assert len(lab.runtime.main.get_all_trades()) == 1


@pytest.mark.parametrize("after_commit", [True, False])
def test_failure_boundary_and_recovery(lab, after_commit):
    run = lab.approve()
    req = buy(run)

    def lost(*args):
        raise TimeoutError("simulated interrupted receipt")

    if after_commit:
        lab.desk.publish = lost
    else:
        lab.desk.settle = lost
    with pytest.raises(TimeoutError):
        lab.send(req)
    assert lab.one("SELECT result FROM requests") == "UNKNOWN"
    lab.enqueue(buy(run))
    lab.restart()
    lab.desk.pump()
    assert (
        lab.one("SELECT result FROM inbox ORDER BY seq DESC LIMIT 1")
        == "NOT_DISPATCHED"
    )
    if after_commit:
        assert lab.send(req) == lab.one("SELECT oid FROM orders")
        assert lab.one("SELECT count(*) FROM orders") == 1
        assert lab.one("SELECT count(*) FROM audit WHERE result='RECONCILED'") == 1
    else:
        assert lab.send(req) == "UNKNOWN"
        assert lab.send(buy(run)) == "UNRESOLVED"
        assert lab.send(buy(lab.approve())) == "UNRESOLVED"
        assert lab.one("SELECT count(*) FROM orders") == 0


def test_revocation_survives_restart_and_tamper_fails_closed(lab):
    run = lab.approve()
    lab.enqueue({"action": "revoke", "run": run}, CONTROL)
    lab.restart()
    assert lab.send(buy(run)) == "NOT_ACTIVE"
    assert lab.one("SELECT status FROM grants") == "REVOKED"
    run = lab.approve()
    with database(lab.path) as c:
        c.execute("UPDATE grants SET until=until+600 WHERE run=?", (run,))
    assert lab.send(buy(run)) == "NOT_ACTIVE"
    assert lab.one("SELECT status FROM grants WHERE run=?", (run,)) == "GRANT_CHANGED"
