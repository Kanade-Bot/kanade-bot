"""塔罗牌：随机选牌阵抽牌，牌面数据与图片均读本地文件（不联网）

数据文件与图片目录由 fun 配置的 `tarot_data_file` / `tarot_image_dir` 指定，
只收录图片文件存在的牌；QQ群聊中整组牌以合并转发发送。
发送用的牌面经 compress_image 压缩（逆位旋转 180°），按正/逆位缓存在
`tarot_render_cache_dir` 下，首次用到时渲染。
"""

import asyncio
import json
import mimetypes
import random
from dataclasses import dataclass
from functools import cache
from io import BytesIO
from pathlib import Path
from typing import Any

from nonebot import logger
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, MessageEvent, MessageSegment
from nonebot.adapters.onebot.v11 import Message as OneBotMessage
from nonebot.matcher import Matcher
from PIL import Image as PILImage
from PIL import ImageOps

from kanade_bot.utils.image import compress_image
from kanade_bot.utils.onebot11 import get_bot_info
from kanade_bot.utils.persistence import atomic_write_bytes

from .config import cfg

TAROT_RESOURCE_MISSING = "塔罗牌资源未就绪，请联系管理员检查日志"
"""本地牌库不可用时发给用户的提示；具体原因（含服务器路径）只写日志"""


class TarotResourceError(Exception):
    """本地牌库缺失或损坏，`str()` 即用户提示"""


@dataclass(frozen=True)
class TarotCard:
    """牌库中的一张牌，`image` 为本地牌面原图"""

    name: str
    meaning_up: str
    meaning_down: str
    image: Path


@dataclass(frozen=True)
class Formation:
    """牌阵：抽牌数量、末张是否为切牌，以及各位置含义的若干组候选"""

    name: str
    cards_num: int
    is_cut: bool
    representations: list[list[str]]


@dataclass(frozen=True)
class DrawnCard:
    """一张抽出的牌：`title` 是它在牌阵中的位置标题（如「第1张牌「过去»」），单抽时为空串"""

    title: str
    card: TarotCard
    upright: bool

    @property
    def text(self) -> str:
        """牌名、正逆位与含义，如「愚者正位」「新的开始、冒险、自信、乐观、好的时机」"""
        meaning = self.card.meaning_up if self.upright else self.card.meaning_down
        return f"「{self.card.name}{'正位' if self.upright else '逆位'}」「{meaning}」"


@cache
def _load_tarot() -> tuple[list[TarotCard], dict[str, Formation]]:
    """读取本地牌库与牌阵，结果缓存在进程内

    资源缺失或损坏时抛 TarotResourceError；失败不缓存，补齐资源后无需重启。
    """
    data_path = cfg.tarot_data_file_path
    image_dir = cfg.tarot_image_dir_path
    try:
        with open(data_path, encoding="utf-8") as f:
            data: dict[str, Any] = json.load(f)
        # 按类型目录索引图片：{类型: {文件名(不含扩展名): 路径}}
        images: dict[str, dict[str, Path]] = {
            type_dir.name: {p.stem: p for p in type_dir.iterdir() if p.is_file()}
            for type_dir in image_dir.iterdir()
            if type_dir.is_dir()
        }
        deck = [
            TarotCard(
                c["name_cn"], c["meaning"]["up"], c["meaning"]["down"], images[c["type"]][c["pic"]]
            )
            for c in data["cards"].values()
            if c["pic"] in images.get(c["type"], {})
        ]
        formations = {
            name: Formation(name, f["cards_num"], f["is_cut"], f["representations"])
            for name, f in data["formations"].items()
        }
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        logger.error("加载塔罗牌资源失败：{} / {}（{}）", data_path, image_dir, repr(e))
        raise TarotResourceError(TAROT_RESOURCE_MISSING) from e

    if not (deck and formations):
        logger.error(
            "塔罗牌资源不完整：{} / {}（牌 {} 张，牌阵 {} 个）",
            data_path,
            image_dir,
            len(deck),
            len(formations),
        )
        raise TarotResourceError(TAROT_RESOURCE_MISSING)
    logger.info("塔罗牌库已加载：牌 {} 张，牌阵 {} 个", len(deck), len(formations))
    return deck, formations


def _draw(title: str, card: TarotCard) -> DrawnCard:
    """正位、逆位各半概率"""
    return DrawnCard(title, card, random.random() < 0.5)


def draw_one() -> DrawnCard:
    """单抽一张牌"""
    deck, _ = _load_tarot()
    return _draw("", random.choice(deck))


def divine() -> tuple[Formation, list[DrawnCard]]:
    """随机选一个牌阵，并为每个位置抽一张牌"""
    deck, formations = _load_tarot()
    formation = random.choice(list(formations.values()))
    cards = random.sample(deck, min(formation.cards_num, len(deck)))
    representations = random.choice(formation.representations)
    drawn = []
    for i, (card, representation) in enumerate(zip(cards, representations)):
        is_cut = formation.is_cut and i == len(cards) - 1
        title = f"切牌「{representation}」" if is_cut else f"第{i + 1}张牌「{representation}」"
        drawn.append(_draw(title, card))
    return formation, drawn


_MEDIA_TYPE_SUFFIX = {"image/webp": ".webp", "image/jpeg": ".jpg", "image/png": ".png"}
"""compress_image 产物类型对应的缓存文件扩展名；其余类型沿用原图扩展名"""


def _render(card: TarotCard, upright: bool) -> tuple[bytes, str]:
    """渲染一张牌面（逆位旋转 180°）并经 compress_image 压缩，返回 `(字节, media_type)`

    逆位先以 PNG 无损中间格式旋转再压缩，避免 JPEG 原图二次有损编码。
    """
    if upright:
        data, media_type = compress_image(
            card.image.read_bytes(), mimetypes.guess_type(card.image)[0]
        )
    else:
        with PILImage.open(card.image) as img:
            buf = BytesIO()
            ImageOps.exif_transpose(img).transpose(PILImage.Transpose.ROTATE_180).save(
                buf, format="PNG"
            )
        data, media_type = compress_image(buf.getvalue(), "image/png")
    # compress_image 失败时会原样返回输入：确保产物可完整解码，损坏的原图在此抛出（调用方降级为只发文字）
    with PILImage.open(BytesIO(data)) as image:
        image.load()
    return data, media_type


def _rendered_image(card: TarotCard, upright: bool) -> Path | bytes:
    """牌面发送用图片：命中渲染缓存时返回缓存文件路径，否则渲染后写入并返回

    缓存按「渲染缓存目录 / 图片目录名 / 类型 / 文件名_up|down.扩展名」存放；原图更新后
    （缓存比原图旧）自动重渲染；写入失败时直接返回渲染结果字节。
    """
    base = f"{card.image.stem}_{'up' if upright else 'down'}"
    cache_dir = (
        cfg.tarot_render_cache_dir_path / cfg.tarot_image_dir_path.name / card.image.parent.name
    )
    cached = (
        next((p for p in cache_dir.iterdir() if p.name.startswith(f"{base}.")), None)
        if cache_dir.is_dir()
        else None
    )
    if cached is not None and cached.stat().st_mtime_ns >= card.image.stat().st_mtime_ns:
        return cached

    data, media_type = _render(card, upright)
    target = cache_dir / f"{base}{_MEDIA_TYPE_SUFFIX.get(media_type, card.image.suffix)}"
    try:
        atomic_write_bytes(target, data)
    except OSError:
        logger.warning("塔罗牌面渲染缓存写入失败，直接发送渲染结果：{}", target)
        return data
    logger.debug("塔罗牌面已渲染并缓存：{}（{}，{:.0f}KB）", target, media_type, len(data) / 1024)
    return target


def _card_message(header: str, card: DrawnCard) -> OneBotMessage:
    """一条牌面消息：标题（牌阵位置或「回应是」）、牌面文字与压缩后的牌面图片；牌面渲染失败时只发文字"""
    message = OneBotMessage(f"{header}\n{card.text}\n")
    try:
        image = _rendered_image(card.card, card.upright)
    except Exception:
        logger.exception("塔罗牌面渲染失败，只发送文字：{}", card.card.image)
    else:
        message += MessageSegment.image(image)
    return message


async def card_message(header: str, card: DrawnCard) -> OneBotMessage:
    """`_card_message` 的异步入口：未命中缓存的牌需压缩（约一秒），放到线程池避免阻塞事件循环"""
    return await asyncio.to_thread(_card_message, header, card)


async def forward_message(bot: Bot, messages: list[OneBotMessage]) -> OneBotMessage:
    """多条消息合并为一条转发消息，节点身份取机器人自身（做法同 chat 插件 deliver.send_messages）"""
    info = await get_bot_info(bot)
    forward = OneBotMessage()
    for message in messages:
        forward += MessageSegment.node_custom(*info, message)
    return forward


async def send_divine_onebot(
    matcher: type[Matcher], bot: Bot, event: MessageEvent, cards: list[DrawnCard]
) -> None:
    """发送整组牌：群聊合并转发为一条，私聊逐张发送；各张牌并行渲染，不阻塞事件循环"""
    messages = await asyncio.gather(*(card_message(card.title, card) for card in cards))
    if isinstance(event, GroupMessageEvent):
        await matcher.finish(await forward_message(bot, messages))
    else:
        for message in messages[:-1]:
            await matcher.send(message)
        await matcher.finish(messages[-1])
