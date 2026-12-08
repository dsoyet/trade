"""Private, read-only account ledger, separate from OMS and trade caches."""

import base64
import calendar
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from decimal import Decimal, DecimalException, localcontext
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from threading import Event, Lock, Thread
from time import time_ns

from .time_semantics import EPOCH, epoch_millis

PATH = "/papi/v1/um/income"
MARKET = "binance_portfolio_um"
ACCOUNT = "PORTFOLIO_USD"
DAY = 86_400_000
PAGE_SIZE = 1000
TYPES = ("FUNDING_FEE", "REALIZED_PNL", "COMMISSION", "TRANSFER")
DIMENSIONS = {"contract": "vt_symbol", "income_type": "income_type", "asset": "asset",
              "account": "source_account", "gateway": "gateway_name"}


class IncomeError(Exception):
    def __init__(self, code, cooldown=0):
        super().__init__(code)
        self.cooldown = cooldown


@dataclass(frozen=True)
class IncomeData:
    gateway_name: str
    source_account: str
    source_market: str
    symbol: str | None
    vt_symbol: str | None
    income_type: str
    amount: Decimal
    asset: str
    time_ms: int
    transaction_id: str
    trade_id: str | None
    extra: dict

    def payload(self):
        row = asdict(self)
        row["amount"] = format(self.amount, "f")
        row["datetime"] = iso(row.pop("time_ms"))
        return json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def iso(ms):
    return (EPOCH + timedelta(milliseconds=ms)).isoformat() if ms is not None else None


def contract_id(symbol):
    if symbol is None:
        return None
    delivery = symbol.rsplit("_", 1)
    suffix = "_BINANCE.GLOBAL" if len(delivery) == 2 and len(delivery[1]) == 6 and delivery[1].isdigit() else "_SWAP_BINANCE.GLOBAL"
    return symbol + suffix


def parse_income(gateway, row):
    def field(name, optional=False, identifier=False):
        value = row.get(name)
        if optional and value in (None, ""):
            return None
        if identifier and type(value) is int:
            value = str(value)
        if not isinstance(value, str) or not value or len(value) > 100:
            raise ValueError(name)
        return value

    try:
        symbol = field("symbol", optional=True)
        stamp = row["time"]
        if type(stamp) is not int or not 0 <= stamp < 253402300800000:
            raise ValueError("time")
        amount = Decimal(field("income"))
        if not amount.is_finite() or not -32 <= amount.as_tuple().exponent <= 32 or len(amount.as_tuple().digits) > 40:
            raise ValueError("income")
        return IncomeData(
            gateway, ACCOUNT, MARKET, symbol, contract_id(symbol),
            field("incomeType"), amount, field("asset"), stamp, field("tranId", identifier=True),
            field("tradeId", optional=True, identifier=True),
            {"info": field("info", optional=True)},
        )
    except (AttributeError, KeyError, TypeError, ValueError, DecimalException):
        raise IncomeError("INCOME_MALFORMED_RESPONSE") from None


def now_ms():
    return time_ns() // 1_000_000


def retention_floor(now):
    date = EPOCH + timedelta(milliseconds=now)
    index = date.year * 12 + date.month - 4
    year, zero_month = divmod(index, 12)
    month = zero_month + 1
    day = min(date.day, calendar.monthrange(year, month)[1])
    return epoch_millis(date.replace(year=year, month=month, day=day)) + DAY


def intervals(ranges):
    merged = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def gaps(start, end, coverage):
    if start >= end:
        return
    for left, right in coverage:
        if left > start:
            yield start, min(left, end)
        start = max(start, right)
        if start >= end:
            return
    if start < end:
        yield start, end


def scan(fetch, start, end, limit=PAGE_SIZE, budget=64):
    """Yield (left, right, rows, complete) for half-open millisecond ranges."""
    stack = [(start, end)]
    while stack:
        left, right = stack.pop()
        if budget <= 0:
            raise IncomeError("INCOME_SYNC_BUDGET")
        budget -= 1
        rows = fetch(left, right - 1, limit)
        if not isinstance(rows, list) or len(rows) > limit or any(
            not isinstance(row, dict) or type(row.get("time")) is not int
            or not left <= row["time"] < right for row in rows
        ):
            raise IncomeError("INCOME_MALFORMED_RESPONSE")
        if len(rows) < limit or right - left == 1:
            yield left, right, rows, len(rows) < limit
        else:
            middle = (left + right) // 2
            stack.extend(((middle, right), (left, middle)))


SCHEMA = """
CREATE TABLE IF NOT EXISTS income_entry (
    ledger TEXT NOT NULL, income_type TEXT NOT NULL, transaction_id TEXT NOT NULL,
    time_ms INTEGER NOT NULL, contract TEXT, asset TEXT NOT NULL, payload TEXT NOT NULL,
    PRIMARY KEY (ledger, income_type, transaction_id)
);
CREATE INDEX IF NOT EXISTS income_time ON income_entry (ledger, time_ms, income_type, transaction_id);
CREATE TABLE IF NOT EXISTS income_coverage (
    ledger TEXT NOT NULL, start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL,
    PRIMARY KEY (ledger, start_ms)
);
CREATE TABLE IF NOT EXISTS income_sync (
    ledger TEXT PRIMARY KEY, last_sync_ms INTEGER, cursor_ms INTEGER,
    revision INTEGER NOT NULL DEFAULT 0
);
"""


def setup(path):
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    os.close(fd)
    if os.name != "nt":
        Path(path).chmod(0o600)
    # This is the OMS database. Leave its user_version under OMS ownership.
    with closing(sqlite3.connect(path, timeout=2)) as db:
        db.executescript(SCHEMA)


def duration_config(cfg):
    defaults = {"initial_days": 7, "interval_seconds": 60, "overlap_seconds": 3600}
    limits = {"initial_days": (1, 89), "interval_seconds": (15, 3600),
              "overlap_seconds": (60, 86400)}
    supplied = cfg.get("income_history", {})
    if not isinstance(supplied, dict) or supplied.keys() - defaults.keys():
        raise ValueError("INVALID_INCOME_CONFIGURATION")
    result = defaults | supplied
    if any(type(value) is not int or not limits[name][0] <= value <= limits[name][1]
           for name, value in result.items()):
        raise ValueError("INVALID_INCOME_CONFIGURATION")
    return result


class IncomeLedger:
    def __init__(self, path, gateway, api_key, fetch, online, log, cfg=None):
        self.path = path
        self.gateway = gateway
        self.identity = f"{gateway}:{MARKET}:{hashlib.sha256(api_key.encode()).hexdigest()}"
        self.fetch = fetch
        self.online = online
        self.log = log
        self.config = duration_config(cfg or {})
        self.stopped = Event()
        self.wake = Event()
        self.lock = Lock()
        self.pending = None
        self.sync_state = "initializing"
        self.error = None
        self.thread = Thread(target=self.run, name=f"income-{gateway}", daemon=True)

    def close(self):
        self.stopped.set()
        self.wake.set()
        if self.thread.ident is not None:
            self.thread.join(timeout=2)

    def coverage(self, db):
        return db.execute("SELECT start_ms,end_ms FROM income_coverage WHERE ledger=? ORDER BY start_ms",
                          (self.identity,)).fetchall()

    def sync_info(self, db):
        return db.execute("SELECT last_sync_ms,cursor_ms,revision FROM income_sync WHERE ledger=?",
                          (self.identity,)).fetchone() or (None, None, 0)

    def save(self, db, start, end, raw, complete):
        batch = [parse_income(self.gateway, row) for row in raw]
        changes = db.total_changes
        with db:
            for row in batch:
                db.execute("""INSERT INTO income_entry VALUES (?,?,?,?,?,?,?)
                    ON CONFLICT(ledger,income_type,transaction_id) DO UPDATE SET
                    time_ms=excluded.time_ms,contract=excluded.contract,asset=excluded.asset,payload=excluded.payload
                    WHERE income_entry.payload != excluded.payload""",
                           (self.identity, row.income_type, row.transaction_id, row.time_ms,
                            row.vt_symbol, row.asset, row.payload()))
            changed = db.total_changes != changes
            if complete:
                coverage = intervals(self.coverage(db) + [(start, end)])
                db.execute("DELETE FROM income_coverage WHERE ledger=?", (self.identity,))
                db.executemany("INSERT INTO income_coverage VALUES (?,?,?)",
                               ((self.identity, a, b) for a, b in coverage))
            db.execute("""INSERT INTO income_sync VALUES (?,?,?,?)
                ON CONFLICT(ledger) DO UPDATE SET revision=revision+excluded.revision,
                last_sync_ms=COALESCE(excluded.last_sync_ms,last_sync_ms),
                cursor_ms=MAX(COALESCE(cursor_ms,0),COALESCE(excluded.cursor_ms,0))""",
                       (self.identity, now_ms() if complete else None, end if complete else None, int(changed)))

    def sync(self, db, start, end):
        complete = True
        for left, right, rows, confirmed in scan(self._paced_fetch, start, end):
            if self.stopped.is_set():
                return False
            self.save(db, left, right, rows, confirmed)
            complete &= confirmed
        return complete

    def _paced_fetch(self, start, end, limit):
        if self.stopped.wait(1) or not self.online():
            raise IncomeError("INCOME_OFFLINE")
        return self.fetch(start, end, limit)

    def schedule(self, start, end):
        with self.lock:
            if self.pending is not None:
                start, end = min(start, self.pending[0]), max(end, self.pending[1])
            self.pending = (start, end)
            self.wake.set()

    def run(self):
        try:
            setup(self.path)
            with closing(sqlite3.connect(self.path, timeout=2)) as db:
                while not self.stopped.is_set():
                    self.wake.clear()
                    delay = self.config["interval_seconds"]
                    if self.online():
                        with self.lock:
                            requested, self.pending = self.pending, None
                        try:
                            now = now_ms()
                            cutoff = retention_floor(now)
                            _, cursor, _ = self.sync_info(db)
                            start = max(cutoff, now - self.config["initial_days"] * DAY
                                        if not cursor else min(now, cursor) - self.config["overlap_seconds"] * 1000)
                            self.sync_state = "syncing"
                            complete = True
                            for left in range(start, now, 7 * DAY):
                                complete &= self.sync(db, left, min(now, left + 7 * DAY))
                            if requested:
                                for a, b in gaps(max(requested[0], cutoff), min(requested[1], now), self.coverage(db)):
                                    for left in range(a, b, 7 * DAY):
                                        complete &= self.sync(db, left, min(b, left + 7 * DAY))
                            self.sync_state = "ready" if complete else "incomplete"
                            self.error = None if complete else "INCOME_SATURATED_MILLISECOND"
                        except (IncomeError, sqlite3.Error) as exc:
                            self.sync_state = "failed"
                            self.error = str(exc) if isinstance(exc, IncomeError) else "INCOME_STORAGE_ERROR"
                            self.log.warning("Income sync gateway={} status={}", self.gateway, self.error)
                            delay = max(delay, getattr(exc, "cooldown", 0))
                            if delay > self.config["interval_seconds"]:
                                self.stopped.wait(delay)
                                continue
                    else:
                        self.sync_state = "offline"
                        delay = min(delay, 5)
                    self.wake.wait(delay)
        except (OSError, sqlite3.Error):
            self.sync_state = "failed"
            self.error = "INCOME_STORAGE_ERROR"
            self.log.warning("Income storage unavailable gateway={}", self.gateway)

    def query(self, filters, groups=None):
        query, offset, expected, fingerprint = query_parameters(filters, groups)
        fingerprint = hashlib.sha256((self.identity + fingerprint).encode()).hexdigest()
        start, end = query["start"], query["end"]
        if query["account"] not in (None, ACCOUNT, f"{self.gateway}.{ACCOUNT}"):
            raise ValueError("INCOME_ACCOUNT_UNAVAILABLE")
        path = Path(self.path)
        if not path.exists():
            return self.result([], None, [], start, end, False, groups)
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            db.execute("BEGIN")
            try:
                coverage = self.coverage(db)
                last, _, revision = self.sync_info(db)
            except sqlite3.Error:
                return self.result([], None, [], start, end, False, groups)
            if expected is not None and (expected != [revision, fingerprint]):
                raise ValueError("INVALID_OR_STALE_CURSOR")
            where = ["ledger=?", "time_ms>=?", "time_ms<?"]
            args = [self.identity, start, end]
            for field, key in (("contract", "contract"), ("income_type", "income_type"), ("asset", "asset")):
                if query[key] is not None:
                    where.append(f"{field}=?")
                    args.append(query[key])
            sql = f"SELECT payload FROM income_entry WHERE {' AND '.join(where)} ORDER BY time_ms,income_type,transaction_id"
            if groups is None:
                sql += " LIMIT ? OFFSET ?"
                args.extend((query["limit"] + 1, offset))
            records = (json.loads(row[0]) for row in db.execute(sql, args))
            missing = list(gaps(start, end, coverage))
            result = self.result(records, last, coverage, start, end, not missing, groups)
            if groups is None:
                items = result["items"]
                result["next_cursor"] = (
                    encode_cursor([start, end, offset + query["limit"], revision, fingerprint])
                    if len(items) > query["limit"] else None
                )
                result["items"] = items[:query["limit"]]
        now = now_ms()
        for left, right in missing:
            a, b = max(left, retention_floor(now)), min(right, now)
            if a < b and a < now - 2 * self.config["interval_seconds"] * 1000:
                self.schedule(a, b)
        return result

    def result(self, records, last, coverage, start, end, complete, groups):
        overlaps = [(a, b) for a, b in coverage if a < end and b > start]
        data = list(records) if groups is None else summarize(records, groups)
        available = bool(overlaps or data)
        result = {
            "ok": True, "gateway": self.gateway,
            "data_state": "live" if available and self.online() and self.sync_state not in {"offline", "failed"}
            else "cached" if available else "unavailable",
            "sync_state": self.sync_state, "sync_error": self.error,
            "complete_in_scope": complete, "last_sync_at": iso(last),
            "coverage_start": iso(coverage[0][0]) if coverage else None,
            "coverage_end": iso(coverage[-1][1]) if coverage else None,
            "coverage_intervals": [{"start": iso(a), "end_exclusive": iso(b)} for a, b in overlaps],
            "missing_intervals": [{"start": iso(a), "end_exclusive": iso(b)} for a, b in gaps(start, end, overlaps)],
            "start": iso(start), "end_exclusive": iso(end),
        }
        if groups is None:
            return result | {"items": data, "next_cursor": None}
        return result | {"groups": data}


def summarize(records, groups):
    dimensions = list(dict.fromkeys([*groups, "asset"]))
    totals = {}
    with localcontext() as context:
        context.prec = 110
        for row in records:
            key = tuple(row[DIMENSIONS[k]] for k in dimensions)
            total = totals.setdefault(key, [Decimal(0), Decimal(0), Decimal(0), 0])
            amount = Decimal(row["amount"])
            total[0 if amount >= 0 else 1] += amount
            if row["income_type"] in {"FUNDING_FEE", "REALIZED_PNL", "COMMISSION"}:
                total[2] += amount
            total[3] += 1
        return [dict(zip(dimensions, key)) | {
            "income_total": format(pos + neg, "f"), "positive_total": format(pos, "f"),
            "negative_total": format(neg, "f"), "net_realized_trading_income": format(net, "f"),
            "record_count": count,
        } for key, (pos, neg, net, count) in sorted(totals.items(), key=lambda pair: str(pair[0]))]


def encode_cursor(data):
    return base64.urlsafe_b64encode(json.dumps(data, separators=(",", ":")).encode()).decode()


def query_parameters(filters, groups):
    def parse(value):
        date = datetime.fromisoformat(value)
        if date.utcoffset() is None:
            raise ValueError
        return epoch_millis(date, round_up=True)

    try:
        if not isinstance(filters, dict) or filters.keys() - {
            "account", "contract", "income_type", "asset", "start", "end", "limit", "cursor",
        }:
            raise ValueError
        result = {key: filters.get(key) for key in ("account", "contract", "income_type", "asset")}
        if any(value is not None and (not isinstance(value, str) or not 0 < len(value) <= 100)
               for value in result.values()):
            raise ValueError
        token = filters.get("cursor")
        expected = None
        offset = 0
        now = now_ms()
        if token:
            if not isinstance(token, str) or len(token) > 256:
                raise ValueError
            start, end, offset, revision, digest = json.loads(base64.b64decode(token, altchars=b"-_", validate=True))
            if not all(type(value) is int for value in (start, end, offset, revision)) or not 0 <= offset <= 10**9:
                raise ValueError
            expected = [revision, digest]
            if ((filters.get("start") is not None and parse(filters["start"]) != start)
                    or (filters.get("end") is not None and parse(filters["end"]) != end)):
                raise ValueError
        else:
            end = parse(filters["end"]) if filters.get("end") is not None else now
            start = parse(filters["start"]) if filters.get("start") is not None else end - DAY
        limit = filters.get("limit", 100)
        if type(limit) is not int or not 1 <= limit <= 200 or not 0 <= start < end <= now + 1000 or end-start > 366*DAY:
            raise ValueError
        if result["contract"] is not None and not result["contract"].endswith("_BINANCE.GLOBAL"):
            raise ValueError
        if groups is not None and (not isinstance(groups, list) or len(groups) > 5
                                   or any(group not in DIMENSIONS for group in groups) or token):
            raise ValueError
        fingerprint = hashlib.sha256(json.dumps([result, start, end], sort_keys=True).encode()).hexdigest()
        return result | {"start": start, "end": end, "limit": limit}, offset, expected, fingerprint
    except (ValueError, TypeError, OverflowError):
        raise ValueError("INVALID_OR_STALE_CURSOR" if isinstance(filters, dict) and filters.get("cursor")
                         else "INVALID_INCOME_QUERY") from None
