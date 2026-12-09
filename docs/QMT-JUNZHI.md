# CS89 君智 QMT Gateway

在 CS89 的现有 TradingServer 服务中启用 `QMT_JUNZHI_LIVE`。Aliyun 继续使用既有的 Trading MCP、OAuth 和私网 RPC。君智保留在用户交互式会话，CFQuant 后台与 Trading Server 分别运行在 Windows Service Session 0。

## 固定版本与文件位置

- CFQuant fork 固定到 `f1540c86ec315ab09afbd07e8403c537515e22a8`（0.2.91）。用该提交生成本机的 `CFQ_JUNZHI_LITE.rzrk`。账户绑定和管道信息随模型生成，配置文件和模型包留在部署机器。
- CFQuant 程序、独立 venv 和服务包装器放在 `C:\Program Files\CFQuantJunzhi`。配置、日志、状态和已验证 wheel 放在 `C:\ProgramData\CFQuantJunzhi`。`config\launch.json` 保存 SDK 连接参数，NT SERVICE\TradingServer 只需要读取权限。
- 两个服务使用命名管道和本机回环 TCP。Trading MCP 复用 CS89 的现有 VPC RPC 和 `https://sha.dsoleaf.top/mcp/trading`，保持实盘交易关闭。

## 准备与启动

1. 从固定提交用 HTTPS 准备 CFQuant 源码和 Windows x64 Python 3.13 独立 venv。由 CI 或控制端构建固定提交的 wheel。将 wheel 和依赖的 SHA-256 清单保存在部署 wheelhouse。
2. 用 `scripts/windows/cfquant-junzhi.py prepare --source <固定版本目录> --state <数据目录> --qmt-root <君智根目录> --exports <导出目录>` 生成模型与本地连接配置。首次绑定使用用户已授权的普通证券资金账号。
3. 将同一脚本的 `serve` 子命令配置为 CFQuantJunzhi Windows Service，使用固定版本的 Python 路径，工作目录指向固定源码，日志位于 ProgramData。服务只监听回环，拒绝远端管道客户端。用户手工登录君智，在「模型研究」导入模型，随后在「模型交易」用目标账户以实盘模式启动一个模型。后台通过上游管理命令确认该模型代次，重新连上时重新确认。
4. 在 CS89 调用 `scripts/windows/service.ps1 -Action update -Revision <Trading Server SHA> -ProjectGitConfig <项目配置> -ListenAddress <现有监听地址> -AllowedPeer <现有同 VPC 访问方> -VpcSecurityGroupConfirmed -PreserveFirewall -QmtLaunchConfig <launch.json> -QmtWheelHouse <已验证 wheelhouse>`。如果旧版依赖已经在本机缓存，可加 `-Offline`。先准备好新版本再切换服务，回滚选取之前记录的部署版本和 QMT 配置。

## 运行与核验

- 用启动器的 `status` 和 `check` 子命令分别核对管道注册和真实只读查询。确认 `QMT_JUNZHI_LIVE` 与 `CTP_LIVE` 在同一 RPC 中可见，再查账户、持仓、证券、委托、成交及历史查询。查询不到历史数据时记录原生返回，使用当时数据新鲜度区分前收缓存与实时行情。
- `Restart-Service CFQuantJunzhi` 只重启独立后台，检查模型的两个实例 ID 和君智 PID 保持一致。Trading Server 在网络中断时禁止新交易并重新读取账户、持仓、委托、成交与恢复现有行情订阅。
- `WAITING_MANUAL` 表示后台在线但模型或资金账户数据不可用。检查用户会话登录和策略日志，必要时手动启动已导入模型。`DISCONNECTED` 时先查 CFQuant Service、回环监听和本机配置。交易权限启用与真实验收需单独授权。
- 本接口以份或股为数量单位，价格按合约返回的最小变动单位检验。沪、深映射为 SSE、SZSE；委托及成交按交易所限定原生标识。买卖方向取原生 `m_nOffsetFlag`。限价之外的委托、Post Only 和 Reduce Only 禁用。委托与成交主动推送及实际成交样本需分别验收。
