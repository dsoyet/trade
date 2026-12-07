# OMS 持久化账户和持仓

Trading Server 为每个已配置网关分别保存最近一次完整账户、持仓数据。账户和持仓各自独立更新。CTP 匹配有效请求及成功结束回执，IB 使用已配置账户的完整下载通知，Binance 使用成功且匹配当前会话的账户或持仓响应。完成同步后的 IB 和 Binance 现货可接收原生流增量。未经确认、失败或过期请求的结果不会替换可信快照。

SQLite 由后台线程读写。每次事务原子替换一个网关的一张表，数据包含格式版本、数据时间、持久化时间、记录数和柜台提供的交易日。服务以当前运行目录下的 `oms-snapshot.sqlite3` 为默认路径，配置可用 `oms_snapshot_path` 指定文件。请为每个实例使用独立文件和权限受限的父目录。

| 节点 | 默认文件 |
| --- | --- |
| Windows CS89 | `%ProgramData%\TradingServer\data\oms-snapshot.sqlite3` |
| OVH | `/var/lib/trading-server/runtime/oms-snapshot.sqlite3` |

进程启动会后台校验已存记录。数据库损坏或遇到未知版本时记录错误，并继续提供可信实时视图。版本回滚会保留该文件。旧程序仍可启动，重新部署支持快照的版本后可继续读兼容记录。数据库包含敏感金融数据，备份时使用一致的 SQLite 在线备份或在服务停止后复制，限制访问。Linux 使用专用服务账号和私有状态目录，Windows 沿用独立服务身份和 data 目录 ACL。

`get_gateway_snapshot` 的 `account_positions` 提供新增的查询视图。原生账户、持仓数组和交易 OMS 沿用现有定义。返回状态为 `live`、`cached` 或 `unavailable`，此状态与网关连接状态分别判断。`data_at` 是所返回数据的更新时间，`snapshot_at` 是成功落盘的时间，`recorded_at` 是本次系统状态读取时间。没有可靠交易日时返回空值。历史账户和持仓仅用于查询，启动时不会写回交易 OMS 或发出历史业务事件。

委托、成交与行情数据继续使用既有逻辑。服务状态中的 `oms_snapshots` 可查看持久化健康状态和每张表的可用性。
