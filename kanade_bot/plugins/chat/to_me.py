"""OneBot v11 消息的点名判定与聊天消息还原（chat 插件使用的 to_me 语义）

上游 nonebot-adapter-onebot 在分发前由 `Bot.handle_event()` 就地改写 `event.message`
并标记 `event.to_me`：私聊恒为 to_me、引用机器人消息即 to_me、@机器人 只看开头和结尾
（查到就删掉）、昵称开头 to_me 且剥掉开头的昵称。chat 插件不用这套语义，直接看
`OneBotMessageEvent.original_message`（`handle_event()` 改写前的原始消息）自己判定：

- 点名 = 消息任意位置有 @机器人，或以昵称（nonebot `nickname`）开头
- 私聊、引用机器人消息本身都不算点名
- 进入聊天的消息就是原始消息，只去掉开头的 reply 段（引用内容由 `event.reply` 单独
  渲染），@机器人、@别人 和开头的昵称都保留

`chat` / `chat_monitor` 的 matcher 规则共用 `is_addressed_to_me`；为什么必须落在规则层
见 `docs/agent_design/AGENT_DESIGN.md` §3.1。进入聊天的消息取 `chat_message`，由
`send_message_in_chunks` 写回 `event.message`。
"""

import re
from copy import deepcopy
from typing import Any

from nonebot import get_driver
from nonebot.adapters import Event
from nonebot.adapters.onebot.v11 import Message, MessageSegment
from nonebot.adapters.onebot.v11 import MessageEvent as OneBotMessageEvent


def _is_at(segment: MessageSegment, user_id: str) -> bool:
    """是否为 @指定用户 的消息段"""
    return segment.type == "at" and str(segment.data.get("qq", "")) == user_id


def _original(event: OneBotMessageEvent) -> Message | None:
    """原始消息的副本（合并相邻文本段）；拿不到原始消息时为 None"""
    original = getattr(event, "original_message", None)
    if original is None:
        return None

    message = deepcopy(original)
    message.reduce()
    return message


def _strip_reply(message: Message, event: OneBotMessageEvent) -> str | None:
    """就地摘掉开头的 reply 段，返回被引用者的 id（没有可摘的时为 None）

    引用内容由 `event.reply` 单独渲染，所以只去掉 reply 段，其余内容原样保留。
    `event.reply` 取不到时适配器不会动消息，这里保持一致。
    """
    if not message or message[0].type != "reply":
        return None
    reply = event.reply
    if reply is None or reply.sender.user_id is None:
        return None

    del message[0]
    return str(reply.sender.user_id)


def _called_by_nickname(message: Message, quoted_id: str | None) -> bool:
    """首段文本是否以昵称开头（正则与适配器 `_check_nickname` 相同）

    `quoted_id` 是刚摘掉的 reply 所引用的人：紧跟 reply 的那个 @ 是 QQ 客户端引用时自动
    带上的，不算消息内容，昵称判定跳过它看后面的文本。适配器会去掉 reply 之后那段文本的
    开头空白，这里保持一致。
    """
    index = 1 if quoted_id and message and _is_at(message[0], quoted_id) else 0
    if index >= len(message) or message[index].type != "text":
        return False

    first_text = message[index].data["text"]
    if quoted_id:
        first_text = first_text.lstrip()

    # 配置类型是 set[str]，但运行期可能被直接赋成 str（冒烟脚本就这么干），按单个昵称处理
    nickname: Any = get_driver().config.nickname
    nicknames = {nickname} if isinstance(nickname, str) else nickname
    nickname_pattern = "|".join(re.escape(n) for n in nicknames if n)
    if not nickname_pattern:
        return False

    return re.search(rf"^({nickname_pattern})([\s,，]*|$)", first_text, re.IGNORECASE) is not None


def is_addressed_to_me(event: Event) -> bool:
    """消息是否点名了机器人：任意位置有 @机器人，或以昵称开头

    OneBot 消息按原始消息判定；其他适配器（Console），以及拿不到原始消息的事件，沿用
    框架的 `event.to_me`。
    """
    if not isinstance(event, OneBotMessageEvent):
        return event.is_tome()

    message = _original(event)
    if message is None:
        return event.is_tome()

    quoted_id = _strip_reply(message, event)
    self_id = str(event.self_id)
    if any(_is_at(segment, self_id) for segment in message):
        return True
    return _called_by_nickname(message, quoted_id)


def chat_message(event: OneBotMessageEvent) -> Message:
    """进入聊天时使用的消息：原始消息只去掉开头的 reply 段

    上游适配器会删掉开头 / 结尾的 @机器人、剥掉开头的昵称；调用方用返回值替换
    `event.message`，让模型看到原始内容。返回的是副本，改它不影响 `original_message`。

    拿不到原始消息（事件不是适配器构造的）时，当前消息原样返回。
    """
    message = _original(event)
    if message is None:
        return event.message

    _strip_reply(message, event)
    return message
