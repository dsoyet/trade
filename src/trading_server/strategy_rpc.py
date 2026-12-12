"""Dedicated one-request JSON channel. No method registration on vn.py or MCP."""

import hashlib
import ipaddress
import secrets
import socket
import socketserver
from contextlib import nullcontext
from pathlib import Path
from threading import Thread

from .strategy_orders import StrategyOrders
from .strategy_protocol import encode, frame, require, tls_context, unix_peer


class StrategyListener:
    def __init__(self, runtime, config):
        require(
            config.get("enabled") is True and config.get("audience"),
            "STRATEGY_DISABLED",
        )
        local = "socket" in config
        policy = runtime.cfg.get("order_rpc" if local else "transactional_rpc")
        require(policy and policy.get("stop_file"), "ORDER_GUARD_REQUIRED")
        if not local:
            require(hasattr(runtime.rpc, "transaction_guard"), "SIGNED_GUARD_REQUIRED")
        engine = StrategyOrders(runtime, {**config, "stop_file": policy["stop_file"]})
        tls = None if local else tls_context(config, True)

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                self.request.settimeout(8)
                try:
                    connection = (
                        nullcontext(self.request)
                        if local
                        else tls.wrap_socket(self.request, server_side=True)
                    )
                    with connection as sock, sock.makefile("rb") as stream:
                        if local:
                            uid, pid = unix_peer(sock)
                            peer = f"unix:{uid}:{pid}"
                        else:
                            peer = (
                                "tls:"
                                + hashlib.sha256(
                                    sock.getpeercert(binary_form=True)
                                ).hexdigest()
                            )
                        challenge = secrets.token_hex(32)
                        sock.sendall(encode(challenge) + b"\n")
                        packet = frame(stream, 1024 * 1024)
                        result = engine.handle(peer, challenge, packet)
                        sock.sendall(encode(result) + b"\n")
                except (OSError, ValueError, TypeError, RecursionError):
                    return

        self.path = None
        if local:
            self.path = Path(config["socket"])
            require(
                self.path.is_absolute() and not self.path.is_symlink(),
                "INVALID_SOCKET_PATH",
            )
            if self.path.is_socket():
                # Only remove a stale socket from the dedicated service directory.
                with socket.socket(socket.AF_UNIX) as probe:
                    probe.settimeout(1)
                    try:
                        probe.connect(str(self.path))
                    except ConnectionRefusedError:
                        self.path.unlink()
                    else:
                        raise RuntimeError("STRATEGY_SOCKET_BUSY")
            self.server = socketserver.UnixStreamServer(str(self.path), Handler)
            self.path.chmod(0o660)
        else:
            host = config["host"]
            ip = ipaddress.IPv4Address(host)
            require(ip.is_private and not ip.is_unspecified, "PRIVATE_BIND_REQUIRED")
            self.server = socketserver.TCPServer((host, config["port"]), Handler)
        self.thread = Thread(
            target=self.server.serve_forever, daemon=True, name="strategy-rpc"
        )
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        if self.path:
            self.path.unlink(missing_ok=True)
