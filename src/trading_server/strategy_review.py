"""Only the independent reviewer inside Trading Server calls decide()."""

import ast
from contextlib import closing
import hashlib
import json
from time import time
from .strategy_grants import approve, revoke, validate
from .strategy_protocol import digest, require
from .order_rpc import canonical, utc_now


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
        require(peer == engine.cfg.get("runner_peer"), "SERVICE_IDENTITY")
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
    return digest({k: v for k, v in row.items() if k != "seen"})


def decide(engine, subject, run, expected, action, expires):
    from .strategy_orders import account_hash
    from .trading_accounts import trading_account

    require(subject and subject == engine.cfg.get("review_subject"), "SUBJECT")
    with closing(engine.connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = snapshot(db, run)
        review = row["review"]
        validate(review)
        require(
            review["audience"] == engine.cfg["audience"]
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
                sides = {
                    "qmt": {"LONG:OPEN", "SHORT:CLOSE"},
                    "binance_spot": {"LONG:NONE", "SHORT:NONE"},
                }
                for rule in scope["rules"].values():
                    require(
                        set(rule["types"]) == {"LIMIT"}
                        and set(rule["sides"]) <= sides.get(kind, set()),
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
