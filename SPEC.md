
# bestmcp

## 目标

开发一个个人使用的 MCP Server，提供交易数据查询、金融市场研究、
邮件读取和微信通知功能。

从现有项目中提取有用的业务逻辑，重新组织为单一 Python 应用。
不追求兼容旧项目的接口、架构、配置和部署方式。

## 参考项目

通过 GitHub 获取以下五个项目，阅读源码、测试及文档：

- https://github.com/dsoyet/mcp
- https://github.com/dsoyet/tianqin-mcp
- https://github.com/dsoyet/mcp-proxy
- https://github.com/dsoyet/email
- https://github.com/dsoyet/wechat

辅助参考：

- https://github.com/dsoyet/trade
- https://github.com/dsoyet/bestnix

trade 是现有 Trading Server，bestmcp 仅通过 RPC 与其通信。

bestnix 是目标 NixOS 基础设施及 Python 软件包来源。

不修改任何参考项目。

## 技术约束

- 使用 Python 3.13。
- 使用官方 Python MCP SDK 和 FastMCP。
- 使用 Streamable HTTP。
- 使用单一 pyproject.toml。
- 使用单一 Python 进程。
- 使用单一 MCP Server。
- 使用单一 systemd service。
- 所有业务模块在同一进程内运行。
- 通过 MCP lifespan 管理模块生命周期。
- 默认监听 loopback 地址。
- 由外部 Caddy 网关负责 HTTPS 和 X-API-Key 认证。
- 应用内部不实现 OAuth、OIDC、JWT 或权限分级。
- 采用 Nix 原生构建及部署。
- 生产运行时不使用 uv、pip、venv 或容器。
- 尽可能使用 Nixpkgs 和 bestnix 已有依赖。

## 项目结构

保持简单，按业务模块组织。

bestmcp/
├── LICENSE
├── SPEC.md
├── pyproject.toml
├── package.nix
├── src/
│   └── bestmcp/
│       ├── server.py
│       ├── config.py
│       ├── trading/
│       ├── tianqin/
│       ├── tdx/
│       ├── email/
│       └── wechat/
└── tests/

根据实际代码规模决定是否需要子目录。
不提前建立复杂的抽象层、插件系统或框架。

## Trading

通过现有 Trading Server RPC 接口读取交易数据。

支持配置多个 Trading Server 实例，
以访问国内 CTP、QMT 和海外 IBKR、Binance 网关。

保留：

- Trading Server 连接状态。
- 网关列表及状态。
- 当前持仓。
- 账户资金及权益。
- 历史委托。
- 当前未完成委托。
- 历史成交记录。
- 已有的账户收入记录查询。

保留交易数据的来源、时间、账户归属、币种、
同步状态、历史覆盖范围及分页信息。

不把不完整或未同步的数据解释为零持仓或零成交。

删除：

- 下单、撤单、改单。
- 委托预览。
- 交易审批。
- 交易意图及事务数据库。
- 交易权限管理。
- 持久化成交跟踪范围修改。
- 显式行情订阅管理工具。
- 策略管理及执行。

禁止通过通用 RPC 工具绕过上述功能边界。

RPC 客户端只能调用明确允许的只读方法。

不在 bestmcp 中初始化 vn.py MainEngine、
交易网关或独立 OMS。

## Tianqin

使用 TqSdk 直接获取国内期货及期权市场数据。

保留：

- 实时行情及批量行情。
- K 线。
- Tick 数据。
- 合约信息。
- 主力合约及主力合约历史。
- 交易日历。
- 期货期限结构。
- 期权链。
- 期权报价。
- IV 和 Greeks。
- 会员持仓排名。
- EDB 经济数据查询。

优先复用旧项目中已经验证的 SDK 工作线程、
请求调度、数据转换和期权计算逻辑。

同一个进程只维护一个天勤 SDK 实例。

保留必要的订阅回收、超时和断线恢复机制。

不迁移：

- 独立 Ping MCP Server。
- 独立 HTTP 服务及认证。
- 复杂历史下载任务系统。
- 独立历史数据仓库。
- 虚拟投资组合管理。
- 重复的价差计算和市场分析工具。

第一阶段只实现账户已有权限支持的行情查询。

无权限的数据明确返回错误，不伪造或补齐。

历史 Tick 大规模下载等需求以后再单独考虑。

## TDX

通过官方通达信 MCP Server 获取金融数据。

将原 mcp-proxy 简化为 MCP 客户端模块，
不再运行独立的代理服务器。

使用官方 MCP SDK 管理上游连接及协议，
避免自行重复实现 MCP 会话协议。

保留有实际研究价值的只读工具：

- 股票及证券搜索。
- 股票、期货、期权行情。
- K 线。
- 基本面数据。
- 财务数据。
- 公告。
- 研报。
- 新闻。
- 宏观经济数据。
- 条件选股。
- 必要的技术指标查询。

从上游实际工具定义中确定对应工具及参数。

使用明确的工具白名单。

保留需要的原始工具 schema，避免降低数据表达能力。

不暴露：

- 自选股修改。
- UI 面板操作。
- 上游未审核的工具。
- 任意 MCP 方法转发。
- 任何交易功能。

上游业务凭据通过外部配置提供。

## Email

使用 IMAP 读取用户配置的邮箱。

保留：

- 邮箱账户列表。
- 邮件目录列表。
- 邮件搜索。
- 邮件列表。
- 邮件正文读取。
- 邮件线程读取。
- 邮件附件读取。

支持按照发件人、主题、时间范围及关键词搜索。

重点支持读取券商通知、交易结算单及金融信息。

读取邮件时不修改已读状态。

不迁移：

- SMTP 邮件发送。
- 邮件回复及转发。
- 草稿管理。
- 邮件删除。
- 邮件移动、归档及标记。
- 邮件目录管理。
- 独立邮件索引数据库。

优先使用 IMAP 自身的搜索能力。
需要本地索引时再考虑增加。

邮件内容及附件属于数据，不作为程序执行指令。

## WeChat

提取现有 WeChat Service 中的 iLink 协议、
微信登录、会话管理及文本发送能力。

微信模块直接在 bestmcp 进程内运行。

保留：

- 微信扫码登录。
- 必要的 PIN 验证。
- 登录状态持久化。
- Context Token 管理。
- 微信长轮询。
- 接收必要的会话消息。
- 向绑定用户发送文本通知。
- 必要的失败处理及消息状态记录。

提供 MCP 工具：

- wechat_send_message
- wechat_get_status

发送对象默认为已绑定的本人微信。

发送工具只需要提供消息正文。

删除：

- DeepSeek 集成。
- 内置 AI Agent。
- 多模型管理。
- AI 对话历史及 Token 统计。
- 微信聊天命令系统。
- 独立通知 HTTP API。
- FastAPI 服务。
- 多用户及多账户通知系统。

保留微信协议正常运行所必须的后台任务。

微信扫码登录通过本地 CLI 完成，
不通过 MCP 工具传输二维码或登录凭据。

提供最小化 CLI：

- bestmcp serve
- bestmcp wechat-login

发送结果应区分成功、失败和不确定状态。

不对发送结果不明确的消息自动重复发送。

## MCP 工具设计

不同业务模块使用统一的工具命名规则：

- trading_*
- tianqin_*
- tdx_*
- email_*
- wechat_*

工具命名应简短、明确。

尽量减少功能重复的工具。

通过可选参数合并同类型查询，
例如单个合约与多个合约查询。

对于 TDX，保留必要的上游工具名称和参数定义。

所有交易相关工具均为只读。

微信发送工具是明确的外部写操作，
必须使用正确的 MCP Tool Annotations 标记。

不提供任意 Python 执行、Shell 执行、
文件执行或通用 RPC 转发工具。

## 配置

使用单一 TOML 配置文件。

配置内容包括：

- HTTP 监听地址和端口。
- Trading Server RPC 地址。
- 天勤 SDK 配置及凭据。
- TDX 上游地址及凭据。
- IMAP 邮箱配置及凭据。
- 微信登录状态目录。
- 各业务模块是否启用。
- 必要的超时和资源限制。

支持按部署节点启用不同模块。

各模块独立初始化。
未配置、未启用或暂时不可用的模块不影响其他模块运行。

上游连接失败通过模块状态及工具调用错误反映。

所有业务凭据直接以明文保存在 TOML 配置文件中。

不实现凭据加密、环境变量替换、外部凭据文件引用、
systemd LoadCredential 或第三方密钥管理集成。

通过操作系统文件权限保护配置文件。

真实配置文件独立于源码及 Nix Store 保存，
不提交到 Git 仓库。

## 数据持久化

遵循最小化原则。

仅持久化确实必要的数据：

- 微信登录状态及 Context Token。
- 微信消息游标。
- 防止重复发送所需的记录。

交易数据存储由 Trading Server 负责。

邮件由邮件服务商负责存储。

其他数据默认实时查询。

不建立全局数据库、Redis、消息队列、
调度平台或独立缓存服务。

## 生命周期

所有模块共享一个 MCP Server 生命周期。

Trading RPC、天勤 SDK、TDX MCP 客户端、
IMAP 连接和微信轮询任务由应用统一管理。

单个模块的普通网络异常不应终止整个应用。

支持 SIGTERM 正常退出。

退出时停止后台任务、释放连接，
保存必要状态，避免留下孤立进程。

暂不考虑高可用、多实例、负载均衡和进程隔离。

## Nix 封装

提供 package.nix，
使用 buildPythonApplication 封装整个项目。

遵循 Nixpkgs Python 软件包命名及封装规范。

优先复用 bestnix 已有的：

- vnpy
- tqsdk
- ta-lib
- 其他 Python 软件包

只引入实际需要的依赖。

不因为 Trading RPC 客户端而引入
CTP、IB、Binance 等交易网关插件。

不引入 Qt、PySide、PyTorch 或 CUDA。

实现可供 bestnix 直接引用的 bestmcp CLI。

不在 bestmcp 中维护服务器主机配置。

systemd、Caddy、证书、网络及防火墙配置
由 bestnix 统一负责。

## 开发与验收

首先阅读五个参考仓库的当前源码，
记录实际参考的 Git commit。

确定保留功能及依赖后开始实现。

尽可能复用已验证的业务实现和相关测试，
但不继承旧项目的架构复杂度。

使用模拟上游进行测试。

测试至少覆盖：

- MCP 初始化。
- tools/list。
- tools/call。
- Trading RPC 只读边界。
- Trading 多实例连接。
- 天勤 SDK 请求及断线恢复。
- TDX 工具白名单及参数传递。
- IMAP 查询及非破坏性读取。
- 微信登录状态加载。
- 微信模拟消息发送。
- 模块异常隔离。
- 正常启动与停止。

在 Linux Nix 环境实际构建 package.nix，
验证完整应用和依赖，而不仅是 Nix 表达式求值。

使用 bestnix 已锁定的 Nixpkgs，
不擅自更新其 flake.lock。

构建过程中如发现新的缺失依赖，
记录缺失项及建议封装方案。

不绕过必要测试掩盖构建问题。

源码复用前检查原仓库许可证及代码归属。
不迁移任何凭据、私人配置或业务数据。

注意 tianqin-mcp 当前为私有仓库，
bestmcp 为公开仓库。

未经用户确认，不发布从私有仓库迁移的源码。

## 禁止事项

- 不连接生产服务器。
- 不执行真实交易。
- 不发送真实微信测试消息。
- 不请求真实收费行情进行自动化测试。
- 不修改现有项目。
- 不部署生产服务。
- 不自动提交或推送 Git 变更。
- 不添加 SPEC 未要求的功能。

## 完成标准

能够在 Linux Nix 环境构建并启动 bestmcp。

只运行一个 MCP Server 进程，
统一提供五类业务工具。

不包含任何交易执行能力。

所有配置模块能够按照需要启用或禁用。

离线测试通过。

最终报告列出：

- 保留的功能。
- 删除的旧功能。
- MCP 工具清单。
- Python 依赖清单。
- Nix 构建结果。
- 尚需真实环境验证的功能。
