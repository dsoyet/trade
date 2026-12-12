"""Bound identity-only requests never dispatch an operation."""

import pytest
from cryptography.exceptions import InvalidSignature

from trading_server.strategy_identity import verify
from trading_server.strategy_protocol import StrategyClient, VERSION, digest, encode


def test_identity_only():
    cfg = dict(instance="fixture", audience="local", fingerprint="worker")
    client = StrategyClient(cfg, dict(instance="fixture", run="a" * 32, pid=123))

    def packet(action):
        body = dict(
            action=action,
            run=client.run,
            binding=digest(client.review),
            args=dict(review=client.review),
        )
        return body, client.key.sign(encode([VERSION, "nonce", body])).hex()

    valid = packet("identify")
    assert verify(cfg, "worker", "nonce", valid) == digest(client.review)
    with pytest.raises(InvalidSignature):
        verify(cfg, "worker", "new", valid)
    with pytest.raises(PermissionError):
        verify(cfg, "other", "nonce", valid)
    with pytest.raises(PermissionError):
        verify(cfg | dict(instance="another"), "worker", "nonce", valid)
    for action in ("approve", "register", "submit", "cancel", "read"):
        with pytest.raises(PermissionError):
            verify(cfg, "worker", "nonce", packet(action))
