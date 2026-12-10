# CS89 君智 OMS 与 OAuth 交易

## 委托与成交

- QMT 使用已绑定账户的原生 `order`、`deal` 查询。查询保留 `None` 与空列表的区别，同时验证账户及委托、成交标识。带成交数量的今日委托需要有对应原生成交明细，才声明当日成交同步完整。
- 完整委托快照覆盖当前活动委托集合。请求发出后到达的推送保留。失败、缺行或无法解析的快照不覆盖；其他网关沿用各自的原生委托生命周期。QMT 普通证券的当日委托在已知交易日收盘后从活动集合排除，历史保留原始状态并附 `lifecycle_state=EXPIRED`。
- `oms-snapshot.sqlite3` 保存原生订单最新版本、已观察到的状态变更和原生成交记录。成交以网关、账户、交易日及交易所限定的原生成交编号去重。柜台原生成交查询覆盖当日，本地查询可返回已归档的早期成交。停机期间未从柜台取得的数据无法追补到已关闭的交易日。
- QMT 的 `READY` 表示账户和持仓初始化，`trading_ready` 还要求交易启用及近期完成委托、成交同步。每张业务表有独立的初始化及时间证据。命名管道重连时会重新读取全量；CFQuant 和常驻模型沿用既有部署。

## 交易权限和确认

请求沿用 Aliyun 正式 Trading MCP。Authelia 核验 issuer、audience、OAuth 客户端和 token；MCP 校验允许交易的 OAuth subject 以及独立的 `order:preview`、`order:submit`、`order:cancel` scope。用户在确认完整预览之后才执行对应的 `send_order` 或 `cancel_order`。该调用需要同一个预览 ID、摘要和显式确认。

MCP 和 CS89 通过现有私网 RPC 传递请求。主机间凭据用于认证内部调用，用户在 MCP 内确认。CS89 再核对绑定账户、允许的 OAuth subject、原生合约和当前网关状态。旧的直接变更 RPC 在交易路由启用时拒绝。预览和执行都保持本地验证，执行意图优先持久化，结果未知通过原生订单查询核对。

部署的交易策略只绑定 CS89 的 `QMT_JUNZHI_LIVE` 和已授权身份。合约按证券代码即时查询，支持 `SSE`、`SZSE`、`BSE`，搜索也识别君智使用的 `SH`、`SZ`、`BJ` 后缀。首次开通时的标的名单、单笔股数与金额上限和固定申报手数已移除。最小报价变动取原生合约元数据，买卖资格、原生申报单位、价量边界和实际受理由券商和交易所判断。资金及可卖量继续使用绑定账户的实时快照核验。

## 部署与恢复

Windows 使用 [service.ps1](../scripts/windows/service.ps1) 的 `-QmtTradingPolicy` 和 `-QmtTradingWheelHouse`。主机策略由管理员写入受限目录，关联已验证的账户和 OAuth subject，后端依赖使用带哈希清单的离线 wheel。策略和服务凭据只保存在受控主机。

Aliyun 由 Nix 声明 MCP、专用 OAuth 客户端 scope 和资源元数据。现有 OAuth 交易部署升级可运行 Nix 仓库的 `scripts/update-aliyun-trading-mcp.sh <已构建的 Aliyun Nix 闭包>`，保持其他服务及认证配置。若需暂停实盘，按正常 Windows 发布流程切回已有的只读部署记录，同时取消该资源的交易 scope。保留 SQLite 成交归档和操作审计。

## 2026-12-10 生产验收

CS89 使用 Trading Server `45037898e9c861dd92fffd517e7ca0066c9acc63`、Trading MCP 后端守卫 `bf6d4196f23ec075f9fabbf623ddab40f099083d` 及现有 CFQuant `f1540c86ec315ab09afbd07e8403c537515e22a8`。Aliyun 使用同一 Trading MCP 提交，配置基线来自 Nix `589fbcd660443a68d1cca0dc03877f0bae70c63a`。Aliyun 局部切换 MCP 和指定的 OAuth 客户端及资源配置，切换脚本已同步至 Nix `9d1246acc33ceb7fc894dd58e285630f348e15f0`。

- 旧 OMS 中 5 条委托在重启前迁移到 SQLite。重启后再次读取 5 条，活动委托 0 条，其中 1 条原来仍显示活动的历史委托标记 `EXPIRED`。原柜台状态未改写。
- 柜台原生 `deal` 返回 `511360.SSE` 逐笔成交。北京时间 10:21:02 卖出 20,500 份，成交价 114.269 元，存在原生成交和委托编号以及原生佣金字段。目标证券的当前持仓为 0，资金和持仓视图均为实时。
- QMT 与 CTP 都回到 `READY`。QMT 启用交易，`trading_ready=true`；后端变更只允许 `QMT_JUNZHI_LIVE`。限价预览通过，无活动委托时撤单预览拒绝。旧直接报单 RPC 被拒绝，实盘执行审计表为 0 条。
- 单独重启 CFQuant，Trading Server 进程保持一致，CTP 全程 `READY`。QMT 进入 `DISCONNECTED` 后恢复两条管道、交易就绪和成交同步。公网 OAuth MCP 随后仍返回同一笔成交，没有重复记录，含交易日和原生佣金字段。
- 公网 OAuth 资源公布全部三个交易 scope。11:34 的 Authelia 授权记载已向同一用户授予这三个 scope。Aliyun 使用部署代码和真实 CS89 RPC 完成 MCP 工具目录及预览验收，结果为 `AWAITING_CONFIRMATION`。该测试的认证在进程内使用测试替身，另外核对了缺 scope、非绑定主体、无显式确认及无活动委托均被拒绝。当前 ChatGPT 会话仍显示旧工具目录，未用公网 OAuth 令牌调用新的交易工具。
- 已验证成交链路为原生查询和轮询补偿。本次部署期间没有新委托可用来独立验收原生委托和成交推送，也没有正向撤单预览样本。
- 自动化测试覆盖明确确认、跨主体拒绝、重复执行与超时核对。Trading Server 91 项测试通过，Trading MCP 36 项测试通过。Ruff 通过，Aliyun NixOS 构建通过。

## 2026-12-10 动态合约与原生规则升级

Trading Server `74b114cd30c2b6ba23d4281be729b502c44afd31`、Trading MCP `0b5c605452d933e0192e1664e0c5b86f52a11526`、Aliyun Nix `71405fb5fa3f94d8415d71868ae1a6b410acf1b1`。

- Windows 服务冷启动时合约数为 0。生产 RPC 动态加载 `510300.SSE`、`159915.SZSE`、`920002.BSE`，同时验证无效代码 `999999.SZSE` 未返回合约。
- 使用此前未配置的 `510300.SSE` 测试限价预览。QMT 报告交易开启且就绪，交易执行记录保持 0 条。
- 正式 OAuth MCP 按需查到 `588000.SSE`，使用君智后缀搜索到 `159919.SZSE` 和 `920002.BSE`。最终 QMT 和 CTP 均为 `READY`。Aliyun 局部更新 Trading MCP unit，沿用在用的 OAuth 与 Caddy 配置。
- 自动化覆盖超过旧上限的 QMT 预览和确认、跨会话重试保护，以及其他网关沿用原上限。Trading Server 92 项和 Trading MCP 38 项测试通过，Ruff 检查与 Aliyun NixOS 构建通过。
