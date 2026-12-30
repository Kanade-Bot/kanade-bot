# 会话压缩设计（Compaction）

> 实现位置：`kanade_bot/plugins/chat/agent/history/compaction.py`（策略与落库编排）、`history/budget.py`（估算与请求预算）、`history/store.py`（重放）、`kanade_bot/utils/pai_runtime.py`（窗口解析）
> 本文只讲压缩策略、触发时机、token 估算与预算控制；压缩事件在数据库中的存储与恢复重放见 `SESSION_STORE_DESIGN.md`。

## 1. 职责与不变式

会话压缩负责在上下文逼近模型窗口时收缩历史，使长会话可以无限延续。全链路只有一条最重要的不变式：

> **在线压缩与恢复重放必须共用同一个 `apply_strategy`。**

DB 保留全量原始消息，压缩以事件（mark）形式落库、恢复时重放。两套实现必然漂移，一漂移重放结果就与在线历史不一致，上游前缀（KV）缓存随之失效。所有压缩产物——不管是在线产生还是轮末产生——都必须能表达为「一条 mark + 一段可重放或可快照的历史」。

## 2. 两档策略

本地 `EscalatingCompaction` 从低档到高档依次尝试，直到满足目标预算（摘要档本身仍是 `pydantic-ai-harness` 的 `SummarizingCompaction`）：

| 档位 | 策略 | 性质 | mark 存储 |
| --- | --- | --- | --- |
| 零成本档 | `RemoveThinking`（本地实现） | 确定性 + 幂等的纯函数：移除历史中全部思考输出（`ThinkingPart`），用户输入、assistant 输出、工具调用/结果原样保留；仅含思考的响应整条删除 | 只存参数，恢复时重放（`remove_thinking`；重放结果与参数无关） |
| 摘要档 | `SummarizingCompaction` | LLM 生成摘要，非确定性，无法重放 | 必须存完整产物快照（`summarizing`） |

**升级循环为何在本地**：harness ≥0.81 把「何时压缩」从策略里拿走——策略不再接受 `max_fraction` 等触发参数，`TieredCompaction` 不再有 `before_model_request` 触发，各档必须是实现 `compact_history` 的处理器，产物须携带一个模型可见的 `CompactionPart`，并经 core 的压缩提交路径改写历史。这与本项目的两条约束冲突：零成本档不注入任何可见内容、消息位置不变，重放才能逐字节复现在线历史；落库（`persist_run`）需要压缩前后完整历史的快照，而 core 只在请求被接受后才提交压缩。因此触发与升级循环由本地 `EscalatingCompaction` 实现，语义与 harness 0.79 的 `TieredCompaction` 一致：每档之前先看估算（首档亦然），每档之后按 harness 的补偿口径重估——锚定基线减去启发式口径的回收量、以产物自身的启发式计数为下限——降到目标以内即停。在线路径在 `before_model_request` 里过阈才压，结果同时写回持久历史与本次请求（与 harness 自家 `ClampOversizedMessages` 同一写法）。

零成本档自 2026-11 起由「清理工具调用」改为「删除思考」：推理模型（DeepSeek）的思考输出经 `reasoning_content` 字段随每次请求重发，是长会话上下文与请求体的主要增长源之一；而旧工具结果常是模型要回看的信息，清理它们损失更大。两者都是确定性纯函数、无 LLM 成本；差异在缓存损耗面：删除思考必然改写最早的含思考消息（前缀缓存自该点失效，无保留名额，最近一轮的思考同样删除），旧清理档就地清空、消息位置不变。由触发阈值与 `min_clear_tokens`（生产 2000，字段名沿用）保证只在确有回收时执行——回收收益太小则跳过，避免白白弄坏缓存；恢复重放时忽略该阈值（mark 记录的是「确实删过」的事实，无条件执行）。

**旧清理档（`ClearToolResults`）保留作迁移重放**：新压缩不再产生 `clear_tool_results` mark，但 restore 重放按 mark 自带策略执行，存量清理档 marks 照常重放；参数漂移后的全量重放（`_restore_after_drift`）也仍以清理档执行——历史 marks 的累积效果是「清理」，清理档重放最接近该状态（漂移后缓存本就失效，重放残留的思考由下一轮轮末闸门自愈）。另注：签名思考（Anthropic/Gemini 需回放 signature 才能续接工具链）不适用删除思考档，生产环境为 OpenAI 兼容端点，无此约束。

清理档重放的形态随 harness 版本变化：≥0.81 起 `compact_now` 经 `Agent.compact_history` 执行，产物里相邻请求按框架规则合并（发请求前本就会合并，线上请求不变），历史开头多一条清理说明（`CompactionPart`）。幸存的清理档 mark（未被之后的摘要 mark 支配）重放结果因此与升级前不同，相关会话升级后的首次请求前缀缓存失效一次；2026-12 的会话库副本里没有这种会话（唯一的清理档 mark 已被摘要 mark 支配）。

摘要档保留被摘要范围内最近的用户消息：`keep_user_messages=True`，`summary_keep_messages` 是用户消息与原样保留的尾部消息共享的名额（用户消息优先）。首条用户消息不单独保留：harness ≥0.81 起不再接受 `preserve_first_user_message`，首条用户消息与其余消息一同被摘要（默认摘要模板的 Intent 段会转述用户最初的请求），与本项此前显式设为 `False` 的行为一致——长期群聊的第一条用户消息没有保留价值，历史上曾因 upstream 默认 `True` 导致「喵喵」复读事故。

摘要档提示词从 `config/chat/CompactionSummary.md` 读入（聊天场景定制，替代 harness 面向编码助手的默认模板；须含 `{messages}` 占位符且无其它未转义花括号），缺失或非法时回退 harness 默认模板。harness 的增量更新指令（英文，`<previous-summary>` 锚点回填）固定追加在模板之后，不可配置。

## 3. 触发时机：轮末压缩 + 在线应急阀（v3）

当前架构出自两起生产事故（在线估算误触发 + 压缩打断进行中的工具链），核心原则是**常规压缩绝不打断进行中的轮次**：

```
轮次内（run 内）                      轮末（finally，回复落库后）
┌────────────────────────┐          ┌──────────────────────────────┐
│ 在线应急阀              │          │ compact_between_turns         │
│ online_valve_fraction   │          │ 闸门 = summary_target_fraction│
│ (0.92，None=完全关闭)    │          │ (0.8，未启用时退 trigger 0.7) │
│ 超阈值才压缩（罕见）     │          │ 或消息列表字节预算超限        │
└────────────────────────┘          └──────────────────────────────┘
```

- **请求前消息列表字节预算**：`send_and_wait` 在发起请求前估算消息列表（历史 + 本轮用户内容）的请求体字节；超过 `message_list_byte_budget` 时先做一次摘要压缩（`compact_by_message_list_budget`），压缩后仍超限则由 `RequestBudgetCapability` 本地拒绝。这是 2026-11-08 事故（图片把 DeepSeek 内联请求体推过 48 MiB）的预防路径。

- **轮末压缩**是常规路径：在 `send_and_wait` 的 finally 里执行，传入 run 结束时的完整历史（避免重复 restore），失败只记日志不影响会话状态。此时 usage 锚点就是最终响应、其后没有新消息，天然免疫 run 内「锚点后字符启发式」的误估。
- **在线应急阀**仅防单轮内上下文暴涨（如工具返回巨型内容）击穿窗口：`RecordingCompaction` 包住分层策略，按会话记录 run 内每次压缩的前后快照，run 结束由 `persist_run` 落库。`online_valve_fraction=None` 时用 `_NoopCapability` 占位，记录路径保持统一。记录前后快照必须各自拷贝：`EscalatingCompaction` 以 `ctx.messages[:] = ...` 原地替换列表，直接引用同一对象会让前后指纹永远相等、压缩事件静默丢失。应急阀内的摘要档经 `compact_now` 执行（独立的内嵌运行），用量由策略并入本轮 usage；摘要遇上模型侧故障（`SUMMARY_FAILURES`，与 harness 0.79 `skip_on` 的默认集一致）只结束这次压缩，保留零成本档结果继续轮次。
- 手动压缩命令（`压缩会话`）经 `compact_now` 直接执行，不经过触发判断。轮末、应急阀与手动三路共用 `build_escalating` / `build_summary` 同一构造，保证策略行为与 mark 重放一致。harness ≥0.81 起 `compact_now` 是 `Agent.compact_history` 的薄封装（`'manual'` 语义：摘要失败抛出、产物必然应用；未发生压缩时返回原列表），并拒绝以未处理工具调用结尾的历史——轮次在工具执行中被中断就会留下这种尾部，三处摘要调用点因此都先经 `compactable_history` 按框架规则补全合成返回，否则这类会话每一轮末尾都压缩失败。

## 4. Token 估算

`estimate_request_tokens` 在 harness 通用估算之上做两点增强：

1. **图片按张计**：通用估算不把二进制 payload 当文本计数。以最近一条带 usage 的 `ModelResponse` 为锚点，锚点之后新增的图片按 `IMAGE_TOKEN_ESTIMATE`（1024 tokens/张，DeepSeek 视觉模型单张上限）计入——既不让本轮图片绕过阈值，也不按文件字节数严重高估。
2. **已知缺口**：upstream 对 `ToolReturnPart` 的 `str(content)` 会把 bytes repr 成巨串（工具返回图片曾产生 47 万幻影 tokens 导致误触发）。未在本地修补，靠轮末压缩的锚点天然免疫（见 §3）；真危险场景仅剩「真实占用逼近窗口时应急阀内压缩打断任务」，属可接受的保底行为。

压缩后的估算（pydantic-ai ≥2.81）：core 会在 `compact_now` 产物的摘要消息上标记「其后 N 条带 usage 的响应度量的是压缩前的请求」，`estimate_context_tokens` 不再把这些响应当锚点——新响应到达前估算回落到启发式口径，之后以新响应重新锚定。`estimate_post_compaction_tokens` 的补偿口径（锚定基线减去启发式口径的回收量）保留尾部内锚点的精确度量、偏保守，继续用于轮末/手动压缩的 `tokens_after` 与升级循环的停机判断。在线应急阀的原地改写不产生该标记，锚点语义与升级前相同：锚点高估改写后的历史，下一次真实响应重新锚定。

## 5. 请求预算（RequestBudgetCapability）

与压缩并列的另一个 capability，解决「input + max_tokens ≤ window」型 400 错误与请求体字节超限：

- 每次模型请求前重估输入 tokens，`可用输出 = window − 估算输入 − 安全余量`（余量 = max(8192, 5% window)），动态收缩 `max_tokens`——400 死区由此消除（曾以生产事故实证服务器约束是两者之和不超过窗口）。
- 可用输出低于 `MIN_OUTPUT_TOKENS`（4096）时抛 `ContextBudgetError`，阻止必然越界的请求发出。
- **消息列表字节预算**：`estimate_message_list_bytes` 按 OpenAI 兼容 body 估算消息列表的文本 UTF-8、图片 base64 与 JSON 开销（不含工具 schema，实测与真实 `_map_messages` 误差约 0.2%）；超过 `message_list_byte_budget` 时抛 `ContextBudgetError`，由轮末/请求前摘要压缩兜底。DeepSeek 视觉内联请求体硬限制为 48 MiB，生产默认预算 44 MiB。
- 摘要请求同样继承主模型设置并预留输出预算，预算不足直接失败而非发出截断的摘要。设置分两层：`summary_model_settings` 给出**静态** `ModelSettings`——harness ≥0.78 把其中的 `max_tokens` 当**分块摘要**的输入预算（窗口 − `max_tokens` − 指令：转录超窗时按工具配对边界切成多块，逐块增量更新同一份摘要）；`summary_request_budget` 产出同一个 `RequestBudgetCapability`，经 `SummarizingCompaction.summarization_capabilities` 挂到嵌套摘要 Agent 上（外层 agent 的 capability 不在摘要请求上运行），逐请求把 `max_tokens` 收缩为 `min(预留, 可用输出)`，可用输出低于 `MIN_OUTPUT_TOKENS` 时抛 `ContextBudgetError`。静态值未配置输出上限时取「安全余量 + `SUMMARY_OUTPUT_RESERVE_TOKENS`（16,384）」——harness 的兜底预留（8,192）低于请求时的安全余量，满块输入会被预算 capability 拒绝。
- **为什么是 capability 而不是可调用的 `model_settings`**：harness <1.1 时曾用「既是 dict 又可调用」的 `_ResolvableModelSettings`——pydantic-ai 逐请求调用它收缩 `max_tokens`，harness 又把它当普通设置 `.get()`。harness 1.1 起 `write_summary` 无条件把 `model_settings` 经 `_scope_summary_settings` 合并成普通字典再交给摘要 Agent，可调用形态不再被求值（1.0.x 也只在 run 没有可继承设置时才透传），摘要请求的 `max_tokens` 退化为静态值、预算校验消失（2026-12-30 升级时由 `RequestBudgetTest` / `RequestBillingTest` 捕获）。`summarization_capabilities` 是 1.1 文档明确的逐请求干预入口，且自 0.81 起存在，不随设置是否被继承而失效。
- 分块摘要让全量复活的大会话能自愈，代价是多次大请求（本地副本演练：3998 条全量历史 3 次摘要请求压回 22 条）。用量口径：run 内（应急阀）触发的摘要并入本轮 usage，不经模型请求钩子，按请求结算也不补收——其输入全是历史、输出是压缩摘要，不属于本轮对话内容（见 `AGENT_DESIGN.md` §5）；请求前字节预算压缩与轮末压缩经 `compact_now` 使用独立的 usage，同样不计费。
- 图片在进入模型输入/会话历史前由 `utils/image.compress_image` 缩放（长边 2048、JPEG q82）；动图与小图保持原样，压缩失败回退原图。

## 6. 压缩事件落库（persist_run）

`persist_run` 把一次 run 的新增消息与压缩事件编排落库，是重放一致性的枢纽：

1. **无压缩**：`new_messages()`（官方以 run_id 多层回退维护的增量边界，仅在未发生压缩时可靠，此时是官方正确机制）直接追加。
2. **有压缩**：对每个事件补写压缩前未落库的消息（DB 行覆盖到最后一个 pre）→ 记 mark（`up_to_seq` = 当前行数 − 1）→ 压缩后新产生的消息追加为 mark 之后的尾部。恢复时按 `up_to_seq` 分段重放并拼尾部。
3. **对齐用内容级公共前缀而非位置**：pydantic-ai 每次请求前跑 `repair_messages()` 可能缩短/改写历史，位置切片会错位丢消息；公共前缀变短即检测到改写，mark 强制走完整快照（正确性优先，放弃该次重放优化）。前缀比对基于消息指纹的 blob 标记形态，详见 `SESSION_STORE_DESIGN.md` §5。
4. **mark 类型自验证**：零成本档对 pre 用记录参数重放，能复现产物就只存参数（零额外存储）；否则视为摘要产物落快照。轮末压缩同判定。

## 7. 上下文窗口固化

窗口来源优先级：显式配置 `context_window` > `/models` 元数据缓存（成功与失败结果都缓存，失败告警一次）> genai-prices > 回退 200k。manager 初始化时把解析结果 `model_copy` 进压缩参数：

- 固化值进入 mark 指纹——窗口两侧都已知且不同时可被检测为参数漂移，restore 自动丢弃旧 marks 全量重放；窗口未知（`None`）不构成漂移（SESSION_STORE_DESIGN §6）；
- `EscalatingCompaction` 不再每请求解析窗口（历史事故：解析在 run 内漂移导致阈值静默变化）；
- 解析失败会告警（`pai_runtime.resolve_model_context_window`），不再静默：窗口未固化意味着轮末压缩跳过、应急阀阈值回退 200k、决策护栏关闭、摘要无法分块。提供方不开放 `/models` 时必须在模型配置里显式写 `context_window` 与 `max_output_tokens`。

## 8. 配置（CompactionConfig）

| 字段 | 默认 | 生产值 | 说明 |
| --- | --- | --- | --- |
| `trigger_fraction` | 0.7 | 0.7 | 零成本档（删除思考）触发比例；摘要档启用时不参与 |
| `keep_pairs` | 3 | 3 | 保留最近 N 组工具调用对；仅迁移重放消费（存量清理档 marks 与漂移全量重放），新压缩不使用 |
| `min_clear_tokens` | None | 2000 | 零成本档（删除思考）回收收益下限（仅在线生效，重放忽略）；字段名自清理档沿用 |
| `context_window` | None | None | 窗口覆盖值；None 时取主模型配置的解析结果并固化。提供方 `/models` 不可用时须在模型配置里显式给出 |
| `message_list_byte_budget` | 44 MiB | 44 MiB | 消息列表请求体字节预算；超限触发摘要压缩，压缩后仍超则本地拒绝；None 关闭 |
| `summary_target_fraction` | None | 0.8 | 摘要档预算比例；None = 不启用摘要档 |
| `summary_model` | None | null | 摘要模型；None 继承主模型 |
| `summary_keep_messages` | 40 | 20 | 摘要范围内保留名额（与用户消息共享） |
| `summary_keep_user_messages` | True | true | 保留被摘要范围内最近用户消息 |
| `summary_prompt_file` | CompactionSummary.md | 同默认 | 摘要档提示词模板（相对插件配置目录）；缺失/非法回退 harness 默认 |
| `online_valve_fraction` | 0.92 | 0.92 | 应急阀阈值；None 完全关闭 |

参数指纹（`fingerprint()`）仅覆盖重放相关字段 `trigger_fraction`/`keep_pairs`/`context_window`：清理档重放消费 `keep_pairs`（另两字段自清理档时代一并纳入，口径保持不变——改动公式会使全部存量 marks 判漂移，触发一次无谓的全量重放与缓存失效）；删除思考档重放结果与参数无关；summarizing 档重放直接用存储的 result，与参数无关（`min_clear_tokens` 仅在线生效，重放本就忽略）。生成期字段不进指纹，schema 演进与生成期调参不触发漂移重放。

阈值约束（1M 窗口实测）：最小 ≥0.7（最大群常态占用 66.8%）；在线阀须低于预算拒绝线 ≈0.945。

## 9. 已知限制

- `ContextBudgetError` 无专门捕获路径：用户侧表现为通用错误文案且本轮消息丢失（finally 轮末压缩会隐式自愈占用）。
- 模型元数据（`/models`）获取失败的结果同样进入进程级缓存（每个端点+模型只告警一次），之后不再重试：瞬态失败造成的窗口未知要重启进程才恢复，生产上应在模型配置里显式写 `context_window` / `max_output_tokens` 规避（见 §7）。
- `summary_keep_user_messages` 保留的用户消息内嵌二进制时原样保留，成本随之（工具返回的图片走 `view_image` 的 tool 通道而非用户消息，清工具结果即自愈，不受此影响）。
- 摘要 marks 被清空后的大会话只能靠分块摘要重新生成摘要：会话的全量原始历史超过模型窗口时（大会话被全量复活后），新摘要要用多次大请求换回来，且替代的是原有摘要链。harness 0.77 及以前没有分块摘要，这种会话每一轮都以 `ContextBudgetError` 结束。
- 幸存的旧清理档 mark 在 harness ≥0.81 下重放形态改变（见 §2），相关会话升级后的首次请求前缀缓存失效一次。
- 在线压缩事件落库时会整段补写：pydantic-ai 在 run 开始时合并历史开头的相邻请求（摘要消息与其后的用户消息副本），恢复得到的历史与 run 内历史没有公共前缀，`persist_run` 判定为「被改写」——零成本档的在线压缩因此一律落快照 mark，并把压缩前的整段历史再写一遍进行库（2026-12 在会话库副本上实测：3998 行 → 5116 行）。run 开始时的合并在 pydantic-ai 2.79 上同样存在，与这次升级无关；应急阀触发罕见，暂未处理，处理方向是落库前对 `base` 做同一套归一化再对齐。
