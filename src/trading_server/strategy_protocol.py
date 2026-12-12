"""Strategy v1 protocol. The worker holds only an ephemeral per-process signing key."""

import hashlib
import json
import re
import socket
import ssl
import struct
from contextlib import contextmanager
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

VERSION = "strategy-v1"
MAX_FRAME = 4 * 1024 * 1024


def encode(value):
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def digest(value):
    return hashlib.sha256(encode(value)).hexdigest()


def require(condition, code):
    if not condition:
        raise PermissionError(code)


def frame(stream, limit=MAX_FRAME):
    raw = stream.readline(limit + 1)
    require(len(raw) <= limit and raw.endswith(b"\n"), "INVALID_FRAME")
    return json.loads(raw)


def tls_context(config, server):
    purpose = ssl.Purpose.CLIENT_AUTH if server else ssl.Purpose.SERVER_AUTH
    ctx = ssl.create_default_context(purpose, cafile=config["ca"])
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.load_cert_chain(config["cert"], config["key"])
    return ctx


def unix_peer(sock):
    pid, uid, _ = struct.unpack(
        "3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
    )
    return uid, pid


@contextmanager
def channel(cfg):
    if "socket" in cfg:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(10)
            sock.connect(cfg["socket"])
            require(unix_peer(sock)[0] == cfg["server_uid"], "WRONG_SERVICE_UID")
            yield sock
    else:
        ctx = tls_context(cfg, False)
        with socket.create_connection((cfg["host"], cfg["port"]), timeout=10) as sock:
            with ctx.wrap_socket(
                sock, server_hostname=cfg["server_name"]
            ) as connection:
                yield connection


class StrategyClient:
    def __init__(self, cfg, binding):
        self.cfg = cfg
        self.key = Ed25519PrivateKey.generate()
        self.review = dict(
            binding,
            public_key=self.key.public_key().public_bytes_raw().hex(),
            audience=cfg["audience"],
        )
        self.run = self.review["run"]

    def call(self, action, **args):
        body = {
            "run": self.run,
            "binding": digest(self.review),
            "action": action,
            "args": args,
        }
        with channel(self.cfg) as sock, sock.makefile("rb") as stream:
            challenge = frame(stream, 256)
            proof = self.key.sign(encode([VERSION, challenge, body])).hex()
            data = encode([body, proof]) + b"\n"
            try:
                sock.sendall(data)
                result = frame(stream)
            except (OSError, ValueError):
                # The peer may have dispatched before the reply was lost.
                if action in ("submit", "cancel"):
                    return {
                        "state": "UNKNOWN",
                        "request_id": request_id(self.run, args["id"]),
                    }
                raise
        if "error" in result:
            raise PermissionError(result["error"])
        return result

    def submit(
        self,
        request_id,
        *,
        vt_symbol,
        direction,
        offset,
        order_type,
        volume,
        price=None,
        time_in_force=None,
        post_only=False,
        reduce_only=False,
    ):
        return self.call(
            "submit",
            id=request_id,
            order=dict(
                vt_symbol=vt_symbol,
                direction=direction,
                offset=offset,
                order_type=order_type,
                volume=volume,
                price=price,
                time_in_force=time_in_force,
                post_only=post_only,
                reduce_only=reduce_only,
            ),
        )

    def cancel(self, request_id, vt_orderid):
        return self.call("cancel", id=request_id, order={"vt_orderid": vt_orderid})

    def operation(self, request_id):
        return self.call("operation", id=request_id)

    def read(self, table):
        return self.call("read", table=table)

    @classmethod
    def from_file(cls, path, binding):
        path = Path(path)
        cfg = json.loads(path.read_text(encoding="utf8"))
        if "socket" not in cfg:
            for name in ("ca", "key", "cert"):
                cfg[name] = str(path.parent / cfg[name])
        return cls(cfg, binding)


def request_id(run, key):
    require(
        isinstance(key, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,96}", key),
        "INVALID_REQUEST_ID",
    )
    return digest([VERSION, run, key])[:32]
