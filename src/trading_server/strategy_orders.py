"""Route trusted ScriptTrader orders through the existing native adapters and intent journal."""

import json
import re
from pathlib import Path
from time import monotonic, sleep
from .order_rpc import OrderRpc, FINAL, decimal
from .trading_accounts import trading_account, TRADEABLE_KINDS


def capabilities(runtime, name):
    kind = runtime.entry(name)["kind"]
    if kind not in TRADEABLE_KINDS:
        return {}
    gate = runtime.main.gateways.get(name)
    portfolio = kind == "binance_portfolio"
    return dict(
        execution_enabled=runtime.policy.allow_trading,
        types=["LIMIT", "MARKET", "FAK", "FOK"] if portfolio else ["LIMIT"],
        time_in_force={
            "binance_spot": ["GTC"],
            "ib": ["DAY", "GTC"],
            "binance_portfolio": ["GTC", "GTX", "IOC", "FOK"],
        }.get(kind, ["DAY"]),
        post_only=portfolio,
        reduce_only=(None if getattr(gate, "hedged", None) is None else not gate.hedged)
        if portfolio
        else False,
    )


class StrategyOrders(OrderRpc):
    def account(self, name):
        gate = self.runtime.main.gateways[name]
        kind = self.runtime.entry(name)["kind"]
        row = self.runtime.status.snapshot()[name]
        if (
            kind not in TRADEABLE_KINDS
            or not self.runtime.policy.allow_trading
            or Path(self.cfg["stop_file"]).exists()
            or row["state"] != "READY"
            or not row["authenticated"]
            or not row["account_initialized"]
            or not row.get("trading_ready", True)
        ):
            raise ValueError("GATEWAY_NOT_READY")
        account = trading_account(gate, kind)
        if not account:
            raise ValueError("ACCOUNT_NOT_READY")
        return account

    def route(self, method, request_id, gateway, payload):
        action = {"send_order": "submit", "cancel_order": "cancel"}[method]
        if not re.fullmatch("[a-f0-9]{32}", request_id):
            raise ValueError("INVALID_REQUEST_ID")
        account = self.account(gateway)
        kind = self.runtime.entry(gateway)["kind"]
        order = dict(
            payload, gateway=gateway, account=account, client_order_id=request_id
        )
        if action == "cancel":
            order = self.normalize(order, True)
            if not order["vt_orderid"].startswith(gateway + "."):
                raise ValueError("WRONG_GATEWAY")
        else:
            self.validate_order(kind, order)

        def check():
            if self.account(gateway) != account:
                raise ValueError("ACCOUNT_CHANGED")

        result = self.execute_once(
            "scripttrader", action, payload, order, {}, request_id, check
        )
        # IB and QMT report the true broker ID asynchronously. Read only, never resend.
        if (
            action == "submit"
            and not result.get("vt_orderid")
            and result["state"] == "PENDING"
        ):
            deadline = monotonic() + 3
            while (
                monotonic() < deadline
                and result["state"] == "PENDING"
                and not result.get("vt_orderid")
            ):
                sleep(0.1)
                result = self.get_trading_operation(request_id, "scripttrader")
        return result

    def validate_order(self, kind, order):
        if (
            type(order["post_only"]) is not bool
            or type(order["reduce_only"]) is not bool
        ):
            raise ValueError("BOOLEAN_REQUIRED")
        decimal(order["volume"])
        if order["order_type"] != "MARKET":
            decimal(order["price"])
        if kind in ("binance_spot", "ib"):
            self.normalize(order)
        elif kind == "binance_portfolio":
            tif = {
                "LIMIT": "GTX" if order["post_only"] else "GTC",
                "MARKET": None,
                "FAK": "IOC",
                "FOK": "FOK",
            }
            if (
                order["direction"] not in ("LONG", "SHORT")
                or order["offset"] not in ("OPEN", "CLOSE", "NONE")
                or order["time_in_force"] != tif[order["order_type"]]
                or order["post_only"]
                and order["order_type"] != "LIMIT"
                or (order["reduce_only"] and order["offset"] != "CLOSE")
                or order["order_type"] == "MARKET"
                and order["price"] is not None
            ):
                raise ValueError("INVALID_PORTFOLIO_PARAMETERS")

    def prepare(self, order, permission):
        if self.runtime.entry(order["gateway"])["kind"] != "binance_portfolio":
            return super().prepare(order, permission)
        from vnpy.trader.constant import Direction, Exchange, Offset, OrderType
        from vnpy.trader.object import OrderRequest

        gate = self.runtime.main.gateways[order["gateway"]]
        symbol, exchange = order["vt_symbol"].rsplit(".", 1)
        if order["reduce_only"] and gate.hedged is not False:
            raise ValueError("REDUCE_ONLY_REQUIRES_ONE_WAY_MODE")
        req = OrderRequest(
            symbol,
            Exchange(exchange),
            Direction[order["direction"]],
            OrderType[order["order_type"]],
            decimal(order["volume"]),
            decimal(order["price"]) if order["price"] is not None else 0,
            Offset[order["offset"]],
        )
        req.extra = {"post_only": order["post_only"]}
        return gate, gate.prepare_order(req), {"native": True}

    def plan(self, db, action, order, permission, digest, gate):
        kind = self.runtime.entry(order["gateway"])["kind"]
        if kind not in ("qmt", "ctp"):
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
        gateway = gate.gateway_name
        kind = self.runtime.entry(gateway)["kind"]
        if kind not in ("qmt", "ctp"):
            return super().dispatch(action, gate, plan, evidence)
        if action == "cancel":
            self.runtime.main.cancel_order(plan, gateway)
        else:
            oid = self.runtime.main.send_order(plan, gateway)
            if kind == "ctp":
                if not oid or not oid.startswith(gateway + "."):
                    raise RuntimeError("NO_NATIVE_ID")
                evidence.update(vt_orderid=oid, order_key=oid.split(".", 1)[1])

    def result(self, db, row, gate):
        if self.runtime.entry(row["gateway"])["kind"] != "ctp":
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
            if native and native.gateway_name == row["gateway"]:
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
