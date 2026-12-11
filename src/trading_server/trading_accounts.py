"""Native account bindings. Execution authorization is server-wide."""

TRADEABLE_KINDS = frozenset({"binance_spot", "binance_portfolio", "ib", "qmt", "ctp"})


def trading_account(gateway, kind):
    if kind == "binance_spot":
        return "SPOT_PRIMARY"
    if kind == "binance_portfolio":
        return "PORTFOLIO_USD"
    if kind == "ib":
        return "IB_PRIMARY" if gateway.api.account else None
    if kind == "ctp":
        api = gateway.td_api
        return "CTP_PRIMARY" if api.login_status and api.userid and api.userid == gateway.source_account else None
    return getattr(gateway, "source_account", None) if kind == "qmt" else None
