"""Ephemeral, loopback-only authentication tests. Also runnable on an isolated Linux builder."""

import hashlib
import os
import socket
import ssl
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from types import SimpleNamespace
from uuid import uuid4

from cryptography import x509
from cryptography.hazmat.primitives import serialization, hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from trading_server.strategy_orders import StrategyOrders, account_hash
from trading_server.strategy_protocol import StrategyClient, digest
from trading_server.strategy_grants import approve, revoke
from trading_server.strategy_rpc import StrategyListener


def certificates(folder):
    now = datetime.now(UTC)

    def create(name, parent=None):
        key = ec.generate_private_key(ec.SECP256R1())
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        builder = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .public_key(key.public_key())
            .issuer_name(parent[0].subject if parent else subject)
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(seconds=-10 if name == "expired" else 600))
            .add_extension(
                x509.BasicConstraints(ca=parent is None, path_length=None), True
            )
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), False)
        )
        if not parent:
            builder = builder.add_extension(
                x509.KeyUsage(
                    False, False, False, False, False, True, True, False, False
                ),
                True,
            )
        ski = x509.SubjectKeyIdentifier.from_public_key(key.public_key())
        builder = builder.add_extension(ski, False).add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(
                (parent[1] if parent else key).public_key()
            ),
            False,
        )
        cert = builder.sign(parent[1] if parent else key, hashes.SHA256())
        (folder / (name + ".crt")).write_bytes(
            cert.public_bytes(serialization.Encoding.PEM)
        )
        (folder / (name + ".key")).write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        return cert, key

    ca = create("authority")
    create("localhost", ca)
    client = create("worker", ca)
    create("another", ca)
    create("expired", ca)
    return (
        "tls:"
        + hashlib.sha256(client[0].public_bytes(serialization.Encoding.DER)).hexdigest()
    )


def exercise(folder, local):
    cfg = dict(enabled=True, audience="test-region")
    if local:
        cfg["socket"] = str(folder / "strategy.sock")
        worker = dict(cfg, server_uid=os.getuid())
        peer = f"unix:{os.getuid()}:{os.getpid()}"
    else:
        peer = certificates(folder)
        cfg.update(
            host="127.0.0.1",
            port=0,
            cert=str(folder / "localhost.crt"),
            key=str(folder / "localhost.key"),
            ca=str(folder / "authority.crt"),
        )
        worker = dict(
            cfg,
            server_name="localhost",
            cert=str(folder / "worker.crt"),
            key=str(folder / "worker.key"),
        )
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
        if not local:
            client.cfg = worker | dict(
                cert=str(folder / "expired.crt"), key=str(folder / "expired.key")
            )
            try:
                client.call("check")
                raise AssertionError("expired certificate")
            except (OSError, PermissionError):
                pass
            client.cfg = worker | dict(server_name="wrong.invalid")
            try:
                client.call("check")
                raise AssertionError("wrong server")
            except ssl.SSLCertVerificationError:
                pass
            client.cfg = worker | dict(
                cert=str(folder / "another.crt"), key=str(folder / "another.key")
            )
        else:
            client.cfg = worker | dict(server_uid=os.getuid() + 1)
        try:
            client.call("check")
            raise AssertionError("wrong peer")
        except PermissionError as exc:
            assert str(exc) in ("NO_GRANT", "WRONG_SERVICE_UID")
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
    print("mTLS passed; SO_PEERCRED tested:", hasattr(socket, "SO_PEERCRED"))
