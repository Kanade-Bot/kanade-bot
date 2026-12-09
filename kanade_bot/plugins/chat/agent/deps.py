from dataclasses import dataclass, field

from pydantic_ai import RunUsage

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

    waived_usage: RunUsage = field(default_factory=RunUsage)
    """本轮被豁免计费的usage：首请求免费额度兑现的请求累计；逐请求结算后不参与扣减，仅作留痕"""

    on_usage: UsageCallback | None = None
    """按请求结算回调：每个模型请求完成时由 `RequestBillingCapability` 调用；`None` 表示本次运行不结算"""

    response_usage: RunUsage = field(default_factory=RunUsage)
    """当前run内经请求钩子看到的响应usage累计（每个run开始时重置），供结算不经钩子的用量（run内应急压缩的摘要请求）"""

    extra: dict = field(default_factory=dict)
    """扩展数据槽"""
