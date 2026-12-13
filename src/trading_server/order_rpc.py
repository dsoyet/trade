"""Authenticated local order RPC. Native read RPC stays separate."""

from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from pathlib import Path
import json
import os
import re
import socket
import sqlite3
import struct
from threading import Thread
from time import time

from .time_semantics import rpc_record
from .trading_accounts import trading_account

SCOPES = {action: "trading:" + action for action in ("preview", "submit", "cancel")}
FINAL = {"REJECTED", "CANCELLED", "FILLED"}
STATES = {"NEW": "ACCEPTED", "PARTIALLY_FILLED": "PARTIALLY_FILLED", "FILLED": "FILLED",
          "CANCELED": "CANCELLED", "REJECTED": "REJECTED", "EXPIRED": "REJECTED",
          "EXPIRED_IN_MATCH": "REJECTED", "PENDING": "PENDING"}
ORDER_FIELDS = {
    "gateway", "account", "vt_symbol", "direction", "offset", "order_type", "price", "volume",
    "time_in_force", "post_only", "reduce_only", "client_order_id",
}
CANCEL_FIELDS = {"gateway", "account", "vt_orderid", "client_order_id"}


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def decimal(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,16}(?:\.[0-9]{1,12})?", value):
        raise ValueError("INVALID_DECIMAL")
    number = Decimal(value)
    if number <= 0:
        raise ValueError("INVALID_DECIMAL")
    return number


class OrderRpc:
    def __init__(self, runtime, cfg):
        self.runtime = runtime
        self.cfg = cfg
        self.path = Path(runtime.root) / "order-intents.sqlite3"
        os.close(os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600))
        with closing(self.connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS intents (
                id TEXT PRIMARY KEY, action TEXT NOT NULL, actor TEXT NOT NULL,
                gateway TEXT NOT NULL, account TEXT NOT NULL, client_id TEXT NOT NULL,
                raw TEXT NOT NULL, normalized TEXT NOT NULL, created TEXT NOT NULL,
                status TEXT NOT NULL, evidence TEXT NOT NULL,
                UNIQUE (action,gateway,account,client_id)
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS audit (
                at TEXT NOT NULL, actor TEXT NOT NULL, request_id TEXT,
                action TEXT NOT NULL, gateway TEXT, account TEXT, code TEXT NOT NULL
            )""")
        self.path.chmod(0o600)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=3)
        db.row_factory = sqlite3.Row
        return db

    def scope(self, actor, scopes, expires, action):
        if not isinstance(actor, str) or not 0 < len(actor) <= 256:
            raise PermissionError("CALLER_INVALID")
        if type(expires) is not int or expires <= time():
            raise PermissionError("ACCESS_EXPIRED")
        if not isinstance(scopes, list) or not all(isinstance(scope, str) for scope in scopes):
            raise PermissionError("INVALID_SCOPES")
        if action != "permissions" and SCOPES[action] not in scopes:
            raise PermissionError("INSUFFICIENT_SCOPE")

    def venue(self, gateway, account):
        gate = self.runtime.main.gateways.get(gateway)
        if gate is None:
            raise PermissionError("GATEWAY_OR_ACCOUNT_FORBIDDEN")
        kind = self.runtime.entry(gateway)["kind"]
        if kind not in {"binance_portfolio", "binance_spot", "ib"}:
            raise PermissionError("GATEWAY_UNSUPPORTED")
        row = self.runtime.status.snapshot().get(gateway, {})
        if not row.get("authenticated") or account != trading_account(gate, kind):
            raise PermissionError("GATEWAY_OR_ACCOUNT_FORBIDDEN")
        return gate

    def permissions(self, actor, scopes, expires, gateway, account):
        self.scope(actor, scopes, expires, "permissions")
        gate = self.venue(gateway, account)
        run = self.runtime
        enabled = run.policy.allow_trading
        halted = Path(self.cfg["stop_file"]).exists()
        row = run.status.snapshot()[gateway]
        ready = row["state"] == "READY" and row["account_initialized"]
        ready = ready and row.get("trading_ready", True)
        if hasattr(gate, "spot_orders"):
            ready = ready and gate.spot_orders.can_trade
        actions = {op: SCOPES[op] in scopes for op in SCOPES}
        actions["submit"] &= enabled and not halted
        actions["cancel"] &= enabled and not halted
        return {
            "ok": True, "actions": actions, "gateway": gateway, "account": account,
            "global_trading_enabled": enabled, "trading_ready": ready,
            "trading_stopped": halted, "explicit_confirmation_required": True,
        }

    def normalize(self, payload, cancel=False):
        fields = CANCEL_FIELDS if cancel else ORDER_FIELDS
        if not isinstance(payload, dict) or payload.keys() != fields:
            raise ValueError("INVALID_ORDER_FIELDS")
        normalized = {}
        for name in fields - {"price", "volume", "post_only", "reduce_only"}:
            value = payload[name]
            if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value):
                raise ValueError("INVALID_ORDER_FIELD")
            normalized[name] = value
        if cancel:
            return normalized
        try:
            kind = self.runtime.entry(payload["gateway"])["kind"]
        except (KeyError, StopIteration):
            raise PermissionError("GATEWAY_OR_ACCOUNT_FORBIDDEN") from None
        offsets = {"NONE"} if kind in {"ib", "binance_spot"} else {"OPEN", "CLOSE"}
        if payload["direction"] not in {"LONG", "SHORT"} or payload["offset"] not in offsets:
            raise ValueError("UNSUPPORTED_DIRECTION_OR_OFFSET")
        time_in_force = {"binance_spot": {"GTC"}, "ib": {"DAY", "GTC"}}.get(kind, {"GTC", "GTX"})
        if (payload["order_type"] != "LIMIT" or
                payload["time_in_force"] not in time_in_force):
            raise ValueError("UNSUPPORTED_ORDER_TYPE_OR_TIME_IN_FORCE")
        if any(type(payload[key]) is not bool for key in ("post_only", "reduce_only")):
            raise ValueError("BOOLEAN_REQUIRED")
        if payload["post_only"] != (payload["time_in_force"] == "GTX"):
            raise ValueError("POST_ONLY_REQUIRES_GTX")
        if kind in {"binance_spot", "ib"} and (payload["reduce_only"] or payload["post_only"]):
            raise ValueError(f"{kind.upper()}_ORDER_FLAGS_UNSUPPORTED")
        if kind == "binance_portfolio" and payload["reduce_only"] != (payload["offset"] == "CLOSE"):
            raise ValueError("CLOSE_REQUIRES_REDUCE_ONLY")
        return normalized | {key: format(decimal(payload[key]).normalize(), "f") for key in ("price", "volume")} | {
            key: payload[key] for key in ("post_only", "reduce_only")
        }

    def prepare(self, order, permission):
        from vnpy.trader.constant import Direction, Exchange, Offset, OrderType, Product
        from vnpy.trader.object import OrderRequest

        gate = self.runtime.main.gateways[order["gateway"]]
        kind = self.runtime.entry(order["gateway"])["kind"]
        row = self.runtime.status.snapshot()[order["gateway"]]
        if row["state"] != "READY" or not row["account_initialized"]:
            raise PermissionError("GATEWAY_OR_ACCOUNT_NOT_READY")
        native_symbol, exchange = order["vt_symbol"].rsplit(".", 1)
        if kind == "binance_spot":
            if not row["orders_initialized"] or not row["user_stream_connected"]:
                raise PermissionError("SPOT_EXECUTION_STATE_NOT_READY")
            price, volume = (decimal(order[key]) for key in ("price", "volume"))
            req = OrderRequest(native_symbol, Exchange(exchange), Direction[order["direction"]],
                               OrderType.LIMIT, volume, price, Offset.NONE)
            params, rules = gate.spot_orders.prepare(req, order["time_in_force"])
            return gate, params, {
                "contract": {"vt_symbol": req.vt_symbol, "base_asset": rules["baseAsset"]},
                "notional": format(price * volume, "f"), "notional_asset": rules["quoteAsset"],
                "checks": {"permission": True, "contract_rules": True, "fresh_account": True},
                "unconfirmed": ["broker_acceptance", "fee", "dynamic_price_bands"],
            }
        if kind == "ib":
            if not row["orders_initialized"] or not row["trades_initialized"]:
                raise PermissionError("IB_EXECUTIONS_NOT_INITIALIZED")
            positions = self.runtime.snapshots.view(order["gateway"], "positions")
            if positions["state"] != "live":
                raise PermissionError("IB_POSITION_DATA_NOT_LIVE")
            price, volume = (decimal(order[key]) for key in ("price", "volume"))
            req = OrderRequest(native_symbol, Exchange(exchange), Direction[order["direction"]],
                               OrderType.LIMIT, volume, price, Offset.NONE)
            params = gate.ib_orders.prepare(req, order["time_in_force"])
            ib_contract, _, rules = params
        evidence = self.runtime.snapshots.view(order["gateway"], "accounts")
        currency = ib_contract.currency if kind == "ib" else None
        account_id = (f"{gate.api.account}.{currency}" if kind == "ib" else order["account"])
        account = next((item for item in evidence["items"] if item.get("accountid") == account_id), None)
        received = evidence.get("confirmed_at") or evidence.get("data_at")
        fresh_seconds = 240 if kind == "ib" else 45
        if (account is None or evidence["state"] != "live" or not received
                or not 0 <= time() - datetime.fromisoformat(received).timestamp() <= fresh_seconds):
            raise PermissionError("ACCOUNT_DATA_NOT_FRESH")
        needs_funds = order["offset"] == "OPEN" or kind == "ib" and order["direction"] == "LONG"
        if needs_funds and (account.get("available") is None or account["available"] <= 0):
            raise PermissionError("NO_FRESH_AVAILABLE_FUNDS")
        if kind == "ib":
            multiplier = Decimal(str(ib_contract.multiplier or "1"))
            return gate, params, {
                "contract": {"vt_symbol": req.vt_symbol, "con_id": ib_contract.conId,
                             "multiplier": str(multiplier), **rules},
                "notional": format(price * volume * multiplier, "f"), "notional_asset": currency,
                "margin_estimate": None,
                "fee_estimate": None, "checks": {"permission": True, "contract_rules": True},
                "unconfirmed": ["broker_acceptance", "fee", "dynamic_price_bands", "open_close_effect"],
            }
        contract = gate.get_contract_by_symbol(native_symbol)
        if exchange != "GLOBAL" or contract is None or contract.product != Product.SWAP:
            raise ValueError("UM_PERPETUAL_REQUIRED")
        if order["reduce_only"] and gate.hedged is not False:
            raise ValueError("REDUCE_ONLY_REQUIRES_ONE_WAY_MODE")
        # Only the separate strategy validator admits native portfolio MARKET.
        market = order["order_type"] == "MARKET"
        price = Decimal(0) if market else decimal(order["price"])
        volume = decimal(order["volume"])
        size = Decimal(str(contract.size))
        notional = price * volume * size
        if size <= 0:
            raise PermissionError("ORDER_LIMIT_EXCEEDED")
        req = OrderRequest(native_symbol, Exchange.GLOBAL, Direction[order["direction"]], OrderType[order["order_type"]],
                           volume, price, Offset[order["offset"]])
        req.extra = {"post_only": order["post_only"]}
        params = gate.prepare_order(req)
        tick = rpc_record(self.runtime.main.get_tick(order["vt_symbol"]))
        quote = {name: getattr(tick, name, None) for name in ("last_price", "bid_price_1", "ask_price_1")}
        quote["datetime"] = tick.datetime.isoformat() if tick is not None and tick.datetime is not None else None
        return gate, params, {
            "contract": {"vt_symbol": contract.vt_symbol, "multiplier": str(size), "quantity_unit": "base_asset",
                         "price_tick": str(contract.pricetick), "quantity_step": str(contract.min_volume)},
            "quote": quote, "notional": None if market else format(notional, "f"), "notional_asset": gate.rules[params["symbol"]]["quoteAsset"],
            "margin_estimate": None, "fee_estimate": None,
            "checks": {"permission": True, "contract_rules": True, "fresh_account": True},
            "unconfirmed": ["exchange_acceptance", "incremental_margin", "fee", "matching_engine_price_bands"],
        }

    def audit(self, db, actor, action, order, code, request_id=None):
        db.execute("INSERT INTO audit VALUES (?,?,?,?,?,?,?)",
                   (utc_now(), actor, request_id, action, order.get("gateway"), order.get("account"), code))

    def result(self, db, row, gate):
        evidence = json.loads(row["evidence"])
        key = evidence.get("order_key")
        status = row["status"]
        adapter = getattr(gate, "ib_orders", getattr(gate, "spot_orders", gate))
        if key and status not in FINAL and hasattr(adapter, "reconcile_intent"):
            if hasattr(gate, "spot_orders"):
                update = adapter.reconcile_intent(key, row["action"], evidence.get("vt_orderid"))
            else:
                update = adapter.reconcile_intent(key, row["action"])
            if update is not None:
                status, vt_orderid = update
                evidence.update(vt_orderid=vt_orderid)
                if status != row["status"]:
                    db.execute("UPDATE intents SET status=?, evidence=? WHERE id=?",
                               (status, canonical(evidence), row["id"]))
                    self.audit(db, row["actor"], row["action"], dict(row), status, row["id"])
        elif key and status not in FINAL:
            with gate.record_lock:
                exchange = gate.records["orders"].get(key, {}).copy()
                uncertain = key in gate.uncertain
            raw_state = exchange.get("status")
            if raw_state and raw_state != "PENDING" and (row["action"] != "cancel" or raw_state in {"CANCELED", "FILLED", "EXPIRED", "EXPIRED_IN_MATCH"}):
                status = STATES.get(raw_state, "UNKNOWN")
                evidence.update(exchange_status=raw_state, exchange_order_id=exchange.get("orderId"))
            elif status == "UNKNOWN" or uncertain and time() - datetime.fromisoformat(row["created"]).timestamp() > 20:
                status = "UNKNOWN"
                symbol, client = key.split(":", 1)
                # The gateway normally reconciles each pending order on its existing poll.
                if not exchange and gate.stream_connected:
                    gate.rest_api.query_one(symbol, client)
            if status != row["status"]:
                db.execute("UPDATE intents SET status=?, evidence=? WHERE id=?", (status, canonical(evidence), row["id"]))
                self.audit(db, row["actor"], row["action"], dict(row), status, row["id"])
        return {"ok": status != "REJECTED", "request_id": row["id"], "state": status, **evidence}

    def get_trading_protocol(self):
        return {"version": 1, "durable_request_ids": True, "oauth_confirmation": True,
                "gateways": sorted(name for name in self.runtime.main.gateways
                                   if self.runtime.entry(name)["kind"] in {"binance_spot", "binance_portfolio", "ib"})}

    def get_trading_permissions(self, gateway, account, actor, scopes):
        try:
            return self.permissions(actor, scopes, int(time()) + 30, gateway, account)
        except PermissionError as exc:
            return {"ok": False, "error": str(exc)}

    def intent(self, action, payload, reference):
        if action == "cancel":
            return self.normalize(payload | {"client_order_id": reference}, cancel=True)
        if action != "submit":
            raise ValueError("UNSUPPORTED_ACTION")
        native = dict(payload)
        symbol = native.pop("symbol")
        exchange = native.pop("exchange")
        native.pop("reference", None)
        native.setdefault("post_only", False)
        native.setdefault("reduce_only", False)
        return self.normalize(native | {"client_order_id": reference, "vt_symbol": f"{symbol}.{exchange}"})

    def cancel_target(self, order):
        row = self.runtime.status.snapshot()[order["gateway"]]
        if row["state"] != "READY" or not row["account_initialized"] or not row["orders_initialized"]:
            raise PermissionError("GATEWAY_OR_ACCOUNT_NOT_READY")
        gate = self.runtime.main.gateways[order["gateway"]]
        native = self.runtime.main.get_order(order["vt_orderid"])
        if native is None or native.gateway_name != order["gateway"] or not native.is_active():
            raise ValueError("ACTIVE_ORDER_NOT_FOUND")
        if hasattr(gate, "ib_orders") and not gate.ib_orders.cancelable(native):
            raise PermissionError("IB_ORDER_NOT_OWNED_BY_CLIENT")
        if hasattr(gate, "spot_orders"):
            if not gate.spot_orders.can_trade or not row["user_stream_connected"]:
                raise PermissionError("SPOT_EXECUTION_STATE_NOT_READY")
            gate.spot_orders.cancel_key(native)
        return gate, native

    def preview_trading_intent(self, action, payload, actor):
        try:
            order = self.intent(action, payload, "preview")
            permission = self.permissions(actor, ["trading:preview"], int(time()) + 30,
                                          order["gateway"], order["account"])
            if not permission["actions"]["preview"]:
                raise PermissionError("TRADING_ACTION_FORBIDDEN")
            if action == "cancel":
                _, native = self.cancel_target(order)
                details = {"vt_orderid": native.vt_orderid, "vt_symbol": native.vt_symbol,
                           "status": native.status.name}
            else:
                _, _, details = self.prepare(order, permission)
            return {"valid": True, "details": details}
        except (ValueError, PermissionError, KeyError, TypeError, InvalidOperation, RuntimeError) as exc:
            return {"valid": False, "code": self.error_code(exc)}

    @staticmethod
    def error_code(exc):
        code = str(exc)
        return code if re.fullmatch(r"[A-Z0-9_]{3,90}", code) else "TRADING_VALIDATION_FAILED"

    def execute_trading_intent(self, request_id, action, payload, approval):
        try:
            actor, expires, digest = (approval[name] for name in ("actor", "expires", "digest"))
            if not re.fullmatch(r"[0-9a-f]{32}", request_id) or type(expires) is not int:
                raise PermissionError("INVALID_CONFIRMATION")
            message = canonical(["trading-mcp-approval-v1", request_id, actor, action, payload, expires])
            if digest != sha256(message.encode()).hexdigest():
                raise PermissionError("INVALID_CONFIRMATION")
            order = self.intent(action, payload, request_id)
            scopes = [SCOPES[action]]
            self.scope(actor, scopes, expires, action)
            if expires > time() + 300:
                raise PermissionError("INVALID_CONFIRMATION")
            permission = self.permissions(actor, scopes, expires, order["gateway"], order["account"])
            if not permission["actions"][action]:
                raise PermissionError("TRADING_ACTION_FORBIDDEN")
            return self.wire_result(self.execute(actor, scopes, expires, action, payload, order, permission, request_id), action)
        except (ValueError, PermissionError, KeyError, TypeError, InvalidOperation, RuntimeError) as exc:
            return {"ok": False, "state": "REJECTED", "code": self.error_code(exc)}

    def get_trading_operation(self, request_id, actor):
        if not isinstance(request_id, str):
            return {"state": "UNKNOWN"}
        with closing(self.connect()) as db, db:
            row = db.execute("SELECT * FROM intents WHERE id=? AND actor=?", (request_id, actor)).fetchone()
            if row is None:
                return {"state": "UNKNOWN"}
            return self.wire_result(self.result(db, row, self.runtime.main.gateways[row["gateway"]]), row["action"])

    @staticmethod
    def wire_result(result, action):
        state = result["state"]
        if state in {"PARTIALLY_FILLED", "FILLED", "CANCELLED"}:
            if action == "cancel" and state != "CANCELLED":
                return result | {"state": "REJECTED", "broker_state": state, "code": "ORDER_FILLED_BEFORE_CANCEL"}
            return result | {"state": "ACCEPTED", "broker_state": state}
        return result

    def plan(self, db, action, order, permission, digest, gate):
        ib = hasattr(gate, "ib_orders")
        spot = hasattr(gate, "spot_orders")
        params = native = venue_id = None
        if action == "submit":
            gate, params, checks = self.prepare(order, permission)
            venue_id = "ct" + digest[:28]
            key = venue_id if ib else params["symbol"] + ":" + venue_id
        else:
            gate, native = self.cancel_target(order)
            key = gate.spot_orders.cancel_key(native) if spot else native.orderid
            checks = {"owned_gateway_account": True, "active_order": True}
        native_id = (order["vt_orderid"] if action == "cancel" else
                     None if ib or spot else order["gateway"] + "." + key)
        evidence = {"order_key": key, "vt_orderid": native_id,
                    "gateway_received": False, "checks": checks.get("checks", checks)}
        return evidence, (params, venue_id, native)

    def dispatch(self, action, gate, plan, evidence):
        params, venue_id, native = plan
        key = evidence["order_key"]
        ib = hasattr(gate, "ib_orders")
        spot = hasattr(gate, "spot_orders")
        if action == "submit":
            getattr(gate, "ib_orders", getattr(gate, "spot_orders", gate)).place_prepared_order(params, venue_id)
        elif ib:
            gate.ib_orders.cancel(native)
        elif spot:
            gate.spot_orders.cancel(key)
        else:
            gate.cancel_order(native.create_cancel_request())

    def execute(self, actor, scopes, expires, action, payload, order, permission, request_id):
        def check():
            if not self.permissions(actor, scopes, expires, order["gateway"], order["account"])["actions"][action]:
                raise PermissionError("TRADING_ACTION_FORBIDDEN")

        return self.execute_once(actor, action, payload, order, permission, request_id, check)

    def execute_once(self, actor, action, payload, order, permission, request_id, check):
        digest = request_id
        gate = self.runtime.main.gateways[order["gateway"]]
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT * FROM intents WHERE id=?", (digest,)).fetchone()
            if existing:
                if (existing["actor"] != actor or existing["action"] != action
                        or existing["normalized"] != canonical(order) or existing["raw"] != canonical(payload)):
                    raise PermissionError("CONFLICTING_CLIENT_ORDER_ID")
                return self.result(db, existing, gate)
            evidence, plan = self.plan(db, action, order, permission, digest, gate)
            db.execute("INSERT INTO intents VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                       (digest, action, actor, order["gateway"], order["account"], order["client_order_id"],
                        canonical(payload), canonical(order), utc_now(), "UNKNOWN", canonical(evidence)))
            self.audit(db, actor, action, order, "INTENT_RECORDED", digest)

        try:
            check()
            self.dispatch(action, gate, plan, evidence)
            evidence["gateway_received"] = True
            state = "PENDING"
        except Exception:
            state = "UNKNOWN"
        with closing(self.connect()) as db, db:
            db.execute("UPDATE intents SET status=?,evidence=? WHERE id=?", (state, canonical(evidence), digest))
            self.audit(db, actor, action, order, state, digest)
            return self.result(db, db.execute("SELECT * FROM intents WHERE id=?", (digest,)).fetchone(), gate)


class LocalOrderListener:
    def __init__(self, runtime, cfg):
        import pwd
        from socketserver import StreamRequestHandler, UnixStreamServer

        service_uid = pwd.getpwnam(cfg["mcp_user"]).pw_uid
        engine = OrderRpc(runtime, cfg)

        class Handler(StreamRequestHandler):
            def handle(self):
                self.request.settimeout(3)
                peer = self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
                if struct.unpack("3i", peer)[1] != service_uid:
                    return
                try:
                    raw = self.rfile.readline(32769)
                    if len(raw) > 32768 or not raw.endswith(b"\n"):
                        return
                    request = json.loads(raw)
                    allowed = {
                        "get_trading_protocol": engine.get_trading_protocol,
                        "get_trading_permissions": engine.get_trading_permissions,
                        "preview_trading_intent": engine.preview_trading_intent,
                        "execute_trading_intent": engine.execute_trading_intent,
                        "get_trading_operation": engine.get_trading_operation,
                    }
                    result = allowed[request["method"]](*request["args"])
                except (OSError, TypeError, ValueError, KeyError):
                    result = {"ok": False, "error": "ORDER_RPC_INVALID"}
                self.wfile.write((canonical(result) + "\n").encode())

        self.path = Path(cfg["socket"])
        self.server = UnixStreamServer(str(self.path), Handler)
        self.path.chmod(0o660)
        self.thread = Thread(target=self.server.serve_forever, daemon=True, name="order-rpc")
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.path.unlink(missing_ok=True)
