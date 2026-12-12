# 行情与成交查询

## 时间规范

`TickData.datetime` 是行情事件时刻。`TickData.localtime` 是 Gateway 产生 Tick 时的本机时钟读数。`market_state.received_at` 记录 Trading Server 收到报价的时间，`requested_at` 和 `queried_at` 分别是订阅和查询时刻。`last_tick` 是 Gateway 最近发出 Tick 的时刻。各自记录的位置不同，允许存在网络和事件队列延迟。

保留 vn.py Gateway 和 OMS 中的原生对象。RPC 查询和事件发布使用副本，把明确来源的时间转换为 UTC。Binance 现货及 USD-M 使用进程的 IANA 时区解释刚生成的本机时间，遇到夏令时回拨歧义时以同时记录的 UTC 时刻消歧。来源不明或无法消歧的时间返回空值，例如从 IB `orderRef` 恢复的无时区委托时间。Windows 可以使用本机时区，Linux 推荐 UTC，应用也支持使用其他系统时区。

K 线区间沿用请求的真实时刻，按 UTC 开盘时间排序。Portfolio 成交时间和 `coverage_start_ms` 使用 Unix 毫秒，游标是交易所成交 ID。`recorded_at`、各类 `*_at` 和 `last_success_at` 是带偏移的 UTC 时间字符串。`age_seconds`、租约 TTL、对账间隔和等待预算以单调时钟计算。确认时间字段或时区来源发生变化后，再制定单独的数据迁移方案。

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

查询未跟踪的 Portfolio 合约时可先调用 `client.track_trade_history(gateway, vt_symbol)`，然后轮询状态。它会持久化跟踪范围。每个 Portfolio Gateway 最多显式新增 16 个合约，相邻新增请求至少间隔 5 秒。已有成交、委托和游标所确定的范围继续对账。

自动查询应调用 `acquire_market_data(gateway, vt_symbol)`，取得 `lease_id` 后读取 `get_market_data_state`，并调用 `release_market_data(lease_id)`。相同合约的并发租约共享一个上游订阅。默认每个 Gateway 16 个受管理合约，全局 128 个租约，未释放租约 30 秒后到期。`market_data` 配置可调整 `max_symbols_per_gateway`、`max_leases` 和 `idle_seconds`。

Binance 现货和 USD-M 使用 vn.py 的订阅和重连逻辑，最后一个租约释放时请求上游取消，并从重连清单移除。`release_requested` 代表已处理本地释放及向活动连接发送取消请求，不等待交易所确认。其他 Gateway 优先使用其原生 `unsubscribe`。不提供上游取消的 Gateway 默认拒绝临时自动订阅。受信客户端若显式使用第三个参数 `False`，可获取受限租约，释放结果为 `retained_unsupported`，仍计入该 Gateway 的合约上限。旧 `subscribe` 继续供长驻 RPC 客户端使用，并保持固定订阅直至进程退出。

Portfolio K 线接受带时区的半开区间 `[start, end)`，按开盘时间升序返回 UTC `BarData`。支持 `Interval.MINUTE`、`Interval.HOUR` 和 `Interval.DAILY`，每页最多 1,000 根，每次最多覆盖 8,000 根，分页请求共享 5 秒预算。空结果为 `[]`，不支持的周期、时间参数错误、上游失败和超时分别报告。其他 Gateway 继续使用各自原生的历史查询能力。沿用 vn.py 基类空实现的 Gateway（如 CTP）通过 RPC 明确返回 `HISTORY_UNSUPPORTED`。

Portfolio 成交首次覆盖跟踪合约的近 24 小时，后续按持久化游标补查。有实时成交但尚未完成对账时可报告 `partial`。完成对账后按是否存在成交报告 `synchronized` 或 `synchronized_empty`。逐合约状态会给出最近的同步结果、覆盖起点及错误。汇总 `initialized` 仅代表全部已跟踪、当前可识别的合约完成当前对账，范围仍受交易所可查询窗口约束。其他 Gateway 可返回 `coverage_not_reported`，并保留其原生 OMS 成交数据和旧查询行为。

## Phase 2 MCP 接入

- `get_bars` 已调用原生 `query_history`。Trading Server 更新后可复用现有调用。后续可将新错误码映射为明确的客户端提示，并提示大窗口分段请求。
- 新版 `get_tick` 可通过受限租约按需订阅，读取后释放。仍可从受信任的 RPC 客户端维护长驻订阅。
- `get_trades` 继续兼容网关汇总初始化标记。若要准确展示指定合约的覆盖范围与失败原因，可以同时查询 `get_trade_history_status(gateway, vt_symbol)`。

## 验证记录

2026-12-06 使用独立 vn.py RPC 客户端验证了 OVH 正式实例的原生订阅及 Tick 查询，并在 OVH 隔离实例验证了新代码。

- 实时 BTCUSDT 永续成功收到有效最新价、买一和卖一。重复订阅可用，模拟测试确认原生上游去重及行情 WebSocket 重连恢复。
- 取得真实 1 分钟线 1,005 根、1 小时线 6 根、日线 5 根。验证了跨页、时间范围、UTC+8 请求与 UTC 返回、顺序、上市前空结果和无时区请求报错。
- 真实账户的 BTCUSDT 永续近 24 小时对账返回 0 条，状态为 `synchronized_empty`，汇总 `initialized=true`。真实环境验证使用 REST；已有成交回放、重复推送去重、分页补查、失败和持久化游标恢复由模拟测试覆盖。
- 本地 50 项测试通过，Ruff 通过。IB、CTP 和 Binance Spot 没有使用实盘连接验证新增行为。
- 隔离实例禁用交易与私有 WebSocket，验证后已停止。OVH 正式实例未替换，未发生真实报单、改单或撤单。

## Binance 合约冷订阅

双边盘口可以作为冷订阅的第一笔可用报价。market_state.quote_source 标明本次新鲜度证据来自盘口或 ticker。盘口时间采用交易所事件时间，最新成交价由 ticker 单独提供，两者可以不同步。标记价格和 K 线更新不会刷新报价新鲜度。received_at 是本地接收时刻，过期判断同时考虑交易所事件时间和单调时钟。释放后重新订阅或连接恢复需要新的报价证据。
