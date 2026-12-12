"""Validate runner registration and decisions from the regional Manager."""

import ast
from contextlib import closing
import hashlib
import json
from time import time
from .strategy_grants import approve, revoke, validate
from .strategy_protocol import digest, require
from .order_rpc import canonical, utc_now


def gateways(cfg):
    return cfg.get("gateways", [cfg.get("gateway")])


def capabilities(kind):
    if kind == "qmt":
        sides = ["LONG:OPEN", "SHORT:CLOSE"]
    else:
        offsets = {
            "binance_spot": ["NONE"],
            "ib": ["NONE"],
            "binance_portfolio": ["OPEN", "CLOSE"],
            "ctp": ["OPEN", "CLOSE", "CLOSETODAY", "CLOSEYESTERDAY"],
        }[kind]
        sides = [f"{side}:{offset}" for side in ("LONG", "SHORT") for offset in offsets]
    return dict(
        types=["LIMIT", "MARKET"] if kind == "binance_portfolio" else ["LIMIT"],
        sides=sides,
    )


def is_manager(cfg, peer):
    if peer.startswith("unix:"):
        import pwd

        return pwd.getpwuid(int(peer.split(":")[1])).pw_name == cfg.get("manager_user")
    return peer == "vpc:" + cfg["source"]


def submitted(engine, db, peer, args):
    review = args["review"]
    source = args["source"]
    meta = args["metadata"]
    require(type(args["resume"]) is bool and len(source.encode()) <= 131072, "DOCUMENT")
    version = hashlib.sha256(
        json.dumps([meta, source], sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()
    require(version == review["version"], "SOURCE_CHANGED")
    tree = ast.parse(source)
    actual = [
        ast.literal_eval(n.value)
        for n in tree.body
        if isinstance(n, ast.Assign)
        and len(n.targets) == 1
        and getattr(n.targets[0], "id", None) == "STRATEGY"
    ]
    require(actual == [meta], "DECLARATION_CHANGED")
    scope = dict(
        gateway=meta["gateway"],
        account=meta["account"],
        symbols=meta.get("symbols", [meta.get("symbol")]),
        rules=meta.get("rules", {}),
        permissions=meta["permissions"],
    )
    require(scope == review["scope"], "SCOPE_CHANGED")
    if peer.startswith("unix:"):
        import pwd

        require(
            pwd.getpwuid(int(peer.split(":")[1])).pw_name == "ss-" + review["instance"],
            "SERVICE_IDENTITY",
        )
    else:
        require(peer == "vpc:" + engine.cfg["source"], "SERVICE_IDENTITY")
    doc = dict(source=source, name=meta["name"], resume=args["resume"])
    db.execute(
        "INSERT INTO strategy_reviews VALUES(?,?,?,?)",
        (review["run"], canonical(doc), time(), "pending"),
    )


def snapshot(db, run):
    row = db.execute(
        """SELECT p.*,r.document,r.seen,r.decision,g.revoked,g.expires
        FROM strategy_pending p JOIN strategy_reviews r USING(run)
        LEFT JOIN strategy_grants g USING(run) WHERE p.run=?""",
        (run,),
    ).fetchone()
    require(row is not None, "NO_REVIEW")
    result = dict(row)
    result["review"] = json.loads(result["review"])
    result["document"] = json.loads(result["document"])
    return result


def fingerprint(row):
    return digest([row[k] for k in ("review", "peer", "account_hash", "document")])


def decide(engine, peer, request):
    from .strategy_orders import account_hash
    from .trading_accounts import trading_account

    require(
        engine.cfg.get("web_review") is True and is_manager(engine.cfg, peer),
        "MANAGER_ONLY",
    )
    require(
        set(request)
        == {
            "run",
            "instance",
            "version",
            "expected",
            "action",
            "expires",
            "audience",
            "resume",
            "session",
        },
        "DECISION_FIELDS",
    )
    run, expected, action, expires = [
        request[k] for k in ("run", "expected", "action", "expires")
    ]
    subject = request["session"]
    require(isinstance(subject, str) and len(subject) == 64, "SESSION")
    require(type(expires) is int and 0 <= expires < 2**63, "EXPIRY")
    with closing(engine.connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = snapshot(db, run)
        review = row["review"]
        validate(review)
        require(
            review["audience"] == engine.cfg["audience"]
            and review["audience"] == request["audience"]
            and review["version"] == request["version"]
            and review["instance"] == request["instance"]
            and row["document"]["resume"] is request["resume"]
            and fingerprint(row) == expected,
            "STALE_REVIEW",
        )
        scope = review["scope"]
        name = scope["gateway"]
        if action == "revoke":
            require(row["revoked"] == 0, "NO_GRANT")
            revoke(db, run)
        else:
            require(row["decision"] == "pending" and row["expires"] is None, "USED")
            if action == "approve":
                require(name in gateways(engine.cfg), "GATEWAY")
                if row["document"]["resume"] and "submit" in scope["permissions"]:
                    require(
                        {"position.read", "order.read", "trade.read"}
                        <= set(scope["permissions"]),
                        "RECOVERY_READ_REQUIRED",
                    )
                require(0 <= time() - row["seen"] < 10, "RUN_OFFLINE")
                require(
                    engine.cfg.get("web_review") is True
                    and engine.cfg.get("enabled") is True,
                    "DISABLED",
                )
                gate = engine.runtime.main.gateways[name]
                kind = engine.runtime.entry(name)["kind"]
                status = engine.runtime.status.snapshot()[name]
                require(
                    status["authenticated"]
                    and status["state"] == "READY"
                    and status["account_initialized"]
                    and trading_account(gate, kind) == scope["account"]
                    and account_hash(gate, kind) == row["account_hash"],
                    "ACCOUNT_NOT_READY",
                )
                contracts = engine.runtime.rpc.read_on_event_thread(
                    lambda: {
                        c.vt_symbol
                        for c in engine.runtime.main.get_all_contracts()
                        if c.gateway_name == name
                    }
                )
                require(set(scope["symbols"]) <= contracts, "CONTRACT")
                policy = capabilities(kind)
                for rule in scope["rules"].values():
                    require(
                        set(rule["types"]) <= set(policy["types"])
                        and set(rule["sides"]) <= set(policy["sides"]),
                        "UNSUPPORTED_RULE",
                    )
                values = [review, row["peer"], row["account_hash"], expires]
                approve(db, *values, digest(values))
            else:
                require(action == "deny", "ACTION")
            db.execute(
                "UPDATE strategy_reviews SET decision=? WHERE run=?", (action, run)
            )
        db.execute(
            "INSERT INTO audit VALUES(?,?,?,?,?,?,?)",
            (
                utc_now(),
                "review:" + digest(subject),
                run,
                action,
                name,
                scope["account"],
                digest([subject, expected, action, expires]),
            ),
        )
