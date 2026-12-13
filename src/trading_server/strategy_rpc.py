"""Dedicated one-request JSON channel. No method registration on vn.py or MCP."""

import ipaddress
import json
import socket
import socketserver
from pathlib import Path
from threading import Thread

from .strategy_orders import StrategyOrders
from .order_rpc import canonical


class StrategyListener:
    """Use the existing order RPC envelope on the private runner socket only."""

    def __init__(self, runtime, config):
        local = "socket" in config
        policy = runtime.cfg["order_rpc" if local else "transactional_rpc"]
        engine = StrategyOrders(runtime, {"stop_file": policy["stop_file"]})
        if not local and not ipaddress.IPv4Address(config["source"]).is_private:
            raise ValueError("PRIVATE_SOURCE_REQUIRED")

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                if not local and self.client_address[0] != config["source"]:
                    return
                self.request.settimeout(8)
                try:
                    raw = self.rfile.readline(32769)
                    if len(raw) > 32768 or not raw.endswith(b"\n"):
                        return
                    request = json.loads(raw)
                    result = engine.route(request["method"], *request["args"])
                except (
                    ValueError,
                    PermissionError,
                    TypeError,
                    KeyError,
                    ArithmeticError,
                    RuntimeError,
                ) as exc:
                    result = {"state": "REJECTED", "code": engine.error_code(exc)}
                self.wfile.write((canonical(result) + "\n").encode())

        self.path = None
        if local:
            self.path = Path(config["socket"])
            if not self.path.is_absolute() or self.path.is_symlink():
                raise ValueError("INVALID_SOCKET_PATH")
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
            if not ip.is_private or ip.is_unspecified:
                raise ValueError("PRIVATE_BIND_REQUIRED")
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
