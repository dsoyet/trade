import ipaddress
import json
import os
import re
import subprocess
from pathlib import Path

KINDS = {"ctp", "binance_spot", "binance_linear", "binance_portfolio", "ib", "mock", "qmt"}


def load(path):
    path = Path(path).resolve()
    cfg = json.loads(path.read_text(encoding="utf-8-sig"))
    if "income_history" in cfg:
        from .income import duration_config
        duration_config(cfg)
    for key in ("allow_trading", "allow_connections", "trusted_network"):
        if type(cfg.get(key, False)) is not bool:
            raise ValueError(f"{key} must be a JSON boolean")
    rpc = cfg.setdefault("rpc", {})
    rpc.setdefault("rep", "tcp://127.0.0.1:4101")
    rpc.setdefault("pub", "tcp://127.0.0.1:4102")
    for address in rpc.values():
        match = re.fullmatch(r"tcp://([\d.]+):(\d+)", address)
        if not match or not 1 <= int(match[2]) <= 65535:
            raise ValueError("RPC requires an explicit IPv4 TCP address and valid port")
        ip = ipaddress.ip_address(match[1])
        if ip.is_unspecified or not (
            ip.is_loopback or cfg.get("trusted_network", False) and ip.is_private
        ):
            raise ValueError(
                "RPC binding must be loopback or explicitly trusted private VPN/LAN"
            )
    if rpc["rep"] == rpc["pub"]:
        raise ValueError("REQ and PUB must use different addresses")
    gateways = cfg.setdefault("gateways", [])
    names = set()
    if sum(gateway.get("kind") == "qmt" and gateway.get("enabled", False) for gateway in gateways) > 1:
        raise ValueError("QMT SDK requires one enabled local bridge per Trading Server process")
    for gateway in gateways:
        name = gateway["name"]
        if not re.fullmatch("[A-Z][A-Z0-9_]{0,47}", name) or name in names:
            raise ValueError("Gateway names must be unique uppercase identifiers")
        names.add(name)
        if gateway["kind"] not in KINDS:
            raise ValueError("Unsupported gateway kind")
        if (gateway["kind"] == "qmt" and gateway.get("enable_trading") and cfg.get("allow_trading")
                and not (cfg.get("transactional_rpc") or cfg.get("order_rpc"))):
            raise ValueError("QMT live trading requires an existing signed transaction interface")
        for key in ("enabled", "auto_connect", "enable_trading", "setting_sops"):
            if type(gateway.get(key, False)) is not bool:
                raise ValueError(f"{key} must be boolean")
    if "trading_gateways" in cfg:
        allowed = cfg["trading_gateways"]
        if not isinstance(allowed, list) or not all(isinstance(name, str) and name in names for name in allowed):
            raise ValueError("Trading gateway allowlist must contain configured gateway names")
        if any(gate["kind"] == "qmt" and gate.get("enable_trading") and cfg.get("allow_trading")
               and gate["name"] not in allowed for gate in gateways):
            raise ValueError("QMT trading must be included in the explicit trading gateway allowlist")
    cfg["runtime"] = str(
        (path.parent / cfg.get("runtime", "../runtime/server")).resolve()
    )
    cfg["_config_path"] = str(path)
    if "oms_snapshot_path" in cfg:
        value = cfg["oms_snapshot_path"]
        if not isinstance(value, str) or not value:
            raise ValueError("oms_snapshot_path requires a file path")
        cfg["oms_snapshot_path"] = str((path.parent / value).resolve())
    if cfg.get("mode", "headless") not in ("headless", "gui"):
        raise ValueError("mode must be headless or gui")
    return cfg


def settings(cfg, gateway):
    value = gateway.get("setting_file")
    if not value:
        raise ValueError("SETTING_FILE_REQUIRED")
    value = os.path.expandvars(value)
    if "${" in value or re.search(r"%\w+%", value):
        raise ValueError("SETTING_ENVIRONMENT_MISSING")
    path = (Path(cfg["_config_path"]).parent / value).resolve()
    if gateway.get("setting_sops"):
        try:
            data = subprocess.run(
                [os.environ["SOPS_EXECUTABLE"], "decrypt", "--input-type", "json",
                 "--output-type", "binary", str(path)],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=30,
                check=True,
            ).stdout
            result = json.loads(data.decode("utf-8-sig"))
        except (KeyError, OSError, subprocess.SubprocessError, ValueError):
            raise ValueError("SETTING_SOPS_DECRYPT_FAILED") from None
    else:
        result = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(result, dict):
        raise ValueError("SETTING_FILE_MUST_BE_OBJECT")
    return result
