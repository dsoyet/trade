# Strategy Server · 隔离授权实验接口

Phase 3B 仅增加可选的 trading_server.strategy_sim 模块和离线测试。正常 Runtime、CLI、MockGateway、CentralRpcEngine、OrderRpc、Trading MCP 与生产配置均不导入或自动启用该模块。没有新增 RPC 方法、网络监听、交易开关或生产数据库迁移。

## 调用约定

隔离宿主创建 Runtime 后显式构造 PaperDesk(runtime, path, control, inspect_run)，在模拟服务进程中串行调用 pump()。要求唯一网关的实际类为 MockGateway、allow_trading 为假。使用模拟订单簿直接发布 vn.py 委托、成交、持仓回调，不调用原生 send_order 或 cancel_order。不要在交易服务生产进程中加载。

- path 为专用 SQLite 文件，inbox 是单机实验队列，grants、requests、orders、audit 分别保存授权、请求、模拟回执与审计。只支持单个服务端写入交易状态。跨进程共享可信本机文件，不能用作隔离不受信进程的生产协议。
- control 为实验启动器向 Manager 和模拟服务分发的随机 32 字节会话密钥。策略只收到按运行 ID 派生的请求密钥。sign 对规范化 JSON 做 HMAC-SHA256。inbox 写入 body 和 mac，按 seq 读取 result。不得将密钥放入请求或审计。
- inspect_run(run, executing) 由受信宿主核对源码、依赖、声明、进程及停止状态，返回绑定证据或 None。服务在批准、巡检及交易执行时核对证据与签名，并实时检查账户快照及合约归属。
- approve 绑定不可复用的 32 位十六进制 run 和 spec（binding、scope），返回 APPROVED。revoke 使原授权不可用，返回 REVOKED。仅控制端可签署。模拟应用使用秒级 Unix 截止时间。
- buy 需要 run、nonce、action、gateway、account、symbol、deadline、整数 price 和 qty。cancel 以完整 oid 代替价格和数量。只支持限价买入和本实例可证明归属的撤单。成功返回完整委托 ID，拒绝返回原因码。相同运行 ID 和 nonce 绑定完整报文，冲突返回 ID_CONFLICT。
- 先持久化 UNKNOWN 再执行。重启时按运行 ID 和请求号核对模拟回执，有确证才恢复结果。无确证时继续冻结同账户、同网关、同品种的后续请求。未派发队列不重放交易，撤权保留。模拟挂单只在提交时判断价格，无后续撮合、部分成交或真实资金结算。

复现使用 uv run --no-sync pytest -q tests/test_strategy_sim.py tests/test_order_rpc.py tests/test_rpc.py。测试中的网关名沿用本地 fixture，实际类型始终为 mock。
