# CS89 君智 QMT 生产验收 · 2026-12-09

验收使用 CS89 上实际登录的君智及证券资金账户。记录均为北京时间。账户标识、认证信息和委托明细省略。挂单和撤单预览没有发送券商请求。

## 生产版本

| 组件 | 提交 | 运行环境 |
| --- | --- | --- |
| CFQuant | `f1540c86ec315ab09afbd07e8403c537515e22a8` | CFQuant 0.2.91，独立 Windows venv 和 `CFQuantJunzhi` 服务。常驻模型在君智桌面会话内运行 |
| Trading Server | `ebec7bbc590c0cf43ee647d765250bf65dc981c5` | CS89 现有 `TradingServer` 服务，`CTP_LIVE` 和 `QMT_JUNZHI_LIVE` 共存 |
| Trading MCP | `ad4c582d326158380955f85892e313e41a5e49f3` | Aliyun 上的既有 OAuth 资源及 Trading MCP unit |
| Nix 配置 | `7577c19c268371c78bf890fc782f6ded84f9d153` | 由 Nix closure 部署 Trading MCP 的 systemd 持久覆盖，Aliyun 系统代次保持原版本 |

## 真实环境结果

| 验收项 | 结果 |
| --- | --- |
| Windows 会话隔离 | Session 0 的 CFQuant 服务与交互式 Session 4 的君智建立了查询和交易上下文的两条命名管道通道。CFQuant TCP 只绑定回环，Trading Server 继续使用原有私网 RPC |
| CS89 QMT 私网 RPC | 账户 1、持仓 1、委托 4、成交 0，初始化完成。查询阶段资金和持仓来源标记为实时 |
| 行情和历史 | CFQuant 直接收到真实 Tick 回调。CS89 和 Aliyun 私网 RPC 查询到证券快照及 241 根分时 K 线。CFQuant 也取得日线样本 |
| 只重启 CFQuant | 管道后台 PID 从 1412 变为 4260。QMT 经 `DISCONNECTED` 和初始化后回到 `READY`，同一君智进程及两个模型通道实例恢复。CTP 全程为 `READY`，Trading Server PID 保持一致 |
| Trading Server 更新重启 | 君智会话及模型保留，两个网关恢复。部署期间 Trading Server RPC 和 CTP 连接短暂中断 |
| 君智退出并重新登录 | 退出期间 QMT 报 `WAITING_MANUAL` 和 `QMT_MODEL_OR_ACCOUNT_UNAVAILABLE`，CTP 保持 `READY`。用户手动登录后，Lite 自动启动，新君智进程 PID 2368 的两个管道通道重新注册，15:50:45 QMT 回到 `READY`。用户手动停止后再次观察到 `WAITING_MANUAL`，恢复启动后在 15:51:39 通过正式 OAuth MCP 确认两个网关均为 `READY` |
| Aliyun VPC | 直接访问 CS89 私网 RPC 验证了两个网关的数据归属。QMT 限价委托预览与已有活动委托的撤单预览返回有效，交易提交关闭 |
| [Aliyun 正式 OAuth MCP](https://sha.dsoleaf.top/mcp/trading) | 匿名请求返回 401。经现有 OAuth 连接查询到两网关、QMT 能力、真实账户及持仓、委托及成交列表、合约。证券快照在收盘后返回 `stale`，14:30 至 15:00 返回真实 1 分钟 K 线 31 根 |

## 覆盖边界

- 实盘下单和撤单处于禁用状态。委托、成交主动推送以及非空成交明细仍需在获得真实样本后验收。
- 公网 OAuth 连接器当前会话的工具目录尚未列出新增的权限查询和两种预览。公网工具调用待验证，预览的真实数据验证发生在 CS89 与 Aliyun 私网 RPC。
- 当前合约列表来自部署配置中的三个证券。券商合约信息中的产品分类字段未返回有效值，ETF 在 vn.py 中暂用通用证券分类。价格使用原生最小变动单位，数量按整数股或份处理。个券申报手数及价格笼子仍须由券商确认。

部署、启动、恢复与故障处理见 [CS89 君智 QMT Gateway](QMT-JUNZHI.md)。只读 RPC 验收脚本见 [verify_qmt_rpc.py](../scripts/verify_qmt_rpc.py)。
