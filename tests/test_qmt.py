from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from vnpy.event import EventEngine
from vnpy.trader.constant import Direction, Exchange, Offset, OrderType, Status
from vnpy.trader.object import OrderRequest

from trading_server.qmt import QmtGateway, security, source_time


def test_qmt_order_uses_offset_and_keeps_broker_identifier():
    gateway = QmtGateway(EventEngine(), "QMT_TEST")
    gateway.account_id = "sample"
    emitted = []
    gateway.on_order = emitted.append
    row = SimpleNamespace(m_strAccountID="sample", order_sysid="0000012345", stock_code="600000.SH",
                          offset_flag=49, direction=48, order_status=50, price_type=11, price=10.3,
                          order_volume=100, traded_volume=0, order_time=None, order_remark="request")
    gateway.receive_order(row)
    gateway.receive_order(row)
    assert len(emitted) == 1
    assert emitted[0].direction == Direction.SHORT
    assert emitted[0].orderid == "SSE:0000012345"
    assert gateway.reconcile_intent("request", "submit") == ("ACCEPTED", emitted[0].vt_orderid)
    row.order_status = 54
    gateway.receive_order(row)
    assert emitted[-1].status == Status.CANCELLED
    row.order_status = 50
    gateway.receive_order(row)
    assert emitted[-1].status == Status.CANCELLED


def test_qmt_rejects_fractional_shares_and_disconnected_trading():
    gateway = QmtGateway(EventEngine(), "QMT_TEST")
    gateway.contracts["511360.SH"] = SimpleNamespace(pricetick=0.001)
    request = OrderRequest("511360", Exchange.SSE, Direction.SHORT, OrderType.LIMIT,
                           Decimal("100"), Decimal("114.268"), Offset.CLOSE)
    assert gateway.prepare_order(request)["volume"] == 100
    with pytest.raises(PermissionError):
        gateway.send_order(request)
    request.volume = Decimal("100.5")
    with pytest.raises(ValueError, match="INCREMENT"):
        gateway.prepare_order(request)


def test_qmt_explicit_china_source_time_and_market():
    assert source_time("20261209150000") == datetime(2026, 12, 9, 7, tzinfo=timezone.utc)
    assert source_time(None) is None
    assert security("000001.SZ") == ("000001", Exchange.SZSE)
    with pytest.raises(ValueError):
        security("000001.HK")


def test_qmt_first_snapshot_establishes_market_before_first_lease():
    gateway = QmtGateway(EventEngine(), "QMT_TEST")
    ticks, states = [], []
    gateway.on_tick = ticks.append
    gateway.observe_state = lambda **value: states.append(value)
    quote = {"600000.SH": {"time": 1796796000000, "lastPrice": 10}}
    gateway.receive_quote(quote)
    assert not gateway.market_online
    assert ticks == []
    gateway.receive_quote(quote, snapshot=True)
    assert gateway.market_online
    assert ticks[0].datetime.utcoffset().total_seconds() == 0
    assert states == [{"market_data_connected": True}]
