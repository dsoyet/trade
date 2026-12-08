# CS89 Windows CTP 部署

CS89 使用与 OVH 同源的 Trading Server。服务 `TradingServer` 以虚拟账号 `NT SERVICE\TradingServer` 运行，仅启用 `CTP_LIVE`，全局和网关交易开关均关闭。

部署脚本按 Git SHA 通过 HTTPS 获取源码，在机器级 Program Files 下存放版本化源码、Python 和依赖。生产依赖从 `uv.lock` 安装，仅启用 CTP extra。ProgramData 下的 TradingServer 目录按配置、业务数据、日志、SOPS 密文、缓存与部署记录分开划分。vn.py 工作目录由 `bootstrap.prepare` 指向 ProgramData 的 data 子目录。WinSW 启用延迟自动启动、两次故障重试和日志轮换。

## 首次部署

管理员使用已获授权的部署文件执行以下命令。Git 配置应为项目级配置，通过明确路径传入。CS89 的 age 私钥保留在 ProgramData 的 `sops\age\keys.txt`。新版本 CTP 密文的唯一接收者是 CS89，服务进程直接把 SOPS 解密结果读入内存。对应机器身份备份集中在 Share Vault，恢复由获授权的控制端处理。

```powershell
.\service.ps1 -Action install -Revision <完整SHA> -ProjectGitConfig <项目git配置> `
  -EncryptedSettings <CTP密文路径> -ListenAddress 172.21.11.246 `
  -AllowedPeer 172.21.11.245 -VpcSecurityGroupConfirmed
```

安全组应仅允许上海 NixOS 私网地址访问 TCP 4101 和 4102。确认规则后才启用 VPC 监听。Windows 脚本同时创建同范围的 Windows 防火墙规则，保留现有防火墙配置文件状态。

## 运行和回滚

```powershell
.\service.ps1 -Action status
.\service.ps1 -Action verify
.\service.ps1 -Action restart
.\service.ps1 -Action rollback
```

更新使用 `-Action update` 并明确指定 Git SHA 和目标网络参数。受限网络可用 `-WheelHouse` 指定提前下载的 Windows x64、Python 3.13 wheel 目录。脚本从该 Git SHA 的 `uv.lock` 导出依赖并要求所有包通过哈希检查。未提供新密文时继续使用现有凭据。版本切换保留 data、logs 和加密设置，首次部署之前没有可回滚的版本。服务状态与 RPC 就绪不代表柜台已登录，实际柜台状态请检查验证命令的 Gateway 字段。日常运维避免在日志和终端显示账户配置。

CTP 交易前置返回错误 7（还没有初始化）或 8（前置不活跃）时，网关在当前连接内分别等待 15 秒和 60 秒，最多补发两次认证。断开连接时取消待发认证，其他拒绝不进入补发流程。使用状态中的 `ctp_auth_error_id` 和 UTF-8 `server.log` 对照原始柜台回复。端到端验收应同时核对交易前置登录成功、实时账户及持仓的来源与同步状态。
