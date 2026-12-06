import json
import os
import socket
import tempfile
import time
from pathlib import Path

import pytest

from trading_server.bootstrap import prepare

initial_cwd = Path.cwd()
prepare(Path(tempfile.mkdtemp(prefix="central-tests-native-")))
from vnpy.trader import utility  # noqa:E402

assert utility.TRADER_DIR != initial_cwd
os.chdir(initial_cwd)

from trading_server.config import load  # noqa:E402
from trading_server.service import Runtime  # noqa:E402


def wait_for(predicate, seconds=5):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("condition did not become true")


def ports():
    with socket.socket() as a, socket.socket() as b:
        a.bind(("127.0.0.1", 0))
        b.bind(("127.0.0.1", 0))
        return tuple(f"tcp://127.0.0.1:{s.getsockname()[1]}" for s in (a, b))


def configuration(tmp_path, count=2, trading=False, native=False):
    rep, pub = ports()
    names = ["CTP_LIVE", "BINANCE_SPOT_LIVE", "BINANCE_LINEAR_LIVE", "IB_LIVE"]
    kinds = ["ctp", "binance_spot", "binance_linear", "ib"]
    gateways = []
    for i in range(count):
        path = tmp_path / f"setting{i}.json"
        path.write_text(json.dumps({"symbol": names[i] + "_SYMBOL"}), encoding="utf-8")
        gateways.append(
            dict(
                name=names[i],
                kind=kinds[i] if native else "mock",
                enabled=True,
                auto_connect=not native,
                setting_file=str(path),
            )
        )
    data = dict(
        runtime=str(tmp_path / "runtime"),
        allow_connections=not native,
        allow_trading=trading,
        gateways=gateways,
        rpc=dict(rep=rep, pub=pub),
    )
    path = tmp_path / "server.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return load(path)


@pytest.fixture
def runtime(tmp_path):
    server = Runtime(configuration(tmp_path))
    wait_for(lambda: len(server.main.get_all_accounts()) == 2)
    yield server
    server.close()
