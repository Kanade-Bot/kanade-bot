# AGENTS.md — kanade-bot 开发指南

面向在仓库内工作的 AI 编码代理（也适用于人类贡献者）。改代码前先通读本文件；
涉及架构改动时再读 `docs/agent_design/` 对应设计文档。文中的命令都应能照字面
执行；发现与代码不一致时以代码为准，并顺手修正本文件。

## 项目是什么

宵崎奏Bot：基于 NoneBot2 的 QQ 机器人（OneBot v11 + Console 双适配器），核心是
[Pydantic AI](https://pydantic.dev/docs/ai/overview/) 驱动的宵崎奏角色聊天 Agent
——流式对话、宿主工具 + MCP、mirage/sandlock 沙箱、主动回复、会话压缩与
SQLite 持久化、水晶计费；外围是娱乐与工具插件。

- Python **3.13+**，包管理一律用 **uv**（`uv run` / `uv pip` / `uv venv`），不用系统 `python3`
- 默认 PyPI 源为清华镜像（`pyproject.toml [tool.uv.index]`）
- 本机若有代理则外网受阻时使用；GitHub 依赖走 gh-proxy.org 镜像

## 常用命令

```bash
uv sync                                    # 安装依赖（可选组 rag：uv sync --with rag）
uv run playwright run-server --port 39211  # 渲染服务——必须先于 bot 启动
nb run                                     # 启动 bot
pytest tests/chat/ --continue-on-collection-errors  # 单测门：只有 tests/chat/ 是维护范围
env PYTHONPATH=. uv run python tests/chat/<smoke>.py   # 冒烟脚本（须从仓库根运行）
ruff check kanade_bot/ && ruff format <改动文件>        # lint/format
```

- `uv run` 会自动重锁 `uv.lock`（版本漂移）——测试后 `git checkout -- uv.lock`；
  直接用 `.venv/bin/pytest` 可避免触发重锁
- 冒烟脚本自带 `asyncio.run` main（项目**无 pytest-asyncio**），不能直接 pytest 跑；
  `proactive_smoke_test` / `smoke_forward_tool_test` 已在 `tests/chat/conftest.py`
  的 collect_ignore 排除
- **`--continue-on-collection-errors` 不能省**：全目录收集时 `smoke_input_build_test` /
  `smoke_reply_image_test` / `test_pai_agent` 会报 `Plugin already exists:
  model_updater`，不带该参数整轮直接 Interrupted，一个用例都不会跑。这三个收集
  错误与 `autoreply_smoke_test.py` 的失败都是已知预存问题；除此之外应全部通过，
  以此作为“改动前基线”
- `tests/chat_legacy/`、部分 `tests/` 顶层脚本存在**预存**收集错误/失败，与你的改动
  无关时不必修复

## 仓库结构

```
bot.py                     # 入口：load_configs → init_nonebot →
                           #   register_adapters_and_load_plugins → patch_foreign_plugins
kanade_bot/plugins/        # 本地插件（pyproject [tool.nonebot] plugin_dirs 声明）
kanade_bot/utils/          # 跨插件工具：pai_runtime(模型)/billing(计费)/parse/persistence…
config/                    # YAML + 运行时配置；提示词在 config/chat/prompts/
config-{环境}.yaml          # 环境覆盖与密钥（gitignore）；anyconfig 深合并
schemas/                   # JSON Schema（config.yaml 顶部 $schema 引用，编辑器补全）
data/                      # 运行时数据；会话库 data/chat/sessions/{session_id}.sqlite3
cache/                     # localstore 缓存（gitignore）
docs/agent_design/         # ★ 权威设计文档（见下节）
scripts/                   # watchdog / session_viewer 等运维脚本
tests/chat/                # 真测试；tests/chat_legacy/ 为旧实验不维护
```

### 插件一览（kanade_bot/plugins/）

| 插件 | 职责 |
| --- | --- |
| **chat** | 核心：AI 聊天 Agent（占代码量大头，结构见下节） |
| crystal | 签到/水晶货币与消耗计费（chat 的 TTS/生成等工具都过余额预检） |
| model_updater | 配置热更新（web UI；会替换 chat_configs 实例指针） |
| tts | TTS 反向 WebSocket 网关（推理节点主动拨号，bot 是 server） |
| tool | 工具杂项：显卡日报/橘鸦AI早报/网安日报周报/MC状态/戳一戳/图片生成等 |
| summary / fun / gallery / help / imgtool / music / wordle / api60s / command_counter | 群总结 / 段子waifu决斗塔罗 / 画廊 / 帮助 / 图片处理 / 点歌 / 猜单词 / 60s新闻 / 命令统计 |

### chat 插件结构（速览）

```
plugins/chat/
├── matcher.py        # 全部 matcher 集中定义（用户约定：不按域拆）
├── handler/          # chat_flow(被动编排) / session(会话命令) / task(定时任务) / ban / proactive / meme
├── config/           # 按域拆分，__init__ 汇总导出（from ..config import cfg）
├── memes/            # 表情包语义检索（index/embedding/tagging）
├── deliver.py        # 分段投递（markdown 图片/表情包/代码块/合并转发）
├── to_me.py          # OneBot 点名判定与聊天消息还原（硬性约定 9）
└── agent/
    ├── manager.py    # Agent 装配与会话管理入口（ChatSessionManager）；
    │                 #   prompt / vision / memory / schedule 等同级模块
    ├── session/      # ChatSession 运行时（runtime.py）与用户消息分段构建
    ├── history/      # 会话历史的存储、压缩与预算（改前读 COMPACTION / SESSION_STORE 设计）
    ├── sandbox/      # mirage + sandlock 沙箱（改前读 SANDBOX_DESIGN）
    ├── tools/        # 宿主工具集（入口 tools/__init__.py 的 build_tools）
    └── proactive/    # 主动回复（改前读 PROACTIVE_DESIGN）
```

消息主链路：`matcher(chat) → handler/chat_flow → ChatSessionManager.get_session(sid)
→ ChatSession.send_and_wait`（会话锁覆盖整轮，含 finally 的缓冲清理与轮末压缩）→
`build_user_content`（分段 list[UserContent]）→ `agent.run_stream_events`
（MCP toolsets per-run 附加）→ 流式 `PartEndEvent` → `deliver` 分段投递 →
finally 轮末压缩 + 落库（`persist_run`）。逐步细节见 `AGENT_DESIGN.md` §3。

会话标识形如 `qq-group-{id}` / `qq-private-{id}` / `console-{group|private}-{id}`。

## 文档分层（写文档前先看）

同一件事只在一个地方维护，其余位置留指针。各层定位：

| 载体 | 读者与时机 | 放什么 | 不放什么 |
| --- | --- | --- | --- |
| `README.md` | 想部署、配置的人 | 部署步骤、配置方法、FAQ | 内部设计 |
| `docs/agent_design/` | 改某子系统之前 | **为什么这样设计**：不变式、决策与权衡、边界事实、已知限制 | 操作步骤、逐函数细节 |
| 代码 docstring / 注释 | 正在读这段代码的人 | 局部契约（参数/返回/副作用）与局部 why（框架怪癖、必须保持的前提） | 演进史、事故复盘、跨模块论证——写进设计文档，代码里留一行「见 X_DESIGN §n」 |
| 本文件 | AI agent，每次会话全文加载 | 怎么干活：命令、门禁、红线、索引 | 设计原理的长篇解释 |
| `docs/changelog/`、`docs/TTS_WebSocket协议.md` | — | 版本变更记录、线协议参考 | — |

- 拿不准放哪时：跨模块的 why → 设计文档；只对这段代码成立 → 注释；怎么干活 → 本文件
- 仓库文档不引用 `cache/` 下的本地文件或未入库的路径（会烂链），外部参考写名称即可
- 行为或架构变了，在同一提交里回写对应设计文档；本文件只在流程/约定变化时改

### 权威设计文档（改架构前必读）

| 文档 | 主题 |
| --- | --- |
| docs/agent_design/AGENT_DESIGN.md | chat agent 总体架构 |
| docs/agent_design/COMPACTION_DESIGN.md | 会话历史压缩（轮末压缩 + 在线应急阀 + 档位） |
| docs/agent_design/SESSION_STORE_DESIGN.md | 每会话一库存储 / marks / blobs / restore |
| docs/agent_design/SANDBOX_DESIGN.md | mirage + sandlock 沙箱 / venv 预配 / 生命周期 |
| docs/agent_design/PROACTIVE_DESIGN.md | 主动回复（防抖/概率闸/退避/决策历史） |
| docs/agent_design/PROMPT_DESIGN.md | 系统提示词分层 / 占位符协议 / 前缀缓存约束 |
| docs/agent_design/MEME_DESIGN.md | 表情包语义检索 |
| docs/agent_design/MEMORY_DESIGN.md | 长期记忆 |

## 硬性约定（违反会破坏正确性或前缀缓存）

1. **在线压缩与恢复重放必须共用同一个 `apply_strategy`**；恢复历史的字节必须与
   关闭前最后一次请求一致（provider 前缀缓存命中是显式设计目标）
2. **系统提示词静态层字节必须稳定**：时间/每轮变化的内容不进 files 静态层
   （时间由 `session/input_build.py` 以 `[时间] 发送者：` 前缀放在用户消息里）；
   提示词占位符是双花括号 `{{var}}` 且只替换已知变量（`{{表情: 描述}}` 这类未知
   占位符是发给模型的活约定，由 `deliver.py` 解析，不能当模板变量处理）
3. **不缓存 `chat_configs.instance` 引用**（model_updater 会热替换实例指针），
   每次现读
4. `min_clear_tokens` 是**绝对 token 阈值**；只有 target 类压缩参数才走 fraction
5. pydantic 字段默认值必须落在最终子类字段上（父类默认值不参与校验会被绕过）
6. 沙箱会话**常驻**（create/close 幂等，`send_and_wait` finally 不关闭沙箱）；
   venv 解释器必须 symlink 形态 + 裸 `python3` 经 PATH 解析（--copies 真文件在
   沙箱内崩溃）
7. 子包内相对导入指向 chat 配置是**三级** `...config`（`..config` 会解析错）
8. 新增 `manager.py`/`runtime.py` 导入时，同步 `tests/chat/test_sandbox_fonts.py`
   的假包桩（kchat.agent.*），否则收集报 ImportError
9. **OneBot 消息的点名判定以 `kanade_bot/plugins/chat/to_me.py` 为准**（chat 插件自己的语义：
   任意位置 @机器人 / 昵称开头；基于 `original_message` 判定，不用框架默认的 to_me）：
   `chat` 与 `chat_monitor` 的 matcher 规则必须共用 `is_addressed_to_me`（一正一反）——
   `chat_monitor`（priority 3）先于 `chat`（100000）匹配，判定只放在 handler 里会让
   未点名消息进不了缓冲区与主动回复流水线；不要改回 `nonebot.rule.to_me()`。进入聊天
   的消息由 `chat_message` 给出、`send_message_in_chunks` 写回 `event.message`（只去掉
   开头的 reply 段）→ `AGENT_DESIGN.md` §3.1
10. **capability 挂载顺序**：`after_model_request` 逆序执行（后挂载者先跑）。manager 的
    `capabilities` 里按请求结算（`RequestBillingCapability`）必须排在 `first_request_free`
    之后——它靠先于豁免钩子看到未兑现的名额来跳过被豁免的请求。测试用的 Agent 是自行
    拼装的，改 manager 里的顺序不会被测试拦住 → `AGENT_DESIGN.md` §5
11. **压缩的触发与升级循环在本地**（`EscalatingCompaction`，替代 harness
    `TieredCompaction`）：零成本档 `RemoveThinking` 是纯函数，不实现 core 的
    `compact_history`（该契约要求产物携带 `CompactionPart`，零成本档就无法
    无感重放）；在线、轮末与恢复重放共用 `RemoveThinking.compact` →
    `COMPACTION_DESIGN.md` §2

## 测试套路

- **pytest 门 = `tests/chat/`**（全目录跑须带 `--continue-on-collection-errors`，
  原因见“常用命令”）；冒烟脚本从仓库根直接运行（`env PYTHONPATH=.
  uv run python tests/chat/xxx.py` 或 `python -m tests.chat.xxx`）
- 需要完整插件链的测试复用 bot.py 四步：`load_configs` → `init_nonebot` →
  `register_adapters_and_load_plugins` → `patch_foreign_plugins`；**不能**直接
  `import kanade_bot.plugins.chat...`（nonebot 自定义 MetaPathFinder 会抛 KeyError），
  要用 `sys.modules["kanade_bot.plugins.chat.agent.manager"]` 取
- 绕开插件链的单测用假包链（`kchat.agent.__path__=[真实目录]` + sys.modules 桩），
  先例见 `tests/chat/test_mirage_backend.py` / `test_pai_agent.py`
- 被测模块自身没有相对导入时，直接按文件路径加载即可（`spec_from_file_location`），
  先例见 `tests/chat/test_first_request_free.py` / `test_to_me.py`
- driver 用 `~fastapi`（`~none` 没有 app，localstore 会 assert 失败）
- `FunctionModel` 测试模型会合成 usage 锚点：断言 output 只能 >0；触发在线压缩
  须显式压低 online_valve_fraction（要真的走到 LLM 摘要档，还得设 summary_target_fraction，
  并把 summary_keep_messages 调小到保留尾部之外有可摘要的历史）
- 涉及渲染的测试需 `render={"provider":"playwright","startup":"off",
  "provider_config":{"skip_browser_install":True,...}}`，否则会尝试 sudo 装系统依赖

## 配置与 Schema

- 配置加载与环境覆盖详见 README「配置」。要点：`config.yaml`（基础）+
  `config-{环境}.yaml`（覆盖/密钥，gitignore）深合并；`localstore_use_cwd: true` →
  cache/、data/ 落仓库根相对路径
- 插件运行时配置（chat_configs.json / crystal_config.json 等）在 `config/` 各子目录
- 新增配置字段后重新生成 schema 获得编辑器补全。开关是配置键 `generate_schemas`
  （`config.yaml` 默认 false，没有对应的环境变量）；在 `init_nonebot` 前覆盖它，
  不必改配置文件：
  `uv run python -c "import bot; from pathlib import Path;
  env,cfg=bot.load_configs(Path(bot.__file__).parent); cfg['generate_schemas']=True;
  bot.init_nonebot(env=env,**cfg); bot.register_adapters_and_load_plugins();
  bot.register_configs_and_generate_schema()`（勿调 nonebot.run()）

## 代码风格

- ruff：`line-length = 100`；lint 只 ignore `B008 / RUF012 / BLE001`，其余默认集；
  全仓 `ruff check kanade_bot/` 零错误是基线，新代码随手 `ruff format` 改动文件
- Python 3.13+ 语法可用；依赖变更走 `uv add/remove`。`pydantic-ai-slim` 要保留
  `mcp,openai` 两个 extra（`OpenAIChatModel` / `OpenAIProvider` 与 MCP 工具集分别
  依赖它们），增删依赖时别弄丢
- `pydantic-ai-harness` 与 `pydantic-ai-slim` 成对升级：harness 精确依赖同版本的
  `pydantic-ai-slim`，用 `uv add "pydantic-ai-harness>=X" "pydantic-ai-slim[mcp,openai]>=Y"`
  一起提下限，不要接受 `uv run` 留下的整份漂移 lock。harness 的压缩行为随小版本变
  （0.78 起摘要分块、并直接读取摘要设置的 `max_tokens`；0.81 起策略不再自带
  触发，`max_fraction` 等传入即 `TypeError`，`compact_now` 改经
  `Agent.compact_history` 执行；1.1 起摘要设置的 `model_settings` 只被当普通
  字典合并进嵌套摘要 Agent、可调用形态不再求值，逐请求预算须经
  `summarization_capabilities` 挂载 → `COMPACTION_DESIGN.md` §5），升级后跑
  `tests/chat`（`test_pai_agent.py` 须单独跑，全目录时它不执行）与沙箱端到端，
  再上线观察一次真实摘要

## 提交与部署

- **推送到 `main` 约等于上线**：GitHub watchdog（`scripts/github_watchdog.py`）每 30s
  轮询 `main`，发现新提交就停服 → `git pull --ff-only` → `uv sync && nb run`。
  未经用户明确确认不要 push，提交前先过下面的自检清单
- 生产为独立副本，仓库内配置/文档改动需同步（gitignore 的配置文件不随 pull 同步）
- 提交信息格式：`type(scope): :gitmoji: 中文摘要`，如
  `feat(tool): :sparkles: 橘鸦AI早报`、`fix(fun): :bug: …`、`docs: :memo: …`。
  type 用 conventional commits 集合；scope 用插件名（`chat` / `tool` / `fun` /
  `crystal` / `tts` …，清单见 `.vscode/settings.json` 的 `conventionalCommits.scopes`），
  不属于单个插件的改动省略 scope
- 架构改动后回写 `docs/agent_design/` 对应设计文档——它们是权威文档，过期即误导

## 安全边界

- `config-{环境}.yaml` 按 README 约定存放密钥/Token：不要打印，不要写进提交、
  文档或日志
- `data/`、`cache/` 是运行时数据（会话库即用户聊天记录）：调试时只看结构，不要把
  对话内容复制到提交、文档或对外输出
- 生成物不手改：`schemas/*.json`（用「配置与 Schema」里的命令重新生成）、
  `uv.lock`（由 uv 维护）

## 运维事实（指针）

以下是 agent 改代码时容易踩的运行环境事实，细节都在别处维护：

- 渲染服务必须先于 bot 启动，bot 退出只断连不关浏览器 → README「Playwright 渲染服务」
- 沙箱依赖 sandlock、默认关闭（`sandbox.enabled: true` 开启）；内核要求与降级
  → README「沙箱」、`SANDBOX_DESIGN.md` §5
- 换提供方/模型时先确认上下文窗口可解析：`/models` 不可用的端点必须在模型配置里显式写 `context_window` / `max_output_tokens`；启动日志
  出现「上下文窗口无法解析」告警即未固化（轮末压缩跳过、阈值回退 200k）
  → `COMPACTION_DESIGN.md` §7
- 会话库相关的已知限制（`ContextBudgetError` 的表现、marks 被清空的后果）→ `COMPACTION_DESIGN.md` §9

## 改动自检清单

1. `ruff check kanade_bot/`（零新增）
2. `pytest tests/chat/ --continue-on-collection-errors`（除已知预存问题外全过，
   见「常用命令」）
3. 涉及 chat 流程/投递/压缩：跑对应冒烟脚本
4. 涉及配置字段：重新生成 schema + 同步 config-example.yaml
5. `grep` 被重命名/移除的旧符号确认无残留 import
6. 提交前 `git checkout -- uv.lock`（若只是跑过测试）
7. 架构改动：回写 `docs/agent_design/` 对应文档（新增文档先登记到「权威设计文档」表）
