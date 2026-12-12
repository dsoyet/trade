"""Ephemeral, loopback-only authentication tests. Also runnable on an isolated Linux builder."""

import os
import socket
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from types import SimpleNamespace
from uuid import uuid4


from trading_server.strategy_orders import StrategyOrders, account_hash
from trading_server.strategy_protocol import StrategyClient, digest
from trading_server.strategy_grants import approve, revoke
from trading_server.strategy_rpc import StrategyListener


def exercise(folder, local):
    cfg = dict(enabled=True, audience="test-region")
    if local:
        cfg["socket"] = str(folder / "strategy.sock")
        worker = dict(cfg, server_uid=os.getuid())
        peer = f"unix:{os.getuid()}:{os.getpid()}"
    else:
        peer = "vpc:127.0.0.1"
        cfg.update(host="127.0.0.1", port=0, source="127.0.0.1")
        worker = dict(cfg)
    gate = SimpleNamespace(source_account="local-test")
    status = dict(authenticated=True, state="READY", account_initialized=True)
    runtime = SimpleNamespace(
        root=folder,
        cfg={
            "order_rpc" if local else "transactional_rpc": {
                "stop_file": str(folder / "stop")
            }
        },
        entry=lambda _: dict(kind="qmt"),
        rpc=SimpleNamespace(
            transaction_guard=object(), read_on_event_thread=lambda fn: fn()
        ),
        snapshots=SimpleNamespace(
            view=lambda *a: dict(
                state="live",
                items=[dict(accountid="local-test", gateway_name="TEST", available=1)],
            )
        ),
        main=SimpleNamespace(gateways={"TEST": gate}),
        status=SimpleNamespace(snapshot=lambda: {"TEST": status}),
    )
    listener = StrategyListener(runtime, cfg)
    try:
        if not local:
            worker["port"] = listener.server.server_address[1]
        client = StrategyClient(
            worker,
            dict(
                instance="watch",
                run=uuid4().hex,
                dependencies="0" * 64,
                version="1" * 64,
                scope=dict(
                    gateway="TEST",
                    account="local-test",
                    symbols=["S.LOCAL"],
                    rules={},
                    permissions=["account.read", "market.read"],
                ),
            ),
        )
        engine = StrategyOrders(runtime, cfg)
        assert client.call("register", review=client.review)["registered"]
        try:
            client.call("check")
            raise AssertionError("registration is not a grant")
        except PermissionError as exc:
            assert str(exc) == "NO_GRANT"
        with closing(engine.connect()) as db:
            row = db.execute(
                "SELECT * FROM strategy_pending WHERE run=?", (client.run,)
            ).fetchone()
            assert row["peer"] == peer and row["account_hash"] == account_hash(
                gate, "qmt"
            )
        values = [client.review, peer, account_hash(gate, "qmt"), int(time()) + 60]
        with closing(engine.connect()) as db, db:
            approve(db, *values, digest(values))
        assert client.call("check")["ok"]
        assert client.read("accounts")["items"][0]["available"] == 1
        if local:
            client.cfg = worker | dict(server_uid=os.getuid() + 1)
            try:
                client.call("check")
                raise AssertionError("wrong peer")
            except PermissionError as exc:
                assert str(exc) == "WRONG_SERVICE_UID"
            client.cfg = worker
        with closing(engine.connect()) as db, db:
            revoke(db, client.run)
        try:
            client.call("check")
            raise AssertionError("revoked")
        except PermissionError as exc:
            assert str(exc) == "REVOKED"
    finally:
        listener.close()


def test_transports(tmp_path):
    exercise(tmp_path, False)
    if hasattr(socket, "SO_PEERCRED"):
        exercise(tmp_path, True)


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        test_transports(Path(directory))
    print("VPC passed; SO_PEERCRED tested:", hasattr(socket, "SO_PEERCRED"))
