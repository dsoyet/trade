# 凭据保管

`config/*.example.json` 是可提交的模板。真实配置、凭据和运行证据分别放在 `config/*.local.json`、`secrets/`、`runtime/` 或 `artifacts/`。服务通过各网关的 `setting_file` 引用真实凭据文件。

| 凭据 | age 收件人 |
| --- | --- |
| Binance、IB | 管理员与运行这两项服务的 Linux 主机 |
| CTP | 管理员。确认 Windows 主机的独立 age 公钥后，可加上该主机收件人 |

示例中的环境变量保存 age 公钥。

```powershell
age -r $env:AGE_ADMIN_RECIPIENT -r $env:AGE_LINUX_RECIPIENT -o secrets/binance.json.age secrets/binance.json
age -r $env:AGE_ADMIN_RECIPIENT -o secrets/ctp.admin.json.age secrets/ctp.json
```

部署时，由对应收件人使用 `age -d -i <identity-file> -o <settings-file> <archive-file>` 直接还原凭据到预先限制权限的目录。Linux 凭据文件只授权服务账户读取，Windows 仅授权服务账户及管理员。NixOS 服务在运行时读取凭据，明文放在 Nix Store 之外。私钥由各收件人自行保管，凭据文件与解密输出不得进入版本控制。
