# Binance 统一账户 PAPI 适配

使用 BinanceLinearGateway 的合约和行情，复用 vn.py 的 OMS、事件与 RPC，扩展 PAPI 普通 U 本位订单。

## 已实现

- PAPI POST/DELETE /papi/v1/um/order：限价 GTC、IOC（FAK）、FOK、可选 GTX，以及市价；止损/条件/算法单不在本次适配范围。
- GET 普通活动委托、单笔查单、U 本位成交补查、账户权益、全量持仓与持仓模式。明确区分单向和双向，双向必须指定 OPEN/CLOSE；单向平仓发送 reduceOnly。不会切换账户模式或杠杆。
- PAPI listenKey 创建、每 25 分钟保活、失效更新；wss://fstream.binance.com/pm/ws/ 私有推送。只处理 fs=UM 的订单/成交；不将币本位事件混入 U 本位。
- 私有委托/成交使用原生 OrderData/TradeData 广播；账户变更触发全量查询，避免用局部推送替换统一账户权益。15 秒定时对账继续保留。
- 数量步长/上下限、价格跳数/上下限、最低名义金额、可选合约白名单及单笔数量/名义金额上限。市价单不能用于设置了本次名义金额上限的测试配置。
- REST 单工作队列、单请求 10 秒超时、查询去重。工作池与 WebSocket 正常关闭并等待退出。

## 只读开关与启用交易

默认仍只读。只有全局 allow_trading=true 且该网关 enable_trading=true 才能交易；初始化完成、私有流连接、持仓模式明确、无未确认委托后才接受新单。撤单不以行情就绪为前提。底层只允许 PAPI 普通订单 POST/DELETE，账户修改与批量撤销接口继续禁用。

从 config/server.portfolio.example.json 复制本机配置。真实交易按当次授权启用，测试后恢复只读。

## 标识及恢复规则

- 本地 orderid 为“交易所合约:clientOrderId”，tradeid 为“交易所合约:成交ID”；完整 vt ID 仍包含 gateway_name。原始交易所 ID 保留于 extra。
- 发单前先将客户端委托号及 PENDING 意图写入 runtime/.vntrader/portfolio-<gateway_name>.json，原子替换文件；REST/WS 回报继续更新。该文件仅用于恢复原生缓存，不是新的 OMS。
- 请求超时、未知服务端结果或查不到订单时保留不确定状态，只使用原客户端号查单，禁止自动重发及新开订单。不根据活动委托列表中消失就推断撤单。
- 重连/重启先重放本地已记录委托和成交，再补查未终结委托、活动委托、资金、持仓和已跟踪合约成交。委托终态与累计成交量不被较旧回报回退；WS 和 REST 成交按合约+成交ID去重。
- 初次成交补查覆盖已跟踪合约最近 24 小时，之后从持久化 REST 成交游标分页补查（每页 1000，分页边界可重复读取以去重）。不声称自动下载全账户全部历史；未跟踪、超出交易所保留期或没有返回的记录仍需另外查询，不能伪造终态。
- 恢复文件绑定 API Key 的 SHA-256 身份摘要，凭据变化导致不匹配时拒绝混用旧记录。更换 Key 即便属于同一账户，也需人工核对后迁移恢复文件。
- RPC 状态增加 trading_enabled、trading_ready、uncertain_order_count、trade_history_scope 与 trade_history_synced_symbols。trades_initialized 仍不表示全账户所有合约的历史已完整下载，应使用声明的范围与已同步合约集合。

## 权益与持仓口径

- PORTFOLIO_USD 是整个统一账户 USD 汇总，不能与现货/U 本位钱包余额重复相加。
- balance=accountEquity（抵押折算后）；extra.actual_equity_usd=actualEquity（未应用抵押率）。available 原样保留 totalAvailableBalance，缺失则标明 unavailable，验收 JSON 为 null；允许负值。
- frozen 仅兼容原生展示，为 max(balance-available,0)，不是交易所实际冻结量。初始与维持保证金单列。
- 持仓覆盖 U 本位；数量是 positionAmt 的标的数量，不是国内期货手数。LONG/SHORT 分别保留，BOTH 用有符号净仓。
- 原始 updateTime 可能是上次持仓变动时间，接收时间另存。REST 各接口并非同一瞬间的原子柜台快照；失败保留旧数据及时间，不把失败当作空仓。

## 本地验收范围

历史本地验收覆盖通过 RPC 发出普通限价单、撤单、成交回报和状态恢复。目标部署应重新验证只读连接与对账。
