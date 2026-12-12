import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from time import monotonic

import pytest

from vnpy.rpc import RpcClient
from vnpy.rpc.client import RemoteException
from vnpy.trader.engine import MainEngine
from vnpy.trader.object import HistoryRequest, OrderRequest, SubscribeRequest, PositionData
from vnpy.trader.constant import Direction, Exchange, Interval, OrderType

from trading_server.bootstrap import prepare
from trading_server.client import add_remote
from trading_server.service import Runtime
from conftest import wait_for, configuration


def connect_client(runtime, tmp_path, names=None):
    prepare(tmp_path)
    engine = MainEngine()
    gateways = []
    try:
        for name in names or runtime.main.gateways:
            g = add_remote(engine, name)
            gateways.append(g)
            g.connect(
                {
                    "主动请求地址": runtime.cfg["rpc"]["rep"],
                    "推送订阅地址": runtime.cfg["rpc"]["pub"],
                }
            )
        wait_for(lambda: len(engine.get_all_accounts()) == len(gateways))
        return engine, gateways
    except BaseException:
        engine.close()
        raise


def test_native_rpc_and_gui_gateway_entries_block_trades(runtime):
    client = RpcClient()
    client.callback = lambda *args: None
    client.subscribe_topic("")
    client.start(runtime.cfg["rpc"]["rep"], runtime.cfg["rpc"]["pub"])
    try:
        assert len(client.get_all_accounts(timeout=2000)) == 2
        assert len(client.get_all_positions(timeout=2000)) == 2
        for method in ("send_order", "cancel_order"):
            with pytest.raises(RemoteException, match="REAL_TRADING_DISABLED"):
                getattr(client, method)(None, "CTP_LIVE", timeout=2000)
        assert not runtime.main.gateways["CTP_LIVE"].requests
        assert not runtime.main.gateways["CTP_LIVE"].cancels
    finally:
        client.wake_clients(timeout=1000)
        client.stop()
        client.join()


def test_rpc_reports_native_tick_freshness_and_legacy_query(runtime):
    client = RpcClient()
    client.callback = lambda *args: None
    client.subscribe_topic("")
    client.start(runtime.cfg["rpc"]["rep"], runtime.cfg["rpc"]["pub"])
    name = "CTP_LIVE"
    symbol = name + "_SYMBOL"
    vt_symbol = symbol + ".LOCAL"
    try:
        assert client.get_market_data_state(name, vt_symbol)["state"] == "not_subscribed"
        assert client.subscribe(SubscribeRequest(symbol, Exchange.LOCAL), name) is None
        wait_for(lambda: client.get_market_data_state(name, vt_symbol)["state"] == "live")
        state = client.get_market_data_state(name, vt_symbol)
        assert state["requested_at"] and state["received_at"]
        assert state["tick"].last_price == client.get_tick(vt_symbol).last_price == 100
        assert state["unsubscribe_reason"] == "NO_GATEWAY_LEVEL_UNSUBSCRIBE_RPC"
        with runtime.mutex:
            # UTC wall-clock correction must not make a two-minute-old tick fresh.
            previous = runtime.market_receipts[(name, vt_symbol)]
            runtime.market_receipts[(name, vt_symbol)] = (
                datetime.now(timezone.utc) + timedelta(hours=1), monotonic() - 120, *previous[2:],
            )
        assert client.get_market_data_state(name, vt_symbol)["state"] == "stale"
        runtime.status.disconnected(name)
        assert client.get_market_data_state(name, vt_symbol)["state"] == "disconnected"
        request = HistoryRequest(symbol, Exchange.LOCAL, datetime.now(timezone.utc), interval=Interval.MINUTE)
        with pytest.raises(RemoteException, match="HISTORY_UNSUPPORTED"):
            client.query_history(request, name)
        with pytest.raises(RemoteException, match="TRADE_HISTORY_TRACKING_UNSUPPORTED"):
            client.track_trade_history(name, vt_symbol)
    finally:
        client.wake_clients(timeout=1000)
        client.stop()
        client.join()


def test_market_leases_share_limit_expire_and_report_unsupported(runtime, monkeypatch):
    name = "CTP_LIVE"
    symbol = name + "_SYMBOL.LOCAL"
    gateway = runtime.main.gateways[name]
    clock = iter([10] * 100)
    monkeypatch.setattr("trading_server.market_leases.monotonic", lambda: next(clock, 10))
    leases = runtime.market_leases
    leases.limits.update(max_leases=2, max_symbols_per_gateway=1)
    with pytest.raises(NotImplementedError, match="MARKET_SUBSCRIPTION_NOT_RELEASABLE"):
        leases.acquire(name, symbol, True)
    first = leases.acquire(name, symbol, False)["lease_id"]
    second = leases.acquire(name, symbol, False)["lease_id"]
    assert first != second and len(gateway.subscriptions) == 1
    with pytest.raises(RuntimeError, match="MARKET_SUBSCRIPTION_LIMIT"):
        leases.acquire(name, symbol, False)
    assert leases.release(first)["upstream"] == "shared"
    assert leases.release(second)["upstream"] == "retained_unsupported"
    unsubscribed = []
    monkeypatch.setattr(gateway, "unsubscribe", unsubscribed.append, raising=False)
    third = leases.acquire(name, symbol, True)["lease_id"]
    monkeypatch.setattr("trading_server.market_leases.monotonic", lambda: 100)
    leases.expire()
    assert not leases.release(third)["released"]
    assert len(unsubscribed) == 1 and not leases.upstream


def test_multi_gateway_ids_routes_and_cache_resync(runtime, tmp_path):
    engine, gateways = connect_client(runtime, tmp_path / "client")
    try:
        assert {a.vt_accountid for a in engine.get_all_accounts()} == {
            "CTP_LIVE.USD",
            "BINANCE_SPOT_LIVE.USD",
        }
        assert len({p.vt_positionid for p in engine.get_all_positions()}) == 2
        # Only this all-mock runtime permits routing assertions to execute orders.
        assert all(e["kind"] == "mock" for e in runtime.cfg["gateways"])
        runtime.policy.allow_trading = True
        for g in gateways:
            symbol = g.gateway_name + "_SYMBOL"
            g.subscribe(SubscribeRequest(symbol, Exchange.LOCAL))
            req = OrderRequest(
                symbol=symbol,
                exchange=Exchange.LOCAL,
                direction=Direction.LONG,
                type=OrderType.LIMIT,
                volume=1,
                price=100,
            )
            assert g.send_order(req) == g.gateway_name + ".same.id"
        wait_for(
            lambda: (
                len(engine.get_all_ticks()) == 2
                and len(engine.get_all_orders()) == 2
                and len(engine.get_all_trades()) == 2
            )
        )
        assert len({o.vt_orderid for o in engine.get_all_orders()}) == 2
        assert len({t.vt_tradeid for t in engine.get_all_trades()}) == 2
        for order in engine.get_all_orders():
            next(
                g for g in gateways if g.gateway_name == order.gateway_name
            ).cancel_order(order.create_cancel_request())
        assert all(
            len(g.requests) == len(g.cancels) == 1
            for g in runtime.main.gateways.values()
        )
        with pytest.raises(RemoteException, match="MISMATCH"):
            gateways[0].send_order(
                OrderRequest(
                    symbol="BINANCE_SPOT_LIVE_SYMBOL",
                    exchange=Exchange.LOCAL,
                    direction=Direction.LONG,
                    type=OrderType.LIMIT,
                    volume=1,
                    price=100,
                )
            )
        gateways[0].on_position(
            PositionData(
                symbol="PHANTOM",
                exchange=Exchange.LOCAL,
                direction=Direction.LONG,
                volume=9,
                gateway_name=gateways[0].gateway_name,
            )
        )
        wait_for(lambda: any(p.symbol == "PHANTOM" for p in engine.get_all_positions()))
        gateways[0].query_all()
        wait_for(
            lambda: not any(p.symbol == "PHANTOM" for p in engine.get_all_positions())
        )
    finally:
        engine.close()


def test_two_independent_client_processes(tmp_path):
    server_root = tmp_path / "server"
    server_root.mkdir()
    runtime = Runtime(configuration(server_root, 4))
    wait_for(lambda: len(runtime.main.get_all_accounts()) == 4)
    processes = []
    outputs = []
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    try:
        for i in range(2):
            output = tmp_path / f"client{i}.json"
            outputs.append(output)
            command = [
                sys.executable,
                "-m",
                "trading_server.client",
                "--rep",
                runtime.cfg["rpc"]["rep"],
                "--pub",
                runtime.cfg["rpc"]["pub"],
                "--seconds",
                "1",
                "--output",
                str(output),
            ]
            for name in runtime.main.gateways:
                command += [
                    "--gateway",
                    name,
                    "--subscribe",
                    f"{name}={name}_SYMBOL.LOCAL",
                ]
            processes.append(
                subprocess.Popen(
                    command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env
                )
            )
        for process in processes:
            out, err = process.communicate(timeout=20)
            assert process.returncode == 0, (
                out.decode("utf-8", errors="replace"),
                err.decode("utf-8", errors="replace"),
            )
        for output in outputs:
            report = json.loads(output.read_text(encoding="utf-8"))
            assert (
                report["accounts"]
                == report["positions"]
                == report["ticks"]
                == report["contracts"]
                == 4
            )
            assert set(report["account_ids"]) == {
                name + ".USD" for name in runtime.main.gateways
            }
        assert runtime.rpc.server.is_active()
        # New independent client reconnects after the previous two exit.
        engine, _ = connect_client(runtime, tmp_path / "third-client")
        try:
            assert len(engine.get_all_accounts()) == 4
        finally:
            engine.close()
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.wait()
        runtime.close()


def test_server_restart_new_generation_and_client_snapshot_recovery(runtime, tmp_path):
    engine, gateways = connect_client(runtime, tmp_path / "restart-client")
    for gateway in gateways:
        gateway.subscribe(
            SubscribeRequest(gateway.gateway_name + "_SYMBOL", Exchange.LOCAL)
        )
    wait_for(lambda: len(engine.get_all_ticks()) == 2)
    old = runtime.instance_id
    runtime.close()
    prepare(runtime.root)
    restarted = Runtime(runtime.cfg)
    try:
        wait_for(lambda: len(restarted.main.get_all_accounts()) == 2)
        for g in gateways:
            g.query_all()
        wait_for(lambda: len(engine.get_all_accounts()) == 2)
        assert all(
            g.instance == restarted.instance_id and g.instance != old for g in gateways
        )
        assert len(engine.get_all_positions()) == 2
        wait_for(lambda: len(engine.get_all_ticks()) == 2)
        assert all(len(g.subscriptions) == 1 for g in restarted.main.gateways.values())
    finally:
        engine.close()
        restarted.close()
