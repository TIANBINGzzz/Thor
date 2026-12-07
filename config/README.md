# 部署配置

MySQL 是可编辑配置的唯一来源。启动 YAML 只保存配置库引导与宿主机参数；不再读取 Nacos、env、.local 或本地客户配置副本。

`config-database` 是 `application.yml` 中的 MySQL 连接配置节，不是独立服务或表名。程序启动时用它连接配置库，再从 `runtime_*` 表读取能力、模型、连接和预算。配置库自身的连接参数必须先从 YAML 取得。

| 位置 | 内容 | 更新生效时点 |
| --- | --- | --- |
| `application.yml` | `config-database` 地址、账号、密码、Fernet 根密钥、TLS CA、超时；server/tools/network/diagnostics | 重启 |
| `runtime_capability` | 基本信息、提示词、`model_ref` 和 `config`。后者保存推理设置、单 Run 预算、Tool 选择、附件规则及能力专属参数和模板名单 | 下一 Run，包括已有会话续聊 |
| `runtime_skill` | 可复用说明、正文、文本资源及依赖 Tool | 下一 Run |
| `runtime_model` | 模型目录：连接引用、模型名、显示名、启停、排序及支持的推理选项 | 下一 Run |
| `runtime_model_connection` | 模型服务地址、API Key 和扩展参数，供 SDK 模型或能力包引用 | 下一 Run |
| `runtime_database_connection` | 类型、地址、端口、库名、账号、密码、TLS、访问范围、查询限额 | 下一 Run |
| `runtime_mcp_server` | HTTP 地址、静态 Header、业务 Token 注入规则、连接参数 | 下一 Run |
| 三张 `runtime_capability_*` 关联表 | Skill 顺序/必载、数据源必需性、MCP 及工具白名单 | 下一 Run |
| `runtime_knowledge_connection` | WeKnora 等供应商连接、租户范围和加密只读凭据 | 下一 Run |
| `runtime_knowledge_purpose`、`runtime_knowledge_library` | 用途、供应商库目录；能力在 `config.knowledgePurposes` 中引用用途 | 下一 Run |
| `runtime_setting` 的 `runtime` 行 | 公共超时、限额、SSE 心跳、Run 队列、Worker 池及观测 | 图像、联网搜索等执行阶段超时下一 Run；进程默认参数、队列、Worker 池、观测、SSE 心跳及 HTTP 请求上限重启 |
| `runtime_setting` 的 `files`、`images` 行 | 文件服务上传与下载分别限额；生图开关、模型名和模型连接引用 | 下一 Run |
| `runtime_setting` 的 `security` 行 | JWT 签发方、受众及各独立密钥 | 管理鉴权下一管理请求；执行、会话读取与观测鉴权重启 |

启动从 config/application.yml 连接配置库，校验后加载进程设置。每个新 Run 在同一读事务中只读取选定能力及所需资源，执行中保持不变；不轮询、不广播、不维护发布表。数据库不可达时新请求失败，已经取得配置的 Run 继续执行。普通业务请求不能覆盖配置。

容器部署从 [application.production.yml](application.production.yml) 复制私有启动文件，只需填写 `config-database`。地址、库名、账号、密码和 Fernet 根密钥必填。端口默认 3306，连接超时默认 10 秒；使用 TLS 时填写 `tls-ca`，省略或留空表示不启用 TLS。镜像默认监听 `0.0.0.0:4310`，运行记录写入 `/app/.scribe-runs/runs.sqlite3`，使用内置文档工具。对外端口通过 Compose 的 `CCSDK_HOST_PORT` 调整。出站代理默认关闭，两个诊断开关默认均为 false。

原生启动默认监听 `127.0.0.1:4310`，运行记录路径相对启动目录。[开发示例](application.example.yml) 列出全部字段，含 Windows 工具路径和渲染镜像。已有完整 YAML 和局部覆盖都按显式值生效；未知字段、重复键和非法值会阻止启动。

私有启动文件与根密钥由部署方保管，不提交 Git、不进镜像。API Key、业务数据库密码、静态 MCP Header 和 setting 秘密字段加密存入 MySQL。对这些秘密，管理接口只返回是否已配置；PUT/PATCH 中秘密字段为 null 表示保留，PATCH 省略字段也保留原值。

配置管理 API、表关系和预算语义见 [配置中心契约](../doc/specs/runtime-config-center.md)。当前表定义在 [config_store.py](../python/runtime/config_store.py)。结构或已有 JSON 数据契约变化时在 [Alembic 版本目录](../python/config_migrations/versions/)新增有序 revision；历史 revision 保持固定。首装、版本校验、停机升级和恢复见[部署操作](../deploy/README.md#首装升级与恢复)。模板、工具和数据库知识随可信代码交付，启用的模板由能力的 `config.templates` 决定。

数据库 `tenant_ids` 默认只允许 `self`，每轮从 Java 已认证后透传的业务 Token 解析；额外测试范围遵循 [REQ-001](../doc/specs/engineering-requirements.md#req-001业务-token-透传与按-mcp-注入)。发现连接不授予能力或数据权限，TLS 显式配置，不自动降级。业务数据库 CA/SQLite 相对路径以 config 目录为基准，配置库 CA 同样按 config 目录解析。

在已授权的测试场景，向 `PATCH /internal/config/v1/database_connections/schoolDoubleHigh` 提交 `{"test_tenant_id":"<名单中已授权的测试学校 ID>"}`。从下一 Run 起，该来源的所有查询固定到这所学校，包括“只查本校”。新建及升级后的默认值为 `null`。提交 `{"test_tenant_id":null}` 恢复原选校规则；若要同时撤销额外授权，可在同一次 PATCH 将 `tenant_ids` 改为 `["self"]`。旧版 PUT 省略此字段时保留现值。

能力用 `model_ref` 选择兼容 Anthropic 协议的 SDK 模型，用 `config.runtime` 设置推理参数。目录的 `thinking_modes`、`effort_options` 为支持的选项数组，null 表示尚未声明，空数组不接受显式选项。管理保存时检查已声明的范围。

生图在 `settings/images` 的 `value` 中配置，例如 `{"enabled":true,"model":"qwen-image-3.0","connectionRef":"image-service"}`。地址和密钥填在所引用的模型连接，地址须支持 `/images/generations`。首装默认关闭，启用时填写模型名并选择已启用的连接。升级会按旧地址和密钥复用匹配的连接或另建一条，实际引用可在该设置中查看。

视频能力默认引用 `yyapi-video`。要换供应商，将 `video-generation` 的 `config.modelConnectionRef` 设为支持 `/videos` 的模型连接。通过 PATCH 将该键设为 null 可恢复包内默认值。视频模型名和文件字节上限仍在 `config.params`。仅声明生图工具或相应视频 Operation 的能力会收到该工具使用的连接。

Worker 仅接收当轮模型、预算、所需数据库和 MCP 配置，不接收配置库密码、根密钥及控制面 JWT 密钥；SDK 环境不接收数据库秘密。Run JWT、管理 JWT、观测 JWT 和业务 Token 各自独立。可信 Worker 不构成生产 OS 沙箱。

## Run 队列与 Worker 准入

`settings/runtime` 的 `value.timeouts.client-queue-ms` 设置为 `180000`，适用于 Client 和 Query；`value.limits.pending-runs` 设置为 `32`，限制单实例同时待分派的 Run（含准备附件）。同会话等待与资源等待使用同一累计预算，附件准备另计。

`value.worker-pool` 保留 `max-idle`（空白 Client 库存）及 `max-starting`（Client、Query 和预热同时启动的进程数）。`min-available-memory-mib` 至少为 `1024`，启动前按宿主机可用内存与容器内存余量的较小值判断。无版本旧库若仍含 `worker-pool.max-live`，须先转到受支持的基线并通过校验。
