# ADR-041: Python Runtime 按能力配置校验 Run 输入和最终结果

| 字段 | 内容 |
| --- | --- |
| 决策日期 | 2026-11-30 |
| 决策状态 | 已采纳 |
| 实现状态 | Python 已接入；临时配置库、RunStore 及真实 SDK CLI 本地撰写回归通过；未启用真实库配置 |
| 最近核对 | 2026-11-30 |
| 替代的旧 ADR | 无 |
| 被哪份 ADR 替代 | 无 |

## 背景

同一个 Runtime 既承载自由撰写，也承载固定输入或固定 JSON 输出的任务。Skill 和模板指导业务工作；模板仍按需选择，DOCX 参考稿仍属于文件资产。Operation 的 Schema 只保证一次工具调用，不能保证 Run 的最终结果。

## 决策

- 复用[配置管理接口](../specs/runtime-config-center.md)。在 MySQL `runtime_capability.config` 保存独立可选的 `inputSchema`、`outputSchema`；无须新增 MySQL 表。PUT 按完整记录替换；PATCH 对这两个键分别执行“省略保留、对象整份替换、外层 null 清除”，Schema 内的 null 原样保留。校验失败整笔回滚。新 Run 冻结实际契约；普通调用不能覆盖。
- 采用 JSON Schema Draft 2020-12；首版按文本、整数、数值、布尔、对象、数组及显式 null 验值，支持嵌套字段、枚举和本地定义。复用项目的校验库，不联网解析引用，日期格式启用实际校验。每份 Schema 和每个结果分别限 32 KiB UTF-8、嵌套 16 层；篇幅较长的文稿沿用 Artifact。
- 输入只对协议归一化后的 `{input: {text, attachmentRefs}, payload}` 校验。执行鉴权和幂等核对后，新 Run 在登记、下载、入队之前校验；不合格返回 HTTP 400、`input_schema_invalid` 和字段路径/规则，不回显原值、不调用模型。相同身份、相同请求重投沿用已冻结契约，冲突仍拒绝；实际重派仍需本次授权，不复用旧凭据。附件 ACL、文件限额及凭据沿用原边界。
- 配有输出契约时，将契约随本轮可信指令交给模型。独立 Query 和持久 Client 共用按轮绑定的 SDK Stop Hook，严格解析主 Agent 最终回答的一个完整 JSON 值，不拼接 SSE、不截取 Markdown 代码块、不做隐式类型转换。反馈给模型字段路径、预期规则；首次失败后最多修正两次，计入同一 Run 的预算。修正时通过已有工具授权 Hook 拒绝全部工具调用，仅改写已有答案；需查证的事实在首次提交候选前完成。
- 只有 SDK 正常完成且最终候选通过校验，Runtime 才提交成功；缺候选、无效 JSON、修正耗尽以 `output_schema_invalid` 失败。取消、超时或预算耗尽优先，结束即清除本轮候选与契约。结构化模式保留进度和文件事件，不把候选正文作为 `message.delta` 交付。JSON 字符串不解析 Markdown 出处，成功终态的 `retrieverResources.items` 为空；未配置输出契约时保留原正文与出处语义。
- 在 [RunStore 终态事务](../../python/runtime/run_store.py) 中按 runId 保存通过验收的 JSON，与状态和终态事件一起提交，取消或回滚不产生结果。只在已鉴权的单 Run 查询中返回 `run.result`；有结果的 JSON null 与没有 result 字段可区分。结果随 Run 主记录保留，不依赖 24 小时 SSE 回放；会话列表、普通日志及错误信息不含结果正文。Java 仍负责授权和 Artifact 绑定，无需解释 Schema。

## 后果与验证

- 不采用仅提示模型返回 JSON 的方案，因为模型可正常结束却返回无效数据。当前 SDK 的原生 `output_format` 通过 CLI 启动参数指定；逐轮 Hook 可以在复用 Client 时切换契约，不需要按格式另建连接池。
- SDK 0.2.171 在三次候选均错时仍可能报告 success，因此 Worker 核对主回答与 Stop 候选，父进程在终态事务前复验。Query、同一 Client 切换契约/恢复普通正文、修正禁用工具、取消和预算均有本地回归。
- [无模板撰写回归](../../python/tests/test_writing_run_schemas.py)通过管理 API 在临时 SQLite 配置文本和附件列表；真实 Worker/CLI 读取两份附件、发布一份简报、修正列表类型并经授权 GET 取回结果。[HTTP 与存储回归](../../python/tests/test_run_schema_http.py)覆盖幂等、事务回滚和重启读取。未配置真实客户能力；结构合格不证明真实模型的文稿质量或 Java 生产链路已验收。

## 工程要求检查

| 要求 | 状态 | 依据与差距 |
| --- | --- | --- |
| [REQ-001](../specs/engineering-requirements.md#req-001业务-token-透传与按-mcp-注入) | 部分满足 | 本轮校验不读取 credentials 或扩大工具权限；沿用原授权和逐轮清理，Java 生产撤销未验。 |
| [REQ-002](../specs/engineering-requirements.md#req-002前端触发-capability执行资产保持内部化) | 部分满足 | 本地撰写回归验证 Capability 入口、可信配置、不可覆盖的 Run 验收及授权结果查询；业务前端与 Java 接入未验。 |

状态变更：2026-11-30，由提议转为已采纳；Python 实现通过本地回归，未部署。
