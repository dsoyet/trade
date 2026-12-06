"""Official RpcService extension; snapshots run on the existing EventEngine."""

from copy import copy, deepcopy
from concurrent.futures import Future
from threading import Timer

from vnpy.event import Event
from vnpy_rpcservice.rpc_service import RpcServiceApp
from vnpy_rpcservice.rpc_service.engine import RpcEngine
from vnpy.trader.event import EVENT_TIMER

CONTROL_EVENT = "eCentralRead"
TABLES = (
    "ticks",
    "contracts",
    "accounts",
    "positions",
    "orders",
    "trades",
    "active_orders",
)


class CentralRpcEngine(RpcEngine):
    def start(self, rep_address, pub_address):
        configured = self.main_engine.runtime.cfg["rpc"]
        if (rep_address, pub_address) != (configured["rep"], configured["pub"]):
            self.write_log("RPC address change requires server config and restart")
            return False
        return super().start(rep_address, pub_address)

    def init_server(self):
        super().init_server()
        self.sequence = 0
        self.event_engine.register(CONTROL_EVENT, self.on_read)
        for name in TABLES:
            getter = "get_all_" + name

            def read(getter=getter):
                return self.read_on_event_thread(
                    lambda: deepcopy(getattr(self.main_engine, getter)())
                )

            read.__name__ = getter
            self.server.register(read)
        self.server.register(self.get_gateway_snapshot)
        self.server.register(self.get_server_status)
        self.server.register(self.connect_gateway)
        self.server.register(self.wake_clients)
        self.server.register(self.pub_probe)

    def load_setting(self):
        # The shared server config is authoritative; never inherit wildcard defaults.
        self.rep_address = self.main_engine.runtime.cfg["rpc"]["rep"]
        self.pub_address = self.main_engine.runtime.cfg["rpc"]["pub"]

    def read_on_event_thread(self, callback):
        future = Future()
        self.event_engine.put(Event(CONTROL_EVENT, (callback, future)))
        return future.result(timeout=5)

    def on_read(self, event):
        callback, future = event.data
        try:
            future.set_result(callback())
        except Exception:
            future.set_exception(RuntimeError("SNAPSHOT_READ_FAILED"))

    def get_gateway_snapshot(self, gateway_name):
        if gateway_name not in self.main_engine.runtime.status.rows:
            raise ValueError("UNKNOWN_GATEWAY")

        def capture():
            return dict(
                instance_id=self.main_engine.runtime.instance_id,
                sequence=self.sequence,
                status=self.main_engine.runtime.snapshot()["gateways"][gateway_name],
                **{
                    name: deepcopy(
                        [
                            v
                            for v in getattr(self.main_engine, "get_all_" + name)()
                            if v.gateway_name == gateway_name
                        ]
                    )
                    for name in TABLES
                },
            )

        return self.read_on_event_thread(capture)

    def get_server_status(self):
        return self.main_engine.runtime.snapshot()

    def connect_gateway(self, gateway_name):
        # No caller-provided credentials/configuration are accepted by RPC.
        return self.main_engine.runtime.connect_gateway(gateway_name)

    def wake_clients(self):
        def wake():
            if self.server.is_active():
                self.server.publish("", Event("eCentralWake"))

        timer = Timer(0.2, wake)
        timer.daemon = True
        timer.start()
        return True

    def pub_probe(self, nonce):
        if not isinstance(nonce, str) or len(nonce) != 32:
            raise ValueError("INVALID_NONCE")
        self.event_engine.put(Event("eCentralProbe", nonce))
        return True

    def process_event(self, event):
        if (
            event.type in (EVENT_TIMER, CONTROL_EVENT, "eCentralPositionsEnd")
            or not self.server.is_active()
        ):
            return
        outgoing = copy(event)
        self.sequence += 1
        outgoing.central_sequence = self.sequence
        outgoing.central_instance = self.main_engine.runtime.instance_id
        self.server.publish("", outgoing)

    def close(self):
        super().close()
        self.event_engine.unregister(CONTROL_EVENT, self.on_read)
        self.event_engine.unregister_general(self.process_event)


class CentralRpcApp(RpcServiceApp):
    engine_class = CentralRpcEngine
