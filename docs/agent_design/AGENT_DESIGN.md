# Agent 总体设计

> 实现位置：`kanade_bot/plugins/chat/`（核心在 `agent/` 子目录）
> 本文档是聊天 Agent 的顶层架构总览。记忆系统、会话存储等模块的内部设计各有专门文档，此处不展开。
> 文档分层约定见根目录 `AGENTS.md`「文档分层」：本文只讲跨模块的设计与理由，局部实现细节留在代码注释里。

## 1. 定位

宵崎奏Bot 是基于 NoneBot2 的多平台聊天机器人（OneBot v11 / Console），其中 chat 插件提供一个具备工具调用、文件操作、持久记忆与长会话能力的对话 Agent，其余插件（水晶、总结、娱乐等）是围绕它的功能生态。

Agent 框架采用 **Pydantic AI**（`pydantic-ai-slim[mcp,openai]` + `pydantic-ai-harness` + `pydantic-ai-backends`），通过 Chat Completions 兼容 API 直连上游（OpenAIChatModel）。历史上经历 github-copilot-sdk → openai-agents → Pydantic AI 两轮全量迁移，2026-10-03 起现行架构稳定运行，迁移期文档已清理。

## 2. 分层结构

```
┌─────────────────────────────────────────────────┐
│ 平台层  bot.py / NoneBot2 / OneBot v11 + Console │  事件、适配器、配置加载（anyconfig YAML）
├─────────────────────────────────────────────────┤
│ 插件层  kanade_bot/plugins/*                     │  chat 为核心，crystal/summary/... 为生态
├─────────────────────────────────────────────────┤
│ 运行时层 plugins/chat/agent/*                    │  会话管理、压缩、沙箱、记忆、工具、提示词
├─────────────────────────────────────────────────┤
│ 模型层  utils/pai_runtime.py                     │  get_model / build_model_settings / 续写
└─────────────────────────────────────────────────┘
```

运行时层各文件职责：

| 文件/子包 | 职责 |
| --- | --- |
| `manager.py` | `ChatSessionManager`：共享运行时（Agent/存储/MCP/沙箱池/压缩配置）持有者、每会话 `ChatSession` 注册表、MCP 连接与缓冲区缓存生命周期钩子；调用方经 `get_session()` 持有会话对象 |
| `session/` | `runtime.py`：`ChatSession`（每会话运行时状态与轮次编排 `send_and_wait`）；`input_build.py`：单一入口 `build_user_content`（文本各来源独立成 `list[UserContent]` 文本部分，取代旧 `$` 分隔拼接；图片按模型能力压缩/转述追加）/图片暂存沙箱；`stats.py`：工作区树形列表等统计辅助 |
| `deps.py` | `ChatDeps`：单次运行绑定的本地上下文（会话/发送者、记忆作用域、沙箱句柄） |
| `request_billing.py` | 按请求结算：每个模型请求完成时把该请求本轮新增的 usage 交给 `ChatDeps.on_usage`，见 §5 |
| `history/` | `compaction.py` + `budget.py`：分层压缩策略、`RequestBudgetCapability`（动态 max_tokens）、轮末压缩与落库（见 `COMPACTION_DESIGN.md`）；`store.py`/`conv_db.py`/`gate_store.py`/`blobs.py`：append-only 会话数据库（主消息/marks/gate 表共享同一 `ConvDBRegistry`）与图片外置（见 `SESSION_STORE_DESIGN.md`） |
| `memory.py` | 作用域隔离的长期记忆（见 `MEMORY_DESIGN.md`） |
| `sandbox/` | mirage VFS + sandlock 沙箱：`hostenv`（Landlock/uv 检查与降级 wrapper）、`workspace`（`KanadeWorkspace` 与 capability）、`session`（常驻会话与 venv）、`manager`（沙箱池）（见 `SANDBOX_DESIGN.md`） |
| `tools/` | 宿主工具集按域拆分：`media`（图片查看/搜索、HTML 渲染）、`messaging`（语音/文件收发/转发记录/文件下载）、`memory`（记忆三件套）、`env`（Python 环境）、`scheduling`（定时任务）；图片发送不设工具，回复中的 `![描述](地址)` Markdown语法由 `deliver` 解析（支持网络URL与工作区内路径，本地路径仅限工作区内；独立成行的块级图片单独成消息，行内图片与文本按原始顺序合入同一条消息） |
| `prompt.py` | 模块化提示词渲染（`config/chat/prompts/` 下的 Markdown 片段） |
| `vision.py` / `schedule.py` | 图片转述子 agent；定时任务存储与触发 |
| `proactive/` | 主动回复：`runtime`（编排与统计）、`gate`（决策 Agent 构建）、`gate_history`（决策消息历史）、`windows`（时段概率）、`debounce`（防抖）、`executor`（主动回复执行）（见 `PROACTIVE_DESIGN.md`） |

插件顶层（接口与共享设施）：`matcher.py`（全部 matcher集中定义）+ `handler/`（按命令域拆分的处理器：`chat_flow` 被动回复编排与回复资格判定、`session`/`task`/`ban`/`proactive`/`meme`）；`config/`（按域拆分的配置包）；`memes/`（表情包语义检索子系统）；`deliver.py`（分段投递）、`rag.py`、`util.py`（按请求计费回调、黑名单判定与群 ID 提取）、`to_me.py`（OneBot 点名判定与聊天消息还原，见 §3.1）。

## 3. 一轮对话的生命周期

```
适配器事件
  → matcher.py 规则匹配（点名机器人的消息进被动通道；未点名的进消息缓冲区与主动回复
    流水线。OneBot 消息的点名判定见 §3.1，不是框架默认的 to_me）
  → handler/chat_flow.py：点名判定 → 黑名单判定 → 水晶计费检查 → send_message_in_chunks
  → chat_manager.get_session(sid) → ChatSession.send_and_wait（异步生成器，逐条 yield 助手消息）
      1. 获取每会话 asyncio.Lock；群聊会话在此锁内切换记忆作用域到当前发送者
      2. 组装输入：RAG 检索片段 + 消息缓冲区 + 引用消息 + 系统通知 + 时间行，各来源作为独立的文本内容部分（`list[UserContent]`）随图片一起发送
      3. 沙箱启用时：获取会话常驻沙箱，用户图片写入工作区并附路径说明
      4. SessionStore.restore：全量历史 + 按 compaction marks 重放压缩
      5. agent.run_stream_events：完整 agent 循环（含工具调用后继续生成）
      6. persist_run：新增消息与压缩事件 append-only 落库
      7. 轮末：压缩 / 摘要（compact_between_turns）
  → 分段发送回平台；每个模型请求完成时结算计费（见 §5）
```

流式消费的三个关键点：产出粒度是 `PartEndEvent`（整条助手消息，token 级 delta 不外发）；无应用层超时——模型可长时间推理或执行工具而不输出事件，首字与流内间隔由网络层（HTTP client 的 read timeout）兜底；异常/取消终止的运行同样落库已完成的消息（悬空的工具调用由 pydantic-ai 在下一轮请求前自动补全合成返回），且任何退出路径都保证消息缓冲区清空与会话锁释放（调用方需 `aclosing` 包裹生成器）。

### 3.1 点名判定（to_me 语义）

`chat` 与 `chat_monitor` 的分流依据不是框架默认的 `event.to_me`，而是
`kanade_bot/plugins/chat/to_me.py` 的 `is_addressed_to_me`（`chat` 的规则是它，`chat_monitor`
的规则是它的反面；进 handler 后只剩黑名单检查）。OneBot v11 消息的判定规则：

| 消息 | 是否点名 |
| --- | --- |
| 任意会话：任意位置有 @机器人 | 是 |
| 仅引用机器人消息，没有 @机器人 | 否 |
| 任意会话：以昵称（nonebot `nickname` 配置）开头 | 是 |
| 私聊：其余消息 | 否 |

- **不用框架 `event.to_me` 的原因**：上游适配器把私聊消息、引用机器人消息也标成
  to_me，@机器人 只看开头和结尾（查到就删掉），还会剥掉开头的昵称。本项目要求 @机器
  人在任意位置都算点名、私聊与引用不算对话，且进入聊天的消息保留原始内容。实现上利
  用 `OneBotMessageEvent.original_message`（`handle_event()` 改写前的原始消息）在进程
  内判定，不需要改适配器（2026-12 之前靠 fork 适配器）。判定只读
  `original_message` 与适配器已取回的 `event.reply`，不改 `event`。
- **为什么落在规则层**：`chat_monitor`（priority 3）先于 `chat`（priority 100000）
  匹配。判定只放在 handler 里的话，被上游标成 to_me 的未点名消息既得不到
  被动回复，也进不了 `chat_monitor`——不进缓冲区与主动回复流水线。
- **聊天消息还原**：进入聊天（`send_message_in_chunks`）时，`chat_message(event)` 给出
  原始消息只去掉开头 reply 段后的样子，@机器人、@别人 与开头的昵称都保留；引用内容由
  `event.reply` 单独渲染。`send_message_in_chunks` 用它替换 `event.message`，不看适配器
  把消息改成了什么样，前提是进入 `chat` 前没有其他插件改写 `event.message`（当前装的
  插件都不改）。其他插件看到的仍是上游处理后的消息与 `event.to_me`，不受影响。
- **引用合并转发不预取图片**：被引用的消息只含一个 forward 段时，`parse_reply_for_ai`
  只展开文本，子消息里的图片保留 `[图片：文件名]` 占位——不写入沙箱工作区 `images/`、
  不作为图片内容进入本轮请求，由模型按需用 `view_image` 按文件名查看。与
  `get_forward_message` 工具同一口径：转发里的图片数量不可控，全部预取会让它们一律
  进入本轮请求与工作区。普通引用消息的图片照常预取。
- **昵称判定与引用时自动带上的 @**：QQ 客户端引用别人时会在 reply 段后自动加一个
  @被引用者。它不算消息内容，昵称判定跳过它再看后面的文本（与适配器一致），否则
  「引用别人再喊昵称」触发不了；但消息里这个 @ 保留。
- **与上游的耦合**：生产代码不重放适配器的算法，只认 `original_message` 与适配器取回
  的 `event.reply`。
  `tests/chat/test_to_me.py` 用参考实现比对已安装适配器的产出，上游改算法时先在那里报。

## 4. 核心设计决策

| 决策 | 要点 |
| --- | --- |
| Chat Completions 直连 | 主用上游是 Chat Completions 兼容 API，选 Pydantic AI 即因其对该路径一等公民支持；不再有代理层 |
| 会话并发模型 | 每会话一把锁串行化；`ChatDeps` 每次 run 重建，Agent 与工具静态化；工具循环无请求数上限（`REQUEST_LIMIT=None`，默认 50 不适用长工具链） |
| 会话对象模型 | 全局单 `ChatSessionManager`（`manager.py`）持有重量级共享资源（Agent、会话/记忆存储、MCP 连接、沙箱池、压缩配置、提示词渲染），会话级运行时状态（消息缓冲区、通知槽、流中断引用、会话锁、记忆上下文）内聚到每会话一个的 `ChatSession`（`session/runtime.py`）。会话对象经 `get_session` 注册表获取：get-or-create 为纯同步代码，事件循环内无协程切换、无需锁；`current_stream` 同理为普通属性赋值，`interrupt` 无锁读取。由此每会话仅一把语义纯粹的锁，无全局锁与锁序约束。依赖方向恒为 session → 共享设施：`SandboxManager._sessions`、`ConvDBRegistry._convs` 这类资源域的每会话分片留在各自模块内部（其生命周期锚点是宿主工作区目录/进程级缓存，而非会话运行时对象，随 ChatSession 重建会丢沙箱 shell 状态与缓存收益）。沿革：Copilot SDK 时期为单 Client 多 Session，迁移 Pydantic AI 后长期残留「5 个平行 dict + 全局锁 + 双层锁序」形态，2026-10 拆分；调用方经 `get_session()` 获取会话对象直接调用 |
| 历史与压缩 | DB 保留全量原始消息，压缩事件以 marks 落库、恢复时重放——内存与磁盘上永远是可重放的确定性状态，且保护上游 KV 前缀缓存（详见 `SESSION_STORE_DESIGN.md`） |
| 压缩策略 | 本地 `EscalatingCompaction`（承接 harness `TieredCompaction` 的触发与升级循环）：先删除思考（`RemoveThinking`，移除全部思考输出，零成本），不够再 `SummarizingCompaction`；旧清理档 `ClearToolResults` 仅保留迁移重放；轮末例行压缩 + 在线应急阀（详见 `COMPACTION_DESIGN.md`） |
| 沙箱 | mirage 进程内 VFS（内存开销见 `SANDBOX_DESIGN.md` §1）+ sandlock（Landlock/seccomp）做边界，取代 Docker；`KanadeWorkspace` 把相对路径绑定到每会话工作区根；低内核自动降级 Landlock ABI（详见 `SANDBOX_DESIGN.md`） |
| 工具体系 | 宿主工具为普通可调用对象，经 `RunContext[ChatDeps]` 取上下文；MCP 工具集（搜索类）per-run 挂载（`Agent.toolsets` 只读，不能运行期改） |
| 记忆 | 自研 SQLite MemoryStore，`(platform, user_id)` / `(platform, group_id)` 作用域隔离；SDK 原生记忆无法表达此边界，不混用（详见 `MEMORY_DESIGN.md`） |
| 提示词 | `config/chat/` 下 Markdown 文件模块化组织，`PromptRenderer` 渲染为静态/会话双层指令（详见 `PROMPT_DESIGN.md`） |
| 上下文预算 | `RequestBudgetCapability` 按窗口动态收缩 max_tokens，消除「input+max_tokens≤window」约束下的 400 死区 |

## 5. 可靠性机制

- **空响应重发**：整轮无文本且无工具调用时，按消息空间基准（`baseline`）与 DB 行基准（`db_floor`）双重回退后重发，最多 2 次；耗尽抛 `EmptyResponseError`（本轮已回退，不污染历史）
- **截断续写**：`finish_reason == "length"` 时以一句续写提示继续，单轮最多 5 次；续写历史已入库，回退点不受影响
- **无应用层超时**：模型可能长时间推理或执行工具而不输出事件，首字与流内间隔由网络层（HTTP client 的 read timeout）兜底，应用层不对流事件间隔计时
- **异常终止落库**：网络错误/手动中断等异常终止的运行同样把已完成的消息（含工具往返）落库，下一轮用户请求从断点继续，而非整轮丢弃
- **按请求计费**：计费单位是单个模型请求（HTTP 请求粒度），不是一轮对话。`request_billing` capability（`agent/request_billing.py`）在每次模型请求完成时把该请求的**可计费用量**交给 `deps.on_usage`，由 `util.make_request_biller` 结算（被动回复与定时任务唤醒传入；峰谷按轮次开始时刻判定）。工具调用后的后续请求、截断续写、框架重发各算一次，请求完成即结算，之后轮次异常或被中断也不回滚——按次计费模式（费率全 0、抬高 `min_cost`）要的是每个请求都收费，推迟到轮末结算会让中途失败或被中断的轮次免费消耗任意多的请求。不结算的请求：空响应（没有文本也没有工具调用，模型没给出任何产出）；未完成的请求（在途时轮次异常或中断，框架不触发钩子）。主动回复轮不传回调，整轮不计费。已知限制：钩子由框架侧任务驱动，投递方在收到某请求的最后一个事件后、还没让出事件循环就中止消费时，该请求不结算
- **只收本轮新增**：可计费用量的输入是「本轮新进入上下文的内容」——用户这条消息与 run 内的工具返回；历史消息、系统提示词、工具 schema、压缩摘要无论前缀缓存是否命中都不计费，`cache_read_tokens` 不参与计算。新增输入无法从 usage 直接读出（`input_tokens` 是整段上下文），按三级公式取值、取到即止：(1) **run 内差分** `input_k − input_{k−1} − output_{k−1}`，两次请求之间上下文只多了上一响应与工具返回，提供方报的数字相减即精确新增；差分为负（中间发生过压缩）转 (2)；(2) **锚定法** `input − estimate_context_tokens(历史)`，锚点（历史里最近一个带 usage 的响应）的 input+output 就是其请求之后的上下文大小，系统提示词、工具 schema 与历史相减后自然抵消；锚点判定复用 `estimate_context_tokens` 自身的实现（pydantic-ai 私有入口 `pydantic_ai._token_estimate._latest_usage_anchor`，必须与估算认同一个锚点；升级后若消失，`request_billing` 退化为整级停用、恒走第 (3) 级，`test_request_billing.py::test_anchor_entry_is_available` 报警）；(3) **字符估算**：无锚点（新会话首条、摘要压缩后首条）或锚点出自另一模型（换模型后旧 token 数不适用）时，只按 harness 字符启发式估算当前这条请求消息（CJK 偏高约 1.6×，图片按张 1024）。锚点响应不含思考部件却报了 reasoning 用量时（删除思考档剥离、或提供方本就不回传），其 output 不在后续上下文里，先从基线扣掉。不用「缓存未命中量」切历史的理由：生产会话库实测系统提示词 + 工具 schema 约 2.5 万 token，缓存一冷整段按未命中计费；缓存热时未命中量也比真实新增多 0～246 token（64-token 块对齐 + 重发的上一响应）；字符启发式对工具返回的误差 0.97×～2.1×，当不了上限。已知限制：提供方若不把 reasoning 回放进输入，差分会低估工具返回（方向是少收）
- **不经请求钩子的用量不计费**：run 内应急压缩的摘要请求把 usage 并入运行总 usage，不经过 `after_model_request`，也不补收——它的输入全是历史、输出是压缩摘要，都不是本轮对话的内容；请求前字节预算压缩、轮末压缩、手动压缩经 `compact_now` 使用独立的 usage，同样不计费

## 6. 子 Agent 与生态

chat 主 agent 之外还有四个独立 `Agent` 实例共用 `pai_runtime` 模型层：`vision.py` 的图片转述（无工具）、`memes/tagging.py` 的表情包打标器（见 `MEME_DESIGN.md`）、`proactive/gate.py` 的插话决策器（见 `PROACTIVE_DESIGN.md`）与 summary 插件的会话总结器（压缩摘要也复用同一套构建函数）。

“被动应答”之外有两条主动出口，都不经过 matcher 事件：

- **定时任务**（`schedule.py`）：agent 经 `schedule_task` 工具创建一次性定时任务，任务持久化为 JSON，重启恢复、过期跳过。到点由 APScheduler 回调以系统通知唤醒会话运行一轮，回复经 `deliver` 主动发回原会话。目标会话已拉黑或创建者水晶余额为负则不唤醒直接放弃；触发失败有限重试，耗尽丢弃；唤醒的运行逐请求向创建者计费。用户命令「任务列表 / 取消任务」可查询与取消。
- **主动回复**（`proactive/`）：旁观群消息，经防抖 → 退避 → 时段概率闸 → LLM 决策后，以空 prompt + 消息缓冲区运行一轮并主动发回（决策、防重判与计费语义见 `PROACTIVE_DESIGN.md`）。

## 7. 代码地图

```
bot.py                          # 入口：配置加载、NoneBot 初始化、适配器与插件注册
kanade_bot/plugins/chat/
├── matcher.py                  # 全部 matcher 集中定义（与其他插件约定一致）
├── handler/                    # 按命令域拆分的处理器；chat_flow 为被动回复编排
├── config/                     # 按域拆分的配置包（__init__ 汇总再导出）
├── memes/                      # 表情包语义检索子系统（索引/打标/embedding）
├── deliver.py                  # 分段投递（被动回复与主动发送共用）
├── to_me.py                    # OneBot 点名判定与聊天消息还原（§3.1）
├── rag.py / util.py
└── agent/                      # 见 §2 职责表（session/history/sandbox/tools/proactive/...）
kanade_bot/utils/pai_runtime.py # 模型层（实例缓存、ModelSettings、续写提示）
docs/agent_design/              # 各子系统设计文档（清单见根目录 AGENTS.md「权威设计文档」）
```
