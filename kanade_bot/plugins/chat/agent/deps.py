from dataclasses import dataclass, field

from kanade_bot.utils.billing import UsageCallback
from kanade_bot.utils.session import SessionInfo

from .memory import MemoryContext, MemoryStore
from .sandbox import SandboxSession


@dataclass
class ChatDeps:
    """一次聊天运行绑定的本地上下文"""

    session_info: SessionInfo
    """当前发送者与会话信息"""

    memory_context: MemoryContext
    """当前发送者对应的记忆作用域上下文"""

    memory_store: MemoryStore
    """长期记忆存储句柄：记忆工具经 deps 访问，无需翻 manager 单例"""

    bot_id: str
    """Bot实例ID"""

    sandbox: SandboxSession | None = None
    """当前聊天会话绑定的沙箱会话"""

    sandbox_root: str | None = None
    """沙箱工作区根的绝对路径"""

    on_usage: UsageCallback | None = None
    """按请求结算回调：每个模型请求完成时由 `RequestBillingCapability` 调用；`None` 表示本次运行不结算"""

    prev_request_usage: tuple[int, int] | None = None
    """当前 run 内上一个已完成模型请求的 (input_tokens, output_tokens)

    按请求结算据此做差分算出本次请求的本轮新增输入；每个 run 开始时清空
    （续写 / 空响应重发各开新 run），见 `RequestBillingCapability`。
    """

    extra: dict = field(default_factory=dict)
    """扩展数据槽"""
