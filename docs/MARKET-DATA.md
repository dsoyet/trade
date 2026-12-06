# 行情与成交查询

## OVH 排查结果

| 现象 | 根因和修改 |
| --- | --- |
| `get_tick` 返回 `no_tick_observed` | 正式环境的 BTCUSDT 永续最初没有订阅。独立 RPC 调用原生 `subscribe` 后约 2 秒收到 Tick，确认 Gateway、vn.py 事件、OMS 和 RPC 缓存链路可用。新增 `get_market_data_state` 区分未订阅、等待首笔、正常、陈旧和断开。 |
| `get_bars` 返回 `UNSUPPORTED` | Portfolio Gateway 明确抛出 `NotImplementedError`，与自身合约的 `history_data=true` 不一致。现通过 Portfolio Gateway 查询 USD-M 公开 K 线，继续沿用原生 `HistoryRequest`、`BarData`、`MainEngine.query_history` 和 RPC 方法。 |
| `get_trades` 返回 `not_synchronized` | REST 完成一轮后只更新合约同步集合，旧汇总标记没有随之更新。现在按已跟踪的合约汇总，并逐合约公开同步、覆盖时间和错误。历史成交缺少 `clientOrderId` 时使用带合约标识的交易所订单引用，保留成交；真实客户端订单标识可用时优先使用。 |

## 独立 RPC 调用

将 SSH 目标替换成有权限访问 Trading Server 主机的用户。两个监听端口只绑定本地回环地址。

```sh
ssh -N -L 127.0.0.1:44101:127.0.0.1:4101 -L 127.0.0.1:44102:127.0.0.1:4102 share@51.79.173.2
```

在具有项目依赖的 Python 环境里运行。示例使用 vn.py 客户端查询已收盘的分钟线，并读取当前已跟踪合约的成交同步状态。

```python
from datetime import datetime, timedelta, timezone
from time import sleep

from vnpy.rpc import RpcClient
from vnpy.trader.constant import Exchange, Interval
from vnpy.trader.object import HistoryRequest, SubscribeRequest

gateway = "BINANCE_PORTFOLIO_LIVE"
symbol = "BTCUSDT_SWAP_BINANCE"
vt_symbol = f"{symbol}.GLOBAL"

client = RpcClient()
client.callback = lambda topic, event: None
client.subscribe_topic("")
client.start("tcp://127.0.0.1:44101", "tcp://127.0.0.1:44102")
try:
    client.subscribe(SubscribeRequest(symbol, Exchange.GLOBAL), gateway, timeout=7000)
    for _ in range(20):
        market = client.get_market_data_state(gateway, vt_symbol, timeout=7000)
        if market["state"] == "live":
            break
        sleep(0.5)
    print(market["state"])
    tick = market["tick"] if market["state"] == "live" else None

    end = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    request = HistoryRequest(symbol, Exchange.GLOBAL, end - timedelta(hours=1), end, Interval.MINUTE)
    bars = client.query_history(request, gateway, timeout=7000)
    print(len(bars))

    history = client.get_trade_history_status(gateway, vt_symbol, timeout=7000)
    print(history["symbol"]["state"])
    snapshot = client.get_gateway_snapshot(gateway, timeout=7000)
    trades = [trade for trade in snapshot["trades"] if trade.vt_symbol == vt_symbol]
    print(len(trades))
finally:
    try:
        client.wake_clients(timeout=1000)
    finally:
        client.stop()
        client.join()
```

查询未跟踪的 Portfolio 合约时可先调用 `client.track_trade_history(gateway, vt_symbol)`，然后轮询状态。它会持久化跟踪范围；现有 `get_tick(vt_symbol)` 和 `get_gateway_snapshot(gateway)` 保持可用。当前没有统一的 Gateway 级取消订阅 RPC，`get_market_data_state` 会公开这一能力限制。Binance 行情使用原生订阅去重和 WebSocket 重连恢复。

Portfolio K 线接受带时区的半开区间 `[start, end)`，按开盘时间升序返回 UTC `BarData`。支持 `Interval.MINUTE`、`Interval.HOUR` 和 `Interval.DAILY`，每页最多 1,000 根，每次最多覆盖 8,000 根，分页请求共享 5 秒预算。空结果为 `[]`，不支持的周期、时间参数错误、上游失败和超时分别报告。其他 Gateway 继续使用各自原生的历史查询能力。沿用 vn.py 基类空实现的 Gateway（如 CTP）通过 RPC 明确返回 `HISTORY_UNSUPPORTED`。

Portfolio 成交首次覆盖跟踪合约的近 24 小时，后续按持久化游标补查。有实时成交但尚未完成对账时可报告 `partial`。完成对账后按是否存在成交报告 `synchronized` 或 `synchronized_empty`。逐合约状态会给出最近的同步结果、覆盖起点及错误。汇总 `initialized` 仅代表全部已跟踪、当前可识别的合约完成当前对账，范围仍受交易所可查询窗口约束。其他 Gateway 可返回 `coverage_not_reported`，并保留其原生 OMS 成交数据和旧查询行为。

## Phase 2 MCP 接入

- `get_bars` 已调用原生 `query_history`。Trading Server 更新后可复用现有调用。后续可将新错误码映射为明确的客户端提示，并提示大窗口分段请求。
- `get_tick` 只读 OMS 缓存。目前线上只读 MCP 禁用了订阅。可从受信任的 RPC 客户端预先订阅。若以后开放 MCP 动态订阅，可由现有订阅工具显式请求，并用 `get_market_data_state` 展示状态。
- `get_trades` 继续兼容网关汇总初始化标记。若要准确展示指定合约的覆盖范围与失败原因，可以同时查询 `get_trade_history_status(gateway, vt_symbol)`。

## 验证记录

2026-12-06 使用独立 vn.py RPC 客户端验证了 OVH 正式实例的原生订阅及 Tick 查询，并在 OVH 隔离实例验证了新代码。

- 实时 BTCUSDT 永续成功收到有效最新价、买一和卖一。重复订阅可用，模拟测试确认原生上游去重及行情 WebSocket 重连恢复。
- 取得真实 1 分钟线 1,005 根、1 小时线 6 根、日线 5 根。验证了跨页、时间范围、UTC+8 请求与 UTC 返回、顺序、上市前空结果和无时区请求报错。
- 真实账户的 BTCUSDT 永续近 24 小时对账返回 0 条，状态为 `synchronized_empty`，汇总 `initialized=true`。真实环境验证使用 REST；已有成交回放、重复推送去重、分页补查、失败和持久化游标恢复由模拟测试覆盖。
- 本地 50 项测试通过，Ruff 通过。IB、CTP 和 Binance Spot 没有使用实盘连接验证新增行为。
- 隔离实例禁用交易与私有 WebSocket，验证后已停止。OVH 正式实例未替换，未发生真实报单、改单或撤单。
