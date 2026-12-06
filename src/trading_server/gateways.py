"""Native gateways with instance-level safety and completion observations."""

import inspect
import time
from threading import RLock, local
from functools import wraps
from copy import copy
from datetime import datetime, timezone
from importlib import import_module
from math import isfinite
from tzlocal import get_localzone

from .safety import protect
from .time_semantics import utc_time


def ib_has_quote(tick):
    """Reject IB's unavailable price/size pairs before they enter the OMS."""
    return any(
        isfinite(price) and (price not in (-1, 0) or size > 0)
        for price, size in (
            (tick.bid_price_1, tick.bid_volume_1),
            (tick.ask_price_1, tick.ask_volume_1),
            (tick.last_price, tick.last_volume),
        )
    )


def defer_disconnected_subscriptions(api):
    """Keep native pending channels until connected; tolerate a disconnect race."""
    from websocket import WebSocketConnectionClosedException

    original = api.subscribe_new_channels

    @wraps(original)
    def subscribe():
        socket = getattr(getattr(api, "wsapp", None), "sock", None)
        if not socket or not socket.connected:
            return
        try:
            return original()
        except WebSocketConnectionClosedException:
            # Native code clears new_channels only after send_packet succeeds.
            return

    api.subscribe_new_channels = subscribe


def fix_spot_stream_endpoint(api):
    """Correct the installed gateway's bare production URL at this instance only."""
    original = api.init

    @wraps(original)
    def initialize(host, *args, **kwargs):
        if host == "wss://stream.binance.com:443":
            host += "/ws"
        return original(host, *args, **kwargs)

    api.init = initialize


def add_binance_market_unsubscribe(gateway):
    """Use vn.py's channel sets and WebSocket clients for market release."""
    from websocket import WebSocketConnectionClosedException

    api = gateway.md_api
    public = getattr(api, "public_api", None)
    mutex = RLock()

    def serialize(obj, name):
        original = getattr(obj, name)

        @wraps(original)
        def wrapped(*args, **kwargs):
            with mutex:
                return original(*args, **kwargs)

        setattr(obj, name, wrapped)

    for name in ("subscribe", "subscribe_new_channels", "on_connected"):
        serialize(api, name)
    if public is not None:
        serialize(public, "on_connected")

    original_packet = api.on_packet

    def on_packet(packet):
        name = packet.get("stream", "").split("@", 1)[0] if public else packet.get("s", "")
        with mutex:
            contract = gateway.get_contract_by_name(name.upper()) if name else None
            if contract and contract.symbol in api.ticks:
                original_packet(packet)

    api.on_packet = on_packet

    def unsubscribe(req):
        with mutex:
            contract = gateway.get_contract_by_symbol(req.symbol)
            if contract is None or req.symbol not in api.ticks:
                return
            if public is None:
                name = contract.name.lower()
                channels = [f"{name}@ticker", f"{name}@bookTicker"]
                if api.kline_stream:
                    channels.append(f"{name}@kline_1m")
                groups = [(api, channels, api.new_channels)]
            else:
                groups = [(api, api.get_market_channels(contract), api.new_market_channels),
                          (public, api.get_public_channels(contract), api.new_public_channels)]
            for connection, channels, pending in groups:
                socket = getattr(getattr(connection, "wsapp", None), "sock", None)
                if socket and socket.connected:
                    api.reqid += 1
                    try:
                        connection.send_packet({"method": "UNSUBSCRIBE", "params": channels, "id": api.reqid})
                    except WebSocketConnectionClosedException:
                        # A closed socket has no upstream subscription to release.
                        pass
                pending[:] = [channel for channel in pending if channel not in channels]
            api.ticks.pop(req.symbol)

    gateway.unsubscribe = unsubscribe


def gateway_class(kind):
    module, name, extra = {
        "ctp": ("vnpy_ctp", "CtpGateway", "ctp"),
        "ib": ("vnpy_ib", "IbGateway", "ib"),
        "binance_spot": ("vnpy_binance", "BinanceSpotGateway", "binance"),
        "binance_linear": ("vnpy_binance", "BinanceLinearGateway", "binance"),
        "binance_portfolio": (".binance_portfolio", "BinancePortfolioGateway", "binance"),
        "mock": (".mock", "MockGateway", None),
    }[kind]
    try:
        return getattr(import_module(module, __package__), name)
    except ModuleNotFoundError as exc:
        if extra is None or exc.name != f"vnpy_{extra}":
            raise
        raise RuntimeError(f"Gateway {kind} requires uv sync --locked --extra {extra}") from exc


def after(obj, method, callback):
    original = getattr(obj, method)
    signature = inspect.signature(original)

    @wraps(original)
    def observed(*args, **kwargs):
        bound = signature.bind(*args, **kwargs).arguments
        result = original(*args, **kwargs)
        callback(dict(bound))
        return result

    setattr(obj, method, observed)


def before(obj, method, callback):
    original = getattr(obj, method)
    signature = inspect.signature(original)

    @wraps(original)
    def observed(*args, **kwargs):
        if callback(dict(signature.bind(*args, **kwargs).arguments)) is False:
            return None
        return original(*args, **kwargs)

    setattr(obj, method, observed)


def instrument(gateway, kind, status, policy, collision_check, position_complete, *, ib_market_contracts=()):
    name = gateway.gateway_name
    binance_local_zone = get_localzone() if kind.startswith("binance") else None

    def update(**values):
        status.update(name, **values)

    def disconnect(*_):
        status.disconnected(name)

    protect(gateway, policy)
    if kind == "binance_portfolio":
        gateway.policy = policy
        gateway.central_status = lambda: status.snapshot()[name]
    log = gateway.write_log
    gateway.write_log = lambda message: log(policy.redact(message))
    collector = local()
    for event_method in (
        "on_account",
        "on_position",
        "on_order",
        "on_trade",
        "on_contract",
        "on_tick",
    ):
        native = getattr(gateway, event_method)

        def provenance(data, native=native, event_method=event_method):
            data = copy(data)
            data.source_market = kind
            data.source_account = getattr(gateway, "source_account", None)
            if event_method == "on_tick" and binance_local_zone is not None:
                data._rpc_localtime_utc = utc_time(
                    data.localtime, binance_local_zone, observed_at=datetime.now(timezone.utc)
                )
            if kind.startswith("binance") and hasattr(data, "accountid"):
                data.source_currency = getattr(data, "quote_currency", data.accountid)
            elif kind == "ib" and hasattr(data, "accountid"):
                data.source_currency = data.accountid.rsplit(".", 1)[-1]
            elif event_method == "on_account":
                data.source_currency = getattr(collector, "currency", None)
            else:
                data.source_currency = None
            native(data)

        setattr(gateway, event_method, provenance)
    original_position = gateway.on_position

    def on_position(position):
        if getattr(collector, "seen", None) is not None:
            collector.seen.add(position.vt_positionid)
        original_position(position)

    gateway.on_position = on_position

    def full_position_query(obj, method, ctp=False):
        original = getattr(obj, method)

        def receive(*args, **kwargs):
            parameters = inspect.signature(original).bind(*args, **kwargs).arguments
            collector.seen = set()
            try:
                # Upstream CTP returns early on an empty final callback. Flush its
                # native accumulated positions before observing the query end.
                if (
                    ctp
                    and parameters.get("last")
                    and not parameters.get("data")
                    and not parameters.get("error", {}).get("ErrorID")
                ):
                    for position in obj.positions.values():
                        gateway.on_position(position)
                    obj.positions.clear()
                result = original(*args, **kwargs)
                if (not ctp or parameters.get("last")) and not parameters.get(
                    "error", {}
                ).get("ErrorID"):
                    position_complete(name, collector.seen)
                return result
            finally:
                collector.seen = None

        setattr(obj, method, receive)

    for method, flag in [("on_contract", "contracts_seen"), ("on_tick", "last_tick")]:
        original = getattr(gateway, method)

        def emit(data, method=method, flag=flag, original=original):
            if kind == "ib" and method == "on_contract" and data.gateway_name == "IB":
                # Official IbApi.save_contract_data hardcodes cached contracts
                # to "IB". Restore this instance's configured name on emission,
                # without modifying the vendor cache or its implementation.
                data = copy(data)
                data.native_cached_gateway_name = data.gateway_name
                data.gateway_name = name
            if not collision_check(data):
                return
            update(
                **{
                    flag: datetime.now(timezone.utc).isoformat()
                    if flag == "last_tick"
                    else True
                }
            )
            original(data)

        setattr(gateway, method, emit)
    if kind == "ctp":
        before(
            gateway.td_api,
            "onRspQryTradingAccount",
            lambda p: setattr(
                collector, "currency", p.get("data", {}).get("CurrencyID")
            ),
        )
        for source, api in [("td", gateway.td_api), ("md", gateway.md_api)]:
            after(api, "onFrontConnected", lambda p: update(network=True))
            after(api, "onFrontDisconnected", disconnect)

            def login(p, source=source):
                if p["error"].get("ErrorID"):
                    update(
                        state="AUTHENTICATION_FAILED", error_code="CTP_LOGIN_REJECTED"
                    )
                elif source == "td":
                    update(authenticated=True, network=True)
                else:
                    update(
                        market_data_connected=True,
                        authenticated=gateway.td_api.login_status,
                    )

            after(api, "onRspUserLogin", login)

        def completed(flag):
            def receive(p):
                if p.get("error", {}).get("ErrorID"):
                    update(error_code="CTP_QUERY_REJECTED")
                elif p.get("last"):
                    update(**{flag: True})

            return receive

        after(
            gateway.td_api, "onRspQryTradingAccount", completed("account_initialized")
        )
        after(
            gateway.td_api,
            "onRspQryInvestorPosition",
            completed("positions_initialized"),
        )
        full_position_query(gateway.td_api, "onRspQryInvestorPosition", ctp=True)
        after(
            gateway.td_api,
            "onRspAuthenticate",
            lambda p: (
                update(state="AUTHENTICATION_FAILED", error_code="CTP_AUTH_REJECTED")
                if p["error"].get("ErrorID")
                else None
            ),
        )
    elif kind == "ib":
        from vnpy.trader.constant import Exchange
        from vnpy_ib.ib_gateway import generate_ib_contract

        api = gateway.api
        before(gateway, "on_tick", lambda p: ib_has_quote(p["data"]))
        contracts = []
        for vt_symbol in ib_market_contracts:
            symbol, exchange = vt_symbol.rsplit(".", 1)
            contract = generate_ib_contract(symbol, Exchange(exchange))
            if contract is None:
                raise ValueError(f"Invalid IB market contract: {vt_symbol}")
            contracts.append((symbol, contract))

        def unsubscribe(req):
            api.unsubscribe(req)
            # A subsequent subscription must cancel the new request ID.
            for reqid, tick in tuple(api.ticks.items()):
                if tick.vt_symbol == req.vt_symbol:
                    api.ticks.pop(reqid, None)

        gateway.unsubscribe = unsubscribe
        for method in ("updateAccountValue", "updatePortfolio", "accountDownloadEnd"):
            before(api, method, lambda p: p.get("accountName") == api.account)
        before(
            api,
            "updateAccountValue",
            lambda p: setattr(collector, "currency", p.get("currency")),
        )
        before(
            api,
            "openOrder",
            lambda p: getattr(p.get("ib_order"), "account", None) == api.account,
        )
        before(
            api,
            "execDetails",
            lambda p: getattr(p.get("execution"), "acctNumber", None) == api.account,
        )
        after(api, "connectAck", lambda p: update(network=True))
        after(api, "connectionClosed", disconnect)

        def authenticated(p):
            update(authenticated=True, network=True)
            # Explicit native read requests provide end callbacks, including empty positions.
            api.client.reqPositions()
            api.client.reqOpenOrders()
            from ibapi.execution import ExecutionFilter

            filt = ExecutionFilter()
            filt.acctCode = api.account
            api.client.reqExecutions(900001, filt)
            for symbol, contract in contracts:
                api.reqid += 1
                if "-" in symbol:
                    api.reqid_symbol_map[api.reqid] = symbol
                api.client.reqContractDetails(api.reqid, contract)

        after(api, "nextValidId", authenticated)
        for callback, flag in [
            ("accountDownloadEnd", "account_initialized"),
            ("positionEnd", "positions_initialized"),
            ("openOrderEnd", "orders_initialized"),
            ("execDetailsEnd", "trades_initialized"),
        ]:
            after(
                api,
                callback,
                lambda p, flag=flag: (
                    update(**{flag: True})
                    if flag != "account_initialized"
                    or p.get("accountName") == api.account
                    else None
                ),
            )

        def ib_error(p):
            code = p.get("errorCode")
            if code in (502, 504, 1100, 1300):
                disconnect()
                update(state="WAITING_MANUAL", error_code=f"IB_{code}")
            elif code in (1101, 1102):
                # Recovery is not proof that prior snapshots are still current.
                status.connecting(name)
                update(network=True, authenticated=True)
                api.client.reqPositions()
                api.client.reqAccountUpdates(True, api.account)
            elif code == 2104:
                update(market_data_connected=True)

        after(api, "error", ib_error)
    elif kind.startswith("binance"):
        add_binance_market_unsubscribe(gateway)
        rest = gateway.rest_api
        if kind == "binance_portfolio":
            update(
                data_delivery="private_ws_and_rest_reconciliation_15_seconds",
                recovery_scope="tracked_um_orders_and_symbol_trade_cursors",
            )
        if kind == "binance_spot":
            fix_spot_stream_endpoint(gateway.md_api)
        for method, flag in [
            ("on_query_account", "account_initialized"),
            ("on_query_order", "orders_initialized"),
        ]:
            after(
                rest,
                method,
                lambda p, flag=flag: update(
                    **{
                        flag: True,
                        flag + "_at": datetime.now(timezone.utc).isoformat(),
                    },
                    network=True,
                    authenticated=True,
                ),
            )
        if kind == "binance_spot":
            after(
                rest,
                "on_query_account",
                lambda p: update(
                    positions_initialized=True,
                    position_semantics="native_spot_balance_mapping",
                ),
            )
            full_position_query(rest, "on_query_account")
            after(
                gateway.trade_api,
                "on_packet",
                lambda p: spot_stream(p),
            )
        else:
            after(
                rest,
                "on_query_position",
                lambda p: update(
                    positions_initialized=True,
                    positions_initialized_at=datetime.now(timezone.utc).isoformat(),
                ),
            )
            full_position_query(rest, "on_query_position")

        def refresh():
            rest.query_account()
            if kind in ("binance_linear", "binance_portfolio"):
                rest.query_position()
            rest.query_order()

        private_seen = False
        lost_transports = set()

        def spot_stream(p):
            nonlocal private_seen
            live = gateway.trade_api.user_stream_subscribed
            previous = status.snapshot()[name]["user_stream_connected"]
            update(user_stream_connected=live)
            if live and not previous:
                if private_seen:
                    refresh()
                private_seen = True
            packet = p.get("packet", {})
            if packet.get("status") in (400, 401, 403) and packet.get("error", {}).get(
                "code"
            ) in (-2014, -2015, -1022):
                update(
                    state="AUTHENTICATION_FAILED", error_code="BINANCE_WS_AUTH_REJECTED"
                )

        for obj_name in (
            "rest_api",
            "trade_api",
            "user_api",
            "md_api",
            "md_public_api",
        ):
            if obj_name == "md_public_api":
                obj = getattr(gateway.md_api, "public_api", None)
            else:
                obj = getattr(gateway, obj_name, None)
            if obj is None:
                continue
            if hasattr(obj, "subscribe_new_channels"):
                defer_disconnected_subscriptions(obj)
            if hasattr(obj, "on_connected"):
                flag = (
                    "market_depth_connected"
                    if obj_name == "md_public_api"
                    else "market_data_connected"
                    if obj_name == "md_api"
                    else "user_stream_connected"
                    if obj_name == "user_api"
                    else "network"
                )
                after(
                    obj,
                    "on_connected",
                    lambda p, flag=flag: update(**{flag: True, "network": True}),
                )

                def reconnected(p, role=obj_name):
                    if role in lost_transports:
                        lost_transports.discard(role)
                        refresh()

                after(obj, "on_connected", reconnected)

                def lost(p, role=obj_name):
                    lost_transports.add(role)

                after(obj, "on_disconnected", lost)
                after(
                    obj,
                    "on_disconnected",
                    lambda p, flag=flag: update(
                        **{flag: False},
                        state="DISCONNECTED",
                        account_initialized=False,
                        positions_initialized=False,
                    ),
                )

            # Native default failures may print signed requests. Never forward those bodies.
            def failure(*args, role=obj_name, **kwargs):
                if kind == "binance_portfolio":
                    if role == "user_api":
                        gateway.stream_connected = False
                        update(user_stream_connected=False)
                    update(
                        network=False,
                        authenticated=False,
                        account_initialized=False,
                        positions_initialized=False,
                        orders_initialized=False,
                    )
                update(
                    state="DISCONNECTED",
                    error_code="BINANCE_TRANSPORT_OR_REQUEST_ERROR",
                )
                gateway.write_log(
                    "Binance transport/request failed; credentials and request details withheld"
                )

            obj.on_error = failure
            if hasattr(obj, "on_failed"):

                def failed(code, request):
                    if kind == "binance_portfolio":
                        update(
                            network=False,
                            authenticated=False,
                            account_initialized=False,
                            positions_initialized=False,
                            orders_initialized=False,
                        )
                    provider_code = None
                    try:
                        provider_code = request.response.json().get("code")
                    except (AttributeError, ValueError):
                        pass
                    update(
                        state="AUTHENTICATION_FAILED"
                        if code in (401, 403) or provider_code in (-2014, -2015, -1022)
                        else "DISCONNECTED",
                        error_code=f"BINANCE_HTTP_{code}",
                    )
                    gateway.write_log(f"Binance HTTP error {code}")

                obj.on_failed = failed


def binance_preflight(setting, http_client=None):
    """GET-only account compatibility checks. Never changes margin/leverage/mode."""
    import hashlib
    import hmac
    from urllib.parse import urlencode
    import httpx

    host = (
        "https://fapi.binance.com"
        if setting["Server"] == "REAL"
        else "https://demo-fapi.binance.com"
    )
    proxy = None
    if setting.get("Proxy Host"):
        proxy = f"http://{setting['Proxy Host']}:{int(setting['Proxy Port'])}"
    with http_client or httpx.Client(
        proxy=proxy, trust_env=False, timeout=10
    ) as client:
        offset = client.get(host + "/fapi/v1/time").json()["serverTime"] - int(
            time.time() * 1000
        )

        def get(path):
            params = {"timestamp": int(time.time() * 1000) + offset, "recvWindow": 5000}
            params["signature"] = hmac.new(
                setting["API Secret"].encode(),
                urlencode(params).encode(),
                hashlib.sha256,
            ).hexdigest()
            response = client.get(
                host + path, params=params, headers={"X-MBX-APIKEY": setting["API Key"]}
            )
            if response.status_code != 200:
                raise RuntimeError("BINANCE_COMPATIBILITY_QUERY_DENIED")
            return response.json()

        mode = get("/fapi/v1/positionSide/dual")
        config = get("/fapi/v1/symbolConfig")
        if mode.get("dualSidePosition") is not False or not isinstance(config, list):
            raise RuntimeError("BINANCE_ONE_WAY_MODE_REQUIRED")
        if any(row.get("marginType") != "CROSSED" for row in config):
            raise RuntimeError("BINANCE_CROSS_MARGIN_REQUIRED")
    return dict(position_mode="one_way", margin_mode="cross", tested=True)
