# trading-server — 中央交易服务器 Phase 1

基于社区版 vn.py 的中央交易服务器，复用 MainEngine、EventEngine、OMS、官方 Gateway、RpcService 和原生 Qt 界面。

币安 Portfolio Margin 资金流水的同步和 RPC 接口见 [Account income ledger](docs/INCOME-HISTORY.md)。

已完成离线回归以及 CTP、IB、Binance 现货和统一账户的独立连接验证。各网关的验收范围及待测事项见[验证说明](docs/ACCEPTANCE.md)。

## 安装与启动

使用 Python 3.13 和独立的 `.venv`。按主机角色从 `uv.lock` 安装依赖。

| 角色 | 安装 | 示例配置 |
| --- | --- | --- |
| Linux（Binance、IB） | `uv sync --locked --no-dev --extra binance --extra ib` | `config/server.linux.example.json` |
| Windows（CTP） | `uv sync --locked --no-dev --extra ctp` | `config/server.windows.example.json` |
| Windows 开发及完整测试 | `uv sync --locked --all-extras` | `config/server.example.json` |

将对应示例复制为所用主机的 `*.local.json` 后再启动。下面用 `server.local.json` 示范。当 `allow_connections=false` 时可以不配凭据做离线检查。

```sh
uv run --no-sync trading-server doctor --config config/server.local.json
uv run --no-sync trading-server run --config config/server.local.json
```

IB API 10.45.1 由 uv 从锁定的发行地址下载并校验 SHA-256。源码仓库只保留[来源和校验记录](vendor/ibapi-source.json)。凭据按[保管说明](docs/SECRETS.md)分别放到对应主机。

GUI调试模式使用完全相同的Runtime和配置：

```powershell
uv run --no-sync trading-server run --config config/server.local.json --mode gui
```

两种模式共用runtime文件锁，不能同时运行同一实例。GUI为vn.py原生MainWindow及RpcService管理器；RPC地址由server配置决定，管理器不能改成通配地址。GUI连接对话框也受连接/交易权限限制。建议两种模式都通过配置引用同一设置文件；GUI临时手填的原生连接设置仅供当前调试，不会自动改写server配置引用文件。

## 配置和顺序登录

`config/server.example.json`说明网关名称、kind、enabled、auto_connect、setting_file、RPC地址、日志级别、运行模式和权限。相对路径按server配置文件所在目录解析，支持`${ENV_NAME}`。`enabled=false`不实例化该Gateway；其他Gateway不受影响。IB账户名必须显式设置，避免原生默认选择某个子账户。

后续每次只验证一个Gateway：

1. 仍保持`allow_trading=false`；只将`allow_connections=true`。
2. 确认所选网关的setting_file；其他网关`auto_connect=false`。
3. 重新启动服务；使用下述RPC命令明确请求连接。也可仅为所选Gateway设置`auto_connect=true`。
4. 查询状态，等待认证、账户、持仓查询结束；订阅合约验证行情。`accepted=true`只代表连接任务提交，不代表登录成功。

```powershell
uv run --no-sync trading-rpc-check --gateway CTP_LIVE --connect-gateway CTP_LIVE --seconds 20
uv run --no-sync trading-rpc-check --gateway CTP_LIVE --subscribe c2701.DCE --seconds 5
```

合约示例仅说明格式，须选择当时实际有效合约。币安示例：`BTCUSDT_SPOT_BINANCE.GLOBAL`和`BTCUSDT_SWAP_BINANCE.GLOBAL`；IB支持原生ConId或`AAPL-USD-STK.SMART`等格式，订阅时由原生Gateway请求合约详情。不可仅凭缓存数量0断言空仓；需要`positions_initialized=true`等完成证据。

多个网关使用稳定名称：`CTP_LIVE`、`BINANCE_SPOT_LIVE`、`BINANCE_LINEAR_LIVE`、`IB_LIVE`。每个未来账户需独立名称。不同账户资金/币种不汇总换算。

## RPC测试客户端

REQ默认`tcp://127.0.0.1:4101`，PUB默认`tcp://127.0.0.1:4102`。测试客户端使用官方RpcClient和RpcGateway的小型归属适配，每个远端Gateway在客户端有对应的原始名称。

```powershell
uv run --no-sync trading-rpc-check --gateway CTP_LIVE --gateway IB_LIVE --seconds 5
uv run --no-sync trading-rpc-check --gateway BINANCE_SPOT_LIVE --gateway BINANCE_LINEAR_LIVE --subscribe BINANCE_SPOT_LIVE=BTCUSDT_SPOT_BINANCE.GLOBAL --seconds 5
```

可以从两个独立终端同时运行。CLI只提供查询、订阅及明确连接请求，没有报撤单命令。服务端仍保留原生交易RPC方法，但默认在多层实际拦截。`get_server_status`查询状态、`get_gateway_snapshot(name)`返回原子缓存快照及初始化证据、`connect_gateway(name)`异步连接服务器本地引用配置，不接收远端密码。

原生RPC使用pickle，不是安全的公网协议。仅允许本机；跨机时使用SSH隧道或私有VPN。配置`trusted_network=true`才可绑定明确私网IPv4，不允许`*`、`0.0.0.0`或公网IP。可信RPC调用者实际上属于同一权限域，不向不可信客户端开放。

[行情与成交查询](docs/MARKET-DATA.md)提供独立 RPC 客户端示例、同步范围和 OVH 验证结果。

## 停止、重连及状态

```powershell
uv run --no-sync trading-server status --config config/server.local.json
uv run --no-sync trading-server stop --config config/server.local.json
```

也可在Headless控制台按Ctrl+C或关闭GUI。stop只写当前instance_id的停止请求，Runtime退出时关闭RPC、等待连接任务并关闭原生Gateway，不撤销交易所委托。停止后检查进程退出、`stopping=true`、`rpc_active=false`和网关`STOPPED`。status.json是最后记录，单凭其存在不证明进程活着。

日志：`runtime/server/server.log`，按10MB轮转；原生运行文件在`runtime/server/.vntrader/`。状态：`runtime/server/status.json`。不输出原始设置、签名HTTP请求或敏感SDK异常；日志保留静态错误类别。秘密文件放`secrets/`或项目外，本地配置/运行目录均忽略提交。

状态有DISABLED、NOT_CONNECTED、CONNECTING、NETWORK_CONNECTED、AUTHENTICATED_INITIALIZING、READY、DISCONNECTED、AUTHENTICATION_FAILED、WAITING_MANUAL、STOPPED；附带账户/持仓查询完成、REST/WS相关证据及最后Tick时间。READY是所述账户初始化证据，不保证每个合约都有最新行情、盘口权限或所有历史委托。

断线优先使用各Gateway原生恢复能力。已连接或仍有币安原生连接运行时不重复启动一组连接；更换币安凭据/代理后重启服务。CTP/IB可按原生能力重新连接。客户端服务器重启后先重新快照恢复；遇到`RESYNC_REQUIRED`调用`query_all()`，如REQ已超时则调用`reconnect()`创建新RpcClient。测试客户端重新启动也会恢复。不会在数据归属不明时猜测路由。

## IB Gateway和币安准备

币安现货和U本位默认共用`secrets/binance.json`，在同一文件填写API Key、API Secret和可选代理；两个网关的 setting_file 可引用该文件。无真实凭据的模板见`config/binance.example.json`。日后需要不同Key时，也可以分别指定不同文件。

需要 IB 的主机应从官方页面取得对应操作系统的 IB Gateway，由操作人完成登录和二次验证。启用 Socket API，由操作方按使用场景设置 IB Gateway 的原生 Read-Only，并确认端口和 Client ID。 [IB Gateway 安装](https://us1.interactivebrokers.com/en/trading/ibgateway-latest.php?menu=B) · [IB API 配置](https://ibkrcampus.com/campus/trading-lessons/installing-configuring-tws-for-the-api/)

币安API设置见`config/binance.example.json`，不要开启提现权限。U本位连接前仅GET检查单向持仓和逐合约CROSSED保证金配置；双向或ISOLATED会停在WAITING_MANUAL。程序不会帮你切换模式、保证金或杠杆。代理通过Gateway原生Proxy Host/Port配置，REST兼容性检查使用相同代理。当前两个币安类型均可引用 secrets/binance.json。未知/拒绝/超时均停止连接，不能绕过检查。

## 测试与文档

```powershell
uv sync --locked --all-extras
uv run --no-sync pytest -q -W error::pytest.PytestUnhandledThreadExceptionWarning
uv run --no-sync ruff check src tests
```

[架构](ARCHITECTURE.md) · [环境与兼容性](docs/ENVIRONMENT.md) · [验收与未完成项](docs/ACCEPTANCE.md) · [本项目工作规范](AGENTS.md)

币安现货验收见 [现货报告](docs/BINANCE-LOCAL-ACCEPTANCE.md)；统一账户需使用 PAPI，而非普通 Linear 网关。


## Binance 统一账户接入

`binance_portfolio` 使用 PAPI 查询、接收私有事件和恢复委托状态。程序默认只读，真实交易需全局 `allow_trading` 和网关 `enable_trading` 同时启用。 [统一账户设计和边界](docs/BINANCE-PORTFOLIO.md)

Windows CTP 后台任务的管理说明见[Windows 部署](docs/DEPLOY-WINDOWS.md)。
