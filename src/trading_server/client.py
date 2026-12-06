"""A validation client, not a new trading terminal. Native RpcClient/RpcGateway."""

import argparse
import json
import threading
import uuid

from vnpy.event import Event
from vnpy.rpc import RpcClient
from vnpy_rpcservice.rpc_gateway import RpcGateway

RESET_EVENT = "eRemoteGatewayReset"


class RoutedRpcGateway(RpcGateway):
    """One adapter per source gateway, retaining all original gateway-qualified IDs."""

    def __init__(self, event_engine, gateway_name):
        super().__init__(event_engine, gateway_name)
        self.syncing = True
        self.pending = []
        self.mutex = threading.RLock()
        self.sequence = 0
        self.instance = None
        self.probe_nonce = None
        self.probe = threading.Event()
        self.remote_status = {"state": "NOT_CONNECTED"}
        self.subscriptions = {}

    def connect(self, setting):
        self.connection_setting = dict(setting)
        self.client.callback = self.client_callback
        self.client.on_disconnected = lambda: self.remote_status.update(
            state="DISCONNECTED"
        )
        self.client.subscribe_topic("")
        self.client.start(setting["主动请求地址"], setting["推送订阅地址"])
        self.query_all()

    def query_all(self):
        with self.mutex:
            self.syncing = True
        # Also verify the subscription after a server restart: REQ can reconnect
        # before SUB, otherwise a one-shot resubscription tick could be lost.
        self.probe.clear()
        self.probe_nonce = uuid.uuid4().hex
        for _ in range(4):
            self.client.pub_probe(self.probe_nonce, timeout=3000)
            if self.probe.wait(0.5):
                break
        else:
            self.remote_status = {"state": "RESYNC_REQUIRED"}
            raise RuntimeError("RPC_PUB_SUBSCRIPTION_NOT_READY")
        snapshot = self.client.get_gateway_snapshot(self.gateway_name, timeout=7000)
        with self.mutex:
            self.instance = snapshot["instance_id"]
            self.sequence = snapshot["sequence"]
            self.remote_status = snapshot["status"]
            self.event_engine.put(Event(RESET_EVENT, self.gateway_name))
            self.symbol_gateway_map.clear()
            for table, method in [
                ("contracts", "on_contract"),
                ("accounts", "on_account"),
                ("positions", "on_position"),
                ("orders", "on_order"),
                ("trades", "on_trade"),
                ("ticks", "on_tick"),
            ]:
                for data in snapshot[table]:
                    if table == "contracts":
                        self.symbol_gateway_map[data.vt_symbol] = self.gateway_name
                    getattr(self, method)(data)
            pending, self.pending = self.pending, []
            self.syncing = False
            for event in pending:
                self._deliver(event)
        for req in self.subscriptions.values():
            self.client.subscribe(req, self.gateway_name)

    def client_callback(self, topic, event):
        if event is None:
            return
        if event.type == "eCentralProbe" and event.data == self.probe_nonce:
            self.probe.set()
        if getattr(event.data, "gateway_name", None) != self.gateway_name:
            return
        with self.mutex:
            if self.syncing:
                self.pending.append(event)
                return
            if self.instance != getattr(event, "central_instance", None):
                self.remote_status = {"state": "RESYNC_REQUIRED"}
                # Reject a new server generation until an explicit snapshot refresh.
                return
            self._deliver(event)

    def _deliver(self, event):
        if (
            getattr(event, "central_instance", None) != self.instance
            or getattr(event, "central_sequence", 0) <= self.sequence
        ):
            return
        self.sequence = event.central_sequence
        if event.type == "eContract.":
            self.symbol_gateway_map[event.data.vt_symbol] = self.gateway_name
        self.event_engine.put(event)

    def subscribe(self, req):
        self._check_ready()
        self.client.subscribe(req, self.gateway_name)
        self.subscriptions[req.vt_symbol] = req

    def send_order(self, req):
        self._check_ready()
        return self.client.send_order(req, self.gateway_name)

    def cancel_order(self, req):
        self._check_ready()
        self.client.cancel_order(req, self.gateway_name)

    def query_history(self, req):
        self._check_ready()
        return self.client.query_history(req, self.gateway_name)

    def _check_ready(self):
        if self.syncing or self.remote_status["state"] in (
            "DISCONNECTED",
            "RESYNC_REQUIRED",
        ):
            raise RuntimeError("RPC_RESYNC_REQUIRED")

    def reconnect(self):
        self.close()
        self.client = RpcClient()
        self.probe.clear()
        self.pending.clear()
        self.syncing = True
        self.connect(self.connection_setting)

    def close(self):
        if not self.client._active:
            return
        try:
            self.client.wake_clients(timeout=1000)
        except Exception:
            pass
        self.client.stop()
        self.client.join()
        self.remote_status = {"state": "DISCONNECTED"}


def add_remote(main, name):
    # Clear this gateway's native client OMS caches at the EventEngine barrier.
    def reset(event):
        if event.data != name:
            return
        oms = main.get_engine("oms")
        for table in (
            "ticks",
            "contracts",
            "accounts",
            "positions",
            "orders",
            "trades",
            "active_orders",
        ):
            mapping = getattr(oms, table)
            for key, value in list(mapping.items()):
                if value.gateway_name == name:
                    mapping.pop(key, None)
        oms.offset_converters.pop(name, None)

    main.event_engine.register(RESET_EVENT, reset)
    return main.add_gateway(RoutedRpcGateway, name)


def main():
    import sys

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(
        description="Read-only native RPC validation client"
    )
    parser.add_argument("--rep", default="tcp://127.0.0.1:4101")
    parser.add_argument("--pub", default="tcp://127.0.0.1:4102")
    parser.add_argument("--gateway", action="append", default=[])
    parser.add_argument(
        "--connect-gateway",
        help="Explicitly request server-side account connection (not trading)",
    )
    parser.add_argument(
        "--subscribe",
        action="append",
        default=[],
        help="gateway=vt_symbol (or vt_symbol with one --gateway)",
    )
    parser.add_argument("--output", help="Optional local JSON report path")
    parser.add_argument("--seconds", type=float, default=3)
    args = parser.parse_args()
    import tempfile
    from pathlib import Path

    # Isolate native client files from both old terminal and central server.
    from .bootstrap import prepare

    root = Path(tempfile.mkdtemp(prefix="trading-rpc-client-"))
    prepare(root)
    from vnpy.trader.engine import MainEngine
    from vnpy.trader.object import SubscribeRequest
    from vnpy.trader.utility import extract_vt_symbol
    import time

    engine = MainEngine()
    gateways = []
    try:
        for name in args.gateway:
            gateway = add_remote(engine, name)
            gateways.append(gateway)
            gateway.connect({"主动请求地址": args.rep, "推送订阅地址": args.pub})
        if not gateways:
            raise ValueError("Specify at least one --gateway")
        if args.connect_gateway:
            print(
                gateways[0].client.connect_gateway(args.connect_gateway, timeout=3000)
            )
        for subscription in args.subscribe:
            if "=" in subscription:
                name, vt_symbol = subscription.split("=", 1)
                gateway = next(g for g in gateways if g.gateway_name == name)
            elif len(gateways) == 1:
                gateway, vt_symbol = gateways[0], subscription
            else:
                raise ValueError(
                    "--subscribe requires gateway=vt_symbol with multiple gateways"
                )
            symbol, exchange = extract_vt_symbol(vt_symbol)
            gateway.subscribe(SubscribeRequest(symbol, exchange))
        time.sleep(args.seconds)
        result = {
            "gateways": {
                g.gateway_name: g.client.get_gateway_snapshot(g.gateway_name)["status"]
                for g in gateways
            },
            "accounts": len(engine.get_all_accounts()),
            "positions": len(engine.get_all_positions()),
            "contracts": len(engine.get_all_contracts()),
            "ticks": len(engine.get_all_ticks()),
            "account_ids": [a.vt_accountid for a in engine.get_all_accounts()],
            "position_ids": [p.vt_positionid for p in engine.get_all_positions()],
        }
        if args.output:
            Path(args.output).write_text(
                json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        print(json.dumps(result, ensure_ascii=False))
    finally:
        engine.close()


if __name__ == "__main__":
    main()
