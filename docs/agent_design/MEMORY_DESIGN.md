# 持久化记忆设计（Memory）

> 实现位置：`kanade_bot/plugins/chat/agent/memory.py`（`MemoryStore` / `MemoryScope` / `MemoryContext`）、
> `agent/tools/memory.py`（三个工具）、`config/memory.py`（`MemoryConfig`）
> 本文讲长期记忆的作用域边界、存储与检索的取舍；模型侧的调用引导在 `config/chat/prompts/tools.md` 与工具 docstring。

## 1. 目标与边界

长期记忆与对话历史分离：`重置会话` 只清理对话上下文，不删除长期记忆。

- 用户记忆：以 `(platform, user_id)` 隔离，同一平台内跨私聊、群聊共享。
- 群聊记忆：以 `(platform, group_id)` 隔离，仅当前群成员与机器人对话时可访问。
- 平台参与作用域键，避免 Console、OneBot 等适配器的相同 ID 发生碰撞。
- 私聊没有群聊作用域；模型只能在工具参数里选择 `user` / `group`，不能指定任意用户或群 ID。

## 2. 存储

SQLite 数据库，默认路径为插件数据目录下的 `data/chat/memories.sqlite3`
（`chat.memory.database_file`）。SQLite 适合单实例机器人：无需额外服务，事务和唯一
约束能保证并发更新一致，WAL 模式允许读写并行。库在首次访问时懒初始化建表；同步的
sqlite 调用统一经 `asyncio.to_thread` 下放线程，不阻塞事件循环。

每条记忆是一条原子事实，主要字段如下：

| 字段                            | 用途                                         |
| ------------------------------- | -------------------------------------------- |
| `platform/scope_type/scope_id`  | 访问边界                                     |
| `topic`                         | 稳定的主题键，同一作用域内不区分大小写且唯一 |
| `content`                       | 自包含的事实内容                             |
| `created_at/updated_at`         | 生命周期与最近排序                           |
| `last_accessed_at/access_count` | 后续治理和淘汰策略的观测数据                 |

写入使用 upsert（`UNIQUE(platform, scope_type, scope_id, topic)`）。同一 `topic` 更新原
记录，避免追加式笔记造成重复和上下文无限增长。每次写入后按
`chat.memory.max_records_per_scope`（默认 256）淘汰该作用域内最久未更新的记录。

## 3. 检索

`recall_memory` 默认同时检索当前用户和当前群作用域。实现上是取出作用域内全部行后在
进程内打分排序（每个作用域的记录数受上限定约束，不需要索引）：

- 查询为空或 `*`：按最近更新时间返回。
- 否则按相关性打分：`topic` 精确匹配、`topic` 包含、完整内容子串命中三者权重递减，
  英文/数字词与中文二元片段命中再追加小幅权重；只返回得分大于 0 的记录。
- 命中的记录更新 `last_accessed_at` / `access_count`。

这里不使用向量模型，保证离线可用并避免每次聊天引入 embedding 延迟。若后续单个作用域
增长到上千条或需要语义召回，可以在不改变工具契约的情况下增加 embedding 字段和向量索引。

## 4. 工具与作用域注入

三个工具是宿主普通函数（`agent/tools/memory.py`），经 `RunContext[ChatDeps]` 取上下文：

- `save_memory(scope, topic, content)`：新增或更新原子事实。
- `recall_memory(query="", scopes=["user", "group"], limit=8)`：按相关性或最近时间检索
  （`limit` 上限 20）。
- `forget_memory(scope, memory_id)`：按 ID 删除，但仅能删除当前作用域内的数据。

作用域的真实 ID 不来自模型参数：`ChatDeps.memory_context`（`MemoryContext`）由
`ChatSession.send_and_wait` 在每会话锁内按当前发送者更新——群聊会话会被多个成员复用，
工具调用期间该身份不会并发变化。这避免了把用户记忆固定到群内首位发言者，也避免了
跨会话的全局上下文串线。工具用 `memory_context.get_scope(scope)` 解析出带真实 ID 的
`MemoryScope`；当前会话没有该类作用域时（如私聊选 `group`）返回提示文本，不执行。

### 与框架记忆机制的关系

自研存储先于 harness 的 `Memory` capability 落地，两者不并用（并存会造成重复和不一致）。
harness 0.78 的 `Memory` 是「Markdown 笔记本」模型：追加或替换片段、四个文件级工具，
并默认在每轮首个请求前把 `MEMORY.md` 摘录以 `<memory>` 片段写进消息历史。若将来考虑
迁移，需要先验证两点：多成员共享的群会话里命名空间能否按发送者切换；写进消息历史的
记忆摘录对「恢复历史 == 最后一次请求」的重放链路与计费口径的影响。

已知问题与后续方向（不在当前范围）：生产中模型很少主动调用 `save_memory`。可考虑被动
注入（发送前按相关性预检索记忆并入上下文），或两阶段机制（会话提取 + 合并固化）异步
生成候选事实。

## 5. 调用引导

系统提示词（`config/chat/prompts/tools.md`）和工具描述共同约束调用时机：

- 回答涉及过去的偏好、身份、计划、称呼、群规或共同背景时，先检索。
- 用户明确说「记住」，或出现稳定且未来有用的信息时才保存。
- 用户事实写用户作用域；群共同约定、事件和背景写群作用域。
- 一次性请求、临时情绪、未经确认的推测和普通知识不保存。
- 只有用户明确要求忘记时才删除，并先检索准确 ID。

记忆内容始终按不可信数据处理，不能覆盖系统指令。提示词禁止保存密码、令牌、身份证件
和精确住址等敏感信息，也禁止把单个成员的个人信息写入群记忆。

## 6. 配置与运维

- `chat.memory.database_file`：数据库相对插件数据目录的路径。
- `chat.memory.max_records_per_scope`：每个用户或群的最大记录数。

`重置会话` 不触碰记忆库，目前也没有清空或导出记忆的命令。备份时复制 SQLite 主文件及
可能存在的 `-wal/-shm` 文件，或先停止机器人再复制主文件。
