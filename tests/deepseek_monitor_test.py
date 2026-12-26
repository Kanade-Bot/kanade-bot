"""DeepSeek 监控冒烟测试：加载 tool 插件链路，验证参数解析、基准比对、推送流程、命令与渲染

需要网络可用（真实请求 monitor.deepseek.bar、下载配图并渲染图片）。不发送任何消息：
推送用的发送函数与命令用的 bot 都换成记录用的替身。监听配置文件在测试前后保持原样。
"""

import asyncio
import copy
import json
import sys
from contextlib import AsyncExitStack, contextmanager
from pathlib import Path

import nonebot

# 测试环境无 config.yaml，显式启用 playwright 引擎并放宽尺寸限制
nonebot.init(
    localstore_use_cwd=True,
    superusers={str(10001)},
    render={
        "provider": "playwright",
        "startup": "off",
        "provider_config": {"skip_browser_install": True, "storage_path": "~/.cache/ms-playwright"},
        "html": {"max_pixels": 2147483647, "max_auto_height": 2147483647},
    },
)
nonebot.load_from_toml("pyproject.toml")

from kanade_bot.plugins.tool import deepseek_monitor as dm
from kanade_bot.plugins.tool.config import deepseek_monitor_configs

GID = 10001
"""冒烟测试用的群号"""

GID2 = 10002
"""冒烟测试用的第二个群号"""

SUPERUSER = 10001
"""冒烟测试用的超级管理员 QQ 号（须与上面 nonebot.init 的 superusers 一致）"""

OUT_DIR = Path("/tmp/deepseek_monitor_test")
"""渲染图输出目录"""

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

ALL = set(dm.TARGET_TYPES)


@contextmanager
def listen_config():
    """在监听配置上做改动并在结束后还原的上下文"""
    registry = deepseek_monitor_configs
    path = registry.path
    original_text = path.read_text(encoding="utf-8") if path.exists() else None
    original_groups = copy.deepcopy(registry.instance.groups)
    assert not original_groups, "本机已有群在监听，冒烟测试会改动监听列表，先清空再跑"
    try:
        yield registry
    finally:
        registry.instance.groups.clear()
        registry.instance.groups.update(original_groups)
        if original_text is None:
            path.unlink(missing_ok=True)
        else:
            path.write_text(original_text, encoding="utf-8")
        dm.stop_poller_if_idle()
        dm._group_states.clear()


def expect_value_error(raw: str):
    try:
        dm.parse_listen_args(raw)
    except ValueError as e:
        print(f"  {raw!r} -> {str(e).splitlines()[0]}")
    else:
        raise AssertionError(f"{raw!r} 应当报无法识别")


async def test_parse_args():
    print("== 参数解析")
    assert dm.parse_listen_args("") == ALL
    assert dm.parse_listen_args("   ") == ALL
    assert dm.parse_listen_args("chat official") == {"chat", "official"}
    assert dm.parse_listen_args("Chat 官方 API Docs 模型指纹") == {
        "chat",
        "official",
        "docs",
        "fingerprints",
    }
    assert dm.parse_listen_args("api-docs, harness、platform") == {"docs", "harness", "platform"}
    assert dm.parse_listen_args("全部") == ALL
    assert dm.parse_listen_args("off") is None
    assert dm.parse_listen_args("关闭") is None
    assert dm.parse_listen_args("OFF") is None
    assert dm.parse_listen_args("chat off") is None
    for raw in ("foo", "chat foo"):
        expect_value_error(raw)
    # 别名表的键必须是规范化后的写法，且都指向已知类型
    for key, target in dm._ALIASES.items():
        assert dm._normalize_word(key) == key, key
        assert target in ALL, key
    assert dm.target_label("chat") == "Chat 网页快照"
    assert dm.target_label("official") == "官网首页快照"
    assert dm.target_label("docs") == "API Docs 文档变更批次"
    print("parse args: ok,", len(dm._ALIASES), "aliases")


async def test_format_brief():
    print("== 摘要排版")
    brief = "## 省流：\n- 标题 **加粗** `code`\n- 第二条 `a_b`\n  - 嵌套\n\n普通段落"
    assert (
        dm.format_brief(brief, "headline") == "• 标题 加粗 code\n• 第二条 a_b\n  ◦ 嵌套\n普通段落"
    )
    assert dm.format_brief("", "headline") == "headline"
    assert dm.format_brief("## 省流：\n", " headline ") == "headline"
    print("format brief: ok")


async def test_fetch():
    print("== 抓取")
    await dm._refresh_data()
    data = dm._data
    assert data is not None and data.schema_version == dm.SCHEMA_VERSION
    assert dm._etag, "站点应返回 ETag"
    assert sum(len(records) for records in data.targets.values()) > 100
    assert len(data.fingerprints) > 10
    print("targets:", {name: len(records) for name, records in data.targets.items()})
    print("fingerprints:", len(data.fingerprints), "etag:", dm._etag)

    etag = dm._etag
    await dm._refresh_data()  # 第二次走条件请求，内容未变时保持原数据
    assert dm._data is data and dm._etag == etag

    try:
        dm.parse_site_data({"schema_version": 999})
    except ValueError as e:
        print("schema mismatch ->", e)
    else:
        raise AssertionError("schema_version 不一致时应报错")

    # 单条记录解析失败只忽略该条
    loose = dm.parse_site_data(
        {
            "schema_version": dm.SCHEMA_VERSION,
            "targets": {
                "chat": [{"id": "a", "timestamp": "2026-01-01T00:00:00+08:00"}, {"foo": 1}]
            },
            "fingerprints": [{"event": "change", "checked_at": "2026-01-01T00:00:00+00:00"}, {}],
        }
    )
    assert [record.id for record in loose.targets["chat"]] == ["a"]
    assert len(loose.fingerprints) == 1

    # 时间转换：纳秒精度的小数秒、UTC 转东八区
    assert dm._local_time("2026-12-14T10:33:49.255604200+00:00").strftime("%Y-%m-%d %H:%M") == (
        "2026-12-14 18:33"
    )
    assert dm._local_time("不是时间") is not None


async def test_plan():
    print("== 基准比对")
    data = dm._data
    state = dm._GroupState()
    state.rebase(data)
    plan = dm._plan_updates(state, data, ALL)
    assert not plan.targets and not plan.fingerprints and not plan.reset

    chat = data.targets["chat"]
    state.seen_targets["chat"].discard(chat[0].id)
    plan = dm._plan_updates(state, data, {"docs"})
    assert not plan.targets, "未监听的类型不应进入推送计划"
    plan = dm._plan_updates(state, data, {"chat", "docs"})
    assert [record.id for record in plan.targets["chat"]] == [chat[0].id]

    # 多条新记录按时间从旧到新
    for record in chat[:3]:
        state.seen_targets["chat"].discard(record.id)
    plan = dm._plan_updates(state, data, {"chat"})
    assert [record.id for record in plan.targets["chat"]] == [
        record.id for record in reversed(chat[:3])
    ]

    # 指纹：只认没见过的 change 事件，baseline 不推
    events = data.fingerprints
    change_events = [event for event in events if event.event == "change" and event.changes]
    for event in change_events[:2]:
        state.seen_fingerprints.discard(event.checked_at)
    plan = dm._plan_updates(state, data, {"fingerprints"})
    assert [event.checked_at for event in plan.fingerprints] == [
        event.checked_at for event in reversed(change_events[:2])
    ]
    baseline = next(event for event in events if event.event != "change")
    state.rebase(data)
    state.seen_fingerprints.discard(baseline.checked_at)
    assert not dm._plan_updates(state, data, {"fingerprints"}).fingerprints

    # 新增过多判为数据源重置
    state.rebase(data)
    for record in data.targets["platform"][: dm.RESET_THRESHOLD + 1]:
        state.seen_targets["platform"].discard(record.id)
    assert dm._plan_updates(state, data, {"platform"}).reset
    state.rebase(data)
    for event in change_events[: dm.RESET_THRESHOLD + 1]:
        state.seen_fingerprints.discard(event.checked_at)
    assert dm._plan_updates(state, data, {"fingerprints"}).reset
    print("plan: ok, change events:", len(change_events))


async def test_push_flow():
    print("== 推送流程")
    sent: list[tuple[int, object]] = []
    fail_at: set[int] = set()
    calls = 0

    async def fake_send(group_id: int, message):
        nonlocal calls
        calls += 1
        if calls in fail_at:
            raise RuntimeError("模拟发送失败")
        sent.append((group_id, message))

    async def must_not_fetch():
        raise AssertionError("无人监听时不应抓取")

    real_send, real_refresh = dm._send_group_message, dm._refresh_data
    dm._send_group_message = fake_send
    with listen_config() as registry:
        path = registry.path
        assert dm._poll_job() is None, "没有群监听时不应有轮询任务"
        assert dm.set_listener(GID, {"fingerprints", "chat"}) is False
        assert registry.instance.groups == {GID: ["chat", "fingerprints"]}
        assert json.loads(path.read_text(encoding="utf-8")) == {
            "groups": {str(GID): ["chat", "fingerprints"]}
        }
        job = dm._poll_job()
        assert job is not None, "启用后应登记轮询任务"
        assert job.trigger.interval.total_seconds() == dm.POLL_INTERVAL_MINUTES * 60
        assert job.next_run_time is not None

        dm._refresh_data = must_not_fetch
        registry.instance.groups.clear()
        await dm.poll()
        registry.instance.groups[GID] = ["chat", "fingerprints"]
        dm._refresh_data = real_refresh

        # 首次轮询：只建立基准，不推送
        await dm.poll()
        assert sent == []
        state = dm._group_states[GID]
        data = dm._data
        assert state.seeded and state.fails == 0

        # 模拟站点新增了一条 Chat 记录和一次指纹变化
        chat_new = data.targets["chat"][0]
        fp_new = next(
            event for event in data.fingerprints if event.event == "change" and event.changes
        )
        state.seen_targets["chat"].discard(chat_new.id)
        state.seen_fingerprints.discard(fp_new.checked_at)
        await dm.poll()
        assert [group_id for group_id, _ in sent] == [GID, GID]
        first, second = sent[0][1], sent[1][1]
        assert "DeepSeek 更新 · Chat 网页快照" in first.extract_plain_text()
        assert "详情: " + dm.record_url("chat", chat_new) in first.extract_plain_text()
        assert str(first).count("[CQ:image") >= 1, "最新一条记录应带浅色配图"
        assert len(second) == 1 and second[0].type == "image"
        assert chat_new.id in state.seen_targets["chat"]
        assert fp_new.checked_at in state.seen_fingerprints

        # 没有新内容时不推送
        sent.clear()
        await dm.poll()
        assert sent == []

        # 推送途中失败：已发出的不重发，剩下的下一轮补发
        state.seen_targets["chat"].discard(chat_new.id)
        state.seen_fingerprints.discard(fp_new.checked_at)
        sent.clear()
        calls = 0
        fail_at = {2}
        await dm.poll()
        assert len(sent) == 1 and state.fails == 1
        assert chat_new.id in state.seen_targets["chat"]
        assert fp_new.checked_at not in state.seen_fingerprints
        sent.clear()
        await dm.poll()
        assert len(sent) == 1 and len(sent[0][1]) == 1 and sent[0][1][0].type == "image"
        assert state.fails == 0 and fp_new.checked_at in state.seen_fingerprints

        # 连续失败达到上限后放弃积压
        state.seen_targets["chat"].discard(chat_new.id)
        sent.clear()
        calls = 0
        fail_at = set(range(1, dm.MAX_SEND_FAILURES + 2))
        for _ in range(dm.MAX_SEND_FAILURES):
            await dm.poll()
        assert state.fails == dm.MAX_SEND_FAILURES
        assert chat_new.id in state.seen_targets["chat"], "积压应已被放弃"

        # 多个群监听同一条记录：配图只下载一次，指纹图只渲染一次
        dm._group_states.clear()
        calls = 0
        fail_at = set()
        registry.instance.groups[GID] = ["chat", "fingerprints"]
        registry.instance.groups[GID2] = ["chat", "fingerprints"]
        await dm.poll()
        assert sent == [] and dm._group_states[GID2].seeded
        for each in dm._group_states.values():
            each.seen_targets["chat"].discard(chat_new.id)
            each.seen_fingerprints.discard(fp_new.checked_at)
        fetch_calls = 0
        real_fetch = dm._fetch_light_images

        async def counting_fetch(record):
            nonlocal fetch_calls
            if record.id not in dm._image_cache:
                fetch_calls += 1  # 只统计未命中缓存、会真正下载的调用
            return await real_fetch(record)

        dm._fetch_light_images = counting_fetch
        sent.clear()
        try:
            await dm.poll()
        finally:
            dm._fetch_light_images = real_fetch
        assert [group_id for group_id, _ in sent] == [GID, GID, GID2, GID2]
        assert fetch_calls == 1
        fingerprint_images = [message[0].data["file"] for _, message in sent if len(message) == 1]
        assert len(fingerprint_images) == 2 and fingerprint_images[0] == fingerprint_images[1]
        registry.instance.groups.pop(GID2)

        # 重复执行会覆盖监听类型；关闭后撤下任务
        assert dm.set_listener(GID, {"docs"}) is True
        assert registry.instance.groups == {GID: ["docs"]}
        assert dm.remove_listener(GID) is True
        assert registry.instance.groups == {} and GID not in dm._group_states
        assert dm._poll_job() is None, "没有群监听时应撤下轮询任务"
        assert dm.remove_listener(GID) is False
    dm._send_group_message, dm._refresh_data = real_send, real_refresh
    print("push flow: ok")


async def test_command():
    """用假 bot 把真实的 matcher 走一遍：前缀匹配、权限、仅群聊、回复文案与落盘"""
    print("== 命令端到端")

    from nonebot import get_adapter, get_driver
    from nonebot.adapters.onebot.v11 import Adapter as OBAdapter
    from nonebot.adapters.onebot.v11 import Bot as OBBot
    from nonebot.adapters.onebot.v11 import GroupMessageEvent, PrivateMessageEvent
    from nonebot.adapters.onebot.v11 import Message as OBMessage
    from nonebot.exception import StopPropagation
    from nonebot.message import check_and_run_matcher
    from nonebot.rule import TrieRule

    matcher = sys.modules["kanade_bot.plugins.tool.matcher"].deepseek_monitor
    counter = sys.modules["kanade_bot.plugins.command_counter.config"].command_counter_data
    counter_backup = copy.deepcopy(counter.root)

    get_driver().register_adapter(OBAdapter)  # 适配器由 bot.py 注册，测试环境里手动补上
    bot = OBBot(get_adapter(OBAdapter), "10000")
    replies: list[str] = []

    async def fake_api(api: str, **data):
        assert api == "send_msg", f"意外的 API 调用：{api}"
        replies.append(OBMessage(data["message"]).extract_plain_text())

    bot.call_api = fake_api

    def make_event(text: str, *, group: bool, user_id: int):
        common = {
            "time": 0,
            "self_id": 10000,
            "post_type": "message",
            "sub_type": "normal" if group else "friend",
            "message_id": 1,
            "font": 0,
            "user_id": user_id,
            "message": OBMessage(text),
            "raw_message": text,
            "sender": {"user_id": user_id, "nickname": "tester"},
        }
        if group:
            return GroupMessageEvent(message_type="group", group_id=GID, **common)
        return PrivateMessageEvent(message_type="private", **common)

    async def run(text: str, *, group: bool = True, user_id: int = SUPERUSER) -> str | None:
        """以给定身份发送一条消息，返回机器人的回复；matcher 未执行时返回 None"""
        event = make_event(text, group=group, user_id=user_id)
        state = {}
        TrieRule.get_value(bot, event, state)
        replies.clear()
        async with AsyncExitStack() as stack:
            try:
                await check_and_run_matcher(matcher, bot, event, state, stack, {})
            except* StopPropagation:
                pass  # 执行完毕且 block=True
        return replies[0] if replies else None

    try:
        with listen_config() as registry:
            # 非 SUPERUSER 与私聊：不应执行 / 提示仅支持群聊
            assert await run("/监听DeepSeek chat", user_id=SUPERUSER + 1) is None
            assert registry.instance.groups == {}
            assert await run("/监听DeepSeek chat", group=False) == "请在群聊中使用本命令"
            assert registry.instance.groups == {}

            reply = await run("/监听DeepSeek chat official")
            assert reply == (
                "已在本群监听 DeepSeek 更新：Chat、官网\n"
                f"每 {dm.POLL_INTERVAL_MINUTES} 分钟检查一次，只推送此后新出现的变更"
            )
            assert registry.instance.groups == {GID: ["chat", "official"]}
            assert dm._poll_job() is not None

            # 别名与大小写：重复执行会覆盖监听类型
            reply = await run("/监听deepseek 指纹")
            assert reply is not None and reply.startswith(
                "已更新本群监听的 DeepSeek 更新类型：模型指纹"
            )
            assert registry.instance.groups == {GID: ["fingerprints"]}

            assert (await run("/监听DeepSeek")) is not None
            assert registry.instance.groups == {GID: sorted(ALL, key=dm.TARGET_TYPES.index)}

            # 无法识别的类型：提示可用类型，不改动监听列表
            reply = await run("/监听DeepSeek foo")
            assert reply is not None and reply.startswith("无法识别的类型：foo")
            assert registry.instance.groups == {GID: list(dm.TARGET_TYPES)}

            assert await run("/监听DeepSeek 关闭") == "已关闭本群的 DeepSeek 监听"
            assert registry.instance.groups == {} and dm._poll_job() is None
            assert await run("/监听DeepSeek off") == "本群没有开启 DeepSeek 监听"
    finally:
        counter.root.clear()
        counter.root.update(counter_backup)
    print("command: ok")


async def test_render():
    print("== 渲染")
    data = dm._data
    change_events = [
        event for event in data.fingerprints if event.event == "change" and event.changes
    ]
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    single = await dm.render_fingerprints(change_events[:1], data)
    assert single.startswith(PNG_MAGIC)
    page = dm._fingerprint_html(change_events[:1], dm._plaintext_map(data.fingerprints))
    assert "3 个指纹变化" in page and "2026年12月14日 18:33" in page and "当时指纹</h2>" in page
    assert '<p class="note">' not in page, "这条事件的摘要没有明文，不应出现明文说明"
    assert "bc19ba97cbe016479903222bb1578db6" in page

    multi = await dm.render_fingerprints(list(reversed(change_events[:3])), data)
    assert multi.startswith(PNG_MAGIC)
    page = dm._fingerprint_html(
        list(reversed(change_events[:3])), dm._plaintext_map(data.fingerprints)
    )
    assert "9 个指纹变化（3 次检测）" in page and "当时指纹（最后一次检测）" in page

    plain_event = next(
        event for event in change_events if any(model.plaintext for model in event.models)
    )
    with_plain = await dm.render_fingerprints([plain_event], data)
    assert with_plain.startswith(PNG_MAGIC)
    page = dm._fingerprint_html([plain_event], dm._plaintext_map(data.fingerprints))
    assert '<p class="note">' in page and 'md5("' in page

    # 早期数据：明文时代的指纹、`A / B` 组合值、空值与伪模型
    legacy_events = list(reversed(data.fingerprints[-6:]))
    legacy = await dm.render_fingerprints(legacy_events, data)
    assert legacy.startswith(PNG_MAGIC)
    page = dm._fingerprint_html(legacy_events, dm._plaintext_map(data.fingerprints))
    assert "GET /models" in page or "（无）" in page or " / " in page

    for name, blob in (
        ("single", single),
        ("multi", multi),
        ("plaintext", with_plain),
        ("legacy", legacy),
    ):
        (OUT_DIR / f"fingerprints_{name}.png").write_bytes(blob)
        print(f"  fingerprints_{name}.png: {len(blob)} bytes")
    print(dm.format_fingerprints_text(list(reversed(change_events[:3]))))
    print("render: ok")


async def test_target_message():
    print("== 网页变更消息")
    data = dm._data
    newest = data.targets["platform"][0]
    images = await dm._fetch_light_images(newest)
    assert images and images[0].startswith(PNG_MAGIC), "最新一条 Platform 记录应有浅色配图"
    outdated = next(record for record in data.targets["platform"] if not record.analysis.images)
    assert await dm._fetch_light_images(outdated) == []
    assert (
        await dm._fetch_light_images(
            dm.TargetRecord.model_validate({"id": "x", "timestamp": "", "analysis": None})
        )
        == []
    )

    for name in ("chat", "official", "harness", "platform", "docs"):
        record = data.targets[name][0]
        message = dm.build_target_message(name, record, images if name == "platform" else [])
        print(f"--- {name}: {len(message)} 个消息段")
        print(message.extract_plain_text())
    message = dm.build_target_message("platform", newest, images)
    assert len(message) == 2 and message[1].type == "image"
    record = dm.TargetRecord.model_validate(
        {"id": "abc", "timestamp": "2026-12-23T20:51:49.836743600+08:00", "headline": "标题"}
    )
    assert dm.build_target_message("platform", record, []).extract_plain_text() == (
        "DeepSeek 更新 · Platform 控制台快照\n"
        "2026-12-23 20:51\n"
        "标题\n"
        f"详情: {dm.BASE_URL}/platform/#/platform/abc"
    )
    print("target message: ok")


async def main():
    await test_parse_args()
    await test_format_brief()
    await test_fetch()
    await test_plan()
    await test_push_flow()
    await test_command()
    await test_render()
    await test_target_message()
    print("ALL OK")


asyncio.run(main())
