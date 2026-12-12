"""Opt-in local paper venue. No imports from live order paths, no RPC registration."""

import hashlib
import hmac
import json
import re
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def sign(key, value):
    return hmac.new(key, encode(value).encode(), "sha256").hexdigest()


def instance_key(control, run):
    return bytes.fromhex(sign(control, ["paper-worker-v1", run]))


@contextmanager
def database(path):
    c = sqlite3.connect(path, timeout=4)
    c.row_factory = sqlite3.Row
    try:
        with c:
            yield c
    finally:
        c.close()


class Denied(ValueError):
    pass


def require(test, reason):
    if not test:
        raise Denied(reason)


def validate(scope):
    require(
        isinstance(scope, dict)
        and set(scope)
        == {
            "gateway",
            "account",
            "symbol",
            "actions",
            "max_qty",
            "min_price",
            "max_price",
            "max_orders",
            "max_exposure",
            "max_notional",
            "seconds",
        },
        "INVALID_DECLARATION",
    )
    for key in ("gateway", "account", "symbol"):
        require(
            isinstance(scope[key], str) and 0 < len(scope[key]) < 100,
            "INVALID_DECLARATION",
        )
    require(scope["actions"] in (["buy"], ["buy", "cancel"]), "INVALID_ACTIONS")
    for key in (
        "max_qty",
        "min_price",
        "max_price",
        "max_orders",
        "max_exposure",
        "max_notional",
        "seconds",
    ):
        require(type(scope[key]) is int and 0 < scope[key] < 2**31, "INVALID_LIMIT")
    require(scope["min_price"] <= scope["max_price"], "PRICE_RANGE")


class PaperDesk:
    """Single writer in the mock Trading Server process. Local files are trusted."""

    def __init__(self, runtime, path, control, inspect_run):
        from .mock import MockGateway

        require(
            not runtime.policy.allow_trading and len(runtime.main.gateways) == 1,
            "MOCK_ONLY",
        )
        self.gate = next(iter(runtime.main.gateways.values()))
        require(type(self.gate) is MockGateway, "MOCK_ONLY")
        require(len(control) == 32, "CONTROL_KEY")
        self.runtime, self.path, self.control, self.inspect_run = (
            runtime,
            Path(path),
            control,
            inspect_run,
        )
        with database(path) as c:
            c.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS grants(
              run TEXT PRIMARY KEY, spec TEXT, until REAL, status TEXT, proof TEXT);
            CREATE TABLE IF NOT EXISTS requests(
              run TEXT, nonce TEXT, body TEXT, result TEXT, PRIMARY KEY(run,nonce));
            CREATE TABLE IF NOT EXISTS orders(
              oid TEXT PRIMARY KEY, run TEXT, nonce TEXT, gateway TEXT, account TEXT, symbol TEXT,
              price INTEGER, qty INTEGER, state TEXT, fill REAL, placed REAL, cancel_nonce TEXT,
              UNIQUE(run,nonce));
            CREATE TABLE IF NOT EXISTS audit(
              seq INTEGER PRIMARY KEY, at REAL, run TEXT, nonce TEXT, result TEXT, body TEXT);
            CREATE TABLE IF NOT EXISTS inbox(
              seq INTEGER PRIMARY KEY, body TEXT, mac TEXT, result TEXT);
            """)
            # Never execute work from a previous process generation.
            for msg in c.execute("SELECT * FROM inbox WHERE result IS NULL").fetchall():
                body = json.loads(msg["body"])
                # Pending revocations survive downtime. No queued trade is replayed.
                if body.get("action") == "revoke":
                    continue
                result = (
                    "UNKNOWN"
                    if c.execute(
                        "SELECT 1 FROM requests WHERE run=? AND nonce=?",
                        (body.get("run"), body.get("nonce")),
                    ).fetchone()
                    else "NOT_DISPATCHED"
                )
                c.execute("UPDATE inbox SET result=? WHERE seq=?", (result, msg["seq"]))
                self.audit(c, body, result)
            for req in c.execute(
                "SELECT * FROM requests WHERE result='UNKNOWN'"
            ).fetchall():
                body = json.loads(req["body"])
                column = "cancel_nonce" if body["action"] == "cancel" else "nonce"
                row = c.execute(
                    f"SELECT oid FROM orders WHERE run=? AND {column}=?",
                    (req["run"], req["nonce"]),
                ).fetchone()
                if row:
                    c.execute(
                        "UPDATE requests SET result=? WHERE run=? AND nonce=?",
                        (row["oid"], req["run"], req["nonce"]),
                    )
                    self.audit(c, body, "RECONCILED")
        self.restored = False

    @staticmethod
    def audit(c, body, result):
        c.execute(
            "INSERT INTO audit(at,run,nonce,result,body) VALUES(?,?,?,?,?)",
            (time.time(), body.get("run"), body.get("nonce"), result, encode(body)),
        )

    def venue(self, scope):
        name = scope["gateway"]
        require(
            name == self.gate.gateway_name and not self.runtime.policy.allow_trading,
            "GATEWAY",
        )
        accounts = self.runtime.snapshots.view(name, "accounts")
        require(
            accounts["state"] == "live"
            and accounts["gateway_status"] == "READY"
            and len(accounts["items"]) == 1
            and accounts["items"][0]["accountid"] == scope["account"],
            "ACCOUNT",
        )
        contract = self.runtime.main.get_contract(scope["symbol"])
        require(contract and contract.gateway_name == name, "SYMBOL")
        return contract

    def active(self, c, run, spec, executing=False):
        grant = c.execute("SELECT * FROM grants WHERE run=?", (run,)).fetchone()
        require(grant is not None and grant["status"] == "ACTIVE", "NOT_ACTIVE")
        require(
            hmac.compare_digest(
                grant["proof"], sign(self.control, ["grant", run, spec, grant["until"]])
            ),
            "GRANT_CHANGED",
        )
        require(time.time() < grant["until"], "EXPIRED")
        require(self.inspect_run(run, executing) == spec["binding"], "INSTANCE_CHANGED")
        return self.venue(spec["scope"])

    def check_order(self, c, b, scope, contract):
        for k in ("gateway", "account", "symbol"):
            require(b.get(k) == scope[k], k.upper())
        require(b["action"] in scope["actions"], "ACTION")
        common = {"run", "nonce", "action", "gateway", "account", "symbol", "deadline"}
        if b["action"] == "cancel":
            from vnpy.trader.constant import Direction, OrderType

            require(set(b) == common | {"oid"} and isinstance(b["oid"], str), "FORMAT")
            order = c.execute(
                "SELECT * FROM orders WHERE oid=?", (b["oid"],)
            ).fetchone()
            require(
                order
                and all(
                    order[k] == b[k] for k in ("run", "gateway", "account", "symbol")
                ),
                "NOT_OWNER",
            )
            native = self.runtime.main.get_order(b["oid"])
            require(
                order["state"] == "OPEN"
                and native
                and native.is_active()
                and native.vt_orderid == b["oid"]
                and native.direction == Direction.LONG
                and native.type == OrderType.LIMIT
                and native.reference == b["run"] + "." + order["nonce"]
                and native.vt_symbol == b["symbol"]
                and native.gateway_name == b["gateway"]
                and native.volume == order["qty"]
                and native.price == order["price"]
                and not native.traded,
                "OWNERSHIP_CONFLICT",
            )
            return order["oid"], None
        require(set(b) == common | {"price", "qty"}, "FORMAT")
        price, qty = b["price"], b["qty"]
        require(type(qty) is int and 0 < qty <= scope["max_qty"], "QUANTITY")
        require(
            type(price) is int and scope["min_price"] <= price <= scope["max_price"],
            "PRICE",
        )
        count, total, exposure = c.execute(
            """SELECT count(*),coalesce(sum(price*qty),0),
            coalesce(sum(CASE WHEN state!='CANCELLED' THEN qty ELSE 0 END),0)
            FROM orders WHERE run=?""",
            (b["run"],),
        ).fetchone()
        require(count < scope["max_orders"], "ORDERS")
        require(exposure + qty <= scope["max_exposure"], "EXPOSURE")
        require(
            (total + price * qty) * contract.size <= scope["max_notional"], "NOTIONAL"
        )
        quote = self.runtime.market_data_state(b["gateway"], b["symbol"], 3)
        tick = quote["tick"]
        require(
            quote["state"] == "live"
            and tick
            and tick.datetime
            and 0 <= time.time() - tick.datetime.timestamp() < 3
            and tick.last_price > 0,
            "STALE",
        )
        return (
            b["gateway"] + ".paper." + uuid4().hex,
            tick.last_price if price >= tick.last_price else None,
        )

    def apply(self, c, b, mac):
        run = b["run"]
        require(isinstance(run, str) and re.fullmatch("[a-f0-9]{32}", run), "RUN")
        admin = b["action"] in ("approve", "revoke")
        key = self.control if admin else instance_key(self.control, run)
        require(
            isinstance(mac, str) and hmac.compare_digest(sign(key, b), mac), "SIGNATURE"
        )
        if b["action"] == "revoke":
            require(
                c.execute(
                    "UPDATE grants SET status='REVOKED' WHERE run=?", (run,)
                ).rowcount,
                "NO_GRANT",
            )
            return "REVOKED"
        if not admin:
            nonce = b["nonce"]
            require(
                isinstance(nonce, str) and re.fullmatch("[a-f0-9]{32}", nonce),
                "REQUEST_ID",
            )
            prior = c.execute(
                "SELECT * FROM requests WHERE run=? AND nonce=?", (run, nonce)
            ).fetchone()
            if prior:
                require(prior["body"] == encode(b), "ID_CONFLICT")
                return prior["result"]
        require(
            type(b["deadline"]) in (float, int)
            and time.time() < b["deadline"] <= time.time() + 60,
            "DEADLINE",
        )
        if b["action"] == "approve":
            spec = b["spec"]
            validate(spec["scope"])
            self.venue(spec["scope"])
            require(
                not c.execute("SELECT 1 FROM grants WHERE run=?", (run,)).fetchone(),
                "REUSED_RUN",
            )
            require(
                isinstance(spec["binding"], dict)
                and spec["binding"].get("declaration") == digest(spec["scope"])
                and self.inspect_run(run, False) == spec["binding"],
                "INSTANCE_CHANGED",
            )
            until = time.time() + spec["scope"]["seconds"]
            c.execute(
                "INSERT INTO grants VALUES(?,?,?,'ACTIVE',?)",
                (
                    run,
                    encode(spec),
                    until,
                    sign(self.control, ["grant", run, spec, until]),
                ),
            )
            return "APPROVED"
        row = c.execute("SELECT spec FROM grants WHERE run=?", (run,)).fetchone()
        require(row, "NO_GRANT")
        spec = json.loads(row[0])
        contract = self.active(c, run, spec, True)
        # A fresh instance must not silently replace an unresolved instruction.
        for pending in c.execute("SELECT body FROM requests WHERE result='UNKNOWN'"):
            old = json.loads(pending["body"])
            require(
                any(
                    old[k] != spec["scope"][k] for k in ("gateway", "account", "symbol")
                ),
                "UNRESOLVED",
            )
        oid, fill = self.check_order(c, b, spec["scope"], contract)
        c.execute(
            "INSERT INTO requests VALUES(?,?,?,'UNKNOWN')", (run, nonce, encode(b))
        )
        self.audit(c, b, "PENDING")
        c.commit()
        # Revalidate after the durability boundary. Never retry an uncertain dispatch.
        self.active(c, run, spec, True)
        require(time.time() < b["deadline"], "DEADLINE")
        self.settle(c, b, oid, fill)
        c.execute(
            "UPDATE requests SET result=? WHERE run=? AND nonce=?", (oid, run, nonce)
        )
        return oid

    def settle(self, c, b, oid, fill):
        if b["action"] == "cancel":
            require(
                c.execute(
                    "UPDATE orders SET state='CANCELLED',cancel_nonce=? WHERE oid=? AND run=? AND state='OPEN'",
                    (b["nonce"], oid, b["run"]),
                ).rowcount
                == 1,
                "OWNERSHIP_CONFLICT",
            )
        else:
            c.execute(
                "INSERT INTO orders VALUES(?,?,?,?,?,?,?,?,?,?,?,NULL)",
                (
                    oid,
                    b["run"],
                    b["nonce"],
                    b["gateway"],
                    b["account"],
                    b["symbol"],
                    b["price"],
                    b["qty"],
                    "FILLED" if fill else "OPEN",
                    fill,
                    time.time(),
                ),
            )
        c.commit()
        self.publish(
            c, c.execute("SELECT * FROM orders WHERE oid=?", (oid,)).fetchone()
        )

    def publish(self, c, order):
        from vnpy.trader.constant import Direction, Exchange, Status
        from vnpy.trader.object import OrderData, PositionData, TradeData

        fields = dict(
            gateway_name=order["gateway"],
            symbol=order["symbol"].split(".")[0],
            exchange=Exchange.LOCAL,
            direction=Direction.LONG,
        )
        oid = order["oid"].split(".", 1)[1]
        values = dict(
            **fields,
            orderid=oid,
            volume=order["qty"],
            datetime=datetime.fromtimestamp(order["placed"], timezone.utc),
        )
        state = {
            "FILLED": Status.ALLTRADED,
            "OPEN": Status.NOTTRADED,
            "CANCELLED": Status.CANCELLED,
        }[order["state"]]
        self.gate.on_order(
            OrderData(
                **values,
                price=order["price"],
                status=state,
                traded=order["qty"] if order["fill"] else 0,
                reference=order["run"] + "." + order["nonce"],
            )
        )
        if order["fill"]:
            self.gate.on_trade(
                TradeData(**values, price=order["fill"], tradeid=oid + ".fill")
            )
            position = c.execute(
                "SELECT sum(qty) FROM orders WHERE state='FILLED'"
            ).fetchone()[0]
            self.gate.on_position(PositionData(**fields, volume=position))

    def pump(self):
        with database(self.path) as c:
            if not self.restored:
                if (
                    self.runtime.status.snapshot()[self.gate.gateway_name]["state"]
                    != "READY"
                ):
                    return
                for order in c.execute("SELECT * FROM orders"):
                    self.publish(c, order)
                self.restored = True
            for grant in c.execute(
                "SELECT * FROM grants WHERE status='ACTIVE'"
            ).fetchall():
                try:
                    self.active(c, grant["run"], json.loads(grant["spec"]))
                except Denied as exc:
                    c.execute(
                        "UPDATE grants SET status=? WHERE run=?",
                        (str(exc), grant["run"]),
                    )
                    self.audit(c, {"run": grant["run"]}, str(exc))
            c.commit()
            for msg in c.execute(
                "SELECT * FROM inbox WHERE result IS NULL ORDER BY seq LIMIT 32"
            ).fetchall():
                b = json.loads(msg["body"])
                try:
                    result = self.apply(c, b, msg["mac"])
                except Denied as exc:
                    result = str(exc)
                except (KeyError, TypeError, ValueError, OverflowError):
                    result = "FORMAT"
                self.audit(c, b, result)
                c.execute("UPDATE inbox SET result=? WHERE seq=?", (result, msg["seq"]))
                c.commit()
