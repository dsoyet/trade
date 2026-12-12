"""Dedicated one-request JSON channel. No method registration on vn.py or MCP."""

import ipaddress
import secrets
import socket
import socketserver
from pathlib import Path
from threading import Thread

from .strategy_orders import StrategyOrders
from .strategy_review import decide, is_manager
from .strategy_protocol import encode, frame, require, unix_peer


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
        if not local:
            require(
                ipaddress.IPv4Address(config["source"]).is_private,
                "PRIVATE_SOURCE_REQUIRED",
            )

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                if (
                    not local
                    and config.get("source")
                    and self.client_address[0] != config["source"]
                ):
                    return
                self.request.settimeout(8)
                try:
                    sock = self.request
                    with sock.makefile("rb") as stream:
                        if local:
                            uid, pid = unix_peer(sock)
                            peer = f"unix:{uid}:{pid}"
                        else:
                            peer = "vpc:" + self.client_address[0]
                        challenge = secrets.token_hex(32)
                        sock.sendall(encode(challenge) + b"\n")
                        packet = frame(stream, 1024 * 1024)
                        if (
                            config.get("web_review")
                            and isinstance(packet, dict)
                            and is_manager(config, peer)
                        ):
                            try:
                                require(
                                    isinstance(packet, dict)
                                    and packet.get("challenge") == challenge,
                                    "DECISION_ONLY",
                                )
                                decide(engine, peer, packet["decision"])
                                result = {"ok": True}
                            except (
                                PermissionError,
                                ValueError,
                                TypeError,
                                KeyError,
                                OverflowError,
                            ) as exc:
                                result = {"error": engine.error_code(exc)}
                        else:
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
            if config.get("socket_group"):
                import os
                import grp

                os.chown(self.path, -1, grp.getgrnam(config["socket_group"]).gr_gid)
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
