# 开发约定

本文件是项目唯一的开发指引。先读 [ARCHITECTURE.md](ARCHITECTURE.md)，再按任务读取所需契约或执行资产；不默认加载全部文档。

## 工作方式

- 使用中文维护项目说明和必要注释；接口、核心逻辑及非显然分支说明约束、失败处理或原因，不逐行翻译代码。
- 采用能满足需求的最简单长期方案，保持模块化；先检查现有实现和依赖，优先复用成熟产品模式及有人维护的库。
- 先跑通最小端到端链路再扩展，不以未完成的抽象替换可用功能；不做预防性配置层，不保留过时兼容层或运行时 fallback。支持的数据库升级步骤随制品交付，按[部署存储契约](doc/ADR/042-deployment-storage-upgrades.md)维护。
- 新增资产前核对复用方式、独立职责、实际调用方和验收方式；删除前核对引用，必要规则先合并。
- CCSDKScribe 的 Codex 实现、验证与发布流程见[仓库级实现流水线 Skill](.agents/skills/ccsdk-implementation-pipeline/SKILL.md)；它只约定开发流程，不替代 Runtime 能力与 Skill 的产品规则。
- 每次改动后执行相应检查并自动创建本地 Git 提交，方便回滚；只提交本任务内容，不覆盖用户改动。
- 新增或修改方案须逐条检查 [工程要求](doc/specs/engineering-requirements.md)，总结列出编号、状态、依据及差距；不适用也说明原因，不把设计符合或测试存在当作验收通过。

## 执行资产边界

- 能力目录、提示词归属、Tool/Service 和业务代码职责以[工程要求 REQ-002](doc/specs/engineering-requirements.md#req-002前端触发-capability执行资产保持内部化)为准；本文件只保留开发时必须遵守的简要边界。
- Python 管理 Runtime、SDK 和通用工具；能力专属实现及部署资产归 `python/capability_packs/<capabilityRef>/`，随 Runtime 部署，按静态 `pack.json` 登记 Operation。MySQL 是能力正文与 Skill 的运行时唯一可信源；显式导出的本地快照仅供审阅，不是 fallback。公开能力目录由 MySQL 控制，本地目录不自动授予或公开能力；管理端不能上传代码或指定 Python 入口。
- Capability 是业务入口，内部资产和权限由可信服务端装配，遵循 [REQ-002](doc/specs/engineering-requirements.md#req-002前端触发-capability执行资产保持内部化)。只有执行步骤、审批、并行、重试或外部副作用确实不同才拆 Workflow。
- Skill 须有可复用方法、适用条件和可验证产出；单工具包装、几条提醒和模板说明不单建 Skill。单流程规则留在其目录，共同规则只维护一份。
- 产品规则通过 MySQL 能力正文、内联指令、`skillRefs`（`requiredSkillRefs` 为必载子集）、所选能力包 `template.json.assets` 和数据库 `source.json.domains` 显式加载。公共规则归 `.claude/prompts/`，工具指引归其 `tool.json.instructionRefs`；统一装配见 `runtime/prompt_assembly.py`，不依赖开发指引自动发现，未登记及 `not_for_model` 材料不进入 Prompt。
- 数据库知识按来源集中，指标含义与 SQL 不复制到模板。未知定义不得编造 SQL，`pending`、`blocked`、`needs_definition` 不因目录整理自动升级；详见 [数据契约](doc/specs/data-source-connections.md)。
- 文稿由 Agent 依据共同规则、所选指南及授权资料自主规划、取证、撰写和核验；OfficeCLI 原生 MCP 编辑，LibreOffice/PDFium 渲染及阅读。不得新增位置地图、固定取数计划、报告状态机或自研编辑层。
- 上传模板作结构和样式参考生成新稿；预制与上传两类均须核验证据、目录和成稿，不用默认值掩盖缺口。执行规则以 MySQL document-writing 能力正文为准。
- 当前未定义项目子代理。仅记录 `.claude/agents/*.md` 中实际存在的名称、职责和场景；新增或删除时同步本节，不臆测代理能力。

## 数据、凭据与验证

- 真实环境测试、登录或截图，先查[测试环境与登录入口](deploy/README.md#测试环境与登录入口)：验业务结果优先用接口，验页面用内置浏览器；仅用户明确指定才操作本机浏览器。
- 启动 YAML 保存配置库引导及宿主参数覆盖，不加载 env 或 .local 覆盖。生产模板只列配置库，开发示例列全可选字段，见[配置字段](config/README.md)。能力、Skill、客户连接、数据源范围、秘密和运行预算只放 MySQL。
- 配置库引导凭据和加密根密钥只在私有启动 YAML，其余静态秘密加密存入 MySQL；本机真实 YAML 不提交、不进镜像，不写入代码、执行资产、Prompt、日志或报告，见[ADR-039](doc/ADR/039-mysql-runtime-configuration.md)。
- 业务 Token、Run JWT 和模型密钥用途分离；业务 Token 仅按 [REQ-001](doc/specs/engineering-requirements.md#req-001业务-token-透传与按-mcp-注入) 注入选定 MCP，不修改全局环境或跨 Run 复用凭据。
- 真实问数使用临时进程配置和只读查询，与独立基准对照；真实租户值、内部 ID、原始结果及私密验证材料留在忽略目录，不提交 Git。
- DBProcessing 的 `doc/model_context` 是双高问数外部语义来源；只提炼硬约束、业务口径及必要字段，`not_for_model` 中的 DDL、样例值、真实 ID 和人工快照不注入 Prompt。
- 普通 Agent 的 `bypassPermissions`、路径约定和容器不构成生产多租户沙箱。真实 Java 授权、撤销、文件/进程/网络/凭据隔离仍须独立验收。
- Python 回归使用 `npm test`；部署检查见 [部署说明](deploy/README.md)，真实能力回归的题库、撰写题目及判定标准统一见 [回归题目与验收](deploy/README.md#回归题目与验收)。仅文档改动按引用、契约示例及涉及资产核验，不把静态检查当作真实业务验收。

## 文档规范

- `README.md` 只写项目描述和功能；`ARCHITECTURE.md` 只保留既定九部分的职责、边界和查找入口。结构变化更新架构，不向 README 堆实现细节。
- 仅保留跨系统契约、业务口径、重要决策及必要运维信息。代码、类型、配置和测试可直接表达的事实不另写教程、代码抄本或逐次工作报告。
- 每条规则只有一个权威来源，其他文档使用链接；过期或重复说明合并后删除，历史从 Git 查找，不另建归档副本。
- 不写超过 100 行的详细教程、长篇使用/排障指南，不在 `doc/` 根目录新增冗长 Markdown。字段参考和模板业务知识按职责集中，不靠拆成大量小文件规避精简。
- ADR 放 `doc/ADR/NNN-kebab-case-title.md`，按 [模板](doc/ADR/template.md) 写背景、决策和后果，优先 20-30 行、最多 50 行；决策状态与实现状态分开，替代及删除规则见 [ADR 索引](doc/ADR/README.md)。
- 模板指南、指标定义和来源核验记录是必要业务知识；执行规则留在 `.claude/`，`doc/verification/` 只保留必要证据、未决口径和验收边界，不自动注入模型。
- 临时计划、原始日志和测试材料放忽略的 `scratch/`，不提交 Git。人工需求备忘已迁至项目外层 `../CCSDKScribe-diagrams/FUTURE-IDEAS.not-for-model.md`，仅在用户要求查看或维护时读取，不据此自行实施。
- 每次远程推送按[维护规则](scripts/doc-review-rules.json)检查用户手册与 API HTML；命中后同步改动或说明无需修改的原因。截图按[手册修改指南](doc/user-manual.md)，执行与 CI 见[推送检查](deploy/README.md#推送前的文档检查)。

## 可部署路径

- 代码、配置、资产和文档不硬编码宿主机盘符、UNC 或 Linux/macOS 主机目录。项目内用仓库相对路径，运行时由 `Path(__file__)`、配置或环境变量解析。
- 部署目录、锁文件和远端发布路径用参数或环境变量，并说明相对路径基准；运行时解析成绝对路径允许。文件引用遵循 [Runtime 文件契约](doc/specs/ccsdk-runtime-interface.md#8-文件下载模块)。
- 固定容器路径仅按明确的容器契约使用；系统解释器入口与 HTTP 路由不是宿主机路径。外部项目或用户文件只记录项目名、文件名和相对位置。
