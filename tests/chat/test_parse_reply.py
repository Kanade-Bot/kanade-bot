"""被引用消息的解析：引用合并转发时不预取其中的图片

`utils/parse.py` 经同包模块间接依赖 nonebot driver（`common.py` 模块级
`get_driver()`），且同进程的其它测试会在 `sys.modules` 留下同名桩。这里把它按文件
路径加载成独立模块：加载期间临时提供三个同包依赖的桩、加载完即还原，不依赖 nonebot
初始化，也不污染 `sys.modules`（做法同 test_to_me.py）。

预期由三条互相独立的规则给出：

- 引用合并转发：不拉取转发里的图片（不调 `get_image_path`），无附件；文本照常展开，
  图片只留 `[图片：文件名]` 占位，供模型按需用 `view_image` 查看
- 引用普通消息：图片照常拉取为附件
- 「合并转发」= 消息只含一个 forward 段；forward 段与其它段混排时不算
"""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import sys
import types
from pathlib import Path
from typing import Any

import pytest
from nonebot.adapters.onebot.v11 import Message, MessageSegment
from nonebot.adapters.onebot.v11 import MessageEvent as OneBotMessageEvent
from nonebot.adapters.onebot.v11.event import Reply

REPO_ROOT = Path(__file__).parents[2]
MODULE_PATH = REPO_ROOT / "kanade_bot/utils/parse.py"

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJ"
    "AAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)


def _load_module():
    """把 utils/parse.py 加载成独立模块，三个同包依赖用最小桩顶替"""
    deps = {
        "kanade_bot.utils.common": {"QQ_EMOJI_INDEXES": {}},
        "kanade_bot.utils.onebot11": {"get_image_path": None},
        "kanade_bot.utils.session": {"extract_session_info": None},
    }
    saved = {name: sys.modules.get(name) for name in deps}
    for name, attrs in deps.items():
        mod = types.ModuleType(name)
        for key, value in attrs.items():
            setattr(mod, key, value)
        sys.modules[name] = mod
    try:
        spec = importlib.util.spec_from_file_location("kanade_bot.utils.parse", MODULE_PATH)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        for name, mod in saved.items():
            if mod is None:
                del sys.modules[name]
            else:
                sys.modules[name] = mod
    return module


parse = _load_module()


class FakeBot:
    """OneBot 替身：被测路径只会调到 `get_forward_msg`，记录调用"""

    def __init__(self, forward_messages: list[dict[str, Any]] | None = None) -> None:
        self.calls: list[str] = []
        self.forward_messages = forward_messages or []

    async def get_forward_msg(self, *, id: str) -> dict[str, Any]:
        self.calls.append(f"get_forward_msg:{id}")
        return {"message": "", "messages": self.forward_messages}


@pytest.fixture
def fetched(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[str]:
    """替换 get_image_path / extract_session_info：记录拉取过的图片文件名，内容用 1×1 PNG"""
    calls: list[str] = []

    async def get_image_path(bot: Any, segment: MessageSegment) -> Path:
        calls.append(segment.data["file"])
        path = tmp_path / f"{len(calls)}.png"
        path.write_bytes(PNG_1X1)
        return path

    async def extract_session_info(event: Any, bot: Any) -> Any:
        return types.SimpleNamespace(
            nickname=event.sender.nickname, user_id=str(event.sender.user_id)
        )

    monkeypatch.setattr(parse, "get_image_path", get_image_path)
    monkeypatch.setattr(parse, "extract_session_info", extract_session_info)
    return calls


def text_seg(text: str) -> dict[str, Any]:
    return {"type": "text", "data": {"text": text}}


def image_seg(file: str) -> dict[str, Any]:
    return {"type": "image", "data": {"file": file}}


def forward_seg(id: str, content: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    data: dict[str, Any] = {"id": id}
    if content is not None:
        data["content"] = content
    return {"type": "forward", "data": data}


def sub_event(user_id: int, nickname: str, *segments: dict[str, Any]) -> dict[str, Any]:
    """一条群消息的原始事件字典（合并转发的子消息、直接发给机器人的消息都用它）"""
    return {
        "post_type": "message",
        "message_type": "group",
        "sub_type": "normal",
        "message_id": user_id,
        "user_id": user_id,
        "message": list(segments),
        "raw_message": "",
        "font": 0,
        "sender": {"user_id": user_id, "nickname": nickname, "card": ""},
        "time": 0,
        "self_id": 10000,
        "group_id": 100,
    }


def make_reply(*segments: dict[str, Any]) -> Reply:
    """被引用消息（适配器 `event.reply` 的形态）"""
    return Reply.model_validate(
        {
            "time": 0,
            "message_type": "group",
            "message_id": 1,
            "real_id": 1,
            "sender": {"user_id": 7, "nickname": "Quoter", "card": ""},
            "message": list(segments),
        }
    )


# ---- is_forward_message ----


@pytest.mark.parametrize(
    "segments",
    [
        [MessageSegment("forward", {"id": "f"})],
        [MessageSegment("forward", {"id": "f", "content": []})],
    ],
)
def test_is_forward_message_single_segment(segments: list[MessageSegment]) -> None:
    assert parse.is_forward_message(Message(segments))


@pytest.mark.parametrize(
    "segments",
    [
        [],
        [MessageSegment.text("看这个")],
        [MessageSegment.image("a.jpg")],
        [MessageSegment("forward", {"id": "f"}), MessageSegment.text("看这个")],
        [MessageSegment.text("看这个"), MessageSegment("forward", {"id": "f"})],
    ],
)
def test_is_forward_message_other_shapes(segments: list[MessageSegment]) -> None:
    assert not parse.is_forward_message(Message(segments))


# ---- parse_reply_for_ai ----


def test_quoted_forward_keeps_placeholders_and_fetches_nothing(fetched: list[str]) -> None:
    content = [
        sub_event(1, "Alice", text_seg("看这张图"), image_seg("{A}.jpg")),
        # 嵌套转发：不预取的口径递归生效
        sub_event(2, "Bob", forward_seg("nested", [sub_event(3, "Carol", image_seg("{N}.png"))])),
    ]
    reply = make_reply(forward_seg("fwd1", content))

    text, attachments = asyncio.run(parse.parse_reply_for_ai(reply, FakeBot()))

    assert fetched == []
    assert attachments == []
    assert text.startswith("<forward id=fwd1>") and text.endswith("</forward>")
    assert "Alice[id=1]：看这张图\n[图片：{A}.jpg]" in text
    assert "<forward id=nested>" in text and "[图片：{N}.png]" in text


def test_quoted_forward_without_content_fetches_nodes_but_no_images(fetched: list[str]) -> None:
    """reply 里没有 content 时经 API 取节点：节点照取，图片仍不拉"""
    bot = FakeBot([sub_event(1, "Alice", image_seg("{A}.jpg"))])
    reply = make_reply(forward_seg("fwd2"))

    text, attachments = asyncio.run(parse.parse_reply_for_ai(reply, bot))

    assert bot.calls == ["get_forward_msg:fwd2"]
    assert fetched == []
    assert attachments == []
    assert "[图片：{A}.jpg]" in text


def test_quoted_plain_image_is_still_fetched(fetched: list[str]) -> None:
    reply = make_reply(text_seg("这是什么"), image_seg("{C}.jpg"))

    text, attachments = asyncio.run(parse.parse_reply_for_ai(reply, FakeBot()))

    assert fetched == ["{C}.jpg"]
    assert [
        (a.name, a.data == base64.b64encode(PNG_1X1).decode(), a.mime_type) for a in attachments
    ] == [("{C}.jpg", True, "image/png")]
    assert "这是什么" in text and "[图片：{C}.jpg]" in text


def test_quoted_forward_mixed_with_text_is_not_expanded(fetched: list[str]) -> None:
    """forward 段与其它段混排不算合并转发：不展开（留给 get_forward_message 工具），无图可拉"""
    reply = make_reply(forward_seg("fwd3"), text_seg("看这个"))

    text, attachments = asyncio.run(parse.parse_reply_for_ai(reply, FakeBot()))

    assert fetched == []
    assert attachments == []
    assert "[forward:id=fwd3]" in text and "看这个" in text


def test_forward_sent_directly_still_fetches_images(fetched: list[str]) -> None:
    """改动只针对引用：用户直接发给机器人的合并转发仍预取图片"""
    event = OneBotMessageEvent.model_validate(
        sub_event(9, "Dan", forward_seg("fwd4", [sub_event(1, "Alice", image_seg("{A}.jpg"))]))
    )

    _, attachments = asyncio.run(parse.parse_message_for_ai(event, FakeBot()))

    assert fetched == ["{A}.jpg"]
    assert [a.name for a in attachments] == ["{A}.jpg"]
