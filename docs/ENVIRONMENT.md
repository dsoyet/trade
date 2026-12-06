# 环境与兼容性

使用 CPython 3.13 和 uv。完整版本与分发文件哈希由 `uv.lock` 锁定。

| 组件 | 固定版本 | 用途 |
| --- | --- | --- |
| vnpy | 4.5.0 | MainEngine、EventEngine、OMS 和 Qt |
| vnpy-ctp | 6.7.11.4 | Windows CTP 部署 |
| vnpy-binance | 2026.8.5 | Spot 网关及 PAPI 扩展 |
| vnpy-ib | 10.45.1.0 | IB Gateway API 适配 |
| ibapi | 10.45.1 | IB Gateway 客户端 |
| vnpy-rpcservice | 1.1.0 | 原生 ZeroMQ RPC |

按 [README 的角色表](../README.md) 安装网关依赖。IB Gateway 单独安装，由操作方登录并配置 API。[IB Python SDK 的分发来源与哈希](../vendor/ibapi-source.json) 由锁文件固定。
