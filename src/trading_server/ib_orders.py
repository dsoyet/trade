"""IB order visibility and per-client order ownership."""

from copy import copy
from datetime import datetime
from functools import wraps
from threading import RLock


class IbOrders:
    def __init__(self, gateway):
        self.gateway = gateway
        self.api = gateway.api
        self.lock = RLock()
        self.external_active = set()
        self.pending_scan = None

    def begin_open_orders(self):
        with self.lock:
            if self.pending_scan is not None:
                return False
            self.pending_scan = set()
            return True

    def reset_open_orders(self):
        with self.lock:
            self.pending_scan = None
            self.external_active.clear()

    def finish_open_orders(self):
        with self.lock:
            if self.pending_scan is not None:
                self.external_active = self.pending_scan
                self.pending_scan = None

    def active(self, order):
        with self.lock:
            return not order.orderid.startswith("external-") or order.orderid in self.external_active

    def observe_id(self, order_id):
        if order_id > 0:
            self.api.orderid = max(self.api.orderid, order_id)

    def prepare(self, req, tif):
        from ibapi.order import Order
        from vnpy_ib.ib_gateway import DIRECTION_VT2IB

        contract = self.api.ib_contracts.get(req.vt_symbol)
        if contract is None or not contract.conId or not self.api.account:
            raise ValueError("IB_CONTRACT_OR_ACCOUNT_UNAVAILABLE")
        native = Order()
        native.action = DIRECTION_VT2IB[req.direction]
        native.account = self.api.account
        native.orderType = "LMT"
        native.totalQuantity = req.volume
        native.lmtPrice = float(req.price)
        native.tif = tif
        return contract, native


def instrument_ib_orders(gateway):
    from vnpy_ib.ib_gateway import DIRECTION_IB2VT, ORDERTYPE_IB2VT

    state = IbOrders(gateway)
    gateway.ib_orders = state
    api = gateway.api
    original_open, original_status, original_exec = api.openOrder, api.orderStatus, api.execDetails
    original_next = api.nextValidId

    @wraps(original_next)
    def next_id(orderId):
        with state.lock:
            original_next(orderId)
            state.observe_id(orderId)

    @wraps(original_open)
    def open_order(orderId, ib_contract, ib_order, orderState):
        with state.lock:
            state.observe_id(orderId)
            if ib_order.account != api.account:
                return
            external = ib_order.clientId != api.clientid or orderId <= 0
            if external and not ib_order.permId:
                return
            if ib_order.orderType not in ORDERTYPE_IB2VT or ib_order.action not in DIRECTION_IB2VT:
                gateway.write_log("IB received an order with a type or side unsupported by vnpy_ib")
                return
            key = f"external-{ib_order.permId}" if external else str(orderId)
            clean = copy(ib_order)
            try:
                datetime.strptime(clean.orderRef, "%Y-%m-%d %H:%M:%S")
            except (TypeError, ValueError):
                clean.orderRef = ""
            if external:
                state.external_active.add(key)
                if state.pending_scan is not None:
                    state.pending_scan.add(key)
            original_open(key, ib_contract, clean, orderState)
            order = api.orders.get(key)
            if order is not None:
                order.source_account = ib_order.account
                order.time_in_force = ib_order.tif
                order.source_order = "external" if external else "own_api_client"
                gateway.on_order(copy(order))

    @wraps(original_status)
    def order_status(orderId, status, filled, remaining, avgFillPrice, permId, parentId,
                     lastFillPrice, clientId, whyHeld, mktCapPrice):
        with state.lock:
            state.observe_id(orderId)
            key = orderId if clientId == api.clientid and orderId > 0 else f"external-{permId}"
            original_status(key, status, filled, remaining, avgFillPrice, permId, parentId,
                            lastFillPrice, clientId, whyHeld, mktCapPrice)

    @wraps(original_exec)
    def execution(reqId, contract, execution):
        if execution.acctNumber != api.account:
            return
        if execution.clientId != api.clientid or execution.orderId <= 0:
            execution = copy(execution)
            execution.orderId = f"external-{execution.permId}"
        original_exec(reqId, contract, execution)

    api.nextValidId = next_id
    api.openOrder = open_order
    api.orderStatus = order_status
    api.execDetails = execution
    return state
