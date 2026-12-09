# 系统提示词设计（Prompt）

> 实现位置：`kanade_bot/plugins/chat/agent/prompt.py`（`PromptRenderer` / `ChatPrompt`）、
> `config/agent.py`（`ChatPromptConfig` / `PromptSectionConfig`）；提示词文件在 `config/chat/prompts/`
> 本文讲提示词的分层、占位符协议及其背后的约束；各片段的具体内容（人设、工具用法）不在本文范围。

## 1. 目标：为前缀缓存而分层

系统提示词由 `config/chat/prompts/` 下的 Markdown 片段模块化拼装，取代单文件长提示词。
分层的边界不是重要程度，而是**变化频率**——真正的收益是 provider 侧的前缀（KV）缓存：

系统提示词位于消息列表最前面，任何一个字节变化都会让其后的整块缓存失效。时间这类
每轮都变的内容若写进系统提示词，缓存每轮必崩；DeepSeek 这类自动前缀缓存同样吃这套。

## 2. 两层结构

| 层 | 配置键 | 求值时机 | 内容约束 | 传给框架的形态 |
| --- | --- | --- | --- | --- |
| 静态层 | `prompt.files` | 进程内一次（`ChatPrompt` 构造时） | 进程恒定 | 每个片段一个 `InstructionPart(name=<文件名去扩展名>, dynamic=False)` |
| 会话层 | `prompt.sections` | 每次运行 | 每会话恒定（平台、群信息、功能开关） | 过滤 `when` 条件后用空行拼成单个字符串（渲染函数） |

- 静态层默认 9 个文件（identity / chat_style / lore_qa / tool_usage / tools /
  system_notifications / wiki / abbreviations / environment），按配置顺序拼接。
- 会话层默认 5 段：`sandbox.md`（`sandbox_enabled`）、`sandbox_python.md`
  （`python_env_available`）、`sandbox_host_commands.md`（`host_commands_available`）、
  `memes.md`（`memes_enabled`）、`group_chat.md`（`is_group`）。
- **当前时间不进任何一层**：`session/input_build.py` 把它作为 `[YYYY-MM-DD HH:MM] 发送者：`
  前缀放在本轮用户消息上（消息缓冲区里的历史消息同样带时间前缀）。
- 片段文件在 `PromptRenderer` 构造时一次性读入，缺失的文件记 warning 后跳过——
  改任何提示词文件都需要重启进程。
- 配置了片段文件却一个都没读到时（如部署漏了 `prompts/` 目录），用代码内置的
  兜底提示词 `FALLBACK_PROMPT` 顶替静态层并告警；显式配置 `files: []` 则静态层
  为空，不兜底。

## 3. 占位符协议

- 语法是双花括号 `{{变量名}}`（变量名须是合法标识符）；渲染时**只替换已知变量**，
  未知的原样保留并记 debug 日志。
- 不能用 `str.format`：它会把 `{{…}}` 当转义渲染成 `{…}`，破坏下一条的活约定。
- `{{表情: 描述}}` 不是模板变量，而是要原样发给模型的**活约定**——投递层
  （`deliver.py`）从回复文本里解析它并替换成表情包（见 `MEME_DESIGN.md`）。
  新增这类约定时，名字不能与已知变量重名（否则会被替换掉）。
- `when` 的真值判定：非空且不在 `false / 0 / no / off / none / null` 之中。

## 4. 变量来源

优先级从低到高：内置环境变量（`os` / `os_release` / `machine` / `python_version`）→
`ChatPrompt` 的基础变量（`bot_name`、`model`）→ `prompt.vars`（配置里的自定义常量）→
调用方传入的会话变量。

会话变量由 `ChatPrompt._session_vars(deps)` 按会话计算：`platform`、`session_id`、
`user_info`、`group_info`、`is_group`、`sandbox_enabled`、`workspace_root`、
`python_env_available`、`host_commands`、`host_commands_available`、`mcp_enabled`、`vision_enabled`、`memories_enabled`、
`tts_enabled`、`memes_enabled`、`rag_enabled`。

- `bot_name` 取 nonebot 的 `nickname` 配置，不硬编码。
- `mcp_enabled` 在 MCP 连接完成后才回填（`set_mcp_available`）——静态层构造时 MCP
  尚未连接，所以依赖它的内容只能放会话层。
- `python_env_available` 取决于 `deps.sandbox` 的 uv / 宿主解释器探测结果；条件段之间
  没有蕴含关系（`sandbox_python.md` 只看 `python_env_available`，运行时另由
  `sandbox_enabled` 间接约束）。
- `host_commands` 取自 `deps.sandbox.host_programs.commands`（沙箱启动期解析的
  `host_commands` 配置，见 `SANDBOX_DESIGN.md` §9），进程内恒定；没有可直调的宿主
  程序或沙箱关闭时 `host_commands_available` 为 false，整段不渲染。

## 5. 不变式与验证

- **静态层字节在进程内恒定**：`ChatPrompt.static_instructions` 构造后不再变化。
- 会话层只允许「同会话内不变」的变量；任何逐轮变化的内容（时间、计数、缓冲区长度）
  都必须走用户消息或工具结果，不得进入 instructions。
- 片段文件名（去扩展名）作为 `InstructionPart.name`，不能是 `agent`、不能含 `:`
  （框架限制）。
- 验证方法：同一会话连续两次运行，比较 `result.all_messages()[0].instructions`
  逐字节相同；`tests/chat/test_prompt_sections.py` 覆盖 `when` 条件、
  `python_env_available` 的判定与兜底分支。

## 6. 已知限制

- 占位符写错变量名只在 DEBUG 日志可见，渲染结果会带着原样的 `{{…}}` 发给模型。
- 未启用 harness 的 `AnnounceCurrentTime`（它把日期放进 instructions）；时间统一走
  用户消息前缀。
