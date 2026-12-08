# 运行与部署

所有命令从仓库根目录执行，另有说明除外。启动 YAML 和 MySQL 配置边界见[配置字段](../config/README.md)。

## 测试环境与登录入口

- **验证接口、业务结果或运行事件：** 从共享项目 `AgentResources/README.md` 找到目标环境与 `scripts/README.md` 的登记任务；需要 59 业务身份时使用 `ccsdk-token-59`。按对应接口测试，凭据只注入临时进程，不打印 Token 或整份私有文件。
- **验证页面交互或截图：** 只查本机 `deploy/environments.local.md` 中目标环境的「业务网页／业务登录」小节。在任务自己的内置浏览器打开该网页，已有登录态直接用，否则按该节登录；不要拿 SSH 或配置中心账号登录业务网页。手册取图的视口和示例要求见[修改指南](../doc/user-manual.md)。只有用户点名本机浏览器或现有标签，才操作那个窗口。
- 59 网页登录遇到图形验证码时，保持同一标签页，只截验证码图片，按[验证码登录步骤](environments.local.md#59-网页图形验证码)识读、填写或换图。
- 环境：newtest（57，单租户测试）、cloud（59，单租户正式）、appai（多租户测试）、ai（多租户正式）。新克隆需单独配置共享环境资料；连接信息和凭据不随源码分发。

## 本地开发

安装 requirements.txt，从 config/application.example.yml 准备本机 config/application.yml，按需填写工具路径。先按[首装、升级与恢复](#首装升级与恢复)初始化两库，再用 python python/server.py 或 npm start 启动。私有文件留在本机，只加载启动 YAML。

回归使用 `npm test`；部署配置回归用 `python -m unittest discover -s deploy -p "test_*.py"`。需要审阅数据库正文的本地副本时，运行 `python python/export_capability_snapshot.py <capabilityRef>`；它只读当前配置库并写入能力包，Runtime 不读取该快照。真实 API/模型验证用 `deploy/smoke.py`，必须传本次获准的 `--tenant` 和 `--domain-name`；单元测试不能代替真实模型、Java 授权和成稿验收。

文档编辑依赖 OfficeCLI，版本、来源和校验值见 [构建依赖](vendor/officecli/README.md)。Linux 镜像内置 LibreOffice/PDFium；Windows 开发先构建 `docker build --target document-renderer -t ccsdkscribe-renderer:local .`，可在 application.tools.render-image 指定镜像。渲染复测入口为 `scripts/benchmark-document.py`。

## 构建与交付

| 路线 | 入口与前提 |
| --- | --- |
| 云效镜像包 | `flow.yml` -> `build.sh` -> `image.tar` 制品 -> `deploy.sh`/Compose。部署机需可下载制品 |
| 仅构建 | 将 `flow-build.stages.yml` 用作 Flow 的 stages，保留组织自己的 sources/defaultWorkspace；无需运行密钥或部署主机组 |
| 外部 ACR 发布 | 云效拉取镜像并执行只读预检，停旧容器后用原数据卷启动新容器。镜像入口负责迁移 |

两条发布路线共用镜像 `entrypoint.py`。构建使用可信 Linux amd64 Docker/BuildKit 环境，基础镜像、PyPI、Debian 源与制品服务须可达；NODE_IMAGE/PYTHON_IMAGE/PIP_INDEX_URL/DEBIAN_MIRROR 可覆盖镜像源。OfficeCLI 随源码校验交付，不在构建时从 GitHub 下载。

Flow 模板的 Codeup 服务连接、代码源、分支及主机组 ID 由实际组织配置替换，不以 UI 显示名代替 ID；CCSDK_DEPLOY_ROOT 必填、无默认值，指向专用持久目录，预先创建其 packages/ 子目录。镜像标签取实际 Git 提交及 BUILD_NUMBER，发布前确保源码已进入所选分支。

## 配置与边界

- 启动文件从 config/application.production.yml 填写，客户配置及静态秘密只在 MySQL 维护。模板凭据不可直接启动，不将真实配置打入镜像。
- 主机预先准备 CCSDK_CONFIG_DIRECTORY/application.production.yml，只需填写配置库一节；也可用 CCSDK_APPLICATION_FILE 选择私有 YAML。deploy.sh 的相对路径基准为脚本所在 deploy 目录；直接使用 Compose 时为 Compose 项目目录。
- YAML 只读挂载到 /app/config/application.yml，配置文件及父目录须允许 UID 10001 读取/进入，不用 chmod 777。缺失挂载源直接失败，不自动生成空文件或目录。数据库 CA 按 数据库连接 tls_ca_file 指定路径另行只读挂载，相对路径基准为 /app/config。
- Flow 只构建和部署。实际配置由主机只读挂载，宿主参数的默认值和覆盖方式见[配置字段](../config/README.md)。
- Compose 路线需要 Docker、Compose >=2.30、flock、tar、sha256sum 及相应主机权限。标准容器端口为 4310，application.server 使用 0.0.0.0:4310，外部访问通过端口映射；代理和业务地址须从容器实际可达。
- 配置库地址和端口按 MySQL 实际监听填写；host 网络可直连宿主机，bridge 另配置可达地址。配置库凭据、根密钥与连接超时只在启动 YAML，其余客户配置只在 MySQL。
- CCSDK_BIND_IP 默认主机回环；跨机访问绑定内网并限制来源。SSE 反向代理关闭缓冲并配置长连接超时；JWT 时钟、issuer/audience 和密钥与 Java 一致。
- 单副本、单 HTTP worker；命名卷保存 .scribe-runs/ 的记录、SDK 历史、文件。已有部署用 CCSDK_DATA_VOLUME 保持原卷，禁止 docker compose down -v，改卷名不会迁移数据。

能力、Skill、连接与预算保存后下一 Run 生效；进程设置变更排空后重启。构建只校验源码资产，不连接客户数据库；部署 --check 连接配置库，probe 另查数据库，均不代表真实业务验收。

本机 YYAPI 试用使用独立的 [LiteLLM Compose](litellm/compose.yaml)，将 Anthropic Messages 转发为 OpenAI Responses。容器启动时将证书、私钥和两把模型凭据通过标准输入写到容器临时内存目录，Runtime 使用可信的 HTTPS 地址；该服务不随 Runtime 发布。

## 首装、升级与恢复

1. DBA 创建 MySQL 库，并在启动 YAML 的 `config-database` 中配置账号。升级及恢复需要账号能读写本产品表、创建和修改表及索引、删除并重建备份中的表。配置库可与其他产品共享，各自按表授权。
2. 只有首次初始化空库时，才需要另备初始配置 JSON，并设置 `CCSDK_INITIAL_CONFIG_FILE` 指向它。文件只含模型和 JWT 密钥等初始数据，不含 MySQL 账号；三个 JWT 密钥分别与对应调用方约定。初始模型密钥及 JWT 密钥按现有规则加密入库，之后不再需要此文件。部署脚本会把它通过标准输入只交给一次性升级容器。

   ```json
   {"initial":{"model":{"name":"<模型名>","baseUrl":"<HTTPS 模型地址>","apiKey":"<供应商密钥>"},
               "security":{"runtimeJwtSecret":"<执行密钥>","observationJwtSecret":"<观测密钥>","configurationJwtSecret":"<管理密钥>"}}}
   ```

3. 在单副本维护窗口停止新 Run 和配置写入，等待在途 Run 完成。镜像 `--check` 只读核对已挂载的存储。只挂 YAML 的预检容器校验配置库，SQLite 留给挂卷的正式容器检查。已知且可升级的旧版本可通过预检；未知版本或配置库不可读会阻止发布。
4. 直接启动镜像时，入口独占 `/app/.scribe-runs`。发现待升级步骤时，把配置表、RunStore 和观测 SQLite（含已有 WAL、SHM 和回滚日志）成对备份至卷内 `.migration-backups/auto.*`，再迁移并启动服务。自动快照跳过工作区和成果文件，备份空间随数据库大小增长。镜像保留最近两份自动备份；新版数据库快照在启动轮换时校验并腾出名额，旧版整卷摘要及淘汰在 HTTP 就绪后后台处理，避免启动时重读大归档。运行账号须能按原所有权恢复数据库文件。应用启动期间的异常由镜像恢复快照，并阻止同一容器重试迁移。
5. 发布机健康等待需覆盖备份、升级和启动。强制终止可能打断迁移或恢复，部署器仅回退镜像可能无法启动。发现 `.migration-backups/pending` 时保留现场，停写后用同一迁移镜像挂原卷和私有 YAML，执行镜像命令 `restore /app/.scribe-runs/.migration-backups/pending --volume-name ccsdk-runtime-data`，恢复成功后启动匹配的镜像。HTTP 端口绑定并开始服务后，恢复快照会覆盖其后的写入。

Compose 发布由 `deploy.sh` 在停服后调用维护命令，备份并恢复自有配置表和完整数据卷。备份保存在 `CCSDK_CONFIG_DIRECTORY/migration-backups/`，可用 `CCSDK_MIGRATION_BACKUP_ROOT` 指定其他持久目录。可显式执行 `sh deploy/deploy.sh upgrade "$backup_dir"` 或 `backup "$backup_dir"`。失败后按输出执行 `sh deploy/deploy.sh restore "$backup_dir"`，它同时恢复原数据和镜像。保留原私有 YAML、CA 和根密钥，必要时用 `CCSDK_ROLLBACK_APPLICATION_FILE` 指定原 YAML。

本机非容器升级可在仓库根目录执行 `python deploy/entrypoint.py upgrade`；空库首次初始化通过标准输入传上述 JSON。`CCSDK_INITIAL_CONFIG_FILE` 供 Compose 部署使用，相对路径以 `deploy` 为基准。

## 独立观测接入

观测库固定为启动 YAML 中 `server.run-db` 同目录的 `observation.sqlite`。从旧版升级时，位置相同会沿用原库。位置不同时，升级命令复制历史记录及采集游标，并保留原文件以便恢复。使用过自定义位置的环境，先确认升级进程能在原路径访问旧文件及其 WAL，卷外文件另行备份。若确认该路径从未生成观测库，可先在旧配置中将路径改回默认的 `.scribe-runs/observation.sqlite`。若目标已有不同的观测库，升级会停下，保留两份数据供核对。

MySQL `settings/runtime` 的 `value.observability.enabled` 控制采集，重启生效。采集平台与 Runtime 使用相同 observationJwtSecret，该密钥与执行及管理密钥分离。Hawkeye 接入源填写 Runtime 根地址，实例标识及游标由平台发现和维护；替换待采库后重新登记。

带专用 observation.read JWT 核对 /internal/observability/v1/info、records、snapshot、metrics；关闭返回404，缺密钥返回503，无效授权返回401。紧急停采在 application.diagnostics.disable-observability 设置 true 并重启；正常采集以 MySQL 为准。

## 验证与回滚

`build.sh` 运行镜像测试并导出校验和；部署校验 SHA-256 后 docker load，以 Compose `--pull never` 启动。CCSDK_SMOKE_TEST=1 且显式设置 CCSDK_SMOKE_TENANT 增加健康、未认证拒绝、签名 Run、真实模型和 SSE 检查；关闭时不能宣称真实链路通过。

数据库版本变更按[维护窗口](#首装升级与恢复)回滚。历史测试及仍未验收的范围见 [验收记录](../doc/verification/acceptance.md)。

## 回归题目与验收

自动测试输入在 `python/tests/test_*.py` 及其夹具；基础模型冒烟题在 `deploy/smoke.py`。真实能力回归统一使用下列来源，不自动并入 `npm test` 或云效构建；每次完整能力回归包含两套问数题库、简单撰写、联网搜索、搜索后撰写、搜索后图表及预热池6并发观测。双高数据长文用于验证长文质量和比较推理档位。专项抽测须列出选题及未测范围。创建 Run 时须同时传本次学校的 `domainName`，冒烟与压测脚本以 `--domain-name` 接收。

| 能力 | 题目来源 | 预期结果 |
| --- | --- | --- |
| 校园大脑问数 | 同级 Eval 项目的 [职业院校对比与常模分析测试问题集.json](../../Eval/职业院校对比与常模分析测试问题集.json) | 保留题目顺序及多轮会话关系；答案的指标、年份、学校范围、排名/常模类型与授权上游证据一致，缺项明确披露 |
| 双高问数 | 同级 Eval 项目的 [双高问题测试集.json](../../Eval/双高问题测试集.json) | 与独立只读查询基准核对数值、年度、单位及项目/租户范围；缺失值不当作零，当前值不冒充历史值 |
| 简单撰写 | 下方 `WRITING-SMOKE-01` | 实际生成、发布并授权下载 DOCX/PDF；事实、结构和逐页格式均通过 |
| 双高数据长文 | 下方 `DH-LONG-REPORT-01` | 使用本轮授权数据库及实际证据，发布可下载的带图表长报告；分开判定来源、数值、结构与版式 |
| 双高工作简报 | `DH-BRIEF-01`：通过 `doublehigh-report` 分别生成全校月报、授权专业群的完整阶段与单月简报，并换一个绩效登记情况不同的专业群复验 | 独立封面、横向三章十一表，原样发布 Word 和 PDF。全校范围对账目录的纳入项目、其他类别和无标记项目。表3、4按任务核对直接负责人及主部门，月内反馈保留日期与实填进度。表6至8分别核对资金来源、二级预算及部门。表9至11只计三级绩效，正文的达标、未达标及缺填项数与同范围明细核对。记录成稿用时 |
| 联网搜索 | `WEB-SMOKE-01`：普通会话联网查教育部《2024年全国教育事业发展统计公报》的发布时间、2024年高等教育毛入学率，并附原文链接 | 实际调用搜索；日期、数值、单位与可访问的官方原文一致，检索不到明确披露，不用模型记忆冒充搜索 |
| 搜索后撰写 | `WEB-WRITING-01`：`document-writing` 先联网核实上述公报，再生成250—400字《2024年高等教育发展简报》，含“核心数据、口径说明、来源”及原文链接，交付DOCX/PDF；不得补写未核实数据 | 搜索先于成稿；来源、事实及统计年度一致；文件按简单撰写同样核验下载、内容和逐页格式 |
| 搜索后图表 | `WEB-CHART-01`：`chart-generation` 联网核实教育部2022—2024年高等教育毛入学率，按年度升序生成正文内Mermaid折线图，标注百分比和官方来源；缺失年度不补零 | 实际搜索后调用图表工具；图表输入与官方证据逐项一致，Mermaid可渲染，正文保留来源；不把HTML、图片或下载文件当本能力默认交付 |

题库按仓库根目录的 `../Eval/` 查找，JSON 是唯一维护和执行来源，原 Word 仅作转换来源保留；结构及待补条件见 [Eval 题库约定](../../Eval/README.md)。按 `cases` 选题，同一用例的 `turns` 顺序共用业务会话，不同用例新开会话；`needs_context` 不直接执行，`needs_parameters` 须先绑定必需参数，未执行/被阻塞单列，不计通过。题目不复制到执行资产；缺失时报告未执行，不用仓内 `midterm-qa-cases.json` 替代（该文件用于中期报告查询覆盖检查）。执行前记录源码版本、环境、模型、题库文件摘要、用例/轮次编号、执行日期及时区，原始问题、实际发送文本、答案、Run/SSE、基准与文件只留忽略的 `scratch/`。真实身份和凭据沿既有授权链路提供，不写入题目。

`WRITING-SMOKE-01`：选择 `document-writing`，新建会话，不选预制模板、不附文件；发送以下完整题目：

> 请只根据以下虚构测试资料，生成《教师数字化教学培训简报》，交付可下载的 DOCX 和 PDF。资料：2026年11月6日，教学发展中心在实训楼201室举办培训，24名教师参加；两个环节依次为“教学平台操作演示”（40分钟）、“课件制作练习”（50分钟）。不得增加讲师、满意度、考核结果等未提供事实，不联网、不查询数据库。正文约250—400字，包含“活动概况”“培训安排”“资料缺项”三个一级标题；“培训安排”下放一个3列、3行的表格，表头为“环节、内容、时长”，两条数据为“1、教学平台操作演示、40分钟”和“2、课件制作练习、50分钟”。资料缺项明确写“讲师、满意度及考核结果未提供”。使用A4纵向、四边页边距2.5厘米、标题居中黑体16磅、一级标题黑体14磅、正文宋体12磅；全文1—2页，无需目录，表格有可见边框。

验收分别记录“链路、内容、格式”，全部通过才判本用例通过：

- 链路：真实模型执行到 `run.completed`，DOCX/PDF 均为可用成果并能通过授权文件接口下载；下载内容与发布文件摘要一致。只有文字承诺、附件链接或上传 ready 不算通过。直连 Runtime 的结果不得写成 Java 全链路通过。
- 内容：标题、日期、地点、24人、两环节及40/50分钟准确；三个章节和缺项说明齐全，未补写未知事实；正文长度符合题目要求，表格内容逐格核对。
- 格式：DOCX 可被文档解析器打开，含真实段落/表格及标题样式；核对纸张、页边距、字体字号、对齐和表格行列/边框。PDF 可解析且1—2页，全文与DOCX一致；逐页渲染检查中文、表格、换行，无乱码、裁切、重叠或多余空白页。复用 `scripts/benchmark-document.py`、`scripts/audit-report.py` 辅助核验，脚本成功不能替代视觉检查。
- 结果：保存输入、Run标识、执行终态、耗时、脱敏错误、文件摘要、结构检查和页面核验结论。失败分为链路、内容或格式失败；未执行/被阻塞单列，不计通过。简单撰写通过不代表预制/上传模板、长报告或复杂目录验收通过。
- 状态观测：各场景保存Python公共SSE与私有观测游标，按Run、scope、toolCallId关联开始/进度/结束，记录同名工具的独立调用次数、耗时及失败；进度事件不算新动作，空文案不丢弃业务事件。并列保存Java下发状态以核对转换，无法采集浏览器渲染时明确标为未测。

### 双高数据长文：DH-LONG-REPORT-01

新会话选择 `document-writing` 和 `doublehigh-annual`（测试环境须先登记模板）。题目：请使用本轮授权双高数据写年度建设报告，按指定年度及反馈窗口覆盖项目群、建设、资金、执行、反馈与待补材料。内部数据缺项时，仅补充适用的官方公开资料并标明出处，无法核实则说明缺口。按[模板指南](../python/capability_packs/document-writing/templates/doublehigh-annual/writing-guide.md)填写并核对独立封面的标题和日期，正文约 5,000–8,000 字，交付可下载的 DOCX 与 PDF。

- 独立能力对照可将[长文实验提示](longform-writing.prompt.md)作为候选能力正文，登记同一模板和授权数据源，挂载 `data`、`web`、`images`、`office`、`documents`、`artifacts`。该文件供本地评估与配置审阅，Runtime 不从此处读取部署配置。
- 执行前冻结年度、反馈窗口、授权范围、模板和证据基准；样本至少两个双高项目群，每群有本年度阶段、3 个一级任务及 20 个三级任务，合计至少 50 个三级任务、8 条期内已审核反馈及两类资金来源。资金与任务须有可复算记录。样本不足记未覆盖，不换租户、不补造数据。
- 用独立只读基准复算任务与资金比例、反馈去重、缺失值及图表数字，分开年度与全周期、当前值与历史快照。核对至少五类表、项目群关系图及资金与执行两幅图、真实目录和页码、长表续页表头、全页视觉与授权下载。缺必要章节或图表、错用数据范围或资金分母、捏造事实、来源混写、文件不可用或严重版式错误，均不通过。
- 评分为内容 20、数值与范围 30、证据与缺项 20、图表一致性 10、版式 20；无硬性失败且总分 ≥85，数值、证据和版式各 ≥80% 才通过。对照推理档位时，每档同条件至少两次，盲评通过率、分数、耗时、调用次数及可核实费用；条件变化的样本单列。版式演示数据不计入真实业务通过率。

### 预热池与6并发：POOL-SMOKE-01

沿用既有业务授权和独立 `observation.read` 观测授权，通过 `/internal/observability/v1/snapshot` 每秒采样，并按游标收集 `records` 的 `pool`、`prewarm` span、`client_acquired` 及 Run 耗时；记录丢失、游标缺口或权限不足时不能判通过。原始证据放本轮 `scratch/`，记录观察起点和终点。

执行前记录 `max-idle`、`max-starting`、内存阈值及观察窗口（默认每阶段120秒，可事先按环境调整，属于测试截止时间而非产品SLA）。六次预热命中以目标配置匹配的 ready 至少6个为前提；条件不足单列，不擅自调整线上配置。先检查宿主机和容器有效剩余内存、磁盘、OOM记录及 `memory_paused`；内存保护触发时标为环境阻塞，不降低保护阈值强跑。暂停后的后台预热需有效剩余内存达到阈值2倍且经过30秒冷却；业务启动等待期间暂停补池。

| 阶段 | 输入与执行 | 期待输出与判断 |
| --- | --- | --- |
| 初始预热 | 在内存恢复或已授权启动后观察；不为测试擅自重启服务 | 容量充足时 `ready` 达到配置目标（通常6）；记录首个可用、全部就绪和单Worker预热耗时；已有满池但无启动证据时，启动速度记未测 |
| 首轮6并发 | 同配置的6个独立新会话，同时发送基础算术题 | 六轮均完成且答案为391；每轮关联不同Client/Worker归属，`client_acquired.source=prewarmed`；记录领取耗时、首字和总耗时，不能只凭总hits变化判本轮命中 |
| 消耗后补池 | 从领取发生前持续观测至库存恢复 | 在内存允许且没有业务等待启动时自动补回目标，记录首次库存下降至恢复耗时、最低ready和补充数量；`starting + businessStarting` 不超 `max-starting`，无持续失败重建 |
| 复用与再次命中 | 先让原6会话同时续聊一轮，再等满池后新建另一组6会话并发 | 续聊6/6为 `session_reuse`，不当作预热命中；新会话6/6命中预热，再次自动补池；三轮共18次请求，前后轮独立统计 |

同步记录 ready/starting/live/retiring、hits/misses/failures增量、memory_paused、pendingRuns、宿主机可用内存、容器内存/CPU/PID及OOM增量；按阶段输出预热、补池、领取、首字和总耗时的样本数、中位数、P95与最大值。六样本的P95通常等于最大值，不据此推断生产容量；无既定速度基线时只报告实测，不宣称提速。

内存保护或业务启动等待期间补不满记资源受限；资源充足却超出观察窗口未补齐记失败。请求须无错误、无凭据/会话串用、无OOM或进程持续增长；与非测试会话交叠导致无法归因的指标记未核实。`deploy/loadtest.py --concurrency 6` 可复用基础负载和资源采样，但其默认多轮只续用同一组会话，不能单独证明新会话补池与再次命中；须补充上述阶段及观测证据。

## 推送前的文档检查

- 普通功能或修复通过检查后，默认提交源码并发布 Codeup `dev` 开发快照；用户明确排除远程发布时除外。提交后，在当前会话展示版本编号、产品版本和更新内容，使用以下三行格式且版本号保持一致。按当前 dev 发布信息和[实现流水线 Skill](../.agents/skills/ccsdk-implementation-pipeline/SKILL.md)选定版本，向 `scripts/publish-codeup.py` 显式传入版本及更新说明；发布检查通过后直接推送，不再等待重复确认。

  ```text
  版本编号:[vX.Y.Z]
  产品版本:[vX.Y.Z]
  更新内容：<本次更新摘要>
  ```

- main Flow 部署是独立路径，仅在用户明确要求时采用；由用户自行触发，或按用户明确要求执行。推送 Codeup `dev` 快照不触发也不替代 main Flow 部署。

- 每次推送按[共享规则](../scripts/doc-review-rules.json)读取源仓库、触发路径和目标文档。始终验证提交中的[手册](../doc/user-manual.md)链接、1920×1080 JPG 及 [API 页](../doc/python-api.html#change-rules)链接和 JSON；命中路径表示需要复核，不等于界面或接口一定变化。
- 命中时在触发提交或后续提交更新目标文档；若只是内部变化，在提交正文末尾另起一段写 `Docs-Manual: 具体原因` 或 `Docs-API: 具体原因`。两份都命中就分别说明。跨仓更新用 `Docs-Manual: updated <完整文档提交 SHA>`（API 同理），先把文档提交推到共享源码仓供 CI 检出。首次推送或无共同发布基线时，在候选提交末尾明确核对两份。
- 完整源码安装 Python 依赖后，用 `git config --local core.hooksPath .githooks` 启用推送前检查；前端保留 Husky，Java 使用同名钩子目录。前端与 Java 另设 `git config --local ccsdk.docsRepo <完整源码目录>`；CI 可用 `CCSDK_DOCS_REPO` 注入此目录，不需要 59 登录资料。Git 提供每个 ref 的新旧提交，检查涵盖本次推送的全部差异。
- 完整源码的 GitHub push/PR 执行同一检查及 API 契约测试；在前端/Java 的远端流水线检出完整文档仓和业务仓历史，从业务仓运行 `python "$CCSDK_DOCS_REPO/scripts/check_docs.py" check --project web --base "$BEFORE" --head "$AFTER"`（Java 改为 `java`）。基线是该 ref 推送前的 SHA，不要用 `HEAD^`。远端强制合并或部署前通过，须在对应平台设置必需检查。
- Codeup 开发快照使用 `scripts/publish-codeup.py`：在过滤文档前核对完整源码、运行 API 契约测试，并把源码 SHA、两份结论和发布树写入快照的 `deploy/doc-review.json`。Flow 构建前核对回执与实际发布树；手册、API 正文及私有登录资料不会随镜像交付。版本推送与下方的 HTML 站点发布是两项操作。

## HTML 文档发布

接口参考发布为 [Python API 文档](https://cp.stringedu.com/ccsdkscribe/python-api.html)。设置 CCSDK_DOCS_RELEASE_SCRIPT/CCSDK_DOCS_INCOMING_DIRECTORY，或传 -RemoteReleaseScript/-RemoteIncomingDirectory；远端路径须符合脚本的 POSIX 路径白名单。

运行 `powershell -ExecutionPolicy Bypass -File ./scripts/publish-docs.ps1`：只提交 HTML 改动、上传确定 Git 版本、原子切换并核对公网 SHA-256，不执行 git push，也不提交其他暂存文件。回滚传 `-RollbackRelease <Previous>`，通常无需重载 Nginx。

远端脚本由 SSHCloudServer 项目的 `deploy/ccsdkscribe-docs/` 维护，本地依赖 Windows Git、OpenSSH 和 curl。文档整理或本地提交本身不代表已发布公网。
