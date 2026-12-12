"""Trading Server identity sidecar. Has no order, grant or generic RPC dispatcher."""

import hashlib
import itertools
import re
import json
import os
import secrets
import socket
import sys
from contextlib import nullcontext
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .strategy_protocol import (
    StrategyClient,
    VERSION,
    digest,
    encode,
    frame,
    require,
    tls_context,
    unix_peer,
)


def verify(cfg, peer, challenge, packet):
    body, signature = packet
    review = body["args"]["review"]
    require(
        body["action"] == "identify" and body["binding"] == digest(review), "ACTION"
    )
    require(
        review["instance"] == cfg["instance"]
        and review["audience"] == cfg["audience"]
        and body["run"] == review["run"]
        and re.fullmatch("[0-9a-f]{32}", body["run"]),
        "INSTANCE",
    )
    Ed25519PublicKey.from_public_bytes(bytes.fromhex(review["public_key"])).verify(
        bytes.fromhex(signature), encode([VERSION, challenge, body])
    )
    if "socket" in cfg:
        uid, pid = peer
        import pwd

        require(
            pwd.getpwuid(uid).pw_name == "ss-" + cfg["instance"]
            and pid == review["pid"],
            "UNIX_PEER",
        )
    else:
        require(peer == cfg["fingerprint"], "CERTIFICATE")
    return digest(review)


def serve(cfg, persistent=False):
    from vnpy.rpc import RpcClient
    from cryptography.exceptions import InvalidSignature

    local = "socket" in cfg
    tls = None if local else tls_context(cfg, True)
    rpc = RpcClient()
    rpc.subscribe_topic("heartbeat")
    endpoint = "tcp://" + cfg["rpc"]
    rpc.start(endpoint + ":4101", endpoint + ":4102")
    try:
        with socket.socket(socket.AF_UNIX if local else socket.AF_INET) as listener:
            listener.settimeout(None if persistent else 150)
            if local:
                path = Path(cfg["socket"])
                if persistent and path.is_socket() and not path.is_symlink():
                    with socket.socket(socket.AF_UNIX) as check:
                        try:
                            check.connect(str(path))
                        except ConnectionRefusedError:
                            path.unlink()
                        else:
                            raise RuntimeError("socket in use")
                listener.bind(cfg["socket"])
                os.chmod(cfg["socket"], 0o660)
            else:
                listener.bind((cfg["host"], cfg["port"]))
            listener.listen(4)
            print("listening", flush=True)
            previous = None
            for _ in itertools.count() if persistent else range(10):
                raw, addr = listener.accept()
                with raw:
                    if not local and addr[0] != cfg["source"]:
                        continue
                    raw.settimeout(6)
                    try:
                        connection = (
                            nullcontext(raw)
                            if local
                            else tls.wrap_socket(raw, server_side=True)
                        )
                        with connection as sock, sock.makefile("rb") as stream:
                            peer = (
                                unix_peer(sock)
                                if local
                                else hashlib.sha256(
                                    sock.getpeercert(binary_form=True)
                                ).hexdigest()
                            )
                            challenge = secrets.token_hex(32)
                            sock.sendall(encode(challenge) + b"\n")
                            binding = verify(cfg, peer, challenge, frame(stream, 8192))
                            require(
                                previous is None or previous == binding, "RUN_CHANGED"
                            )
                            # Resolve the running Trading Server directly, once per connection.
                            status = rpc.get_server_status(timeout=5000)
                            require(cfg["gateway"] in status["gateways"], "GATEWAY")
                            identity = digest([status["instance_id"], status["pid"]])
                            sock.sendall(
                                encode(
                                    dict(
                                        binding=binding, server=identity, trading=False
                                    )
                                )
                                + b"\n"
                            )
                            print(
                                "verified",
                                "unix" if local else sock.version(),
                                status["pid"],
                                flush=True,
                            )
                            if persistent:
                                continue
                            if previous:
                                return
                            previous = binding
                    except (
                        OSError,
                        ValueError,
                        KeyError,
                        TypeError,
                        IndexError,
                        AttributeError,
                        RecursionError,
                        RuntimeError,
                        OverflowError,
                        InvalidSignature,
                    ) as exc:
                        print("rejected", type(exc).__name__, flush=True)
            raise RuntimeError("probe incomplete")
    finally:
        rpc.stop()
        rpc.join()


def probe(cfg):
    client = StrategyClient(
        cfg,
        dict(
            instance=cfg["instance"], run=os.environ["INVOCATION_ID"], pid=os.getpid()
        ),
    )
    results = []
    for _ in range(2):
        response = client.call("identify", review=client.review)
        require(
            response["binding"] == digest(client.review)
            and response["trading"] is False,
            "IDENTITY",
        )
        results.append(response["server"])
    require(results[0] == results[1], "SERVER_CHANGED")
    print("verified two independent connections", flush=True)


if __name__ == "__main__":
    cfg = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8-sig"))
    if sys.argv[1] == "daemon":
        serve(cfg, persistent=True)
    elif sys.argv[1] == "serve":
        serve(cfg)
    elif sys.argv[1] == "probe":
        if "socket" not in cfg and os.environ.get("CREDENTIALS_DIRECTORY"):
            cfg["key"] = str(Path(os.environ["CREDENTIALS_DIRECTORY"]) / "identity.key")
        probe(dict(cfg, instance=sys.argv[3]))
    else:
        raise SystemExit(2)
