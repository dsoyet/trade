# 架构与必要扩展

```text
Headless CLI / Native Qt MainWindow
                │
           shared Runtime + instance file lock
                │
         MainEngine + EventEngine
          ├─ native OMS (only order/position caches)
          ├─ native CtpGateway
          ├─ native BinanceSpotGateway / BinanceLinearGateway
          ├─ native IbGateway → separately installed IB Gateway / TWS
          └─ CentralRpcApp extends official RpcServiceApp/RpcEngine
                       │ native RpcServer, ZeroMQ REQ/PUB, pickle
                 independent validation clients
                       │
       native MainEngine + RoutedRpcGateway per source gateway
```

没有策略引擎、交易账本、订单协调器、数据库、消息中间件或Web API。实例扩展在应用进程内完成。

## 源码与模块边界

- `config.py`：JSON配置、默认本机绑定、权限布尔类型和设置引用；没有密码内容的示例。
- `bootstrap.py`：在导入vn.py前指定独立`.vntrader`，避免使用用户旧终端数据。
- `service.py`：同一个Runtime供GUI/Headless使用，原生MainEngine初始化、连接任务、文件锁、状态与停止。各网关连接任务分开，最多4个，不阻塞RPC查询。
- `gateways.py`：原生回调观察和最低限度缺口修复，记录查询结束（含空仓）、原始账户/币种、IB账户过滤及币安只读模式检查。
- `safety.py`：公共入口和底层发送入口只读约束、日志脱敏。不是针对恶意本地Python代码的沙箱。
- `rpc.py`：官方RpcEngine扩展；官方事件广播继续使用。增加服务器本地配置连接请求、状态和快照方法。
- `client.py`：小型原生RpcGateway归属适配与验证CLI，不是正式客户端。
- `mock.py`：显式仅用于离线测试的假Gateway，绝不访问经纪商。

## 为什么需要RpcGateway适配

所固定的官方RpcGateway会改写所有数据gateway_name为同一个本地名字，重算账户/持仓/委托/成交ID，并用vt_symbol映射路由；订单ID还按`.`拆分。这会合并不同来源的同币种账户，并丢失带`.`的原生订单ID。

适配仅改变客户端归属和初始化：每个来源对应同名Gateway，保留原始gateway_name、vt_accountid、vt_positionid、vt_orderid、vt_tradeid及AccountData.available；请求显式发往该来源。没有改ZeroMQ协议、重写OMS或重新设计交易对象。

真实Binance 2026.8.5安装包中，现货为`BTCUSDT_SPOT_BINANCE.GLOBAL`，永续为`BTCUSDT_SWAP_BINANCE.GLOBAL`，交割合约保留月份符号和原生后缀。虽然项目网页存在Evo描述，发布包实际导入`vnpy`，按安装包源码和回调测试验证，不按名称猜兼容性。

中央OMS的Contract/Tick仍以vt_symbol为键；若未来两个Gateway发布完全相同vt_symbol，最小检测层拒绝第二来源的冲突合约和Tick，明确WAITING_MANUAL，不默默覆盖。未来同市场多个账户需要单独验证或合约命名约定；本轮不声称已支持任意同标识多账户。

## 快照、事件和重连

标准get_all查询和get_gateway_snapshot在已有EventEngine队列内读取原生缓存，避免遍历同时被改写的dict。PUB事件额外携带进程instance_id和广播序号；仍是vn.py Event对象。

客户端先用PUB探针确认订阅已建立，再读取快照；初始化期间缓冲事件，忽略快照边界以前和旧服务器代次的事件。重查前在客户端EventEngine上清理该Gateway的原生缓存和OffsetConverter，发出eRemoteGatewayReset，再填回快照。其他客户端或Gateway缓存不受影响。自己的业务App未来应处理重置事件，不能假设App自有缓存自动清理。

新服务器代次的数据在客户端完成重查前被标记RESYNC_REQUIRED；不会直接混入旧代次。重查也确认PUB探针，避免REQ先恢复而SUB尚未连接；完成快照后恢复该客户端已经请求的行情订阅。原生RpcClient在REQ超时后可能进入EFSM状态，因此reconnect创建新RpcClient。正常退出利用一个延迟PUB唤醒原生订阅线程；服务已不可达时原生关闭仍可能等待心跳超时（约30秒）。保留这一真实限制，不伪称零等待退出。

此RPC是实时会话缓存与事件流，不是持久历史回放账本。服务重启的数据范围取决于原生Gateway/柜台重新提供的记录。特别是CTP委托/成交依赖原生私有流；Binance原生REST主要初始化当前活动委托，不能冒称返回全部历史成交。后续实盘验收分别记录支持范围。

## 查询完成与零持仓

CTP依据登录/认证回调及资金、持仓查询last；IB依据nextValidId、accountDownloadEnd、positionEnd等；币安依据REST成功回调及独立WS连接证据。事件数量0本身不是空仓证明。

原生CTP对空的最终持仓回调可能提前返回，且原生OMS保留先前持仓对象。本层只在无错误的完整查询结束后，使用原生缓存和原生零持仓事件把此次未出现的旧仓位归零；币安完整持仓响应同样处理。没有按断线或超时清空持仓。零数量对象仍可能留在原生缓存，判断空仓应结合查询完成标记和volume，不以list长度判断。

账户不合并、不换汇，原始market/symbol/exchange、gateway-qualified ID及原始可用资金保持。AccountData额外保留可获得的source_account/source_currency/source_market；币安未提供账户UID时source_account为null，身份域由独立gateway_name区分。缺失币种不猜测。

## 只读与配置变更

默认不连接，连接和交易是分开的两个开关。allow_connections仅控制登录；allow_trading默认为false，即使连接真实账户，也在MainEngine/Gateway及CTP报单动作、IB EClient报撤单、Binance REST/WS发送边界拦截交易。RPC没有任意方法调用、远程设置文件读取或凭据输入接口。

币安持仓模式/保证金/杠杆/划转REST变更始终不在允许列表；用户数据流listen-key生命周期属于连接维护，可用POST/PUT/DELETE，不是交易委托。期货/股票/期权报撤单仍沿用原生Gateway方法，后续用户单独开启交易时不另造执行器。

RPC 仅用于可信本机、专网或 SSH 隧道。原生 pickle 对不可信输入没有隔离边界。Headless 与 GUI 共用同一服务，文件锁阻止同一运行目录被多个进程占用。网关依赖通过安装 extras 选择，服务只导入配置中启用的网关。

## 统一账户交易扩展

binance_portfolio.py 继承官方 Linear Gateway，公共行情复用原生实现；PAPI 私有 REST 和 WebSocket 转成原生 OrderData/TradeData。普通报撤单仍经原生 MainEngine/RPC 路由和只读策略，无额外执行服务。

本地原子 JSON 保存恢复所需的原始委托、成交和 REST 游标，重放进入原生 OMS。恢复范围、未确认订单阻断及账户身份约束见[统一账户文档](docs/BINANCE-PORTFOLIO.md)。
