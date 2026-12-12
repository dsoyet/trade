from copy import deepcopy
from datetime import datetime, timezone
from threading import RLock


class Status:
    """Evidence, not optimistic socket-based availability. No credentials stored."""

    def __init__(self, gateways):
        self.lock = RLock()
        self.rows = {
            g["name"]: dict(
                kind=g["kind"],
                enabled=g.get("enabled", False),
                state="NOT_CONNECTED" if g.get("enabled") else "DISABLED",
                network=False,
                authenticated=False,
                account_initialized=False,
                positions_initialized=False,
                contracts_seen=False,
                market_data_connected=False,
                user_stream_connected=False,
                **({"user_stream_applicable": False, "trading_events_connected": False}
                   if g["kind"] == "ib" else {}),
                orders_initialized=False,
                historical_orders_initialized=False,
                trades_initialized=False,
                last_tick=None,
                error_code=None,
                generation=0,
            )
            for g in gateways
        }
        self.epochs = dict.fromkeys(self.rows, 0)

    def update(self, name, **values):
        with self.lock:
            row = self.rows[name]
            previous_state = row["state"]
            row.update(values)
            if row["kind"] == "ib":
                row["trading_events_connected"] = all(row[key] for key in (
                    "network", "authenticated", "orders_initialized", "trades_initialized",
                ))
            if "state" not in values:
                keep_failure = (
                    previous_state
                    in (
                        "DISABLED",
                        "STOPPED",
                        "WAITING_MANUAL",
                        "AUTHENTICATION_FAILED",
                        "DISCONNECTED",
                    )
                    and not values.get("network")
                    and not values.get("authenticated")
                )
                streams = (
                    not row["kind"].startswith("binance")
                    or row["user_stream_connected"]
                    and row["market_data_connected"]
                )
                if row.get("error_code") == "CONTRACT_ID_COLLISION":
                    row["state"] = "WAITING_MANUAL"
                elif keep_failure:
                    row["state"] = previous_state
                elif (
                    row["network"]
                    and row["authenticated"]
                    and row["account_initialized"]
                    and row["positions_initialized"]
                    and (
                        row["kind"] != "binance_portfolio" or row["orders_initialized"]
                    )
                    and (row["kind"] != "ib" or row["trading_events_connected"])
                    and streams
                ):
                    row["state"] = "READY"
                elif row["authenticated"]:
                    row["state"] = "AUTHENTICATED_INITIALIZING"
                elif row["network"]:
                    row["state"] = "NETWORK_CONNECTED"
            row["updated_at"] = datetime.now(timezone.utc).isoformat()
            if row["state"] in {"DISCONNECTED", "WAITING_MANUAL", "AUTHENTICATION_FAILED", "STOPPED"} and (
                previous_state != row["state"] or values.get("authenticated") is False
            ) or values.get("state") == "CONNECTING":
                self.epochs[name] += 1

    def snapshot_evidence(self, name):
        with self.lock:
            return self.epochs[name], self.rows[name].copy()

    def connecting(self, name):
        with self.lock:
            generation = self.rows[name]["generation"] + 1
        self.update(
            name,
            state="CONNECTING",
            network=False,
            authenticated=False,
            account_initialized=False,
            positions_initialized=False,
            orders_initialized=False,
            historical_orders_initialized=False,
            trades_initialized=False,
            contracts_seen=False,
            market_data_connected=False,
            user_stream_connected=False,
            last_tick=None,
            error_code=None,
            generation=generation,
        )

    def disconnected(self, name, **extra):
        self.update(
            name,
            state="DISCONNECTED",
            network=False,
            authenticated=False,
            account_initialized=False,
            positions_initialized=False,
            orders_initialized=False,
            historical_orders_initialized=False,
            trades_initialized=False,
            **extra,
        )

    def snapshot(self):
        with self.lock:
            return deepcopy(self.rows)
