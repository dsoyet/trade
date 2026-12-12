"""Trading Server administrator only. Nothing in this module is exported on RPC."""

import argparse
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from time import time

from .order_rpc import canonical, decimal, utc_now
from .strategy_protocol import digest, require

READ = {
    "accounts": "account.read",
    "positions": "position.read",
    "orders": "order.read",
    "trades": "trade.read",
}


def validate(review):
    require(
        set(review)
        == {
            "instance",
            "run",
            "version",
            "dependencies",
            "scope",
            "audience",
            "public_key",
        },
        "BINDING_FIELDS",
    )
    require(
        re.fullmatch("[a-z][a-z0-9_]{0,19}", review["instance"])
        and re.fullmatch("[0-9a-f]{32}", review["run"]),
        "INSTANCE",
    )
    for k in ("version", "dependencies", "public_key"):
        require(re.fullmatch("[0-9a-f]{64}", review[k]), "DIGEST")
    scope = review["scope"]
    require(
        set(scope) == {"gateway", "account", "symbols", "permissions", "rules"},
        "SCOPE_FIELDS",
    )
    for k in ("account", "gateway"):
        require(re.fullmatch("[A-Za-z0-9_.:-]{1,128}", scope[k]), "ACCOUNT_OR_GATEWAY")
    symbols = scope["symbols"]
    require(
        isinstance(symbols, list)
        and symbols
        and len(set(symbols)) == len(symbols)
        and all(re.fullmatch(r"[A-Za-z0-9_-]+\.[A-Z0-9]+", s) for s in symbols),
        "SYMBOLS",
    )
    rights = scope["permissions"]
    require(
        isinstance(rights, list)
        and "market.read" in rights
        and len(rights) == len(set(rights))
        and set(rights) <= set(READ.values()) | {"market.read", "submit", "cancel"},
        "RIGHTS",
    )
    rules = scope["rules"]
    require(
        isinstance(rules, dict)
        and set(rules) <= set(symbols)
        and bool(rules) == ("submit" in rights)
        and ("cancel" not in rights or "submit" in rights),
        "TRADE_SCOPE",
    )
    for rule in rules.values():
        require(
            set(rule)
            == {"types", "sides", "max_volume", "max_total_volume", "limit_range"},
            "RISK_FIELDS",
        )
        require(
            isinstance(rule["types"], list)
            and rule["types"]
            and set(rule["types"]) <= {"LIMIT", "MARKET"},
            "ORDER_TYPES",
        )
        require(
            isinstance(rule["sides"], list)
            and rule["sides"]
            and all(
                re.fullmatch(
                    "(LONG|SHORT):(OPEN|CLOSE|NONE|CLOSETODAY|CLOSEYESTERDAY)", side
                )
                for side in rule["sides"]
            ),
            "SIDES",
        )
        require(
            decimal(rule["max_volume"]) <= decimal(rule["max_total_volume"]),
            "VOLUME_LIMIT",
        )
        bounds = rule["limit_range"]
        if "LIMIT" in rule["types"]:
            require(
                isinstance(bounds, list)
                and len(bounds) == 2
                and decimal(bounds[0]) <= decimal(bounds[1]),
                "PRICE_RANGE",
            )
        else:
            require(bounds is None, "MARKET_HAS_NO_PRICE_GUARANTEE")


def init(db):
    db.execute("""CREATE TABLE IF NOT EXISTS strategy_pending(
        run TEXT PRIMARY KEY, review TEXT NOT NULL, peer TEXT NOT NULL, account_hash TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS strategy_reviews(
        run TEXT PRIMARY KEY, document TEXT NOT NULL, seen REAL NOT NULL, decision TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS strategy_grants(
        run TEXT PRIMARY KEY,review TEXT NOT NULL,peer TEXT NOT NULL,account_hash TEXT NOT NULL,
        expires INTEGER NOT NULL, revoked INTEGER NOT NULL DEFAULT 0)""")


def approve(db, review, peer, account_hash, expires, confirmation):
    validate(review)
    require(
        re.fullmatch(r"unix:[0-9]+:[0-9]+|tls:[0-9a-f]{64}", peer), "SERVICE_IDENTITY"
    )
    require(re.fullmatch("[0-9a-f]{64}", account_hash), "ACCOUNT_BINDING")
    require(type(expires) is int and expires > time(), "EXPIRED")
    require(
        confirmation == digest([review, peer, account_hash, expires]), "REVIEW_MISMATCH"
    )
    run = review["run"]
    db.execute(
        "INSERT INTO strategy_grants VALUES(?,?,?,?,?,0)",
        (run, canonical(review), peer, account_hash, expires),
    )
    scope = review["scope"]
    db.execute(
        "INSERT INTO audit VALUES(?,?,?,?,?,?,?)",
        (
            utc_now(),
            "strategy-admin",
            run,
            "grant",
            scope["gateway"],
            scope["account"],
            confirmation,
        ),
    )


def revoke(db, run):
    require(
        db.execute("UPDATE strategy_grants SET revoked=1 WHERE run=?", (run,)).rowcount,
        "NO_GRANT",
    )
    db.execute(
        "INSERT INTO audit VALUES(?,?,?,?,?,?,?)",
        (utc_now(), "strategy-admin", run, "revoke", None, None, "REVOKED"),
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("database", type=Path)
    parser.add_argument("action", choices=("review", "approve", "revoke"))
    parser.add_argument("target", help="invocation ID")
    parser.add_argument("--expires", type=int)
    parser.add_argument("--confirm")
    args = parser.parse_args()
    with (
        closing(
            sqlite3.connect(args.database.resolve().as_uri() + "?mode=rw", uri=True)
        ) as db,
        db,
    ):
        if args.action == "revoke":
            revoke(db, args.target)
            return
        row = db.execute(
            "SELECT review,peer,account_hash FROM strategy_pending WHERE run=?",
            (args.target,),
        ).fetchone()
        require(
            row and args.expires and args.expires > time(),
            "PENDING_AND_EXPIRY_REQUIRED",
        )
        review = json.loads(row[0])
        values = [review, row[1], row[2], args.expires]
        if args.action == "review":
            validate(review)
            print(json.dumps(values, indent=2), digest(values))
        else:
            approve(db, *values, args.confirm)


if __name__ == "__main__":
    main()
