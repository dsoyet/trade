# Windows CTP 服务

使用 Python 3.13 和 uv，从仓库根目录执行：

```powershell
uv sync --locked --no-dev --extra ctp
Copy-Item config/server.windows.example.json config/server.windows.local.json
uv run --no-sync trading-server doctor --config config/server.windows.local.json
```

将 CTP 登录参数放在仅对服务账户和管理员开放的本机凭据文件，并在配置中引用。模板默认禁止真实登录与交易。确认运行目录、凭据权限及柜台可用后，再安排只读登录验证。保留 RPC 的回环地址，远程客户端可通过 SSH 隧道访问。

后台运行可使用 `scripts/windows/install-task.ps1` 注册 `TradingServer-ReadOnly`。默认以 SYSTEM 运行，使用仓库的虚拟环境和本机配置，拒绝启用交易的配置。通过同目录中的 `start.ps1`、`status.ps1` 和 `stop.ps1` 管理任务。正常退出保留交易所现有委托。

应用日志与状态分别位于运行目录的 `server/server.log` 和 `server/status.json`。状态须与任务及进程是否存活一起核对。任务的 stdout 和 stderr 位于运行目录的 `service/` 下。
