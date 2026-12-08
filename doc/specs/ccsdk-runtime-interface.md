# CCSDK Runtime 执行契约

本文维护 Java/Python 的执行语义、职责及文件边界；HTTP 路径、字段表、状态、错误码和可解析示例统一维护在 [API 参考](../python-api.html)。接口变化同步参考页和协议测试；不复制实现教程或未实现接口。

观测出口由主配置 `runtime.observability.enabled` 控制，供独立平台主动拉取，接口见 [API 参考](../python-api.html#observation)。当前采集范围为 Python Runtime、Actor、Worker 及其可观察的工具和成果阶段；浏览器收字/渲染与 Java 阶段不由本出口采集。现有 Timing 保持阶段含义，新增 `originUnixMs`、`clockId` 用于 Trace 定位；同 scope 的相邻里程碑形成区间，跨 scope 不相加。Run 与返回 202 的 HTTP 创建独立记录；预热使用独立 Trace，领取通过 Link 关联。运行中依赖里程碑，已结束的区间转换为 Span 供平台导出，完整 Trace 在 Run 结束后收齐。Python `first_text` 表示 SDK 首次返回非空正文，不等同于用户首字。CLI 内部模型 HTTP 未埋点时标记缺失。采集故障不影响业务执行，丢弃量与游标缺口可查。

## 1. 职责边界

Java 授权业务身份、Capability、会话和文件；Python 解析可信执行资产、准备输入、管理 SDK 历史并交付结果。Workflow、Skill、模型、MCP 地址、工具权限及工作目录不能由浏览器覆盖；持续约束见 [工程要求](engineering-requirements.md)。

提示词采用[显式归属与统一装配](../ADR/036-explicit-prompt-assembly.md)。能力与 Skill 配置由 MySQL 维护，可信第三方后端通过独立管理接口新增和修改，保存即供后续 Run 使用；普通 Run 输入不能修改执行资产，见[配置中心契约](runtime-config-center.md)。

## 2. 通用约定

Base URL 来自部署配置，JSON 使用 UTF-8，事件使用 SSE。runId 标识一次执行，messageId 关联业务消息，businessSessionId 关联业务会话；SDK session_id 只在 Python 内部管理，不返回业务接口或替代上述标识。

## 3. Run 请求模块

- 创建接口收到合法请求即返回 202，不等待文件或模型；同 runId 的同形请求返回 200，输入或归属冲突返回 409。传输重试保留原请求快照并使用新 JWT jti；重新执行使用新 runId。
- 如果 Run 在引入完整 payload 摘要前已登记，且原请求有非空 payload，升级后重投返回 409：旧摘要不足以证明正文相同。可用已授权的 GET 查询原 Run 与成果，不要自动重跑。原请求只有文本或附件的重投不受影响。
- 已鉴权的普通 Run 先进入实例内有界队列。同身份同会话按接收顺序执行；等待冷启动的会话不阻塞其他会话复用连接。全队列已满返回已失败的 Run 和 SSE 地址；排队预算见[配置说明](../../config/README.md#run-队列与-worker-准入)。
- 省略或 null capabilityRef 归一为 conversation，JWT 仍须绑定该能力；空字符串拒绝。能力选择只作用于本轮，Python 不恢复前端选中值。
- 能力目录无需鉴权，只说明已登记能力，不代表用户授权、模型/MCP 健康或模板可用；Java 按业务权限筛选。
- 同 tenant、sub、businessSessionId 的 Run 串行续接 SDK 历史，跨能力也连续；模型、工具和凭据逐轮热装配，连接固定项变化或 Client 故障时重建并恢复历史。无业务会话不保证连续上下文，重启须保留 RunStore 和 SDK transcript。历史续接不回滚工具副作用。
- 所有能力共用内置工具白名单：Read、Write、Edit、Glob、Grep、WebFetch 及平台支持的 Bash/PowerShell；direct 不再表示零内置工具，模式切换本身不改变连接指纹。业务 MCP、规则及凭据逐轮装配，Hook 允许统一基础工具并检查本轮 MCP 授权；其他固定启动参数变化时仍重建并恢复历史。CLI 后台任务及自动工具搜索关闭，显式后台 Shell 调用拒绝。白名单不构成进程或租户沙箱。逐轮规则仍随历史保留，Hook 不会删除旧规则；恢复的系统提示词快照不随新配置自动替换。

### 3.4 业务 payload

- 业务要求放 input.text，文件放 input.attachmentRefs；document-writing 选择预制模板时使用 payload.templateKey，取值以部署的能力配置登记为准。没有约定业务参数的场景省略 payload 或传 {}，不自行新增字段。
- 所有现有能力支持附件普通问答，复用同一只读入口和本轮输入目录。支持UTF-8文字、DOCX、PDF及PNG/JPEG/WebP，读取上限20MiB；不支持的格式明确反馈。附件不改变业务工具权限，也不作为接口最新数据。
- 配有 `inputSchema` 时，Python 在鉴权、幂等核对后，用归一化的 `{input:{text,attachmentRefs},payload}` 校验新请求，失败返回 HTTP 400 和安全的字段路径/规则，不登记 Run、准备附件或调用模型。相同请求重新派发时沿用冻结契约、执行模式和工作目录，并核对当次授权及凭据。未配置则仅执行通用协议检查；保留字段和既有附件限制不会因配置 Schema 而放开。见 [payload 字段参考](../python-api.html#business-payload)。
- templateKey 不是路径、数据库名或权限参数。省略/null 不选模板，其他非空值须通过登记、启用、能力及路径校验；校验在异步准备阶段，202 不代表模板通过。其他能力传非 null 模板值同样触发校验。
- 预制模板由 template.json 登记 DOCX、指南及来源绑定；本 Run 冻结实际资源版本。共同规则显式加载，指南仅按所选模板加载；缺失、越界或版本漂移失败，不静默省略。指标含义与 SQL 只维护在数据库包。
- 上传模板使用 document-writing、不传 templateKey，通过附件引用及文字说明用途；purpose 仅 input/reference。Python 参考结构和样式生成新稿，不自动登记模板、生成位置地图或扩大数据权限。再次使用须重新提交授权引用。
- 同时传 templateKey 和附件仍以预制模板为准，附件只补充材料。两类模板及无模板共用同一撰写流程，见 MySQL document-writing 能力共同规则；工具成功或文件 ready 不代表业务及版式验收。
- 图表数据、单位和要求放 input.text，Mermaid 作为 message.delta 正文交付，不产生图表 Artifact；图像生成使用正文要求及参考附件，PNG 按 Artifact 交付。

## 4. Run 查询与控制模块

- Run 查询返回公开状态、最大事件序号及稳定错误码。配置 `outputSchema` 且成功时，只有绑定该 Run 的 GET 返回 `run.result`，为验收后的原类型 JSON（含合法的 null）。普通回答、未完成、失败或取消时省略 result；创建、取消、会话列表和 SSE 不返回该值。
- 会话检索按 JWT 的 tenant、sub、businessSessionId 过滤，独立使用 session.read。按 createdAt/runId 倒序分页，cursor 原样传回，不能作为权限依据；分页不是数据库快照。无记录不证明 Java 会话不存在。
- **待发送列表由前端本地管理**：按身份和业务会话隔离保存内容、能力、文件引用、顺序及暂停状态，不保存凭据；排序、编辑、移除和暂停不调用 Runtime。当前 Run 成功结束后才经 Java 授权、保存消息并创建下一 Run；失败、取消或状态不明时暂停发送，SSE 断开不表示完成。关闭页面后不继续派发，重开先核对已提交 Run；防重复提交及多标签页协调由业务前端/Java 接入。本仓库不实现浏览器待发送列表或队列管理接口。steer 和 cancel 不进入普通 Run 队列。
- 运行中补充要求使用 `POST /internal/v1/runs/{runId}/steer`，沿用当前 Run；仅在 SDK 已接收本轮输入且仍处于执行中时接受，默认不打断在途工具，SDK 在合适的消息边界处理。需要立即停止使用 cancel，之后的新消息另建 Run。
- 引导复用绑定原 Run、tenant、sub、businessSessionId 和 capabilityRef 的 Run JWT；正文中的新 messageId 只标识补充消息，不改写原 Run JWT。仅允许文本，不接受附件、凭据或执行配置。`accepted` 表示已持久接收，`delivered` 表示已写入 SDK，`applied` 表示 SDK 以 UUID 回显确认已纳入会话，不保证模型遵从；`rejected` 表示未发送，`unknown` 表示不能确认，不自动重发。回执随原 Run SSE 推送，断线按事件游标补放，不提供独立回执查询接口。相同 runId/messageId/文本重试仅返回当前回执，不同文本冲突。Run 结束、等待执行、准备文件、保存文件和取消期间不接受新引导。
- cancel 是唯一停止入口，按 runId 幂等取消排队或活动 Run；重复取消合并在途请求，不重复发送 SDK 命令，已结束 Run 不变。HTTP 断开或控制超时不撤销已接受的取消，504 后查询状态或重试；取消不抢先宣告活动执行终态。文件准备期取消准备，持久 Client 模型期通过 SDK 中断并收尾，独立执行期停止任务；不提供暂停/恢复。
- 持久 Client 正常取消后读至 SDK Result，等待进程内工具收尾并清理本轮凭据，再复用于同业务会话的下一 Run；带引导的中断、尚有未确认输入、收尾超时或异常时销毁 Worker，后续 Run 重建并恢复历史，不重投引导。取消确认不表示新 Run 已可执行，同会话仍串行。
- 控制不删除业务会话、已有文件或已完成工具副作用；断开 SSE 不取消执行，继续对话创建新 Run。

## 5. SSE 事件模块

- 每 Run 的 sequence 从 1 递增。afterSequence 优先于 Last-Event-ID，只补发更大的序号；消费端保存已处理游标，不能用服务端 lastSequence 跳过尚未消费事件。回放不重新执行模型。
- 普通回答用 message.delta 追加新增正文，按 Run/sequence 去重。配置 `outputSchema` 后只保留进度、工具、文件及终态等事件，不流出候选正文。首次不合格可在同一 Run 的预算内修正两次，修正时禁用工具；仍不合格以 `output_schema_invalid` 失败。所有 payload 含 displayName，空值只隐藏状态提示。工具按 Run、scope、toolCallId 关联。
- 初始思考提示由 phase.model_starting 提供；run.started 的显示名为空。思考增量只进入私有观测，不生成公共 phase。工具 started/progress/finished 按实际事件即时发送，不因同名合并、不节流，显示间隙由消费端处理；工具结束不额外发送思考状态。显示名称及终态处理见 [API 参考](../python-api.html#events)。
- `knowledge.sources` 与 `web.sources` 发送本轮新登记的候选出处，`payload.items` 每批最多 20 项。重复命中同一分块或同一网页 URL 时复用 `ref`。实时展示可消费这两类事件，保存完整回答只需消费成功终态。公共工具状态只提供 toolKey 和显示名，公共出处只提供归一化快照。思考、内部工具名、原始参数和结果、Prompt、内部路径、供应商标识及凭据不作为公开字段发送。
- `kind:"knowledge"` 的 `kN` 快照包含库名、文档名、摘录和原文位置，见[知识库契约](knowledge-base-connections.md#引用与出处)。`kind:"web"` 的 `wN` 快照含页面 `title`（可为空）、HTTP(S) `url`、站点名 `siteName`（缺失时用链接主机名），以及可选 `icon`（图标 URL）、`index`（首次登记时的搜索结果序号）和 `pageAge`（上游提供的页面时间线索）。同一 Run 的引用始终用 `ref` 关联。历史快照可能缺少新增字段。搜索综合摘要不会作为单个网页的逐字引文。
- 普通回答在 `message.delta` 写入和发送前，将正文中已登记的连续角标放到紧随的标点和结束引号之后，例如 `结论。[^k1][^w2]`。代码、转义和显式 Markdown 链接保留原文。消费方按序追加文本，分片可能跨越模型输出的边界。
- 成功终态总是携带 `run.completed.payload.retrieverResources = {"version":1,"items":[…]}`。Python 拼接本 Run 的 `message.delta`，按正文中 `[^kN]`、`[^wN]` 首次出现的顺序选取已登记快照，每个 `ref` 只保留最近一次公开的版本。句末角标只指向本轮出处，文末同名 Markdown 链接定义不能替换它。未知标记和未引用候选不入选。无引用时返回 `items:[]`，失败或取消时省略该字段。文件通过 Artifact 事件交付。
- 结构化结果不解析 Markdown 出处，成功事件的 `retrieverResources.items` 恒为空数组。Runtime 在同一事务提交验收后的结果、Run 终态、待结算的引导回执和终态事件，再通知 SSE；提交失败全部回滚。终态满 24 小时后清理 `run_events`，结果随 Run 主记录保留。SDK transcript、工作区和 Artifact 沿用各自生命周期。
- Java 接入约定：普通回答按 Run/messageId 幂等保存正文、完整 `retrieverResources` 和成功状态；结构化回答在成功后查询并保存 `run.result`，无须解析 Schema。断线按已保存的消息进度续收，游标不能越过尚未保存的正文或终态。历史出处随消息长期保存。
- Java 每 12 小时扫描待补收消息；用户打开历史会话时也触发该会话的补收。两种触发共用上述保存逻辑。回放过期后若仅能查到 Run 状态，不能据此补写 `items:[]`；只有实际收到的成功终态才能确认回答没有引用。
- 引导状态以 `steering.accepted`、`steering.delivered`、`steering.applied`、`steering.rejected`、`steering.unknown` 事件公开，payload 仅含 messageId、状态、稳定错误码及可信显示名。引导正文不写入 RunStore 或公共事件；SDK 对话历史由 SDK 管理。事件协议仍为 `agent-events/v1`。
- `queued` 覆盖同会话等待、附件准备和资源等待；分派后进入 `running`，发出 `run.started` 和 `phase.model_starting`。附件未准备完成不启动模型，无附件跳过文件阶段；进度属于当前文件，文件字节不经 SSE。
- SDK 结束后可进入 saving_files，等待已登记上传收尾；SSE EOF 不代表成功。结构化 Run 须 SDK 成功且最终值通过验收才发 run.completed；文件状态须分别消费。

## 6. Artifact 模块

- 发布创建 artifactId 和不可变快照，父 Runtime 绑定可信 Run 并自动上传；同名再次发布是新版本。模型只得到 artifactId/name/size 交稿回执，不管理上传状态或下载链接。
- DOCX 快照须能作为 Word 文件打开，不接受文本冒充或 .docx.md；发布检查不替代事实、目录和版式核验。
- 文件状态及事件原子保存，仅 ready 带远端 fileId。Java 按 Run/messageId/artifactId 更新卡片、绑定 fileId 并校验下载 ACL；文件服务 data.url 不是公开下载地址。
- Python 内部仅重试 HTTP 500、2xx body state=500 及连接建立失败，最多 3 次、等待 2/5 秒，共用上传预算；不重跑模型、不提供外部重传 API。发送结果不确定为 unknown，不自动重传；重启只恢复 pending，原 uploading 转 unknown。
- 文件列表、详情和内容 GET 均限制本 Run、禁止缓存；本地快照可用于授权核验或人工恢复，不能证明远端 ready。取消不撤销已提交上传。

## 7. 鉴权模块

- Java 用部署共享密钥签发短期 HS256 Run JWT，Python 校验签名、issuer/audience、时间、jti、身份及请求绑定。domainName 仅由 Java 在 Run 正文中提交，JWT 不携带或绑定该字段；文件路由使用 Run 正文值。配置见 [鉴权字段](../python-api.html#auth)，密钥不进入浏览器、正文或日志。
- 身份仅来自已验 JWT 的 tenant/sub。创建绑定 runId、capabilityRef、messageId 和可选 businessSessionId；后续单 Run 操作对已保存归属校验。引导正文携带新 messageId，Python 校验其格式及不与触发消息冲突；普通查询与控制不绑定触发消息的 messageId。
- 创建、引导、查询、SSE、成果和取消统一使用绑定该 Run 的 JWT，不要求、不校验 scope。创建消耗 jti，引导、读取和 cancel 不消耗。每次仍校验签名、有效期、身份与请求绑定；过期须重新签发。session.read 是独立授权；私有观测使用独立的 observation.read 采集 JWT，不能从普通 Run 权限推导。
- credentials.platformBearer 是 Java 认证后透传的业务 Token，只向登记目标注入；数据库 self 每轮解析其中的 tenantId，按所选来源的 access.tenantIds 生成学校范围，见[数据库边界](data-source-connections.md#查询边界)。Run JWT 的 tenant/sub 绑定执行归属，不来自部署固定值；业务 Token 不写入 JWT、Prompt、事件或 Run 存储，不授予额外工具权限。
- 签名、有效期、身份及请求绑定校验通过后才消费 jti；进程内重放缓存满时拒绝新授权，不淘汰未过期记录。缓存重启丢失且不能跨实例共享，当前单进程部署边界仍适用。

## 8. 文件下载模块

Java 先校验文件 ACL 并将业务附件 ID 解析为文件服务 fileId。Python 只下载本轮显式引用；后续再次使用仍须提交引用，不扫描文件库或从正文猜 ID。

唯一通道使用 `settings/files` 的服务地址及 `download` 限额；学校 domainName 仅随 Java 创建 Run 的正文提交，RunStore 保存于 runs.metadata_json 供文件上传重试恢复。下载及上传只发送本 Run 的 domain-name 与部署 remote-url，不转发 Run JWT、业务 Token 或 Cookie，不跟随重定向。200 必须是原始文件流，文件名取 Content-Disposition；校验已声明长度并流式限额。平台未提供权威 SHA-256，本地摘要只记录实际输入，下载成功不证明业务授权。

附件由 Runtime 父进程下载到 `.scribe-runs/work/<runId>/input/`；Client 分派时才移到 `.scribe-runs/client-sessions/<workspaceId>/.current-input/`，Query 使用原目录，工作稿另存 `.work/`。RunStore 按可信 Run JWT 的 tenant、sub 和 businessSessionId 原子绑定随机 workspaceId，跨能力保持绑定；无业务会话的 Client 按 Run 隔离，已有目录就地登记保留。身份不从业务 Token 或正文解析，workspaceId 不授予权限。失败、取消和终态清理临时输入，不删除平台原件、工作稿或发布快照。

排队、全部文件准备、单次网络等待、SDK 执行分别计时；见 [超时字段](../python-api.html#file-download)。文件下载使用 `download.maxBytes/timeoutMs/prepareMs`，单文件限制不是磁盘总配额。

## 9. 错误响应

- 校园 MCP 鉴权、连接、服务及返回结构失败仍发出工具错误，并将最终 Run 标为 failed，使用 upstream_service_error 区别于 SDK 执行异常；即使模型正常结束答复也不记成功。参数纠正、澄清和成功空结果不触发此映射，下一 Run 清空失败标记。公共 run.failed.message 由服务端固定中文文案生成，Java 不向用户展示内部 code 或异常正文。
- Worker/Actor 包装必须保留具体错误码，Run.error、实时 SSE 和回放一致。内存不足时等待启动；队列已满为 `worker_capacity_exceeded`，排队超时为 `run_queue_timeout`（用户请求过多，排队超时）。进程启动超时为 `worker_start_timeout`，模型连接超时为 `sdk_connection_timeout`，意外退出为 `worker_exited`。未知异常保留通用提示，禁止直接透传异常正文。文案唯一来源为 `runtime/event_display.py`。

同步业务错误通常为 text/plain，查询参数校验 422 返回 JSON detail；状态映射见 [错误参考](../python-api.html#errors)。创建后发生的附件/模板/模型错误通过 run.failed 和 Run.error 表达，上传错误通过文件事件表达，不能只按 HTTP 202 或 SDK 成功判断交付。

## 10. 开发观测

独立平台读取 `/internal/observability/v1/`：由主配置 `runtime.observability.enabled` 控制，使用独立于 Run JWT 的 `CCSDK_OBSERVATION_JWT_SECRET` 校验只读采集 JWT；启用后收集所有会话及能力的脱敏事件。Runtime 只保存有界待采日志，长期事件、Trace、时序指标和分析索引由观测平台维护。读取不消费或删除记录，各采集方独立维护游标；断连超过保留窗口或队列溢出时不能保证完整补采，须报告缺口。实例标识自动生成并随待采库持久化，数据源登记时发现；库重建后须重新登记，采集指标也须校验相同实例。该出口只读取 Python Runtime 观测，不提供浏览器遥测写入接口。

私有证据只写有界待采日志，不再写业务 RunStore 或提供单 Run 调试接口。证据包含 SDK 初始化、实际返回的思考/工具输入输出、结果及异常类型、脱敏消息和堆栈位置；不记录异常局部变量、源代码或未返回的内部推理。逐条正文分片仍只走公共 SSE，观测保留首次正文里程碑。SDK message_start 的真实 messageId 记录为 assistant_turn，工具调用以 messageId 关联；最终 turns 是 SDK 汇总值，两者不应当作业务会话轮次互相替代。工具缺少结果时标记 tool.incomplete，不伪造完成时间。截断、缺口和下游显示支持须由消费方明确呈现。

性能观测基准 **v1**：面向用户的首字仍指浏览器收到第一条非空正文，从请求提交前计时；HTTP 202、SDK 首消息、thinking、Python `first_text`、SSE yield 均不能替代。当前独立平台不采集浏览器网络/渲染时间，因此其 `runtime.first_text` 只用于诊断 Python SDK 到 Runtime 的阶段耗时，不能称为端到端首字。每次比较须固定版本、依赖、模型、问题、工具、池容量、预热完成状态、并发数及首轮/续轮，交替重复并报告样本数、失败、分布和资源。

| 链路 / 计时原点 | 里程碑和指标 | 采集边界 |
| --- | --- | --- |
| 浏览器 / 提交前 | 请求发出、首段 SSE 到达、正文渲染 | 本平台不采集；端到端首字指标保持缺失 |
| Java / 请求入口 | 鉴权结束、Python 请求/202、SSE 首字接收/转发 | Java 计时；本仓库不实现 |
| Python / Run 路由入口 | `runtime`：accepted、scheduled、enqueued、prepare_begin、prepared、assembled、queue_exit、first_message、first_thinking、first_text、text_stored、sse_yield、completed | queue_exit 记录获得执行资源，待分派数量见 `ccsdk_run_queue_depth`；sse_yield 是生成器交出首段正文，非网络发送完成；迟到/回放订阅可能缺失 |
| Actor / 命令入队 | `actor`：queue_exit、prepared、worker_ready、query_sent、first_text、completed；worker_created/reused、pool_hit、rebuilt | 同会话串行；冷启动的 worker_ready − prepared 包含领取、导入和连接；预热创建单独记录，预热完成时间不计入本轮；续轮复用不沿用上次启动值 |
| Worker / 模块加载前、初始配置收到、本轮命令收到 | `worker_boot.imported`；`worker_start`：configured、connect_begin、connected；`worker_run`：bound、configured、query_begin、query_sent、first_message、first_thinking、first_text、completed | boot 不含解释器启动；命中池时导入已在请求前完成；connect 包含 CLI 版本检查/启动及 SDK 初始化，部分 MCP 握手可延至首个 query；query_sent 只是写入 SDK |
| 模型 HTTP / 每次请求发出前 | 请求次数/状态、响应头、首字节、首个流事件、首段思考/正文、结束；请求字节数/工具数量/Token 用量 | 测试透传探针或可信模型网关；不由 SDK init 推断，不记录 Header/正文/凭据 |
| 工具与文件服务 / 每次调用 | MCP/HTTP 连接、鉴权、调用、首响应、结束；上传与 artifact.ready 分开 | trace 关联调用；需要下游计时才可继续细分 |

`performance` 私有事件固定 `version=1`、`scope`、`elapsedMs`、`cpuMs`、`counts`，仅接受登记名称及有限非负数值，记录故障不阻断业务执行或清理。elapsedMs/cpuMs 是各进程相对各自原点的累计值，阶段用同 scope 两里程碑相减；缺失不等于零，不跨进程/机器直接相减，不相加嵌套或重叠耗时。Query 覆盖 Runtime、worker_boot 和 worker_run；持久 Client 另覆盖 Actor、worker_start 和 worker_run，准备阶段仍归 Runtime，预热启动保留在独立 Trace。CPU 是该进程 CPU 时间，Runtime 的并发 CPU 不可归给单 Run；CLI/MCP 需另采各 PID 的 CPU、RSS/PSS、可用内存与事件循环延迟。修改计时语义须升级版本；新增里程碑可保持同版。
