"""A separate authority for Strategy Server using the existing native intent journal."""

import json
from contextlib import closing
from copy import copy
from pathlib import Path
from time import time

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .order_rpc import OrderRpc, FINAL, ORDER_FIELDS, decimal, canonical
from .strategy_grants import READ, init, validate
from .strategy_protocol import VERSION, digest, encode, request_id, require
from .trading_accounts import trading_account
from .strategy_review import gateways
from .time_semantics import rpc_record


def account_hash(gate, kind):
    # Aliases alone cannot distinguish a rotated broker login.
    if kind.startswith("binance"):
        key = gate.rest_api.key
        source = key.hex() if isinstance(key, bytes) else key
    elif kind == "ib":
        source = gate.api.account
    else:
        source = gate.source_account
    require(isinstance(source, str) and source, "ACCOUNT_UNBOUND")
    return digest([kind, source])


class StrategyOrders(OrderRpc):
    def __init__(self, runtime, cfg):
        super().__init__(runtime, cfg)
        with closing(self.connect()) as db, db:
            init(db)

    def handle(self, peer, challenge, packet):
        # Only the listener supplies peer and challenge. Never accept either from JSON.
        call = copy(self)
        call.actor = "strategy:unverified"
        call.action = "request"
        call.scope_data = {}
        call.key = None
        try:
            return call.process(peer, challenge, packet)
        except (
            ValueError,
            SyntaxError,
            RecursionError,
            OverflowError,
            KeyError,
            PermissionError,
            TypeError,
            IndexError,
            AttributeError,
            ArithmeticError,
            InvalidSignature,
            RuntimeError,
            StopIteration,
        ) as exc:
            code = (
                "INVALID_PROOF"
                if isinstance(exc, InvalidSignature)
                else self.error_code(exc)
            )
            with closing(self.connect()) as db, db:
                self.audit(db, call.actor, call.action, call.scope_data, code, call.key)
            return {"error": code}

    def register(self, peer, challenge, body, signature):
        # A registration alone carries no authority.
        review = body["args"]["review"]
        validate(review)
        if self.cfg.get("web_review"):
            require(
                "source" in body["args"]
                and review["scope"]["gateway"] in gateways(self.cfg),
                "GATEWAY_OR_SOURCE",
            )
        require(
            review["audience"] == self.cfg["audience"]
            and body["run"] == review["run"]
            and digest(review) == body["binding"],
            "BINDING_CHANGED",
        )
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(review["public_key"])).verify(
            bytes.fromhex(signature), encode([VERSION, challenge, body])
        )
        scope = review["scope"]
        name = scope["gateway"]
        gate = self.runtime.main.gateways[name]
        kind = self.runtime.entry(name)["kind"]
        require(
            self.runtime.status.snapshot()[name]["authenticated"]
            and trading_account(gate, kind) == scope["account"],
            "ACCOUNT_NOT_READY",
        )
        values = (review["run"], canonical(review), peer, account_hash(gate, kind))
        with closing(self.connect()) as db, db:
            inserted = db.execute(
                "INSERT OR IGNORE INTO strategy_pending VALUES(?,?,?,?)", values
            )
            row = db.execute(
                "SELECT * FROM strategy_pending WHERE run=?", (review["run"],)
            ).fetchone()
            require(tuple(row) == values, "INSTANCE_CONFLICT")
            if "source" in body["args"]:
                from .strategy_review import submitted

                require(inserted.rowcount == 1, "INSTANCE_CONFLICT")
                submitted(self, db, peer, body["args"])
            if inserted.rowcount:
                self.audit(
                    db,
                    "strategy:" + review["run"],
                    "register",
                    scope,
                    "PENDING_REVIEW",
                    review["run"],
                )
            if "source" in body["args"]:
                from .strategy_review import snapshot, fingerprint

                return {
                    "registered": True,
                    "expected": fingerprint(snapshot(db, review["run"])),
                    "execution": self.cfg.get("execution_enabled") is True,
                }
        return {"registered": True}

    def process(self, peer, challenge, packet):
        require(isinstance(packet, list) and len(packet) == 2, "RUNNER_ONLY")
        body, signature = packet
        require(
            set(body) == {"run", "binding", "action", "args"}
            and isinstance(body["run"], str),
            "BAD_REQUEST",
        )
        if body["action"] == "register":
            return self.register(peer, challenge, body, signature)
        with closing(self.connect()) as db, db:
            if body["action"] in ("check", "retire"):
                db.execute("BEGIN IMMEDIATE")
            grant = db.execute(
                "SELECT * FROM strategy_grants WHERE run=?", (body["run"],)
            ).fetchone()
            if not grant and body["action"] in ("check", "retire"):
                pending = db.execute(
                    "SELECT * FROM strategy_pending WHERE run=? AND peer=?",
                    (body["run"], peer),
                ).fetchone()
                if pending:
                    review = json.loads(pending["review"])
                    require(body["binding"] == digest(review), "BINDING_CHANGED")
                    Ed25519PublicKey.from_public_bytes(
                        bytes.fromhex(review["public_key"])
                    ).verify(
                        bytes.fromhex(signature), encode([VERSION, challenge, body])
                    )
                    row = db.execute(
                        "SELECT decision FROM strategy_reviews WHERE run=?",
                        (body["run"],),
                    ).fetchone()
                    if row:
                        require(row["decision"] == "pending", "DENIED")
                        db.execute(
                            "UPDATE strategy_reviews SET seen=?,decision=? WHERE run=? AND decision='pending'",
                            (
                                time(),
                                "stopped" if body["action"] == "retire" else "pending",
                                body["run"],
                            ),
                        )
                        if body["action"] == "retire":
                            return {"ok": True}
        require(grant and grant["peer"] == peer, "NO_GRANT")
        review = json.loads(grant["review"])
        require(
            review["audience"] == self.cfg["audience"]
            and digest(review) == body["binding"],
            "BINDING_CHANGED",
        )
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(review["public_key"])).verify(
            bytes.fromhex(signature), encode([VERSION, challenge, body])
        )
        validate(review)
        self.grant = grant
        self.actor = "strategy:" + grant["run"]
        self.scope_data = s = review["scope"]
        self.gateway = s["gateway"]
        if self.cfg.get("web_review"):
            require(self.gateway in gateways(self.cfg), "GATEWAY")
        self.kind = self.runtime.entry(self.gateway)["kind"]
        self.gate = self.runtime.main.gateways[self.gateway]
        action, args = body["action"], body["args"]
        require(
            action
            in ("check", "read", "operation", "submit", "cancel", "retire", "reconcile")
            and isinstance(args, dict),
            "INVALID_ACTION",
        )
        self.action = action
        with closing(self.connect()) as db, db:
            if action == "retire":
                db.execute(
                    "UPDATE strategy_grants SET revoked=1 WHERE run=?", (grant["run"],)
                )
                self.audit(db, self.actor, "retire", s, "RETIRED", grant["run"])
                return {"ok": True}
            self.active(db)
            if action == "check":
                return {"ok": True, "expires": grant["expires"]}
            if action == "reconcile":
                return self.reconcile(db, review, args)
            if action == "read":
                table = args["table"]
                require(
                    set(args) == {"table"} and READ[table] in s["permissions"],
                    "READ_FORBIDDEN",
                )
                result = self.runtime.rpc.read_on_event_thread(lambda: self.read(table))
                self.active(db)
                return result
            self.key = request_id(grant["run"], args["id"])
            if action == "operation":
                row = db.execute(
                    "SELECT * FROM intents WHERE id=? AND actor=?",
                    (self.key, self.actor),
                ).fetchone()
                require(row is not None, "NO_INTENT")
                return self.result(db, row, self.gate)
        require(
            set(args) == {"id", "order"} and action in s["permissions"],
            "ACTION_FORBIDDEN",
        )
        raw = args["order"]
        require(
            isinstance(raw, dict)
            and raw.keys()
            == (
                {"vt_orderid"}
                if action == "cancel"
                else ORDER_FIELDS - {"gateway", "account", "client_order_id"}
            ),
            "ORDER_FIELDS",
        )
        order = dict(
            raw, gateway=self.gateway, account=s["account"], client_order_id=self.key
        )
        if action == "cancel":
            self.normalize(order, True)
        else:
            rule = s["rules"].get(order["vt_symbol"])
            require(
                rule
                and order["order_type"] in rule["types"]
                and order["direction"] + ":" + order["offset"] in rule["sides"],
                "ORDER_FORBIDDEN",
            )
            require(
                decimal(order["volume"]) <= decimal(rule["max_volume"]), "VOLUME_LIMIT"
            )
            require(
                type(order["post_only"]) is bool and type(order["reduce_only"]) is bool,
                "FLAGS",
            )
            if order["order_type"] == "MARKET":
                require(
                    self.kind == "binance_portfolio"
                    and order["price"] is None
                    and order["time_in_force"] is None
                    and not order["post_only"]
                    and order["offset"] in ("OPEN", "CLOSE")
                    and order["reduce_only"] == (order["offset"] == "CLOSE"),
                    "UNSUPPORTED_MARKET",
                )
            else:
                low, high = map(decimal, rule["limit_range"])
                require(low <= decimal(order["price"]) <= high, "PRICE_LIMIT")
                if self.kind not in ("qmt", "ctp"):
                    self.normalize(order)
        return self.execute(
            self.actor, [], grant["expires"], action, raw, order, {}, self.key
        )

    def active(self, db):
        current = db.execute(
            "SELECT * FROM strategy_grants WHERE run=?", (self.grant["run"],)
        ).fetchone()
        require(
            current and not current["revoked"] and tuple(current) == tuple(self.grant),
            "REVOKED",
        )
        require(time() < current["expires"], "EXPIRED")
        require(self.cfg.get("enabled") is True, "STRATEGY_DISABLED")
        row = self.runtime.status.snapshot()[self.gateway]
        require(
            row.get("authenticated")
            and row["state"] == "READY"
            and row["account_initialized"]
            and self.runtime.main.gateways.get(self.gateway) is self.gate
            and trading_account(self.gate, self.kind) == self.scope_data["account"]
            and account_hash(self.gate, self.kind) == current["account_hash"],
            "ACCOUNT_NOT_READY",
        )
        if self.action in ("submit", "cancel"):
            require(self.cfg.get("execution_enabled") is True, "EXECUTION_DISABLED")
            require(
                self.runtime.policy.allow_trading
                and row.get("trading_ready", True)
                and not Path(self.cfg["stop_file"]).exists(),
                "TRADING_DISABLED",
            )
        return row

    def permissions(self, actor, scopes, expires, gateway, account):
        with closing(self.connect()) as db:
            self.active(db)
        return {"actions": {self.action: True}}

    def matches(self, source):
        expected = (
            self.gate.api.account
            if self.kind == "ib"
            else getattr(self.gate, "source_account", None)
        )
        return source in (None, "", expected, self.scope_data["account"])

    def read(self, table):
        symbols = self.scope_data["symbols"]
        if table in ("accounts", "positions"):
            view = self.runtime.snapshots.view(self.gateway, table)
            require(view["state"] == "live", "SNAPSHOT_NOT_LIVE")
            rows = []
            for row in view["items"]:
                if row.get("gateway_name") != self.gateway or not self.matches(
                    row.get("source_account")
                ):
                    continue
                if table == "positions" and row.get("vt_symbol") not in symbols:
                    continue
                if table == "accounts":
                    key = row["accountid"]
                    if self.kind == "ib" and not key.startswith(
                        self.gate.api.account + "."
                    ):
                        continue
                    if self.kind in (
                        "qmt",
                        "ctp",
                        "binance_portfolio",
                    ) and not self.matches(key):
                        continue
                rows.append(
                    {
                        k: v
                        for k, v in row.items()
                        if k not in ("source_account", "extra")
                    }
                )
            return {"items": rows, "state": "live", "data_at": view.get("data_at")}
        row = self.runtime.status.snapshot()[self.gateway]
        require(row.get(table + "_initialized"), "TABLE_NOT_READY")
        items = []
        for item in self.runtime.rpc.table_rows(table, self.gateway):
            if (
                item.gateway_name != self.gateway
                or item.vt_symbol not in symbols
                or not self.matches(getattr(item, "source_account", None))
            ):
                continue
            data = rpc_record(item)
            values = {
                k: getattr(data, k)
                for k in (
                    "vt_orderid",
                    "vt_tradeid",
                    "vt_symbol",
                    "volume",
                    "price",
                    "traded",
                )
                if hasattr(data, k)
            }
            for key in ("status", "direction", "offset", "type"):
                if hasattr(data, key):
                    values[key] = getattr(data, key).name
            values["datetime"] = data.datetime.isoformat() if data.datetime else None
            items.append(values)
        return {"items": items, "state": "initialized"}

    def reconcile(self, db, review, args):
        # Never dispatch or return previous-run order data here. Registration
        # and approval of this run, including all three read scopes, come first.
        tables = ("positions", "orders", "trades")
        require(
            set(args) == {"previous_run"}
            and all(READ[t] in self.scope_data["permissions"] for t in tables),
            "READ_FORBIDDEN",
        )
        prior = db.execute(
            "SELECT * FROM strategy_grants WHERE run=?", (args["previous_run"],)
        ).fetchone()
        require(
            prior
            and (prior["revoked"] or prior["expires"] <= time())
            and prior["account_hash"] == self.grant["account_hash"],
            "PREVIOUS_GRANT_UNVERIFIED",
        )
        saved = json.loads(prior["review"])
        require(
            all(
                saved[k] == review[k]
                for k in ("instance", "version", "audience", "scope")
            ),
            "RECOVERY_BINDING_CHANGED",
        )
        views = self.runtime.rpc.read_on_event_thread(
            lambda: {t: self.read(t)["items"] for t in tables}
        )
        self.active(db)
        # A checkpoint can precede later unsuccessful restarts. Check the
        # whole instance journal, not just IDs supplied by a script.
        pending = 0
        for row in db.execute(
            """SELECT i.*, g.review AS binding, g.account_hash AS owner
            FROM intents i JOIN strategy_grants g ON i.actor='strategy:'||g.run
            WHERE i.gateway=? AND i.account=? AND i.status NOT IN ('FILLED','CANCELLED','REJECTED')""",
            (self.gateway, self.scope_data["account"]),
        ).fetchall():
            origin = json.loads(row["binding"])
            if (
                origin["instance"] != review["instance"]
                or origin["audience"] != review["audience"]
            ):
                continue
            require(row["owner"] == self.grant["account_hash"], "ACCOUNT_CHANGED")
            if self.result(db, row, self.gate)["state"] not in FINAL:
                pending += 1
        active = sum(
            o.get("status") not in {"ALLTRADED", "CANCELLED", "REJECTED"}
            for o in views["orders"]
        )
        self.active(db)
        self.audit(
            db,
            self.actor,
            "reconcile",
            self.scope_data,
            "BLOCKED" if pending or active else "CHECKED",
            prior["run"],
        )
        return {
            "positions": len(views["positions"]),
            "active_orders": active,
            "trades": len(views["trades"]),
            "unsettled": pending,
        }

    def reserve(self, db, order):
        symbol = order["vt_symbol"]
        total = decimal(order["volume"])
        rows = db.execute(
            "SELECT * FROM intents WHERE gateway=? AND account=? AND actor LIKE 'strategy:%'",
            (self.gateway, order["account"]),
        ).fetchall()
        for row in rows:
            old = json.loads(row["normalized"])
            if (
                row["status"] == "UNKNOWN"
                or (
                    self.kind == "ctp"
                    and row["status"] not in FINAL
                    and json.loads(row["evidence"]).get("server")
                    != self.runtime.instance_id
                )
            ) and old.get("vt_symbol", symbol) == symbol:
                require(
                    self.result(db, row, self.gate)["state"] != "UNKNOWN",
                    "UNRESOLVED_INTENT",
                )
            if row["actor"] == self.actor and old.get("vt_symbol") == symbol:
                total += decimal(old["volume"])
        require(
            total <= decimal(self.scope_data["rules"][symbol]["max_total_volume"]),
            "TOTAL_VOLUME_LIMIT",
        )

    def owned(self, db, order):
        oid = order["vt_orderid"]
        candidates = []
        for row in db.execute(
            "SELECT * FROM intents WHERE action='submit' AND gateway=? AND account=?",
            (self.gateway, order["account"]),
        ).fetchall():
            ev = json.loads(row["evidence"])
            if ev["vt_orderid"] == oid:
                candidates.append(row)
        require(
            len(candidates) == 1 and candidates[0]["actor"] == self.actor,
            "OWNERSHIP_UNVERIFIED",
        )
        row = candidates[0]
        result = self.result(db, row, self.gate)
        require(
            result.get("vt_orderid") == oid
            and result["state"] in ("ACCEPTED", "PARTIALLY_FILLED"),
            "ORDER_NOT_ACTIVE",
        )
        target = None if self.kind == "qmt" else self.runtime.main.get_order(oid)
        if self.kind == "qmt":
            target = next(
                (
                    v
                    for v in self.gate.execution_view("active_orders")
                    if v.vt_orderid == oid
                ),
                None,
            )
        original = json.loads(row["normalized"])
        require(
            target
            and target.is_active()
            and target.gateway_name == self.gateway
            and target.vt_orderid == oid
            and target.vt_symbol == original["vt_symbol"]
            and self.matches(getattr(target, "source_account", None)),
            "OWNER_CONFLICT",
        )
        key = result["order_key"]
        if self.kind == "ib":
            require(getattr(target, "order_ref", None) == key, "OWNER_CONFLICT")
        elif self.kind == "qmt":
            require(target.reference == key, "OWNER_CONFLICT")
        elif self.kind == "binance_spot":
            require(target.orderid == key.split(":", 1)[1], "OWNER_CONFLICT")
        elif self.kind == "ctp":
            require(
                result.get("server") == self.runtime.instance_id
                and target.orderid == key,
                "OWNER_CONFLICT",
            )
        else:
            require(target.orderid == key, "OWNER_CONFLICT")
        return target

    def plan(self, db, action, order, permission, digest, gate):
        self.active(db)
        if action == "submit":
            self.reserve(db, order)
        else:
            self.owned(db, order)
            for pending in db.execute(
                "SELECT * FROM intents WHERE action='cancel' AND actor=?", (self.actor,)
            ).fetchall():
                if (
                    json.loads(pending["normalized"])["vt_orderid"]
                    == order["vt_orderid"]
                ):
                    require(
                        self.result(db, pending, gate)["state"] == "REJECTED",
                        "CANCEL_ALREADY_RECORDED",
                    )
        if self.kind not in ("qmt", "ctp"):
            return super().plan(db, action, order, permission, digest, gate)
        native = dict(order)
        native.pop("client_order_id")
        key = None
        if action == "submit":
            native["symbol"], native["exchange"] = native.pop("vt_symbol").rsplit(
                ".", 1
            )
            key = "cq" + digest[:20]
            native["reference"] = key
        _, req = self.runtime.rpc.transaction_guard.parse(
            action, native, executing=True
        )
        if action == "cancel":
            key = req.orderid
        return {
            "order_key": key,
            "vt_orderid": order.get("vt_orderid"),
            "server": self.runtime.instance_id,
            "gateway_received": False,
            "checks": {"native": True},
        }, req

    def dispatch(self, action, gate, plan, evidence):
        # Serialize local revocation with the last authorization check and native handoff.
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self.active(db)
            if action == "cancel":
                self.owned(
                    db,
                    {
                        "vt_orderid": evidence["vt_orderid"],
                        "account": self.scope_data["account"],
                    },
                )
            if self.kind in ("qmt", "ctp"):
                if action == "submit":
                    oid = self.runtime.main.send_order(plan, self.gateway)
                    if self.kind == "ctp":
                        require(
                            oid and oid.startswith(self.gateway + "."), "NO_NATIVE_ID"
                        )
                        evidence.update(vt_orderid=oid, order_key=oid.split(".", 1)[1])
                else:
                    self.runtime.main.cancel_order(plan, self.gateway)
            else:
                super().dispatch(action, gate, plan, evidence)

    def result(self, db, row, gate):
        if self.kind != "ctp":
            return super().result(db, row, gate)
        evidence = json.loads(row["evidence"])
        state = row["status"]
        if state not in FINAL and evidence["server"] != self.runtime.instance_id:
            if state != "UNKNOWN":
                db.execute(
                    "UPDATE intents SET status='UNKNOWN' WHERE id=?", (row["id"],)
                )
                self.audit(
                    db, row["actor"], row["action"], dict(row), "UNKNOWN", row["id"]
                )
            state = "UNKNOWN"
        if (
            state not in FINAL
            and evidence["server"] == self.runtime.instance_id
            and evidence["vt_orderid"]
        ):
            native = self.runtime.main.get_order(evidence["vt_orderid"])
            if native and native.gateway_name == self.gateway:
                current = {
                    "NOTTRADED": "ACCEPTED",
                    "PARTTRADED": "PARTIALLY_FILLED",
                    "ALLTRADED": "FILLED",
                    "CANCELLED": "CANCELLED",
                    "REJECTED": "REJECTED",
                }.get(native.status.name)
                if (
                    current
                    and (row["action"] == "submit" or current in FINAL)
                    and state != current
                ):
                    state = current
                    db.execute(
                        "UPDATE intents SET status=? WHERE id=?", (state, row["id"])
                    )
                    self.audit(
                        db, row["actor"], row["action"], dict(row), state, row["id"]
                    )
        return {"request_id": row["id"], "state": state, **evidence}
