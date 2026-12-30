from datetime import datetime
from typing import Literal

from nonebot import require
from nonebot.adapters import Event
from pydantic_ai.usage import RunUsage

from kanade_bot.utils.billing import (
    UsageCallback,
    compute_token_cost,
    has_billable_usage,
    is_peak_hours,
)
from kanade_bot.utils.common import PlatformType
from kanade_bot.utils.session import extract_session_info_sync

from .config import cfg, chat_configs

require("crystal")
from kanade_bot.plugins.crystal import consume_crystal

type BanType = Literal["user", "group"]


def group_id_of(event: Event) -> str | None:
    """从群消息事件提取群 ID；非群消息返回 None"""
    return extract_session_info_sync(event).group_id


def get_ban_list(ban_type: BanType, platform: PlatformType):
    """取指定平台对应类型的黑名单集合"""
    config = chat_configs.instance.get_by_platform(platform)

    if ban_type == "user":
        return config.banned_users
    if ban_type == "group":
        return config.banned_groups
    return set()


QQ_OFFICIAL_BOT_UIN_RANGES = [
    (3328144510, 3328144510),
    (2854196301, 2854216399),
    (66600000, 66600000),
    (3889000000, 3889999999),
    (4010000000, 4019999999),
]


def is_banned(id: str, ban_type: BanType, platform: PlatformType) -> bool:
    """检查指定 ID 是否在指定平台的黑名单中"""
    # 禁止官方 QQ 机器人账号触发本Bot
    if platform == "onebot" and ban_type == "user":
        try:
            uin = int(id)
            for start, end in QQ_OFFICIAL_BOT_UIN_RANGES:
                if start <= uin <= end:
                    return True
        except ValueError:
            pass

    return id in get_ban_list(ban_type, platform)


def make_request_biller(
    platform: PlatformType | None, user_id: str | None, turn_start: datetime
) -> UsageCallback:
    """构造按请求计费回调：每收到一份可计费用量就结算一次（扣费允许至负数）

    被动回复与定时任务主动唤醒共用；峰谷按轮次开始时刻判定。usage由
    `RequestBillingCapability` 在每个模型请求完成时传来，`input_tokens` 是该请求的
    本轮新增输入（用户消息 + run 内工具返回；历史、系统提示词、工具 schema 无论
    缓存是否命中都不计），空响应不传，run内应急压缩的摘要请求不计费。
    """

    def bill(usage: RunUsage) -> None:
        if not platform or not user_id:
            return
        if not has_billable_usage(usage):
            return
        cost = compute_token_cost(usage, cfg.billing, peak=is_peak_hours(turn_start))
        consume_crystal(platform, user_id, cost)

    return bill
