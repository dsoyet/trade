# Strategy v1 · 独立策略授权接口

2026-12-13。生产可开启通道并单独禁止策略执行。无真实报撤验证。

## 边界

- Runtime 仅在 strategy_rpc.enabled 严格为 true 时初始化独立监听器。配置省略或 false 不监听。依赖原有 order_rpc 或 transactional_rpc 交易保护。沿用同一停止文件、全局交易策略和动态账户检查。没有在普通 vn.py RPC 或 MCP 套接字上注册策略方法，没有生成 MCP 逐笔确认。PaperDesk 不在调用链上。
- 从服务端可信配置读取 audience。OVH 模式使用独立 Unix Socket，服务端从 SO_PEERCRED 取得 UID 与 PID，客户端校验服务端 UID。使用受保护的服务目录，socket 只允许指定服务组访问。Windows 仅绑定私网地址并限制来源为可信 Aliyun 主机。两区沿用 Manager 登录会话，由详情页确认本次运行，独立 execution_enabled 开关默认关闭。
- 每个连接只处理一条换行分隔的 JSON 请求。服务端产生 32 字节随机挑战。策略启动时生成仅存于进程内存的 Ed25519 私钥，对协议版本、挑战及完整请求签名。身份包含 audience、实例、运行 ID、策略版本摘要、依赖摘要、公钥和 scope。策略包更新或进程重启后须重新审核。可信启动器必须先核对安装文件，用户在详情页确认本次版本、权限和期限。该机制不提供对恶意 Python 或失陷主机的远程证明。
- register 只能产生待审记录，绑定实际服务身份和原生账户摘要。运行中重新核验交易账户及摘要。IB 和国内网关使用原生账户身份，Binance 额外绑定当前 API 身份的摘要，密钥轮换需重新审核。审核前通过可信渠道对照工作进程的 review.json 与服务端显示的公钥、实例、版本、权限、目标账户、区域、身份和有效期。绝不能仅因收到申请就批准。
- 服务端本机管理员使用 python -m trading_server.strategy_grants 操作受保护的 order-intents.sqlite3。参数顺序为数据库路径、review 或 approve、运行 ID、--expires UTC Unix 秒。review 显示审核内容及摘要，确认无误后 approve 还需 --confirm 与本次内容完全匹配的摘要。revoke 只需数据库路径与运行 ID 作为操作前后参数。Web 决策通过同一策略通道提交，服务端比对待审记录。禁止通过程序自动串联审核和批准。已撤权的运行 ID 不复用。正常停止前客户端请求 retire。失联时检查服务端记录并主动撤权，禁止恢复旧进程密钥。

## 交易与读取

- scope 包含 gateway、account、symbols、permissions 和 rules。读取分别使用 account.read、position.read、order.read、trade.read，读取网关当前账户的授权品种，委托及成交读取是授权范围内的账户视图。账户和持仓要求 live，委托及成交要求相应初始化完成。保留原始时间语义，来源不明确的时间为空。对账使用 operation，仅能访问本次运行自己的请求。
- submit 需对应合约的 types、sides、max_volume、max_total_volume、limit_range。正数传十进制字符串。sides 为方向与开平组合。累计量按本次运行、合约及提交量保守计入，包括未确认和后来撤回的报单，不返还预算。未设置统一交易额度。MARKET 须单独声明，price 与 time_in_force 为空，市价不承诺成交价格。只声明市价时 limit_range 为空。
- 复用 OrderRpc 的意图、审计、原子占用和恢复。Binance Portfolio 使用原生 LIMIT 和 MARKET，Spot 与 IB 复用原有限价适配器。国内使用既有 TradingGuard.parse 和 MainEngine，QMT、CTP 限价。其他组合拒绝。MCP 的限价校验不变。
- cancel 需要独立权限，查验本次运行唯一已记录的提交、当前活跃原生委托、网关、账户、品种及可核验的原生引用或订单键。CTP 会话变化时无法证明归属的结果置 UNKNOWN。不能撤销其他策略、上次运行或手工下达的订单。撤权或停止不撤单、不平仓。
- 业务请求 ID 在运行内唯一，重复请求仅查询历史，冲突拒绝。发送前写入 UNKNOWN，原生交接前再次核验，交接和撤销以同库写事务排序。收到不确定结果时只做 operation 和原生状态核对。未核清的相关 UNKNOWN 阻止继续提交。禁止用新的 ID 重发原意图。部分成交与最终结果按原生事件和查询更新，具体成交量通过委托和成交视图获取。

## 验证

运行 uv run --no-sync pytest -q 和 uv run --no-sync ruff check src tests。tests/test_strategy_orders.py 复用原生 Portfolio 适配器并替换 REST 发送，覆盖交易、委托归属、重复请求、账户切换、权限范围、重启和不确定结果。tests/test_strategy_transport.py 在 Windows 回环和隔离 Linux 中验证私网协议，Linux 另测 Unix 身份。Strategy Server 仓库 tests/domestic_channel.py 使用 ScriptTrader、交易校验器和 QMT 适配器，券商 SDK 为替身。尚未验证实际跨主机网络、真实撮合与国内交易时段行情。

## Web 授权

复用现有 Manager 登录会话。仅在用户确认后提交 decision。Trading Server 复核运行、源码、账户、网关、风险及有效期。OVH 使用本机 Unix Socket，国内只监听私网并限定来源。普通 RPC 和 MCP 不变。execution_enabled 默认关闭，只有明确为 true 且原交易条件通过时才允许执行。停止及撤权不自动撤单或平仓。

## 显式恢复的只读核对

仅签名策略通道支持 reconcile(previous_run)。要求新运行独立获批，旧运行已撤销或到期，同实例、源码、区域、账户指纹与范围，具备持仓、委托及成交读取权限。按当前账户读取实时持仓、已初始化委托及成交，核对该实例跨运行的非终态意图，返回 positions、active_orders、trades、unsettled 四个计数。核对不下单、不撤单、不转移委托所有权。运行器遇到错误、活动委托或未决意图即阻止恢复。旧服务不支持时同样阻止。普通 RPC 和 MCP 不变。
