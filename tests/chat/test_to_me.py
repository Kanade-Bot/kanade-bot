"""OneBot v11 点名判定与聊天消息还原（kanade_bot/plugins/chat/to_me.py）

被测模块无相对导入（仅 nonebot），按文件独立加载，避开 `kanade_bot.plugins.chat` 包
`__init__` 连带启动 nonebot 插件运行时（做法同 test_first_request_free.py）。

chat 插件的点名规则不看框架的 `event.to_me`，测试用三条互相独立的规则给出预期：

- 点名 = 原始消息里任意位置有 @机器人，或上游适配器的处理走到「昵称开头」那一步
- 进入聊天的消息 = 原始消息（合并相邻文本段）去掉开头的 reply 段
- 上游适配器处理后的消息 = 参考实现（照搬 nonebot-adapter-onebot 的 `_check_*` 三步）

参考实现用**已安装**适配器真实的 `Bot.handle_event` 校验逐字节一致——上游改算法时
这里先报。
"""

from __future__ import annotations

import asyncio
import copy
import importlib.util
import random
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

import nonebot.adapters.onebot.v11.bot as ob_bot_mod
import pytest
from nonebot.adapters.onebot.v11 import GroupMessageEvent, MessageSegment, PrivateMessageEvent
from nonebot.adapters.onebot.v11 import MessageEvent as OneBotMessageEvent
from nonebot.adapters.onebot.v11.event import Reply

REPO_ROOT = Path(__file__).parents[2]
MODULE_PATH = REPO_ROOT / "kanade_bot/plugins/chat/to_me.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("kchat_to_me", MODULE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


to_me = _load_module()

SELF_ID = 10000
OTHER_ID = 30001
NICK = "宵崎奏"
DEFAULT_NICKNAMES = {NICK}

type Kind = Literal["group", "private"]
type Quote = Literal["bot", "other", "no_sender", "fail"]
type Expectation = tuple[bool, str, str]
"""(是否点名, 上游适配器处理后的消息, 进入聊天时使用的消息)"""


@pytest.fixture(autouse=True)
def nickname_config(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """让昵称读取不依赖 nonebot 初始化，并静音适配器的 get_msg 失败告警

    返回的 config 同时喂给参考实现与已安装适配器的 Bot（`bot.config.nickname`），
    用例可直接改 `config.nickname`。
    """
    config = SimpleNamespace(nickname=set(DEFAULT_NICKNAMES))
    monkeypatch.setattr(to_me, "get_driver", lambda: SimpleNamespace(config=config))
    monkeypatch.setattr(ob_bot_mod, "log", lambda *_args, **_kwargs: None)
    return config


def text(content: str) -> MessageSegment:
    return MessageSegment.text(content)


AT_ME = MessageSegment.at(SELF_ID)
AT_OTHER = MessageSegment.at(OTHER_ID)
REPLY = MessageSegment.reply(9)
IMAGE = MessageSegment("image", {"file": "a.jpg"})

AT = f"[CQ:at,qq={SELF_ID}]"
AT_OTHER_TEXT = f"[CQ:at,qq={OTHER_ID}]"
RP = "[CQ:reply,id=9]"
IMG = "[CQ:image,file=a.jpg]"

SEGMENT_FACTORIES = (
    lambda: AT_ME,
    lambda: AT_OTHER,
    lambda: REPLY,
    lambda: IMAGE,
    lambda: text(""),
    lambda: text(" "),
    lambda: text("  "),
    lambda: text("你好"),
    lambda: text(f" {NICK}"),
    lambda: text(NICK),
    lambda: text(f"{NICK} "),
    lambda: text(f"{NICK}，"),
    lambda: text("奏"),
    lambda: text("K"),
    lambda: text("k"),
    lambda: text("k,"),
    lambda: text("a"),
    lambda: text(f"{NICK} K 你好"),
    lambda: text(f"，{NICK}"),
)

# (说明, 会话类型, 原始消息段, 被引用消息, 是否点名, 上游适配器处理后的消息, 进入聊天时使用的消息)
# 第三列消息在未点名的用例里不会进入聊天，写出来只为把规则钉死
CASES: tuple[tuple[str, Kind, list[MessageSegment], Quote | None, Expectation], ...] = (
    # ---- @机器人 在任意位置都点名 ----
    ("群 开头 @机器人", "group", [AT_ME, text(" 你好")], None, (True, "你好", f"{AT} 你好")),
    (
        "群 中间 @机器人",
        "group",
        [text("我觉得"), AT_ME, text("怎么样")],
        None,
        (True, f"我觉得{AT}怎么样", f"我觉得{AT}怎么样"),
    ),
    ("群 结尾 @机器人", "group", [text("你好 "), AT_ME], None, (True, "你好 ", f"你好 {AT}")),
    (
        "群 结尾 @机器人后跟空白文本",
        "group",
        [text("你好 "), AT_ME, text("  ")],
        None,
        (True, "你好 ", f"你好 {AT}  "),
    ),
    ("群 @机器人后仅空白", "group", [AT_ME, text("   ")], None, (True, "", f"{AT}   ")),
    ("群 仅空白文本后 @机器人", "group", [text("  "), AT_ME], None, (True, "  ", f"  {AT}")),
    ("群 仅 @机器人", "group", [AT_ME], None, (True, "", AT)),
    (
        "群 连续两个 @机器人",
        "group",
        [AT_ME, AT_ME, text(" 你好")],
        None,
        (True, "你好", f"{AT}{AT} 你好"),
    ),
    (
        "群 图片后的 @机器人",
        "group",
        [IMAGE, AT_ME, text(" 你好")],
        None,
        (True, f"{IMG}{AT} 你好", f"{IMG}{AT} 你好"),
    ),
    (
        "私聊 开头 @机器人",
        "private",
        [AT_ME, text(" 你好")],
        None,
        (True, f"{AT} 你好", f"{AT} 你好"),
    ),
    # ---- 未点名 ----
    ("群 普通消息", "group", [text("大家好")], None, (False, "大家好", "大家好")),
    (
        "群 @别人",
        "group",
        [AT_OTHER, text(" 你好")],
        None,
        (False, f"{AT_OTHER_TEXT} 你好", f"{AT_OTHER_TEXT} 你好"),
    ),
    (
        "群 图片+文字",
        "group",
        [IMAGE, text("看这个")],
        None,
        (False, f"{IMG}看这个", f"{IMG}看这个"),
    ),
    ("群 空消息", "group", [], None, (False, "", "")),
    (
        "群 昵称不在开头",
        "group",
        [text(f"你好 {NICK}")],
        None,
        (False, f"你好 {NICK}", f"你好 {NICK}"),
    ),
    (
        "群 @别人后接昵称",
        "group",
        [AT_OTHER, text(f" {NICK} 你好")],
        None,
        (False, f"{AT_OTHER_TEXT} {NICK} 你好", f"{AT_OTHER_TEXT} {NICK} 你好"),
    ),
    (
        "群 昵称前有空白（无引用）",
        "group",
        [text(f" {NICK} 你好")],
        None,
        (False, f" {NICK} 你好", f" {NICK} 你好"),
    ),
    (
        "群 引用机器人不带@",
        "group",
        [REPLY, text(" 你说得不对")],
        "bot",
        (False, "你说得不对", " 你说得不对"),
    ),
    ("群 仅引用机器人", "group", [REPLY], "bot", (False, "", "")),
    ("群 引用别人不带@", "group", [REPLY, text(" 你好")], "other", (False, "你好", " 你好")),
    (
        "群 引用别人且@被引用者",
        "group",
        [REPLY, AT_OTHER, text(" 你好")],
        "other",
        (False, "你好", f"{AT_OTHER_TEXT} 你好"),
    ),
    (
        "群 reply 不在开头",
        "group",
        [text("你好"), REPLY, text(f"{NICK} 你好")],
        "other",
        (False, f"你好{NICK} 你好", f"你好{RP}{NICK} 你好"),
    ),
    (
        "群 get_msg 失败，无@",
        "group",
        [REPLY, text(" 你好")],
        "fail",
        (False, f"{RP} 你好", f"{RP} 你好"),
    ),
    ("私聊 普通消息", "private", [text("你好")], None, (False, "你好", "你好")),
    ("私聊 空消息", "private", [], None, (False, "", "")),
    ("私聊 引用机器人不带@", "private", [REPLY, text(" 你好")], "bot", (False, "你好", " 你好")),
    # ---- 昵称开头点名，且进入聊天时昵称保留 ----
    ("群 昵称开头", "group", [text(f"{NICK} 你好")], None, (True, "你好", f"{NICK} 你好")),
    ("群 昵称开头无分隔", "group", [text(f"{NICK}你好")], None, (True, "你好", f"{NICK}你好")),
    (
        "群 @机器人后接昵称",
        "group",
        [AT_ME, text(f" {NICK} 你好")],
        None,
        (True, "你好", f"{AT} {NICK} 你好"),
    ),
    (
        "群 相邻文本段合并后命中昵称",
        "group",
        [text("宵崎"), text("奏 你好")],
        None,
        (True, "你好", f"{NICK} 你好"),
    ),
    ("群 昵称后接图片", "group", [text(f"{NICK} "), IMAGE], None, (True, IMG, f"{NICK} {IMG}")),
    ("群 仅昵称", "group", [text(NICK)], None, (True, "", NICK)),
    (
        "群 引用别人且@被引用者，后接昵称",
        "group",
        [REPLY, AT_OTHER, text(f"{NICK} 你好")],
        "other",
        (True, "你好", f"{AT_OTHER_TEXT}{NICK} 你好"),
    ),
    (
        "群 引用别人且@被引用者，昵称前有空白",
        "group",
        [REPLY, AT_OTHER, text(f" {NICK} 你好")],
        "other",
        (True, "你好", f"{AT_OTHER_TEXT} {NICK} 你好"),
    ),
    (
        "群 引用别人，昵称前有空白",
        "group",
        [REPLY, text(f" {NICK} 你好")],
        "other",
        (True, "你好", f" {NICK} 你好"),
    ),
    ("私聊 昵称开头", "private", [text(f"{NICK} 你好")], None, (True, "你好", f"{NICK} 你好")),
    ("私聊 仅昵称", "private", [text(NICK)], None, (True, "", NICK)),
    # ---- 引用 + @机器人：只去掉 reply 段，@机器人 保留 ----
    (
        "群 引用机器人且@机器人",
        "group",
        [REPLY, AT_ME, text(" 你好")],
        "bot",
        (True, "你好", f"{AT} 你好"),
    ),
    ("群 引用机器人且@机器人，无文本", "group", [REPLY, AT_ME], "bot", (True, "", AT)),
    (
        "群 引用机器人，@机器人在结尾",
        "group",
        [REPLY, text("你好 "), AT_ME],
        "bot",
        (True, f"你好 {AT}", f"你好 {AT}"),
    ),
    (
        "群 引用别人且@机器人",
        "group",
        [REPLY, AT_ME, text(" 你好")],
        "other",
        (True, "你好", f"{AT} 你好"),
    ),
    (
        "群 get_msg 失败，中间 @机器人",
        "group",
        [REPLY, AT_ME, text(" 你好")],
        "fail",
        (True, f"{RP}{AT} 你好", f"{RP}{AT} 你好"),
    ),
    (
        "群 被引用者无 user_id，中间 @机器人",
        "group",
        [REPLY, AT_ME, text(" 你好")],
        "no_sender",
        (True, f"{RP}{AT} 你好", f"{RP}{AT} 你好"),
    ),
    (
        "私聊 引用机器人且@机器人",
        "private",
        [REPLY, AT_ME, text(" 你好")],
        "bot",
        (True, "你好", f"{AT} 你好"),
    ),
    (
        "私聊 引用别人且@机器人",
        "private",
        [REPLY, AT_ME, text(" 你好")],
        "other",
        (True, f"{AT} 你好", f"{AT} 你好"),
    ),
)


def make_event(kind: Kind, segments: list[MessageSegment]) -> OneBotMessageEvent:
    """用原始消息段构造事件（消息段深拷贝，避免处理过程中的就地改写串到下一条）"""
    data: dict[str, Any] = {
        "time": 0,
        "self_id": SELF_ID,
        "post_type": "message",
        "sub_type": "normal" if kind == "group" else "friend",
        "user_id": 20001,
        "message_type": kind,
        "message_id": 1,
        "message": [copy.deepcopy(segment) for segment in segments],
        "raw_message": "",
        "font": 0,
        "sender": {"user_id": 20001, "nickname": "u"},
    }
    if kind == "group":
        data["group_id"] = 1
        return GroupMessageEvent(**data)
    return PrivateMessageEvent(**data)


def make_get_msg(quote: Quote | None):
    """模拟 `bot.get_msg`：`quote` 决定被引用消息的发送者，`fail` 表示接口失败"""

    async def get_msg(message_id: int) -> dict[str, Any]:
        if quote == "fail":
            raise RuntimeError("get_msg failed")
        sender_id = {"bot": SELF_ID, "other": OTHER_ID}.get(quote or "")
        return {
            "time": 0,
            "message_type": "group",
            "message_id": message_id,
            "real_id": 0,
            "sender": {"user_id": sender_id, "nickname": "q"},
            "message": [{"type": "text", "data": {"text": "quoted"}}],
        }

    return get_msg


class Harness:
    """昵称配置 + 被引用消息的取回行为；参考实现与已安装适配器共用同一份"""

    def __init__(self, config: SimpleNamespace) -> None:
        self.config = config
        self.quote: Quote | None = None

    def bot(self) -> SimpleNamespace:
        return SimpleNamespace(
            self_id=SELF_ID, config=self.config, get_msg=make_get_msg(self.quote)
        )


async def preprocess(bot: Any, event: OneBotMessageEvent) -> str | None:
    """适配器 `Bot.handle_event` 的消息改写部分（参考实现）

    逐段照搬上游 nonebot-adapter-onebot 的 `_check_reply` → `_check_at_me` →
    `_check_nickname`。

    :return: 处理后的首段文本命中的昵称；未命中为 None
    """
    self_id = str(event.self_id)
    event.message.reduce()

    # ---- _check_reply ----
    index = next((i for i, seg in enumerate(event.message) if seg.type == "reply"), None)
    if index is not None:
        try:
            event.reply = Reply.model_validate(
                await bot.get_msg(message_id=int(event.message[index].data["id"]))
            )
        except Exception:
            index = None  # 上游此处直接 return
        reply = event.reply
        if index is not None and reply is not None and reply.sender.user_id is not None:
            quoted_id = str(reply.sender.user_id)
            if quoted_id == self_id:
                event.to_me = True
            del event.message[index]
            if (
                len(event.message) > index
                and event.message[index].type == "at"
                and event.message[index].data.get("qq") == quoted_id
            ):
                del event.message[index]
            if index < len(event.message) and event.message[index].type == "text":
                event.message[index].data["text"] = event.message[index].data["text"].lstrip()
                if not event.message[index].data["text"]:
                    del event.message[index]
            if not event.message:
                event.message.append(MessageSegment.text(""))

    # ---- _check_at_me ----
    if not event.message:
        event.message.append(MessageSegment.text(""))

    def is_at_me(segment: MessageSegment) -> bool:
        return segment.type == "at" and str(segment.data.get("qq", "")) == self_id

    if event.message_type == "private":
        event.to_me = True
    else:
        if is_at_me(event.message[0]):
            event.to_me = True
            event.message.pop(0)
            if event.message and event.message[0].type == "text":
                event.message[0].data["text"] = event.message[0].data["text"].lstrip()
                if not event.message[0].data["text"]:
                    del event.message[0]
            if event.message and is_at_me(event.message[0]):
                event.message.pop(0)
                if event.message and event.message[0].type == "text":
                    event.message[0].data["text"] = event.message[0].data["text"].lstrip()
                    if not event.message[0].data["text"]:
                        del event.message[0]

        if not event.to_me:
            i = -1
            last_segment = event.message[i]
            if (
                last_segment.type == "text"
                and not last_segment.data["text"].strip()
                and len(event.message) >= 2
            ):
                i -= 1
                last_segment = event.message[i]

            if is_at_me(last_segment):
                event.to_me = True
                del event.message[i:]

        if not event.message:
            event.message.append(MessageSegment.text(""))

    # ---- _check_nickname ----
    first_segment = event.message[0]
    if first_segment.type != "text":
        return None
    nicknames = {re.escape(n) for n in bot.config.nickname}
    if not nicknames:
        return None
    pattern = "|".join(nicknames)
    first_text = first_segment.data["text"]
    if not (m := re.search(rf"^({pattern})([\s,，]*|$)", first_text, re.IGNORECASE)):
        return None
    event.to_me = True
    first_segment.data["text"] = first_text[m.end() :]
    return m[1]


async def handle_with_installed_adapter(bot: Any, event: OneBotMessageEvent) -> None:
    """用已安装适配器真实的 `Bot.handle_event` 处理事件（分发函数换成空操作）"""
    adapter = SimpleNamespace(config=bot.config)
    real_bot = ob_bot_mod.Bot(adapter, str(SELF_ID))  # type: ignore[arg-type]
    real_bot.get_msg = bot.get_msg

    async def noop_dispatch(_: Any, __: Any) -> None:
        return None

    # 适配器模块在 import 时绑定了分发函数，替换模块属性即可截住分发
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ob_bot_mod, "handle_event", noop_dispatch)
        await real_bot.handle_event(event)


def has_at_me(event: OneBotMessageEvent) -> bool:
    """原始消息里任意位置是否有 @机器人"""
    self_id = str(event.self_id)
    return any(
        segment.type == "at" and str(segment.data.get("qq", "")) == self_id
        for segment in event.original_message
    )


def chat_view(event: OneBotMessageEvent) -> str:
    """进入聊天时应有的消息：原始消息（合并相邻文本段）去掉开头的 reply 段"""
    message = copy.deepcopy(event.original_message)
    message.reduce()
    reply = event.reply
    if (
        message
        and message[0].type == "reply"
        and reply is not None
        and reply.sender.user_id is not None
    ):
        del message[0]
    return str(message)


def snapshot(event: OneBotMessageEvent) -> tuple[bool, str]:
    return event.to_me, str(event.message)


def assert_analysis(event: OneBotMessageEvent, expected: Expectation, label: str) -> None:
    """对一条事件，核对点名判定与进入聊天时使用的消息

    两个接口都不改写事件；`chat_message` 返回的是副本，调用方照
    `send_message_in_chunks` 的用法把它写回 `event.message`。
    """
    addressed, adapter_message, expected_chat = expected
    original = str(event.original_message)

    before = snapshot(event)
    assert to_me.is_addressed_to_me(event) is addressed, (label, "is_addressed_to_me")
    chat_msg = to_me.chat_message(event)
    assert str(chat_msg) == expected_chat, (label, "chat_message")
    assert snapshot(event) == before, (label, "判定与取消息都不应改写事件")

    chat_msg.append(text("改一下副本"))
    assert str(event.original_message) == original, (label, "改返回值不应影响 original_message")
    assert str(event.message) == adapter_message, (label, "改返回值不应影响 event.message")

    # 调用方的用法：写回后就是进入聊天的消息，与适配器把消息改成了什么样无关
    event.message = to_me.chat_message(event)
    assert str(event.message) == expected_chat, (label, "写回后的消息")
    assert str(to_me.chat_message(event)) == expected_chat, (label, "重复调用结果不变")
    assert str(event.original_message) == original, (label, "original_message 不应被改写")


async def assert_case(
    harness: Harness,
    kind: Kind,
    segments: list[MessageSegment],
    *,
    label: str,
    expected: Expectation | None = None,
) -> None:
    """参考实现与已安装适配器处理过的同一条消息，判定与聊天消息都必须符合预期

    `expected` 给出时先断言独立推导出的预期与手写一致（校验参考实现与推导本身）。
    """
    bot = harness.bot()
    reference = make_event(kind, segments)
    nickname = await preprocess(bot, reference)
    installed = make_event(kind, segments)
    await handle_with_installed_adapter(bot, installed)

    # 已安装适配器必须与参考实现逐字节一致：上游再改算法时这里先报
    assert snapshot(installed) == snapshot(reference), (label, snapshot(installed))

    derived: Expectation = (
        nickname is not None or has_at_me(reference),
        str(reference.message),
        chat_view(reference),
    )
    assert expected is None or derived == expected, (label, "预期", derived, expected)

    for name, event in (("reference", reference), ("installed", installed)):
        assert_analysis(event, derived, f"{label} [{name}]")


class TestSemantics:
    def test_cases(self, nickname_config: SimpleNamespace) -> None:
        async def run() -> None:
            harness = Harness(nickname_config)
            for label, kind, segments, quote, expected in CASES:
                harness.quote = quote
                await assert_case(harness, kind, segments, label=label, expected=expected)

        asyncio.run(run())

    def test_random_messages(self, nickname_config: SimpleNamespace) -> None:
        """随机拼消息做差分：预期由参考实现 + 两条独立规则推导，多昵称（含 ASCII）"""
        nickname_config.nickname = {NICK, "K"}

        async def run() -> None:
            harness = Harness(nickname_config)
            rng = random.Random(20261206)
            quotes: list[Quote | None] = [None, "bot", "other", "no_sender", "fail"]
            for _ in range(2000):
                kind: Kind = rng.choice(["group", "private"])
                segments = [rng.choice(SEGMENT_FACTORIES)() for _ in range(rng.randint(0, 5))]
                harness.quote = rng.choice(quotes)
                await assert_case(harness, kind, segments, label=f"{kind} {segments}")

        asyncio.run(run())

    def test_chat_message_ignores_adapter_output(self, nickname_config: SimpleNamespace) -> None:
        """聊天消息只看原始消息：适配器（或别的插件）把 event.message 改成什么样都不影响"""

        async def run() -> None:
            harness = Harness(nickname_config)
            event = make_event("group", [AT_ME, text(" 你好")])
            await handle_with_installed_adapter(harness.bot(), event)
            assert str(event.message) == "你好"
            event.message[0].data["text"] = "被改过"
            assert str(to_me.chat_message(event)) == f"{AT} 你好"

        asyncio.run(run())

    def test_unprocessed_event(self) -> None:
        """没经过适配器处理的事件：消息本来就是原始的，判定照常、聊天消息与之一致"""
        event = make_event("group", [AT_ME, text(" 你好")])
        assert to_me.is_addressed_to_me(event) is True
        assert str(to_me.chat_message(event)) == f"{AT} 你好"

    def test_event_without_original_message_falls_back_to_framework_to_me(self) -> None:
        """拿不到原始消息（非适配器构造的事件）时按框架的 to_me 判定，消息原样返回"""
        event = make_event("private", [text("你好")])
        del event.original_message
        assert to_me.is_addressed_to_me(event) is False
        event.to_me = True
        assert to_me.is_addressed_to_me(event) is True
        assert to_me.chat_message(event) is event.message


class TestNicknameConfig:
    @staticmethod
    def private_text_addressed(content: str) -> bool:
        """私聊纯文本消息是否被判为点名"""
        return to_me.is_addressed_to_me(make_event("private", [text(content)]))

    def test_str_nickname(self, nickname_config: SimpleNamespace) -> None:
        """冒烟脚本会把 nickname 直接赋成 str，按单个昵称处理而不是拆成单字"""
        nickname_config.nickname = NICK
        assert self.private_text_addressed(f"{NICK} 你好") is True
        assert self.private_text_addressed("奏 你好") is False

    def test_no_nickname(self, nickname_config: SimpleNamespace) -> None:
        nickname_config.nickname = set()
        assert self.private_text_addressed(f"{NICK} 你好") is False

    def test_empty_nickname_ignored(self, nickname_config: SimpleNamespace) -> None:
        """空串昵称会让任何文本都"命中"，直接忽略"""
        nickname_config.nickname = {""}
        assert self.private_text_addressed("你好") is False

    def test_regex_metacharacters_are_escaped(self, nickname_config: SimpleNamespace) -> None:
        nickname_config.nickname = {"K+"}
        assert self.private_text_addressed("K+ 你好") is True
        assert self.private_text_addressed("KKK 你好") is False


class TestOtherAdapters:
    def test_non_onebot_event_follows_framework_to_me(self) -> None:
        """Console 等非 OneBot 事件沿用框架的 to_me，不做点名判定"""
        tome = SimpleNamespace(is_tome=lambda: True)
        not_tome = SimpleNamespace(is_tome=lambda: False)
        assert to_me.is_addressed_to_me(tome) is True  # type: ignore[arg-type]
        assert to_me.is_addressed_to_me(not_tome) is False  # type: ignore[arg-type]
