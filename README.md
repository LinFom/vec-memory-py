# vec-memory-py

自托管的 Python 多空间记忆服务，接替 [vec-memory](https://github.com/LinFom/vec-memory) 的 Node.js 版本。提供消息归档、证据追溯、关键词与向量检索、人物和事件记忆、HTTP API 及本地管理页。可选用 CPU 运行 Qwen3-VL 做本地图文检索。

从旧版升级请先看[多账号服务](#多账号服务)。迁移会创建一个独立目录，保留原空间和凭据摘要。切换嵌入模型时需[重建旧索引](docs/local-vl.md)。模型权重、账号和记忆数据均不随代码分发。

## 本地运行

需要 Python 3.13 和 uv。在 PowerShell 中执行下列命令。示例使用空白开发库，令牌只在当前终端环境生效。

```powershell
uv sync --locked
New-Item -ItemType Directory -Force private | Out-Null
uv run vec-memory init private/demo.sqlite demo
$env:VEC_TOKEN = (uv run python -c "import secrets;print(secrets.token_urlsafe(32))")
uv run vec-memory serve private/demo.sqlite demo
```

默认仅监听 127.0.0.1 的 18091 端口。每个实例只绑定一个空间。打开 http://127.0.0.1:18091/ 进入只读控制台，使用 demo 和本次终端的 VEC_TOKEN 登录。打开 http://127.0.0.1:18091/docs 查看请求格式。业务接口需要 Authorization 请求头，值为 Bearer 加空格和令牌。

| 路径 | 当前行为 |
|---|---|
| GET /health 和 /api/v1/version | 存活及开发版能力声明 |
| POST /api/v1/spaces/{sid}/messages | 批量写入、重复提交和冲突回执，最多 500 条 |
| POST /api/v1/spaces/{sid}/history-search | 开发版原文查询，仅在指定 scope 内按时间倒序返回最多十条 |
| GET /api/v1/spaces/{sid}/readiness | 检查绑定空间的数据库访问 |
| PUT /api/v1/spaces/{sid}/entities/{key} | 登记身份、名称和别名 |
| POST /api/v1/spaces/{sid}/memories | 同场合证据校验、操作去重与内容冲突 |
| POST /api/v1/spaces/{sid}/recall | 关键词及向量混合召回，支持预览 |
| POST /api/v1/spaces/{sid}/observations | 按版本写入有原文证据的事项，支持 record@1 的 observation v1 和 v2 |
| POST /api/v1/spaces/{sid}/adoptions | 60 秒有效期、选择性采用与重放去重 |
| POST /api/v1/spaces/{sid}/working-state | 分项合并私有思考与会话状态 |
| POST /api/v1/spaces/{sid}/role-memory | 角色经验读取、清单与版本冲突检查 |
| POST /api/v1/spaces/{sid}/doctor/preview | 强制使用只读连接，不产生回执 |
| GET /api/v1/spaces/{sid}/doctor | 只读检查 SQLite、导入计数与待处理数，大库需要几秒 |

```json
{"messages":[{"messageId":"m-1","conversationId":"c","actorId":"u","role":"user","timestamp":"2026-12-26T08:00:00Z","text":"喜欢喝热茶","scope":{"kind":"private","id":"c"}}]}
```

查询请求示例为 `{"scope":{"kind":"private","id":"c"},"query":"喝热茶"}`。写入返回成功表示原文和待处理任务已提交。当前召回覆盖原文、显式事实、旧版事实与事件、局部向量检索和新增消息的部分中文表达。不同版本的排序和画像投影存在差异，迁移时请检查本地数据与召回结果。

## 从冻结副本导入

把单个空间的离线副本放到 private/demo 下。目录名必须与空间 ID 一致。目标使用单独的新数据库。以下命令在当前项目目录执行。

```powershell
uv run vec-memory import private/sample.sqlite demo --source private/demo
uv run vec-memory audit private/sample.sqlite demo
uv run vec-memory index private/sample.sqlite demo
uv run vec-memory search private/sample.sqlite demo --search private c 喝热茶
uv run vec-memory trace private/sample.sqlite demo --record messages m-1
uv run vec-memory doctor private/sample.sqlite demo
```

- import 按行校验 input/*.jsonl 的 DurableLog v1 序号、操作、前序摘要、内容和消息指纹。每五千条提交一次。同一副本中断后重跑原命令。禁止并发执行导入，源文件变化后请用新目标。单个空间完成全部验收后才能使用。
- 附加导入 legacy/data/memory-vec 下的事件、事实槽位和人工修订，以及 imported-source/memory/evidence.jsonl。保留原始记录，运行 project 后将修订应用到召回使用的旧版画像。缺少的附加文件不会生成对应计数。trace 可按 messages、events、slots、revisions 或 evidence 和原标识查看原始记录。
- audit 将已导入各文件的原始字节按顺序重新拼接计算摘要，与导入清单比对。只证明列出的文件一致，无法证明整个旧库已覆盖。doctor 不写入数据，不执行修复。
- index 显式构建 FTS5 三字符索引并安装增量插入触发器。少于三个字符的查询回退到会话扫描。索引只支持追加，不能在外部直接修改表或重新编号 rowid。
- private 目录保存本地副本与基线，已排除在 Git 之外。查询和 trace 可能输出私人内容。测试使用合成数据。

## 验证

```powershell
uv run pytest -q
uv run ruff check
uv run python tools/bench.py private/sample.sqlite demo -n 200
```

基准工具选择消息量最大的会话，按时间取最近符合条件的消息前六个字符交替执行两种查询，逐项比对结果。只打印统计数字。详见 [开发验证记录](docs/validation.md)。


## 适配器与控制台联调

联调脚本创建临时目录和随机本机端口，结束时销毁临时库。测试数据仅含合成聊天。加 --ui 时需本机有 Chrome。

```powershell
$adapter = '../linfun-agent/plugins/memory-vec/protocol-v1.mjs'
uv run python tools/bridge.py $adapter
uv run --with playwright python tools/bridge.py $adapter --ui
```

导入命令还会读取 input/entities.json、working-state.json 和 role-memory/lessons-*.json，保留原文件及摘要，再建立业务表。相同副本重复导入保留已更新的状态。只读诊断不会执行导入或重建。


## 旧版事实与事件

在 import 完成后显式运行下列命令。源目录需要包含同一空间的 normalizer 身份文件与原始密钥，或已从同一快照生成的 mapping.json。请使用完整冻结副本，确认人工修订和合并记录没有遗漏。

```powershell
uv run vec-memory project private/sample.sqlite demo --source private/demo
```

按证据数量、版本号选取旧版事实，应用合并清单、人工新增、隐藏、替换、恢复。重建过程只重写旧版派生查询表。不能唯一确定来源会话或人物的字段保留在原始归档，计入 unresolved。事件只采用有明确会话且未被取代的记录。工具 tools/projection.mjs 接受旧仓路径和带 mapping.json 的空间副本路径，使用旧版代码独立计算可见字段摘要。


## 旧向量导入与查询

先运行 import 和 project。源副本需有 legacy/data/memory-vec/vector-active.json 和对应 vector-generations 目录。开发实例停止时执行下列命令，启动时加载已发布的索引。

```powershell
uv run vec-memory vectors private/sample.sqlite demo --source private/demo
uv run python tools/check_vectors.py private/demo private/sample.sqlite
```

每空间保留独立 SQLite 目录表与同目录下按内容摘要命名的 .f32 文件，迁移时两者都需保留。加载时检查目录与矩阵摘要，按会话范围截取向量。排除删除记录、无对应会话的小时摘要、无有效事件记录的旧事件。旧库导入主向量代次。新增原话和事件可单独开启增量向量，按编码身份分开保存。

- 默认离线工作。根据同会话词项命中取最多四条已有向量作为查询示例，再按余弦相似度扩展。没有样本时使用关键词。离线查询不具备对全新语义直接编码的能力。
- 可选 serve 参数 --embedding-config 指向私有 JSON，字段为 endpoint、model、dimensions、revision 及可选 instruction、timeout。密钥从 VEC_EMBED_KEY 读取。使用旧矩阵时会核对编码身份，近期和增量索引使用各自的编码身份。代码替换目录中已知身份并拦截部分敏感格式，未验证与旧版出境归一化完全一致，当前联调使用合成请求。
- 请求 mode 指定 keyword 时不查向量。人物过滤查询排除没有可靠人物证据的摘要。doctor/preview 始终在本机执行，不请求模型。debug 中的 vectorMethod 区分 embedding 与 local-centroid。

## 新消息的后台加工

启动服务后自动消费 jobs 中已提交的新增消息。当前识别明确的中文第一人称偏好及称呼，按事件时间保存版本。30 天内至少两个不同 UTC 日期重复表达才形成带证据的偏好印象，每天只计一次。置信度是规则评分。最近一次明确陈述优先，旧印象保留历史。该规则尚未覆盖自由表达、反讽和所有歧义。旧库原文不会自动重跑加工。

## 备份和旧版转换

先在独立目录测试。若设置 VEC_BACKUP_PASSWORD，命令会用它加密新包、解密旧包。未设置时新包为明文。下面前两条针对旧版完整空间包，后两条演示 Python 原生包的备份和恢复。目标目录必须尚不存在。

```powershell
uv run vec-memory inspect private/old.vmb demo
uv run vec-memory convert private/old.vmb demo --destination private/converted
uv run vec-memory backup private/converted/memory.sqlite demo --destination private/native.vmb
uv run vec-memory restore private/native.vmb demo --destination private/recovered
```

- inspect 和 restore 支持旧版 VMB1、VMB2，服务包用 @service 代替空间名。restore 只解包到新目录。convert 才会把完整的旧空间包转换成 SQLite、向量矩阵及 migration.json，完成日志和数据库校验后发布。保留原包，旧服务配置、用量等未全部转换。
- 可以用 --expected-checksum 绑定已检查的包。CLI 原生备份包含角色状态和原文。Node 可以检查外层 VMB2，但无法直接运行其中的 Python 数据库。
- 设置独立的 VEC_ADMIN_TOKEN 才会启用 /api/v1/admin/backups。创建时指定 spaceId，默认 evidence 模式排除原始消息及角色文件，派生内容仍可能包含私人信息。完整模式用 mode=full，包含角色状态还需 includeRoleNotes=true。
- 管理接口支持进度、下载、预览和本机同空间完整原生包恢复。恢复需指定与当前空间相同的 owner 和 spaceId、replace=true 及预览的 expectedChecksum。恢复前暂停新请求和后台写入，生成回退包。未包含角色文件时保留现有角色状态。管理操作与只读自检分离。

## 事项与提醒

在服务启动前设定 VEC_REMINDER_TIMEZONE，例如 Asia/Shanghai，默认 UTC。相对日期按消息发送时刻计算。支持“明天下午三点半提交报告”“提交报告改到后天”“取消提交报告”等明确语句。改期和取消要求同一会话、同一发言人及唯一匹配的任务。多日期、转述和模糊说法可能无法识别。

用 recall 查询已记录的事项，例如：

```json
{"purpose":"query","scope":{"kind":"private","id":"c"},"observations":{"status":"planned","order":"dueAt","limit":20}}
```

asOf 限定记录时间，effectiveAt 限定生效时间。count 和 sum 在证据缺失时返回空值，sum 还要求单位一致。自动召回按到期窗口返回一条提醒，60 秒内暂不重复投递，采用后对该版本永久去重。仅日期的事项按当地日历日判断。preview 和 doctor/preview 不领取提醒，也不写回执。

## 近期记忆和连续状态

下表路径相对于 /api/v1/spaces/{sid}。查询使用 POST，明确标注 GET 的除外。

| 接口 | 行为 |
|---|---|
| GET /status | 返回消息、实体、队列、索引和模型配置概况。只读，不执行重建 |
| /recent-memory、/recent-memory/query、/recent-memory/source | 使用当前会话的用户证据写入，支持关键词和可选语义检索。打开来源可强化，30 分钟冷却。支持 event: 原话和时间窗口 |
| GET /recent-memory/retired | 仅管理员可读最近 50 条已退役且未取代的旧事件 |
| /workspace | ensureScene 同步群名，scenes 和 query 查询，entry 写入，support 补证。管理员可通过 state、scene、preview、retract 管理，修改使用版本与预览令牌 |
| /temporal-memory、/temporal-memory/query | 原话必须出自同会话本人，断言值须出现在原文。可查询 current、history 或 allAttributes，支持生效、过期、例外和撤回 |
| /continuity-tasks、/continuity-tasks/query | 有来源的待办，可完成或取消。按 expectedRevision 防止并发覆盖 |
| /role-notes、/role-notes/query | 按会话和 roleId 分隔 thought、concern、day。计划转为已发生需要原话 |
| /experiences、/experiences/query | 按角色管理经验。自动查询只返回唯一匹配全部线索的已验证经验。验证检查调用方提交的试验和样本编号及结果，未独立执行试验 |

同一空间内，显式标记 portable 的已验证经验可以跨会话提供摘要，其他会话看不到试验和原话引用。不同空间不共享。场景的人工命名优先，普通写入必须在已绑定会话。仅管理员可确认或设置 shareable。管理员可维护账号关联，修改人物字段前可预览受影响的场景记录。

若在私有嵌入配置中设置 indexRecent 为 true，后台会将近期记忆标题、详情和标签发到指定嵌入端点。默认关闭。请求失败后间隔 30 秒重试。常规召回可复用查询向量。只读预览不调用外部模型。旧事件强化保留在新日志，尚未完整继承旧版独立命中日志。

## 离线交换

以下命令使用已有的 demo 数据库。validate-import 只读取输入文件，数据库位置参数沿用现有 CLI 格式。import-document 写入前复核空间、说话人、原话角色和会话，任一冲突整批回滚。未署名条目不参与召回。署名历史条目仅在显式 purpose=query 时作为未核验内容返回。随附原话进入原文库，可按原话检索，不排入新消息加工队列。

~~~powershell
uv run vec-memory validate-import private/demo.sqlite demo --source private/history.json
uv run vec-memory import-document private/demo.sqlite demo --source private/history.json
uv run vec-memory export-records private/demo.sqlite demo --namespace vec-memory.capture --include-observations --destination private/records
uv run vec-memory restore-records private/records demo --destination private/imported
~~~

通用历史文档遵循 vec-memory/import@1。逻辑包使用 vec-memory/bundle@1 与 vec-memory/record@1。默认导出消息，加 --include-observations 可包含事项、近期记忆与使用记录、时间记忆和连续任务。再加 --include-role-notes 才包含角色笔记。导出命名空间须与来源一致。恢复到新目录，验证分段摘要和引用后发布。资产、未知能力和未支持的数据集会被拒绝。逻辑包不覆盖全部画像、场景、经验及历史导入条目，完整保留请用原生备份。

## 人物、关系和群聊印象

- 在空间的 /discoveries 写入有证据的发现，GET /subjects 查询事物，按 ID 查看详情。/subjects/{id}/revisions 支持更正与撤回。/people 查看人物字段，管理员可预览依赖，按 expectedEtag 替换、隐藏或恢复。
- /graph、/graph-evidence 和 /graph-memories 提供关系及其来源。普通凭据按会话查看，管理员可维护 /relationships、/graph-identity。离线执行 `uv run vec-memory graph-index private/demo.sqlite demo` 可生成关系图索引，查询会合并索引生成之后的新消息。自检不会重建索引。
- 启动 serve 时添加 `--scene-culture` 才启用群聊印象，默认关闭。仅针对当前群或频道、conversationId 与会话一致、agentView=true 的自然自动召回。已有场景条目必须有同会话用户原话。询问群氛围时，取近 90 天最多 60,000 条消息，按本机日历日统计。至少两人、两天提及才算反复出现。Agent 的参与和过去感受单列。直接问具体说法时可返回单条有证据的旧解释。此开关控制召回，不会自动生成场景条目。

## 可选模型加工

通过 `serve --model-config private/model.json` 指定 endpoint、model、可选 timeout 和 automatic。密钥来自 VEC_LLM_KEY。automatic 默认为 false，显式开启后会将新用户发言按会话分批发送给指定模型，每批最多 20 条，单条最多 1,200 个字符。发言人与提及对象使用批内代号，正文可能含真实身份。输出分别存为本人陈述、主观印象、事件摘要或关系等，保留引用。引文匹配只能证明原话存在，推断仍可能出错。

管理员可用 /relation-backfill 预览、启动、暂停或恢复指定时间范围的关系加工，GET /jobs 和 /jobs/{job_id} 查看进度。已配置模型时，手动启动的关系加工会提交对应历史文本。自检不会触发推理、重试或修复。

嵌入配置中的 indexMessages、indexEvents 和 indexRecent 分别控制新增用户原文、加工事件和近期记忆是否发送至嵌入模型。默认不打开这些后台任务。自检中可查看证据缺失、索引、队列和模型调用异常。只读预览不会产生使用回执。

## Agent 追问与话题目录

服务声明 natural-recall 与 contextual-recall。带 context 的自动召回按当前问题控制返回数量。用户追问具体事项的后续时，按发言人和会话筛选原话，最多沿两次回复追溯计划和结果。只接受时间顺序合理的关联，已纠正的旧结果不再作为结论。当前状态优先取未过期的本人自述，最新陈述被撤回时提示待确认。未确定发言人时不会凭最近一条群聊猜测归属。

开启 Agent 的 globalOverview 后，可通过 includeOverview 请求带有原话证据的话题目录，限于当前会话。目录中的 recurring 表示多个窗口提到，longTerm 表示旧版已提升为长期话题。显示目录不会强化记忆。目录目前排除未解析的旧版人物标签。

## 整理进度和手动任务

- POST /api/v1/spaces/{sid}/coverage 按 scope、from、to 查询至多七天的半开区间，时间单位为毫秒。pending 表示尚未处理的用户发言数，eligible 表示旧游标之前没有覆盖的可补录条数。旧库的 consolidate/state.json 在新导入时随原始记录归档。已在此功能之前生成的副本需要从带状态文件的源重新导入才能继承旧游标。
- POST /api/v1/spaces/{sid}/jobs 提交任务。传 operationId 可安全重试，相同 ID 携带不同参数返回 409。GET /jobs、GET /jobs/{job_id} 查询状态。完整备份保留任务记录。自检只报告异常。
- history-lexical 在本机重建全文索引。consolidate 将指定范围的用户消息送入已配置的整理模型，每批按会话分组，最多 20 条，默认一次至多 8 批，可设 limit。传 scope 和 repair 对象中的 from、to 可仅整理旧游标内的缺口。成功批次按消息 ID 记账，保留旧游标。
- index 根据 indexMessages、indexEvents 配置，将尚未编码的用户消息和 Python 生成的事件发送给嵌入模型。可通过 scope 限定会话。reembedEvents=true 重算已索引的 Python 事件，失败时仍沿用旧向量。旧版 .f32 矩阵由 vectors 命令单独导入。
- 手动整理和索引可能处理大量旧消息。未指定 scope 时覆盖整个绑定空间。不要将模型开关或任务提交用于只读检查。

## 多账号服务

每个项目只绑定一个空间，各空间的数据库、向量文件、后台任务、模型配置和备份相互独立。以下命令在全新开发目录建立服务。管理员令牌只需在初始化时提供，请另行妥善保存。

```powershell
$env:VEC_ADMIN_TOKEN = (uv run python -c "import secrets; print(secrets.token_urlsafe(32))")
uv run vec-memory init-service private/demo-service
uv run vec-memory serve-service private/demo-service --port 18091
```

使用管理员 Bearer 令牌向 /api/v1/admin/projects 提交 {"projectId":"demo-agent"}，保存返回的项目令牌。向 /api/v1/admin/spaces 提交 {"spaceId":"demo","owner":"demo-agent"}。在同一个服务地址下用项目令牌访问 /api/v1/spaces/demo/readiness。控制台入口为 http://127.0.0.1:18091/ 。管理员令牌可以访问所有空间，Agent 使用各自的项目令牌。禁止添加共享读者。

已有旧版服务离线副本时，直接迁移至不存在的目录，不要先初始化目标。迁移保留原访问凭据摘要与空间设置，配置文件可能包含模型密钥。源目录必须停止写入且没有 .service.lock。

```powershell
uv run vec-memory migrate-service private/offline-node --destination private/migrated-service
uv run vec-memory serve-service private/migrated-service --port 18091 --no-background
```

- 默认不连接模型。--enable-models 按空间启用已配置的嵌入和整理端点。--no-background 暂停后台处理，普通写接口仍然可用。只读诊断使用 doctor 和 doctor/preview。
- 管理员在 /api/v1/admin/spaces/{sid}/settings 读取设置，PUT 请求体使用 patch。密钥只显示是否存在，空字符串保留原值，null 删除。activeInPython 标记已接入的字段，storedOnly 列出本次只保存的字段。生效需重启。嵌入超时沿用旧配置的 0 值默认 30 秒。
- /api/v1/admin/backups 管理单个空间的本机备份。服务根目录的访问表和模型配置需单独保管。服务整包恢复和跨版本增量回退尚未验收。
- POST /api/v1/spaces/{sid}/entity-names 支持 list、add、rebind、remove。改动时传 entityId 和 surface 或 surfaces，可先传 dryRun=true。remove 会移除该名字的全部归属。旧标签从新迁移的映射中读取，缺少映射时返回 null。slots 按已投影的人物字段去重统计，可能与旧库未解析的槽位有差异。
- 群聊自动召回在 agentView 和 context.resolveContacts 启用时返回当前发言命中的候选。context.scopedNames 仅用于当次请求。候选不代表当前群成员资格，最终由 Agent 复核名单。该功能尚未复刻旧版完整的人物召回排序。

## 可重复验收

在项目根目录执行 `uv sync --locked`。测试入口使用独立临时目录和回环端口，真实历史数据只读自已冻结的本机副本。详细的指标、样本来源和放行条件见 [测试计划与验收记录](docs/acceptance.md)。

```powershell
uv run python tools/acceptance.py T1 T4 T5 T7.faults T7.rollback T8
uv run python tools/acceptance.py T2 T3 T6 T7.backup-qq-main T7.backup-qq-secondary
uv run python tools/acceptance.py --retry
uv run python tools/acceptance.py --report
```

T6 日常压力测试与 24 小时持续测试分开运行，长测命令为 `uv run --with psutil python tools/check_load.py --hours 24`。所有输出位于被 Git 忽略的 private/acceptance 下。长测期间可随时执行 --report 汇总最新状态。每个阶段可单独执行，--retry 只重跑中断或失败的任务。请勿同时启动多个验收调度进程。

### Agent 自动拉起开发服务

现有插件以 Node 调用 tools/standalone-server.mjs。兼容入口使用本项目 .venv 中的 Python 启动 Uvicorn，仅接受已有的本地 Python 服务目录。配置 serviceRoot 为本项目绝对路径，serviceDataRoot 为 init-service 或 migrate-service 产生的目录，另需匹配的 serviceBaseURL、spaceId 和项目令牌。各账号使用独立的 Agent 数据目录。最后一个注册进程退出后服务自动停止。该入口默认关闭模型。核对各空间配置后，可在服务根目录 service.json 增加 managedModels 布尔字段并设为 true，以启用各空间配置的向量和整理模型。管理页兼容 /standalone.html?space=demo，仅允许显式配置的回环控制台来源内嵌。

本机 Qwen3-VL 图文向量的安装、接口和历史索引重建见 [本机图文向量](docs/local-vl.md)。
