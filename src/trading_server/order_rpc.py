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
        self.public_key = None
        if cfg.get("operator_public_key"):
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
            from cryptography.hazmat.primitives.serialization import load_pem_public_key

            key = load_pem_public_key(Path(cfg["operator_public_key"]).read_bytes())
            if not isinstance(key, Ed25519PublicKey):
                raise ValueError("ED25519_OPERATOR_KEY_REQUIRED")
            self.public_key = key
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
        candidate = self.cfg.get("venues", {}).get(gateway)
        if candidate is None or candidate["account"] != account:
            raise PermissionError("GATEWAY_OR_ACCOUNT_FORBIDDEN")
        if self.runtime.entry(gateway)["kind"] not in {"binance_portfolio", "ib", "qmt"}:
            raise PermissionError("GATEWAY_UNSUPPORTED")
        return candidate

    def permissions(self, actor, scopes, expires, gateway, account):
        self.scope(actor, scopes, expires, "permissions")
        venue = self.venue(gateway, account)
        run = self.runtime
        enabled = getattr(run, "gateway_policies", {}).get(gateway, run.policy).allow_trading and run.entry(
            gateway
        ).get("enable_trading", False)
        halted = self.cfg.get("stop_new_orders", True) or Path(self.cfg["stop_file"]).exists()
        revoked = Path(self.cfg["revoke_file"]).exists()
        actions = {op: SCOPES[op] in scopes and op in venue["actions"] for op in SCOPES}
        actions["submit"] &= enabled and self.public_key is not None and not (halted or revoked)
        actions["cancel"] &= enabled and self.public_key is not None and not revoked
        if run.entry(gateway)["kind"] == "ib":
            actions["submit"] = actions["cancel"] = False
        return {
            "ok": True, "actions": actions, "gateway": gateway, "account": account,
            "global_trading_enabled": run.policy.allow_trading, "gateway_trading_enabled": enabled,
            "new_orders_stopped": halted, "operator_approval_required": True,
            "limits": {key: venue.get(key) for key in ("symbols", "max_volume", "max_notional", "per_minute")},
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
        offsets = {"NONE"} if kind == "ib" else {"OPEN", "CLOSE"}
        if payload["direction"] not in {"LONG", "SHORT"} or payload["offset"] not in offsets:
            raise ValueError("UNSUPPORTED_DIRECTION_OR_OFFSET")
        time_in_force = {"qmt": {"DAY"}, "ib": {"DAY", "GTC"}}.get(kind, {"GTC", "GTX"})
        if (payload["order_type"] != "LIMIT" or
                payload["time_in_force"] not in time_in_force):
            raise ValueError("UNSUPPORTED_ORDER_TYPE_OR_TIME_IN_FORCE")
        if any(type(payload[key]) is not bool for key in ("post_only", "reduce_only")):
            raise ValueError("BOOLEAN_REQUIRED")
        if payload["post_only"] != (payload["time_in_force"] == "GTX"):
            raise ValueError("POST_ONLY_REQUIRES_GTX")
        if kind in {"qmt", "ib"} and (payload["reduce_only"] or payload["post_only"]):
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
        evidence = self.runtime.snapshots.view(order["gateway"], "accounts")
        currency = "USD"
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
        symbols = permission["limits"]["symbols"]
        if (kind != "ib" or symbols is not None) and order["vt_symbol"] not in (symbols or ()):
            raise PermissionError("CONTRACT_FORBIDDEN")
        native_symbol, exchange = order["vt_symbol"].rsplit(".", 1)
        if kind == "ib":
            contract = gate.api.contracts.get(order["vt_symbol"])
            if contract is None or not row.get("orders_initialized"):
                raise ValueError("IB_CONTRACT_OR_ORDERS_UNAVAILABLE")
            if contract.product not in {Product.EQUITY, Product.ETF}:
                raise ValueError("IB_US_STOCK_OR_ETF_REQUIRED")
            price, volume = (decimal(order[key]) for key in ("price", "volume"))
            tick = Decimal(str(contract.pricetick))
            notional = price * volume
            if not tick.is_finite() or tick <= 0 or price % tick or volume % 1:
                raise ValueError("IB_INVALID_TICK_OR_WHOLE_SHARES")
            for field, value in (("max_volume", volume), ("max_notional", notional)):
                limit = permission["limits"][field]
                if limit is not None and value > decimal(limit):
                    raise PermissionError("ORDER_LIMIT_EXCEEDED")
            req = OrderRequest(native_symbol, Exchange(exchange), Direction[order["direction"]],
                               OrderType.LIMIT, volume, price, Offset.NONE)
            params = gate.ib_orders.prepare(req, order["time_in_force"])
            if params[0].currency != currency:
                raise ValueError("IB_USD_CONTRACT_REQUIRED")
            return gate, params, {
                "contract": {"vt_symbol": contract.vt_symbol, "multiplier": "1", "quantity_unit": "shares",
                             "price_tick": str(tick), "quantity_step": "1"},
                "notional": format(notional, "f"), "notional_asset": currency, "margin_estimate": None,
                "fee_estimate": None, "checks": {"permission": True, "contract_rules": True},
                "unconfirmed": ["broker_acceptance", "fee", "dynamic_price_bands", "open_close_effect"],
            }
        if kind == "qmt":
            contract = self.runtime.main.get_contract(order["vt_symbol"])
            if contract is None or contract.gateway_name != order["gateway"]:
                raise ValueError("CONTRACT_UNAVAILABLE")
            price, volume = (decimal(order[key]) for key in ("price", "volume"))
            notional = price * volume
            if volume > decimal(permission["limits"]["max_volume"]) or notional > decimal(permission["limits"]["max_notional"]):
                raise PermissionError("ORDER_LIMIT_EXCEEDED")
            req = OrderRequest(native_symbol, Exchange(exchange), Direction[order["direction"]],
                               OrderType.LIMIT, volume, price, Offset[order["offset"]])
            if not row.get("trading_ready"):
                raise PermissionError("QMT_TRADE_NOT_READY")
            gate.check_execution_funds(req)
            return gate, gate.prepare_order(req), {
                "contract": {"vt_symbol": contract.vt_symbol, "multiplier": "1", "quantity_unit": "shares",
                             "price_tick": str(contract.pricetick), "quantity_step": "1"},
                "notional": format(notional, "f"), "notional_asset": "CNY", "margin_estimate": None,
                "fee_estimate": None, "checks": {"permission": True, "contract_rules": True, "local_limits": True},
                "unconfirmed": ["broker_acceptance", "fee", "broker_lot_and_price_bands"],
            }
        contract = gate.get_contract_by_symbol(native_symbol)
        if exchange != "GLOBAL" or contract is None or contract.product != Product.SWAP:
            raise ValueError("UM_PERPETUAL_REQUIRED")
        if order["reduce_only"] and gate.hedged is not False:
            raise ValueError("REDUCE_ONLY_REQUIRES_ONE_WAY_MODE")
        price, volume = (decimal(order[key]) for key in ("price", "volume"))
        size = Decimal(str(contract.size))
        notional = price * volume * size
        if size <= 0 or volume > decimal(permission["limits"]["max_volume"]) or notional > decimal(permission["limits"]["max_notional"]):
            raise PermissionError("ORDER_LIMIT_EXCEEDED")
        req = OrderRequest(native_symbol, Exchange.GLOBAL, Direction[order["direction"]], OrderType.LIMIT,
                           volume, price, Offset[order["offset"]])
        req.extra = {"post_only": order["post_only"]}
        params = gate.prepare_order(req)
        tick = rpc_record(self.runtime.main.get_tick(order["vt_symbol"]))
        quote = {name: getattr(tick, name, None) for name in ("last_price", "bid_price_1", "ask_price_1")}
        quote["datetime"] = tick.datetime.isoformat() if tick is not None and tick.datetime is not None else None
        return gate, params, {
            "contract": {"vt_symbol": contract.vt_symbol, "multiplier": str(size), "quantity_unit": "base_asset",
                         "price_tick": str(contract.pricetick), "quantity_step": str(contract.min_volume)},
            "quote": quote, "notional": format(notional, "f"), "notional_asset": gate.rules[params["symbol"]]["quoteAsset"],
            "margin_estimate": None, "fee_estimate": None,
            "checks": {"permission": True, "contract_rules": True, "local_limits": True, "fresh_account": True},
            "unconfirmed": ["exchange_acceptance", "incremental_margin", "fee", "matching_engine_price_bands"],
        }

    def audit(self, db, actor, action, order, code, request_id=None):
        db.execute("INSERT INTO audit VALUES (?,?,?,?,?,?,?)",
                   (utc_now(), actor, request_id, action, order.get("gateway"), order.get("account"), code))

    def result(self, db, row, gate):
        evidence = json.loads(row["evidence"])
        key = evidence.get("order_key")
        status = row["status"]
        if key and status not in FINAL and hasattr(gate, "reconcile_intent"):
            update = gate.reconcile_intent(key, row["action"])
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

    def verify_approval(self, actor, action, order, approval):
        from base64 import b64decode
        from cryptography.exceptions import InvalidSignature

        try:
            expiry = approval["expires"]
            if type(expiry) is not int or not time() < expiry <= time() + 300:
                raise ValueError
            message = canonical(["trading-order-v2", actor, action, order, expiry]).encode()
            self.public_key.verify(b64decode(approval["signature"], altchars=b"-_", validate=True), message)
        except (ValueError, AttributeError, KeyError, TypeError, InvalidSignature):
            raise PermissionError("INVALID_OPERATOR_APPROVAL") from None

    def call(self, actor, scopes, expires, action, payload, approval=None):
        clean = {}
        try:
            self.scope(actor, scopes, expires, action)
            if action == "permissions":
                return self.permissions(actor, scopes, expires, payload["gateway"], payload["account"])
            clean = self.normalize(payload, cancel=action == "cancel")
            permission = self.permissions(actor, scopes, expires, clean["gateway"], clean["account"])
            if not permission["actions"][action]:
                raise PermissionError("TRADING_ACTION_FORBIDDEN")
            if action == "preview":
                _, _, details = self.prepare(clean, permission)
                with closing(self.connect()) as db, db:
                    self.audit(db, actor, action, clean, "PREVIEW_VALID")
                return {"ok": True, "normalized": clean, **details, "can_submit": permission["actions"]["submit"],
                        "operator_approval_required": True}
            return self.execute(actor, scopes, expires, action, payload, clean, permission, approval)
        except (ValueError, PermissionError, KeyError, InvalidOperation, RuntimeError) as exc:
            code = exc.args[0] if type(exc) in {PermissionError, ValueError, RuntimeError} and exc.args else ""
            if not isinstance(code, str) or not re.fullmatch(r"[A-Z0-9_]{3,90}", code):
                code = "TRADING_VALIDATION_FAILED"
            with closing(self.connect()) as db, db:
                self.audit(db, actor, action, clean, code)
            return {"ok": False, "state": "REJECTED", "error": code, "can_submit": False}

    def execute(self, actor, scopes, expires, action, payload, order, permission, approval):
        digest = sha256(canonical([action, order["gateway"], order["account"], order["client_order_id"]]).encode()).hexdigest()
        gate = self.runtime.main.gateways[order["gateway"]]
        qmt = hasattr(gate, "reconcile_intent")
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT * FROM intents WHERE id=?", (digest,)).fetchone()
            if existing:
                if existing["actor"] != actor or existing["normalized"] != canonical(order):
                    raise PermissionError("CONFLICTING_CLIENT_ORDER_ID")
                return self.result(db, existing, gate)
            self.verify_approval(actor, action, order, approval)
            rate = db.execute("SELECT COUNT(*) FROM intents WHERE gateway=? AND account=? AND action=? AND created>=?",
                              (order["gateway"], order["account"], action,
                               datetime.fromtimestamp(time()-60, timezone.utc).isoformat())).fetchone()[0]
            if rate >= permission["limits"]["per_minute"]:
                raise PermissionError("TRADING_RATE_LIMIT")
            if action == "submit":
                gate, params, checks = self.prepare(order, permission)
                venue_id = "ct" + digest[:20 if qmt else 28]
                key = venue_id if qmt else params["symbol"] + ":" + venue_id
            else:
                row = self.runtime.status.snapshot()[order["gateway"]]
                if row["state"] != "READY" or not row["account_initialized"]:
                    raise PermissionError("GATEWAY_OR_ACCOUNT_NOT_READY")
                if qmt:
                    native = next((item for item in gate.execution_view("active_orders")
                                   if item.vt_orderid == order["vt_orderid"]), None)
                else:
                    native = self.runtime.main.get_order(order["vt_orderid"])
                if native is None or native.gateway_name != order["gateway"] or not native.is_active():
                    raise ValueError("ACTIVE_ORDER_NOT_FOUND")
                if native.vt_symbol not in permission["limits"]["symbols"]:
                    raise PermissionError("CONTRACT_FORBIDDEN")
                key, checks = native.orderid, {"owned_gateway_account": True, "active_order": True}
            evidence = {"order_key": key, "vt_orderid": (None if qmt and action == "submit" else order["gateway"] + "." + key),
                        "gateway_received": False, "checks": checks.get("checks", checks)}
            db.execute("INSERT INTO intents VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                       (digest, action, actor, order["gateway"], order["account"], order["client_order_id"],
                        canonical(payload), canonical(order), utc_now(), "UNKNOWN", canonical(evidence)))
            self.audit(db, actor, action, order, "INTENT_RECORDED", digest)

        try:
            if not self.permissions(actor, scopes, expires, order["gateway"], order["account"])["actions"][action]:
                raise PermissionError("TRADING_ACTION_FORBIDDEN")
            if action == "submit":
                gate.place_prepared_order(params, venue_id)
            else:
                gate.cancel_order(native.create_cancel_request())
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
                    result = engine.call(**json.loads(raw))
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
