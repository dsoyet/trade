from types import SimpleNamespace

import pytest

from trading_server.gateways import ib_has_quote


@pytest.mark.parametrize(
    ("bid_price", "bid_size", "ask_price", "last_price", "expected"),
    [
        (-1, 0, -1, -1, False),
        (0, 0, 0, 0, False),
        (-1, -1, -1, -1, False),
        (0, 1, -1, -1, True),
        (-1, 2, -1, -1, True),
        (-8, 0, -1, -1, True),
        (-1, 0, 1.08, -1, True),
        (-1, 0, -1, 1.07, True),
    ],
)
def test_ib_has_quote(bid_price, bid_size, ask_price, last_price, expected):
    tick = SimpleNamespace(
        bid_price_1=bid_price,
        bid_volume_1=bid_size,
        ask_price_1=ask_price,
        ask_volume_1=0,
        last_price=last_price,
        last_volume=0,
    )
    assert ib_has_quote(tick) is expected
