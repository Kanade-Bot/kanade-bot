"""DeepSeek 监控：轮询 monitor.deepseek.bar 的导出数据，把新出现的变更推送到监听的群

数据源是站点在每次新增记录时整体重新导出的 `site.json`（约 550KB，支持 ETag 条件请求），
含两类按时间倒序的追加列表：`targets`（Chat / 官网 / Harness / Platform / API Docs 的网页
快照与文档变更批次）与 `fingerprints`（模型指纹变化事件）。旧记录只会被清理、不会被改写，
因此「有更新」定义为出现了没见过的记录（targets 按 `id`，指纹事件按 `checked_at`）。

基准（已见记录集合）每个群各一份，只放在内存里：启动后第一次抓取成功时、或某个群开始
监听后的第一次抓取时，以当时的数据整体建立，之后只推送新出现的记录——重启与停用期间错过
的更新不补发。基准只在推送到该群成功后才前移，推送失败的群下一轮会重试，连续失败
`MAX_SEND_FAILURES` 轮后视为该群已收不到，跳过积压并记日志。
"""

import asyncio
import html
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from operator import attrgetter
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from apscheduler.job import Job
from apscheduler.triggers.interval import IntervalTrigger
from nonebot import get_bots, logger, require
from nonebot.adapters.onebot.v11 import Bot as OneBot
from nonebot.adapters.onebot.v11 import Message as OneBotMessage
from nonebot.adapters.onebot.v11 import MessageSegment
from pydantic import BaseModel, ValidationError

from kanade_bot.utils.common import HTTPX_CLIENT, asia_shanghai_now

from .config import DeepSeekTargetType, deepseek_monitor_configs

require("nonebot_plugin_apscheduler")
from nonebot_plugin_apscheduler import scheduler

require("nonebot_plugin_htmlrender")
from nonebot_plugin_htmlrender import render_html

BASE_URL = "https://monitor.deepseek.bar"
"""DeepSeek Monitor Archive 站点地址"""

DATA_URL = f"{BASE_URL}/data/site.json"
"""站点导出数据的地址"""

SCHEMA_VERSION = 9
"""已适配的数据`schema_version`；不一致时跳过抓取，确认结构后再更新"""

POLL_INTERVAL_MINUTES = 10
"""轮询间隔（分钟）"""

POLL_JOB_ID = "deepseek_monitor_poll"
"""轮询任务在调度器里的 id"""

RESET_THRESHOLD = 10
"""单个分类一轮新增记录超过该数即判为数据源重置或长期未抓取，按当前数据重建基准、不补推"""

MAX_SEND_FAILURES = 6
"""同一群连续推送失败多少轮后放弃其间积压的更新"""

SEND_GAP_SECONDS = 1.0
"""同一群连续推送多条消息的间隔（秒）"""

type TargetType = DeepSeekTargetType
"""监听的数据类型，对应站点的六个分类"""

TARGET_TYPES: tuple[TargetType, ...] = (
    "chat",
    "official",
    "harness",
    "platform",
    "docs",
    "fingerprints",
)
"""全部监听类型，按站点侧栏顺序排列"""

TARGET_NAMES: dict[str, str] = {
    "chat": "Chat",
    "official": "官网",
    "harness": "Harness",
    "platform": "Platform",
    "docs": "API Docs",
    "fingerprints": "模型指纹",
}
"""各分类在站点上的名称"""

_TARGET_SUBTITLES: dict[str, str] = {
    "chat": "网页快照",
    "official": "首页快照",
    "harness": "产品页快照",
    "platform": "控制台快照",
    "docs": "文档变更批次",
}
"""各网页类分类在站点上的副标题"""

_ALIASES: dict[str, TargetType] = {
    "chat": "chat",
    "chats": "chat",
    "聊天": "chat",
    "对话": "chat",
    "网页": "chat",
    "网页快照": "chat",
    "chat网页快照": "chat",
    "official": "official",
    "官网": "official",
    "官方": "official",
    "官方网站": "official",
    "首页": "official",
    "首页快照": "official",
    "官网首页快照": "official",
    "harness": "harness",
    "产品页": "harness",
    "产品页快照": "harness",
    "harness产品页快照": "harness",
    "platform": "platform",
    "平台": "platform",
    "控制台": "platform",
    "控制台快照": "platform",
    "platform控制台快照": "platform",
    "docs": "docs",
    "apidocs": "docs",
    "api": "docs",
    "文档": "docs",
    "api文档": "docs",
    "文档变更": "docs",
    "文档变更批次": "docs",
    "fingerprints": "fingerprints",
    "fingerprint": "fingerprints",
    "fp": "fingerprints",
    "指纹": "fingerprints",
    "模型指纹": "fingerprints",
}
"""监听类型的别名（键为规范化后的词：小写、去掉空格与连字符）"""

_ALL_WORDS = frozenset({"all", "*", "on", "全部", "所有"})
"""表示监听全部类型的词"""

_OFF_WORDS = frozenset({"off", "关闭"})
"""表示关闭监听的词"""

_SHANGHAI = ZoneInfo("Asia/Shanghai")
"""展示时间使用的时区（与站点一致）"""

_FRACTION_RE = re.compile(r"(\.\d{6})\d+")
"""ISO 时间里超过微秒精度的小数秒，解析前截掉以兼容各 Python 版本"""

_BULLET_RE = re.compile(r"^(\s*)[-*+]\s+(.*)$")
"""Markdown 列表项"""

_INLINE_CODE_RE = re.compile(r"`([^`\n]*)`")
"""Markdown 行内代码"""

_BOLD_RE = re.compile(r"\*\*([^*\n]+)\*\*")
"""Markdown 粗体"""

_WORD_SEP_RE = re.compile(r"[\s_-]+")
"""别名里不参与匹配的分隔符"""

_ARG_SEP_RE = re.compile(r"[\s,，、;；/]+")
"""命令参数之间的分隔符：空白、逗号、顿号、分号、斜杠"""


# ---------- 数据模型 ----------


class _AnalysisImage(BaseModel):
    """记录配图中的一张"""

    theme: str
    """主题（`dark` / `light`）"""
    page: int = 1
    """页码，长页面会分成多张"""
    path: str
    """相对站点根目录的图片路径"""


class Analysis(BaseModel):
    """站点对一条记录的分析结果"""

    brief: str = ""
    """省流摘要（Markdown：`## 省流：`标题加要点列表）"""
    images: list[_AnalysisImage] = []
    """配图；站点只为每个分类最新的几条记录保留，旧记录的图片地址会失效"""


class _DocChange(BaseModel):
    """docs 分类一批变更里的一篇文档"""

    kind: str = ""
    """`added` / `updated` / `removed`"""
    title: str = ""


class TargetRecord(BaseModel):
    """`targets`里的一条记录：一次网页快照变更或一批文档变更"""

    id: str
    """记录 ID，在同一分类内唯一"""
    timestamp: str
    """记录时间（ISO 8601，东八区）"""
    headline: str = ""
    """一句话标题；页面内容未变时为「本次无用户可见变化」"""
    commit_id: str | None = None
    """网页类：部署的 commit"""
    build_id: str | None = None
    """网页类：部署的 build 标识"""
    changes: list[_DocChange] = []
    """docs 类：本批次变更的文档"""
    analysis: Analysis | None = None
    """分析结果，缺失时为 None"""


class FingerprintChange(BaseModel):
    """一次指纹变化：某个模型的指纹由`old`变为`new`"""

    model: str = ""
    """请求模型名；历史数据里可能是逗号拼接的多个模型名，或`GET /models`这类伪模型"""
    old: str | None = None
    """变化前的指纹；多节点不一致时是`A / B`组合"""
    new: str | None = None
    """变化后的指纹"""
    old_plaintext: str | None = None
    """变化前指纹对应的明文，站点未收录时为 None"""
    new_plaintext: str | None = None
    """变化后指纹对应的明文，站点未收录时为 None"""


class FingerprintModel(BaseModel):
    """事件发生时某个模型的指纹"""

    id: str
    """请求模型名"""
    model: str
    """实际（服务端返回的）模型名"""
    fingerprint: str
    """指纹"""
    plaintext: str | None = None
    """指纹对应的明文，站点未收录时为 None"""


class FingerprintEvent(BaseModel):
    """`fingerprints`里的一个事件：站点一次检测发现指纹与上次不同"""

    event: str
    """`change`或`baseline`（首次建立基线）"""
    checked_at: str
    """检测时间（ISO 8601，UTC）；在数据内唯一，用作事件标识"""
    changes: list[FingerprintChange] = []
    """本次检测到的变化"""
    models: list[FingerprintModel] = []
    """检测时全部模型的指纹快照"""


class SiteData(BaseModel):
    """一份`site.json`"""

    schema_version: int
    generated_at: str = ""
    targets: dict[str, list[TargetRecord]] = {}
    """各分类的记录，按时间倒序"""
    fingerprints: list[FingerprintEvent] = []
    """指纹事件，按时间倒序"""


def parse_site_data(payload: Mapping[str, Any]) -> SiteData:
    """校验并解析一份`site.json`，单条记录解析失败时忽略该条

    Raises:
        ValueError: `schema_version`与已适配的版本不一致
    """
    version = payload.get("schema_version")
    if version != SCHEMA_VERSION:
        raise ValueError(f"schema_version={version!r}，已适配的是 {SCHEMA_VERSION}")

    targets: dict[str, list[TargetRecord]] = {}
    for name, records in (payload.get("targets") or {}).items():
        parsed: list[TargetRecord] = []
        for raw in records or []:
            try:
                parsed.append(TargetRecord.model_validate(raw))
            except ValidationError:
                logger.warning(
                    f"DeepSeek 监控：{name} 下有一条记录无法解析，已忽略：{str(raw)[:200]}"
                )
        targets[str(name)] = parsed

    events: list[FingerprintEvent] = []
    for raw in payload.get("fingerprints") or []:
        try:
            events.append(FingerprintEvent.model_validate(raw))
        except ValidationError:
            logger.warning(f"DeepSeek 监控：有一条指纹事件无法解析，已忽略：{str(raw)[:200]}")

    return SiteData(
        schema_version=version,
        generated_at=payload.get("generated_at") or "",
        targets=targets,
        fingerprints=events,
    )


# ---------- 命令参数 ----------


def _normalize_word(word: str) -> str:
    """统一大小写并去掉空格、连字符、下划线，便于别名匹配"""
    return _WORD_SEP_RE.sub("", word).lower()


def parse_listen_args(raw: str) -> set[TargetType] | None:
    """解析`/监听DeepSeek`的参数

    Returns:
        监听的类型集合（留空为全部）；参数含关闭词时返回 None

    Raises:
        ValueError: 含无法识别的词
    """
    words = [word for word in _ARG_SEP_RE.split(raw) if word]
    if any(_normalize_word(word) in _OFF_WORDS for word in words):
        return None

    types: set[TargetType] = set()
    unknown: list[str] = []
    for word in words:
        key = _normalize_word(word)
        if key in _ALL_WORDS:
            types.update(TARGET_TYPES)
        elif key in _ALIASES:
            types.add(_ALIASES[key])
        else:
            unknown.append(word)

    if unknown:
        names = "、".join(f"{key}（{TARGET_NAMES[key]}）" for key in TARGET_TYPES)
        raise ValueError(
            f"无法识别的类型：{'、'.join(unknown)}\n可用类型：{names}\n留空为全部，off（关闭）停止监听"
        )
    return types or set(TARGET_TYPES)


def set_listener(group_id: int, types: Collection[TargetType]) -> bool:
    """让群监听指定的数据类型并落盘

    Returns:
        该群此前是否已在监听
    """
    groups = deepseek_monitor_configs.instance.groups
    existed = group_id in groups
    groups[group_id] = [target for target in TARGET_TYPES if target in types]
    deepseek_monitor_configs.save_to_file()
    logger.info(f"DeepSeek 监控：群 {group_id} 监听 {groups[group_id]}")
    ensure_poller()
    return existed


def remove_listener(group_id: int) -> bool:
    """关闭群的监听并落盘

    Returns:
        该群此前是否在监听
    """
    groups = deepseek_monitor_configs.instance.groups
    existed = groups.pop(group_id, None) is not None
    if existed:
        deepseek_monitor_configs.save_to_file()
        logger.info(f"DeepSeek 监控：群 {group_id} 关闭监听")
    _group_states.pop(group_id, None)
    stop_poller_if_idle()
    return existed


# ---------- 基准与比对 ----------


@dataclass
class _GroupState:
    """某个群的已见记录集合（即它的更新基准）与连续推送失败次数"""

    seeded: bool = False
    """是否已建立基准"""
    seen_targets: dict[str, set[str]] = field(default_factory=dict)
    seen_fingerprints: set[str] = field(default_factory=set)
    fails: int = 0

    def rebase(self, data: SiteData) -> None:
        """以给定数据整体重建基准（建立初始状态、放弃积压、数据源重置时调用）"""
        self.seen_targets = {
            name: {record.id for record in records} for name, records in data.targets.items()
        }
        self.seen_fingerprints = {event.checked_at for event in data.fingerprints}
        self.seeded = True


@dataclass
class _Plan:
    """一个群这一轮要推送的内容"""

    targets: dict[str, list[TargetRecord]] = field(default_factory=dict)
    """各网页类分类的新记录，按时间从旧到新"""
    fingerprints: list[FingerprintEvent] = field(default_factory=list)
    """新的指纹变化事件，按时间从旧到新"""
    reset: bool = False
    """新增过多，判为数据源重置或长期未抓取"""


def _plan_updates(state: _GroupState, data: SiteData, types: Collection[str]) -> _Plan:
    """挑出该群没见过的记录；`state`须已建立基准"""
    plan = _Plan()
    for name, records in data.targets.items():
        seen = state.seen_targets.get(name)
        if seen is None:
            continue  # 数据源新出现的分类：没有群监听它，基准前移时一并记为已见
        fresh = [record for record in reversed(records) if record.id not in seen]
        if len(fresh) > RESET_THRESHOLD:
            plan.reset = True
        elif fresh and name in types:
            plan.targets[name] = fresh

    fresh_events = [
        event
        for event in reversed(data.fingerprints)
        if event.checked_at not in state.seen_fingerprints
        and event.event == "change"
        and event.changes
    ]
    if len(fresh_events) > RESET_THRESHOLD:
        plan.reset = True
    elif "fingerprints" in types:
        plan.fingerprints = fresh_events
    return plan


# ---------- 抓取 ----------


_data: SiteData | None = None
"""最近一次成功解析的数据；推送失败的群下一轮靠它重试"""

_etag: str | None = None
"""最近一次成功抓取的 ETag，用于条件请求"""

_group_states: dict[int, _GroupState] = {}
"""各群的基准，键为群号"""

_image_cache: dict[str, list[bytes]] = {}
"""本轮已下载的配图，键为记录 ID；多个群监听同一条记录时只下载一次"""

_render_cache: dict[tuple[str, ...], bytes] = {}
"""本轮已渲染的指纹变化图，键为各事件的检测时间"""


async def _refresh_data() -> None:
    """抓取`site.json`；内容未变（304）或解析失败时保持现有数据"""
    global _data, _etag
    resp = await HTTPX_CLIENT.get(DATA_URL, headers={"If-None-Match": _etag} if _etag else None)
    if resp.status_code == httpx.codes.NOT_MODIFIED:
        return
    resp.raise_for_status()
    data = parse_site_data(resp.json())
    _data = data
    _etag = resp.headers.get("etag")


async def _fetch_light_images(record: TargetRecord) -> list[bytes]:
    """下载记录的浅色配图（按页码排序）；没有配图或某张下载失败时跳过该张

    结果在本轮轮询内缓存。
    """
    if record.id in _image_cache:
        return _image_cache[record.id]
    images: list[bytes] = []
    if record.analysis is not None:
        for image in sorted(
            (item for item in record.analysis.images if item.theme == "light"),
            key=attrgetter("page"),
        ):
            try:
                resp = await HTTPX_CLIENT.get(f"{BASE_URL}/{image.path}")
                resp.raise_for_status()
            except httpx.HTTPError as exc:
                logger.warning(f"DeepSeek 监控：下载配图失败 {image.path}：{exc!r}")
                continue
            images.append(resp.content)
    _image_cache[record.id] = images
    return images


async def _send_group_message(group_id: int, message: OneBotMessage) -> None:
    """通过在线的 OneBot 账号发送群消息

    多个账号在线时固定用账号 ID 最小的那个，避免同一消息重复推送。
    """
    bots = sorted(
        (bot for bot in get_bots().values() if isinstance(bot, OneBot)),
        key=attrgetter("self_id"),
    )
    if not bots:
        raise RuntimeError("没有在线的 OneBot 账号")
    await bots[0].send_group_msg(group_id=group_id, message=message)


async def _push(group_id: int, state: _GroupState, plan: _Plan, data: SiteData) -> None:
    """按「网页变更逐条、指纹变化合并一张图」的顺序推送

    每发成功一条就把对应记录记为已见，中途失败时下一轮只补发剩下的部分。
    """
    first = True
    for name in TARGET_TYPES:
        for record in plan.targets.get(name, []):
            if group_id not in deepseek_monitor_configs.instance.groups:
                return  # 推送途中本群关闭了监听
            if not first:
                await asyncio.sleep(SEND_GAP_SECONDS)
            first = False
            images = await _fetch_light_images(record)
            await _send_group_message(group_id, build_target_message(name, record, images))
            state.seen_targets.setdefault(name, set()).add(record.id)

    if plan.fingerprints:
        if group_id not in deepseek_monitor_configs.instance.groups:
            return  # 推送途中本群关闭了监听
        if not first:
            await asyncio.sleep(SEND_GAP_SECONDS)
        try:
            image = await _render_fingerprints_cached(plan.fingerprints, data)
        except Exception:
            logger.exception("DeepSeek 监控：渲染指纹变化图片失败，降级为文字")
            content: MessageSegment | str = format_fingerprints_text(plan.fingerprints)
        else:
            content = MessageSegment.image(image)
        await _send_group_message(group_id, OneBotMessage(content))
        state.seen_fingerprints.update(event.checked_at for event in plan.fingerprints)

    # 此刻该群已看完这份数据：整体对齐，同时丢掉数据源已清理的旧 ID
    state.rebase(data)


async def poll() -> None:
    """抓取一次数据并把新变更推送到各监听群；无人监听时不抓取"""
    groups = dict(deepseek_monitor_configs.instance.groups)
    if not groups:
        return
    _image_cache.clear()
    _render_cache.clear()

    try:
        await _refresh_data()
    except Exception as exc:
        # 抓取失败时保留已缓存的数据：推送失败的群仍可用它重试
        logger.warning(f"DeepSeek 监控：抓取 site.json 失败，本轮跳过抓取：{exc!r}")
    data = _data
    if data is None:
        return

    for group_id in list(_group_states):
        if group_id not in groups:
            del _group_states[group_id]

    reset_logged = False
    for group_id, types in groups.items():
        state = _group_states.setdefault(group_id, _GroupState())
        if not state.seeded:
            state.rebase(data)  # 初始状态：只记基准，不推送
            continue
        plan = _plan_updates(state, data, types)
        if plan.reset:
            state.rebase(data)
            if not reset_logged:
                logger.warning(
                    f"DeepSeek 监控：单轮新增记录超过 {RESET_THRESHOLD} 条"
                    "（数据源重置或长期未抓取），已按当前数据重建基准，不补推"
                )
                reset_logged = True
            continue
        if not plan.targets and not plan.fingerprints:
            continue
        try:
            await _push(group_id, state, plan, data)
        except Exception:
            state.fails += 1
            logger.exception(f"DeepSeek 监控：向群 {group_id} 推送失败（连续第 {state.fails} 轮）")
            if state.fails >= MAX_SEND_FAILURES:
                logger.warning(f"DeepSeek 监控：群 {group_id} 连续推送失败，跳过其间积压的更新")
                state.rebase(data)
        else:
            state.fails = 0


def _poll_job() -> Job | None:
    """调度器里的轮询任务；调度器尚未启动时也能查到待执行的任务"""
    return scheduler.get_job(POLL_JOB_ID)


def ensure_poller() -> None:
    """确保轮询任务已登记；登记时立刻执行一次，用来建立基准"""
    if _poll_job() is not None:
        return
    scheduler.add_job(
        poll,
        trigger=IntervalTrigger(minutes=POLL_INTERVAL_MINUTES),
        id=POLL_JOB_ID,
        next_run_time=asia_shanghai_now(),
        # 启动钩子可能让事件循环晚几秒才空出来，默认 1 秒的宽限会把建立基准的首次执行判为错过
        misfire_grace_time=POLL_INTERVAL_MINUTES * 60 // 2,
        coalesce=True,
        max_instances=1,
    )


def stop_poller_if_idle() -> None:
    """已没有群监听时撤下轮询任务"""
    if not deepseek_monitor_configs.instance.groups and _poll_job() is not None:
        scheduler.remove_job(POLL_JOB_ID)
        logger.info("DeepSeek 监控：已无群监听，停止轮询")


# ---------- 排版 ----------


def _local_time(iso: str) -> datetime:
    """把数据源的时间字符串转成东八区时间；无法解析时退回当前时间"""
    try:
        parsed = datetime.fromisoformat(_FRACTION_RE.sub(r"\1", iso))
    except ValueError:
        return asia_shanghai_now()
    return (
        parsed.replace(tzinfo=_SHANGHAI) if parsed.tzinfo is None else parsed.astimezone(_SHANGHAI)
    )


def target_label(name: str) -> str:
    """分类在消息里的称呼，如「Chat 网页快照」「官网首页快照」"""
    title = TARGET_NAMES.get(name, name)
    if subtitle := _TARGET_SUBTITLES.get(name):
        title += (" " if title.isascii() else "") + subtitle
    return title


def record_url(name: str, record: TargetRecord) -> str:
    """记录在站点上的详情页地址"""
    return f"{BASE_URL}/{name}/#/{name}/{record.id}"


def format_brief(brief: str, headline: str) -> str:
    """把省流摘要整理成可直接发送的纯文本：去掉标题行与 Markdown 标记，列表项转成圆点

    摘要为空时退回标题。
    """
    lines: list[str] = []
    for line in brief.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if bullet := _BULLET_RE.match(line):
            depth = len(bullet.group(1)) // 2
            lines.append(f"{'  ' * depth}{'•' if depth == 0 else '◦'} {bullet.group(2).strip()}")
        else:
            lines.append(stripped)
    text = _BOLD_RE.sub(r"\1", _INLINE_CODE_RE.sub(r"\1", "\n".join(lines)))
    return text.strip() or headline.strip()


def build_target_message(
    name: str, record: TargetRecord, images: Collection[bytes]
) -> OneBotMessage:
    """一条网页变更记录的推送消息：分类与时间、省流摘要、详情链接，后附浅色配图"""
    meta = [f"{_local_time(record.timestamp):%Y-%m-%d %H:%M}"]
    if record.commit_id:
        meta.append(f"commit {record.commit_id}")
    elif record.build_id:
        meta.append(f"build {record.build_id}")
    if record.changes:
        meta.append(f"{len(record.changes)} 项文档")
    lines = [f"DeepSeek 更新 · {target_label(name)}", " · ".join(meta)]
    if body := format_brief(record.analysis.brief if record.analysis else "", record.headline):
        lines.append(body)
    lines.append(f"详情: {record_url(name, record)}")

    message = OneBotMessage("\n".join(lines))
    for image in images:
        message += MessageSegment.image(image)
    return message


def _plaintext_map(events: Sequence[FingerprintEvent]) -> dict[str, str]:
    """汇总「指纹 → 明文」对照

    2026-08-13 起指纹是明文的 MD5，站点只在部分事件里附上明文，这里跨事件合并后共用。
    """
    mapping: dict[str, str] = {}
    for event in events:
        for model in event.models:
            if model.plaintext:
                mapping[model.fingerprint] = model.plaintext
        for change in event.changes:
            if change.old and change.old_plaintext:
                mapping[change.old] = change.old_plaintext
            if change.new and change.new_plaintext:
                mapping[change.new] = change.new_plaintext
    return mapping


def _short_fingerprint(value: str | None) -> str:
    """文字消息里的指纹写法：保留首尾，中间省略"""
    if not value:
        return "无"
    parts = [part if len(part) <= 16 else f"{part[:8]}…{part[-4:]}" for part in value.split(" / ")]
    return " / ".join(parts)


def format_fingerprints_text(events: Sequence[FingerprintEvent]) -> str:
    """指纹变化的文字形式（图片渲染失败时的降级内容）"""
    change_count = sum(len(event.changes) for event in events)
    lines = [
        f"DeepSeek 模型指纹变化 · {change_count} 处"
        if len(events) == 1
        else f"DeepSeek 模型指纹变化 · {change_count} 处（{len(events)} 次检测）"
    ]
    for event in events:
        if len(events) > 1:
            lines.append(f"{_local_time(event.checked_at):%m-%d %H:%M:%S}")
        lines.extend(
            f"{change.model or '（未知模型）'}: {_short_fingerprint(change.old)} → {_short_fingerprint(change.new)}"
            for change in event.changes
        )
    lines.append(f"详情: {BASE_URL}/fingerprints/")
    return "\n".join(lines)


_FONT_STACK = (
    '"PingFang SC", "HarmonyOS Sans SC", "Noto Sans CJK SC", "Source Han Sans SC", '
    '"Microsoft YaHei", sans-serif'
)
_MONO_STACK = 'ui-monospace, SFMono-Regular, Menlo, Consolas, "DejaVu Sans Mono", monospace'

RENDER_WIDTH = 900
"""指纹变化图片的渲染宽度（CSS 像素）"""

RENDER_DEVICE_SCALE_FACTOR = 2.0
"""指纹变化图片的设备像素比"""

_FP_CSS = f"""
  * {{ margin: 0; padding: 0; box-sizing: border-box; }}
  body {{ background: #e9ecf1; font-family: {_FONT_STACK}; color: #1f2937; }}
  .card {{
    width: 820px; margin: 20px auto; padding: 28px 30px 22px;
    background: #ffffff; border: 1px solid #e5e7eb; border-radius: 12px;
  }}
  .top {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 10px; }}
  .eyebrow {{
    font-size: 13px; font-weight: 700; letter-spacing: 0.06em; color: #6b7280;
  }}
  .badge {{
    font-size: 13px; font-weight: 600; color: #92400e;
    background: #fef3c7; border-radius: 999px; padding: 3px 12px;
  }}
  h1 {{ font-size: 26px; line-height: 1.35; font-weight: 700; margin-bottom: 10px; }}
  .facts {{
    display: flex; flex-wrap: wrap; gap: 6px 18px;
    font-size: 13.5px; color: #6b7280;
    padding-bottom: 16px; border-bottom: 1px solid #ebeef5;
  }}
  .facts strong {{ color: #374151; font-weight: 600; }}
  h2 {{ font-size: 16px; font-weight: 700; margin: 20px 0 8px; }}
  .event + .event {{ margin-top: 8px; padding-top: 12px; border-top: 1px dashed #e5e7eb; }}
  .event-time {{ font-family: {_MONO_STACK}; font-size: 13px; color: #92400e; margin: 4px 0 2px 15px; }}
  .change {{ border-left: 3px solid #f59e0b; padding: 4px 0 4px 12px; margin: 10px 0; }}
  .model {{ font-size: 15px; font-weight: 700; color: #111827; overflow-wrap: anywhere; }}
  .values {{ display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 8px; margin-top: 3px; }}
  .to {{ display: inline-flex; flex-wrap: wrap; align-items: baseline; gap: 4px 8px; min-width: 0; max-width: 100%; }}
  .val {{ display: inline-flex; flex-direction: column; min-width: 0; max-width: 100%; }}
  .digest {{ font-family: {_MONO_STACK}; font-size: 14px; color: #4b5563; overflow-wrap: anywhere; }}
  .val small {{
    font-family: {_MONO_STACK}; font-size: 11.5px; line-height: 1.5; color: #9ca3af;
    overflow-wrap: anywhere;
  }}
  .arrow {{ color: #d97706; font-weight: 700; }}
  .sep {{ color: #9ca3af; }}
  .none {{ color: #9ca3af; }}
  /* 固定列宽：放不下时只让指纹列折行，模型名不被挤成两行 */
  table {{ width: 100%; border-collapse: collapse; table-layout: fixed; }}
  th, td {{
    text-align: left; vertical-align: top; padding: 8px 10px;
    border-bottom: 1px solid #ebeef5; font-size: 14px; overflow-wrap: anywhere;
  }}
  th {{
    background: #f7f8fa; color: #6b7280; font-size: 12px; font-weight: 700;
    letter-spacing: 0.04em; white-space: nowrap;
  }}
  tbody tr:last-child td {{ border-bottom: 0; }}
  td.hash .digest {{ font-size: 13.5px; }}
  .note {{ margin-top: 16px; font-size: 12.5px; line-height: 1.6; color: #9ca3af; }}
  .foot {{
    margin-top: 16px; padding-top: 12px; border-top: 1px solid #ebeef5;
    font-size: 12.5px; color: #a8abb2;
  }}
"""


def _value_html(value: str | None, plaintexts: Mapping[str, str]) -> str:
    """一个指纹值的 HTML；`A / B`组合逐段显示，已知明文时在摘要下方标注"""
    if not value:
        return '<span class="val none">（无）</span>'
    parts: list[str] = []
    for digest in value.split(" / "):
        part = f'<code class="digest">{html.escape(digest)}</code>'
        if plaintext := plaintexts.get(digest):
            part += f'<small>md5("{html.escape(plaintext)}")</small>'
        parts.append(f'<span class="val">{part}</span>')
    return '<span class="sep"> / </span>'.join(parts)


def _shown_digests(events: Sequence[FingerprintEvent]) -> list[str]:
    """这次推送里会显示的全部指纹值（组合值拆成单段），用来判断是否需要附明文说明"""
    values = [
        digest
        for event in events
        for change in event.changes
        for digest in (change.old, change.new)
    ]
    values += [model.fingerprint for event in events for model in event.models]
    return [part for value in values if value for part in value.split(" / ")]


def _fingerprint_html(events: Sequence[FingerprintEvent], plaintexts: Mapping[str, str]) -> str:
    """把一次推送里的指纹变化事件排成网页，版式参照站点详情页"""
    change_count = sum(len(event.changes) for event in events)
    first, last = events[0], events[-1]
    first_time = f"{_local_time(first.checked_at):%Y年%m月%d日 %H:%M}"
    last_time = f"{_local_time(last.checked_at):%Y年%m月%d日 %H:%M}"
    if len(events) == 1:
        title = f"{change_count} 个指纹变化"
        when = first_time
    else:
        title = f"{change_count} 个指纹变化（{len(events)} 次检测）"
        when = f"{first_time} – {last_time}"
    facts = "".join(
        f"<span>{label}<strong>{value}</strong></span>"
        for label, value in (
            ("检测时间 ", when),
            ("事件类型 ", html.escape(last.event)),
            ("变化数 ", str(change_count)),
            ("模型数 ", str(len(last.models))),
        )
    )

    blocks: list[str] = []
    for event in events:
        time_html = (
            f'<div class="event-time">{_local_time(event.checked_at):%m-%d %H:%M:%S}</div>'
            if len(events) > 1
            else ""
        )
        changes_html = "".join(
            f'<div class="change"><div class="model">{html.escape(change.model or "（未知模型）")}</div>'
            f'<div class="values">{_value_html(change.old, plaintexts)}'
            f'<span class="to"><span class="arrow">→</span>'
            f"{_value_html(change.new, plaintexts)}</span></div></div>"
            for change in event.changes
        )
        blocks.append(f'<section class="event">{time_html}{changes_html}</section>')

    rows = "".join(
        f"<tr><td>{html.escape(model.id)}</td><td>{html.escape(model.model)}</td>"
        f'<td class="hash">{_value_html(model.fingerprint, plaintexts)}</td></tr>'
        for model in last.models
    )
    note = (
        '<p class="note">小字为已收录的明文对照：md5("原文") = 摘要。2026-08-13 起服务端只返回'
        "明文的 MD5 摘要，未收录的摘要只显示自身。</p>"
        if any(digest in plaintexts for digest in _shown_digests(events))
        else ""
    )
    snapshot_title = "当时指纹" if len(events) == 1 else "当时指纹（最后一次检测）"

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<style>{_FP_CSS}</style>
</head>
<body>
  <div class="card">
    <div class="top">
      <span class="eyebrow">模型指纹 · 行为事件</span>
      <span class="badge">{change_count} 个变化</span>
    </div>
    <h1>{title}</h1>
    <div class="facts">{facts}</div>
    <h2>变化</h2>
    {"".join(blocks)}
    <h2>{snapshot_title}</h2>
    <table>
      <colgroup><col style="width: 31%"><col style="width: 28%"><col style="width: 41%"></colgroup>
      <thead><tr><th>请求模型</th><th>实际模型</th><th>指纹</th></tr></thead>
      <tbody>{rows}</tbody>
    </table>
    {note}
    <div class="foot">数据来源：DeepSeek Monitor Archive · monitor.deepseek.bar</div>
  </div>
</body>
</html>
"""


async def render_fingerprints(events: Sequence[FingerprintEvent], data: SiteData) -> bytes:
    """把一次推送里的指纹变化事件渲染成一张 PNG"""
    artifact = await render_html(
        _fingerprint_html(events, _plaintext_map(data.fingerprints)),
        width=RENDER_WIDTH,
        device_pixel_ratio=RENDER_DEVICE_SCALE_FACTOR,
    )
    return artifact.data


async def _render_fingerprints_cached(events: Sequence[FingerprintEvent], data: SiteData) -> bytes:
    """`render_fingerprints`的本轮轮询内缓存；渲染失败不缓存，下一个群会再试"""
    key = tuple(event.checked_at for event in events)
    if key not in _render_cache:
        _render_cache[key] = await render_fingerprints(events, data)
    return _render_cache[key]


# 重启后沿用落盘的监听列表；轮询任务的首次执行只建立基准
if deepseek_monitor_configs.instance.groups:
    ensure_poller()
