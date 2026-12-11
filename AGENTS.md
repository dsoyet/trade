# trading-server

通用规则见 [共享交易工程规范](https://github.com/dsoyet/share/blob/main/standards/trading-development.md)。交易审批与幂等逻辑跨 Gateway 复用，原生合约、交易规则与恢复能力在 Gateway 适配器中实现。禁止从老的直通 RPC 绕开授权和意图记录。

- 复用 vn.py 的 MainEngine、EventEngine、OMS、Gateway 和 RpcService。GUI 和无界面服务共用 Runtime 和进程锁。
- 先初始化独立运行目录，再导入 vn.py。保留 RPC 的网关归属、完整委托及成交 ID，以及初始化状态。空缓存可能表示查询尚未完成。
- 自有时间字段使用带时区的 UTC 或明确单位的 Unix 时间戳，超时、行情年龄和租约使用单调时钟。保留原生 Gateway 与 OMS 时间语义，在 RPC 副本上转换为 UTC。仅按已确认的来源时区解释 naive 时间，来源不明时返回空值。新增时间转换应覆盖非 UTC 和夏令时边界。
- 默认禁止连接和交易。自动化测试使用模拟网关、回调替身和离线检查。真实登录、报单和撤单要求本次任务明确授权。
- 凭据、真实订单、运行状态和内部部署信息放在本地忽略目录。提交前检查代码、示例、文档与构建产物，参见 [凭据保管](docs/SECRETS.md)。
- 使用 `uv sync --locked --all-extras` 准备完整开发环境，使用 `uv run --no-sync pytest` 和 `uv run --no-sync ruff check src tests` 做离线验证。服务按角色安装网关。

## 单用户交易授权

本系统只服务一位 OAuth 用户。实盘策略和停止开关覆盖所有已配置、动态发现真实账户并具备原生报撤能力的 Gateway。禁止新增逐 Gateway 或逐账户实盘开关、静态账户授权名单和重复 OAuth 授权流程。报单和撤单均须核验目标账户，并将 Gateway、账户和操作参数绑定到逐笔确认。保留幂等及审计。
