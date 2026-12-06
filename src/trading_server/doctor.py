"""Local environment inventory, no account login or gateway construction."""

import importlib.metadata as metadata
import os
import socket
import sys
from pathlib import Path


def report(cfg):
    names = (
        "vnpy",
        "vnpy_ctp",
        "vnpy_ib",
        "vnpy_binance",
        "vnpy_rpcservice",
        "vnpy_rest",
        "vnpy_websocket",
        "ibapi",
        "protobuf",
        "pyzmq",
        "PySide6",
    )
    packages = {}
    for name in names:
        try:
            packages[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            packages[name] = None
    bindings = {}
    for address in cfg["rpc"].values():
        host, port = address.removeprefix("tcp://").split(":")
        with socket.socket() as client:
            client.settimeout(0.2)
            bindings[address] = (
                "listening"
                if client.connect_ex((host, int(port))) == 0
                else "not_listening"
            )
    ib_paths = [
        str(p)
        for p in (
            Path("C:/Jts"),
            Path("C:/IBGateway"),
            Path("C:/Program Files/IB Gateway"),
        )
        if p.exists()
    ]
    references = []
    for entry in cfg["gateways"]:
        value = os.path.expandvars(entry.get("setting_file", ""))
        unresolved = "${" in value
        path = (
            (Path(cfg["_config_path"]).parent / value).resolve()
            if value and not unresolved
            else None
        )
        references.append(
            dict(
                name=entry["name"],
                kind=entry["kind"],
                enabled=entry.get("enabled"),
                setting_reference_resolved=not unresolved,
                setting_file_exists=bool(path and path.is_file()),
            )
        )
    return dict(
        python=sys.version,
        executable=sys.executable,
        packages=packages,
        rpc=bindings,
        gateway_config=references,
        allow_trading=cfg.get("allow_trading", False),
        allow_connections=cfg.get("allow_connections", False),
        ib_installation_paths=ib_paths,
        proxy_environment_names=[k for k in os.environ if "proxy" in k.lower()],
        checked_scope="local filesystem/runtime; no account authentication attempted",
    )
