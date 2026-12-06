import json
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import RLock
from copy import copy

from filelock import FileLock

from .config import settings
from .safety import Policy
from .status import Status


class Runtime:
    def __init__(self, cfg):
        self.cfg = cfg
        self.root = Path(cfg["runtime"])
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = FileLock(self.root / "server.lock", timeout=0)
        self.lock.acquire()
        self.instance_id = uuid.uuid4().hex
        self.closed = False
        self.connect_pool = ThreadPoolExecutor(
            max_workers=4, thread_name_prefix="gateway-connect"
        )
        self.connections = {}
        self.mutex = RLock()
        self.contract_owners = {}
        self.status = Status(cfg["gateways"])
        self.policy = Policy(cfg.get("allow_trading", False))
        try:
            # vn.py chooses its data directory at import time, before MainEngine.
            (self.root / ".vntrader").mkdir(exist_ok=True)
            os.chdir(self.root)
            from vnpy.trader import utility

            utility.TRADER_DIR = self.root
            utility.TEMP_DIR = self.root / ".vntrader"
            from vnpy.trader.engine import MainEngine
            from vnpy.trader.logger import logger

            logger.remove()

            def redact(record):
                record["message"] = self.policy.redact(record["message"])
                return True

            logger.add(
                str(self.root / "server.log"),
                rotation="10 MB",
                retention=5,
                diagnose=False,
                backtrace=False,
                filter=redact,
                level=cfg.get("logging", {}).get("level", "INFO"),
            )
            if cfg.get("logging", {}).get("console"):
                import sys

                logger.add(
                    sys.stdout,
                    diagnose=False,
                    backtrace=False,
                    filter=redact,
                    level=cfg.get("logging", {}).get("level", "INFO"),
                )
            from .rpc import CentralRpcApp
            from .gateways import gateway_class, instrument

            self.main = MainEngine()
            self.main.runtime = self
            # Enforce at the GUI/MainEngine entry as well as Gateway/native calls.
            for method in ("send_order", "cancel_order", "send_quote", "cancel_quote"):
                from .safety import wrap

                wrap(self.main, method, self.policy.trading)
            self.native_connect = self.main.connect
            self.main.connect = self.gui_connect
            native_subscribe = self.main.subscribe

            def subscribe(req, gateway_name):
                contract = self.main.get_contract(req.vt_symbol)
                is_ib_query = not contract and self.entry(gateway_name)["kind"] == "ib"
                if not is_ib_query and (
                    not contract or contract.gateway_name != gateway_name
                ):
                    raise ValueError("CONTRACT_GATEWAY_MISMATCH_OR_NOT_INITIALIZED")
                return native_subscribe(req, gateway_name)

            self.main.subscribe = subscribe
            for method in ("send_order", "cancel_order"):
                native = getattr(self.main, method)

                def routed(req, gateway_name, native=native):
                    self.policy.trading()
                    contract = self.main.get_contract(req.vt_symbol)
                    if not contract or contract.gateway_name != gateway_name:
                        raise ValueError("CONTRACT_GATEWAY_MISMATCH")
                    return native(req, gateway_name)

                routed.__name__ = method
                setattr(self.main, method, routed)
            for entry in cfg["gateways"]:
                if not entry.get("enabled"):
                    continue
                gateway = self.main.add_gateway(gateway_class(entry["kind"]), entry["name"])
                if entry["kind"] == "ib":
                    gateway.api.data_filepath = str(
                        self.root / ".vntrader" / "ib_contract_data.db"
                    )
                instrument(
                    gateway,
                    entry["kind"],
                    self.status,
                    self.policy,
                    self.check_contract,
                    self.position_complete,
                )
            self.main.event_engine.register(
                "eCentralPositionsEnd", self.on_positions_end
            )
            self.rpc = self.main.add_app(CentralRpcApp)
            if not self.rpc.start(cfg["rpc"]["rep"], cfg["rpc"]["pub"]):
                raise RuntimeError("RPC_BIND_FAILED")
            for entry in cfg["gateways"]:
                if entry.get("enabled") and entry.get("auto_connect"):
                    self.connect_gateway(entry["name"])
            self.persist()
        except BaseException:
            if hasattr(self, "main"):
                self.main.close()
            self.connect_pool.shutdown(wait=False, cancel_futures=True)
            self.lock.release()
            raise

    def check_contract(self, contract):
        with self.mutex:
            prior = self.contract_owners.setdefault(
                contract.vt_symbol, contract.gateway_name
            )
            if prior != contract.gateway_name:
                self.status.update(
                    contract.gateway_name,
                    state="WAITING_MANUAL",
                    error_code="CONTRACT_ID_COLLISION",
                )
                return False
            return True

    def position_complete(self, name, seen):
        from vnpy.event import Event

        self.main.event_engine.put(Event("eCentralPositionsEnd", (name, set(seen))))

    def on_positions_end(self, event):
        from vnpy.event import Event
        from vnpy.trader.event import EVENT_POSITION

        name, seen = event.data
        oms = self.main.get_engine("oms")
        for position in list(oms.positions.values()):
            if (
                position.gateway_name != name
                or position.vt_positionid in seen
                or not position.volume
            ):
                continue
            zero = copy(position)
            zero.volume = zero.frozen = zero.yd_volume = zero.pnl = 0
            # Update the native cache at this EventEngine barrier, then emit the
            # native zero-position event for clients and native offset converters.
            oms.process_position_event(Event(EVENT_POSITION, zero))
            self.main.gateways[name].on_position(zero)

    def entry(self, name):
        return next(g for g in self.cfg["gateways"] if g["name"] == name)

    def connect_gateway(self, gateway_name):
        with self.mutex:
            if not self.cfg.get("allow_connections"):
                raise PermissionError("CONNECTIONS_DISABLED_FOR_OFFLINE_DEVELOPMENT")
            if self.closed:
                raise RuntimeError("SERVER_STOPPING")
            entry = self.entry(gateway_name)
            if not entry.get("enabled"):
                raise ValueError("GATEWAY_DISABLED")
            active = self.connections.get(gateway_name)
            if active and not active.done():
                return dict(accepted=False, reason="ALREADY_CONNECTING")
            row = self.status.snapshot()[gateway_name]
            if row["state"] == "READY":
                return dict(accepted=False, reason="ALREADY_CONNECTED")
            if (
                entry["kind"].startswith("binance")
                and self.main.gateways[gateway_name].rest_api.active
            ):
                return dict(
                    accepted=False,
                    reason="NATIVE_CONNECTION_ACTIVE_RESTART_AFTER_CONFIG_CHANGE",
                )
            self.status.connecting(gateway_name)
            self.connections[gateway_name] = self.connect_pool.submit(
                self._connect, entry, None
            )
            return dict(accepted=True, gateway_name=gateway_name)

    def gui_connect(self, setting, gateway_name):
        if not self.cfg.get("allow_connections"):
            raise PermissionError("CONNECTIONS_DISABLED_FOR_OFFLINE_DEVELOPMENT")
        with self.mutex:
            entry = self.entry(gateway_name)
            active = self.connections.get(gateway_name)
            if active and not active.done():
                return
            if self.status.snapshot()[gateway_name]["state"] == "READY":
                return
            if (
                entry["kind"].startswith("binance")
                and self.main.gateways[gateway_name].rest_api.active
            ):
                self.main.write_log(
                    "Native Binance connection active; configuration changes require restart",
                    "Central",
                )
                return
            self.status.connecting(gateway_name)
            self.connections[gateway_name] = self.connect_pool.submit(
                self._connect, entry, dict(setting)
            )

    def _connect(self, entry, supplied):
        name = entry["name"]
        try:
            setting = supplied if supplied is not None else settings(self.cfg, entry)
            self.policy.remember(setting)
            if entry["kind"] == "binance_portfolio":
                setting = dict(setting)
                setting["Enable Portfolio Trading"] = (
                    self.policy.allow_trading and entry.get("enable_trading", False)
                )
                for field in (
                    "Trading Symbols",
                    "Max Order Quantity",
                    "Max Order Notional",
                ):
                    if field in entry:
                        setting[field] = entry[field]
            self.main.gateways[name].source_account = (
                setting.get("用户名")
                if entry["kind"] == "ctp"
                else setting.get("交易账户")
                if entry["kind"] == "ib"
                else None
            )
            if entry["kind"] == "binance_linear":
                from .gateways import binance_preflight

                self.status.update(name, compatibility=binance_preflight(setting))
            if entry["kind"] == "ib":
                import socket

                if not setting.get("交易账户"):
                    raise ValueError("IB_ACCOUNT_REQUIRED")
                with socket.create_connection(
                    (setting["TWS地址"], int(setting["TWS端口"])), timeout=3
                ):
                    pass
            if self.closed:
                return
            self.native_connect(setting, name)
            if entry["kind"] == "mock":
                self.status.update(
                    name,
                    network=True,
                    authenticated=True,
                    account_initialized=True,
                    positions_initialized=True,
                    orders_initialized=True,
                    trades_initialized=True,
                )
        except Exception as exc:
            # Do not include third-party exception text, settings or signed URLs.
            code = (
                str(exc)
                if str(exc)
                in {
                    "BINANCE_ONE_WAY_MODE_REQUIRED",
                    "BINANCE_CROSS_MARGIN_REQUIRED",
                    "BINANCE_COMPATIBILITY_QUERY_DENIED",
                    "IB_ACCOUNT_REQUIRED",
                    "SETTING_FILE_REQUIRED",
                    "SETTING_ENVIRONMENT_MISSING",
                }
                else type(exc).__name__
            )
            self.status.update(name, state="WAITING_MANUAL", error_code=code)
            self.main.write_log(
                f"Gateway connection incomplete: {name}; {code}", "Central"
            )

    def snapshot(self):
        from datetime import datetime, timezone

        rows = self.status.snapshot()
        for name, row in rows.items():
            if row["kind"] == "binance_portfolio" and name in self.main.gateways:
                gateway = self.main.gateways[name]
                row.update(
                    trading_enabled=gateway.trading_enabled
                    and self.policy.allow_trading,
                    uncertain_order_count=len(gateway.uncertain),
                    trade_history_scope="tracked_um_symbols; initial_24h_then_persisted_cursor",
                    trade_history_synced_symbols=sorted(gateway.trade_sync),
                    trading_ready=(
                        row["state"] == "READY"
                        and gateway.stream_connected
                        and gateway.hedged is not None
                        and not gateway.uncertain
                        and gateway.trading_enabled
                        and self.policy.allow_trading
                    ),
                )
        return dict(
            instance_id=self.instance_id,
            pid=os.getpid(),
            mode=self.cfg.get("mode", "headless"),
            readonly=not self.policy.allow_trading,
            gateways=rows,
            rpc=self.cfg["rpc"],
            stopping=self.closed,
            recorded_at=datetime.now(timezone.utc).isoformat(),
            rpc_active=bool(hasattr(self, "rpc") and self.rpc.server.is_active()),
        )

    def persist(self):
        path = self.root / "status.json"
        temporary = path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(self.snapshot(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        temporary.replace(path)

    def stop_requested(self):
        path = self.root / "stop-request.json"
        if not path.exists():
            return False
        try:
            return json.loads(path.read_text())["instance_id"] == self.instance_id
        except (OSError, ValueError, KeyError):
            return False

    def close(self):
        if self.closed:
            return
        self.closed = True
        # Stop ingress first, then wait for finite connection jobs before closing gateways.
        self.rpc.close()
        self.connect_pool.shutdown(wait=True, cancel_futures=True)
        self.main.close()
        for name in self.status.rows:
            if self.status.rows[name]["enabled"]:
                self.status.update(
                    name, state="STOPPED", network=False, authenticated=False
                )
        self.persist()
        self.lock.release()
