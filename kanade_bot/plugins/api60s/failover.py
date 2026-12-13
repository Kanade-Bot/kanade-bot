"""60s API 多站点故障转移客户端

同一个请求按配置顺序（优先级从高到低）逐个站点尝试：站点一旦给出「不可用」信号，本次
请求立即改用下一个站点，并按信号的确定程度给该站点设置冷却期。冷却期内的后续请求
直接跳过它；冷却到期后它自动回到原优先级，之后第一个打到它的请求就是探测。

判定依据按可靠程度排列：

- Cloudflare Workers 免费层日额度耗尽（Error 1027，HTTP 429）：边缘节点直接返回的
  确定性错误，重试必然失败；额度在 UTC 0 点重置（Cloudflare 文档 Workers Limits →
  Daily requests），所以一次即判定，停用到下一个 UTC 0 点。同一站点的错误页有纯文本
  与 HTML 两种形态，都要认（见 ``CF_DAILY_LIMIT_PATTERN``）
- 429 且带 ``Retry-After``：服务端已明示恢复时间，停用到该时刻
- 其余 429：单次 429 也可能只是瞬时限流，需要「连续 ``RATE_LIMIT_THRESHOLD`` 次、
  且相邻两次间隔不短于 ``RATE_LIMIT_MIN_INTERVAL``」才判定为当日不可用，停用到
  ``LOCAL_DAY_TZ`` 的次日零点。冷却到期后若仍是 429 会立刻再次停用，所以额度
  重置时刻不在本地零点的服务也能自愈
- 连接失败、超时等请求异常与 5xx：多为临时故障，短暂冷却并指数退避
  （``OUTAGE_COOLDOWN_BASE`` 起、``OUTAGE_COOLDOWN_MAX`` 封顶）

不在同一次请求里对同一站点重试——重试只会推迟切换、拖慢响应。证据改由后续真实请求
累积，证据不足期间每次请求至多额外付出一次很快失败的请求。

其余 4xx（400、404 等）说明请求本身有问题：原样返回给调用方，不切换也不冷却。所有
站点都不可用时抛出 ``AllSitesUnavailableError``（``httpx.HTTPError`` 子类），交给插件
公共后处理器统一提示。状态只存在内存里，进程重启后重新判定，代价只是几次探测请求。
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from email.utils import parsedate_to_datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from nonebot.log import logger

CF_DAILY_LIMIT_PATTERN = re.compile(rb"error(?:\s+code)?\s*:?\s*1027\b", re.IGNORECASE)
"""Cloudflare Workers 免费层日额度耗尽（Error 1027）的错误页正文特征（HTTP 429）

同一错误有两种形态，都要认：纯文本 ``error code: 1027``，以及 HTML 页里的
``<h2 class="cf-subheadline">Error 1027</h2>``（httpx 实测拿到的是后者）。
Cloudflare 短时限流页（1015）的「Error」与错误码分在不同标签里，不会误中。
"""

LOCAL_DAY_TZ = ZoneInfo("Asia/Shanghai")
"""「当天」所在时区：通用 429 被判定为不可用后，停用到该时区的次日零点"""

RATE_LIMIT_THRESHOLD = 3
"""通用 429 连续多少次后判定为不可用"""

RATE_LIMIT_MIN_INTERVAL = timedelta(seconds=30)
"""相邻两次被计入的 429 的最小间隔；间隔内的 429 不计数，避免把瞬时限流误判为额度耗尽"""

OUTAGE_COOLDOWN_BASE = timedelta(minutes=1)
"""请求异常 / 5xx 的首次冷却时长，连续失败则逐次翻倍"""
OUTAGE_COOLDOWN_MAX = timedelta(minutes=30)
"""请求异常 / 5xx 的冷却时长上限"""


def utc_now() -> datetime:
    """当前 UTC 时间；单独成函数便于测试替换"""
    return datetime.now(UTC)


class AllSitesUnavailableError(httpx.HTTPError):
    """所有站点都不可用：都在冷却中，或本次请求逐个尝试后全部失败"""


@dataclass
class _Site:
    """单个站点及其故障状态。状态只在事件循环内、于 await 之间同步修改，无需加锁"""

    base_url: str
    client: httpx.AsyncClient
    cooldown_until: datetime | None = None
    """停用截止时刻；None 表示当前没有被停用过"""
    cooldown_reason: str = ""
    rate_limit_streak: int = 0
    """连续被计入的通用 429 次数，站点正常响应后清零"""
    last_rate_limited_at: datetime | None = None
    outage_streak: int = 0
    """连续的请求异常 / 5xx 次数，站点正常响应后清零"""


def _cooling_down(site: _Site, now: datetime) -> bool:
    return site.cooldown_until is not None and now < site.cooldown_until


def _fmt(at: datetime) -> str:
    """给日志和提示看的北京时间"""
    return at.astimezone(LOCAL_DAY_TZ).strftime("%m-%d %H:%M")


def _next_midnight(now: datetime, tz: ZoneInfo) -> datetime:
    """``now`` 之后 ``tz`` 时区的第一个零点"""
    day = now.astimezone(tz).date() + timedelta(days=1)
    return datetime.combine(day, time.min, tzinfo=tz)


def _outage_cooldown(streak: int) -> timedelta:
    """连续第 ``streak`` 次请求异常 / 5xx 后的冷却时长：1 分钟起逐次翻倍，30 分钟封顶

    指数封顶在 5：再大只会让 timedelta 溢出，结果也仍是上限。
    """
    return min(OUTAGE_COOLDOWN_BASE * 2 ** min(streak - 1, 5), OUTAGE_COOLDOWN_MAX)


def _parse_retry_after(value: str | None, now: datetime) -> timedelta | None:
    """把 ``Retry-After``（秒数或 HTTP 日期）换算成距 ``now`` 的时长

    缺失、格式无法解析或指向过去时返回 None。
    """
    if not value:
        return None
    try:
        seconds = int(value)
    except ValueError:
        try:
            at = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if at.tzinfo is None:
            at = at.replace(tzinfo=UTC)
        seconds = (at - now).total_seconds()
    return timedelta(seconds=seconds) if seconds > 0 else None


class FailoverClient:
    """按优先级在多个 base_url 之间故障转移的 GET 客户端，判定规则见模块文档"""

    def __init__(
        self,
        base_urls: Sequence[str],
        timeout: float = 20,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """创建客户端

        Args:
            base_urls: 按优先级从高到低排列，重复项会被去重
            timeout: 单个站点的请求超时秒数
            transport: 替换各站点的底层传输，仅测试用
        """
        if not base_urls:
            raise ValueError("至少需要配置一个 base_url")
        self._sites = [
            _Site(
                base_url=url,
                client=httpx.AsyncClient(base_url=url, timeout=timeout, transport=transport),
            )
            for url in dict.fromkeys(base_urls)
        ]

    async def get(self, path: str, *, params: Mapping[str, Any] | None = None) -> httpx.Response:
        """GET ``path``，站点不可用时按优先级切换到下一个站点

        Args:
            path: 相对 ``base_url`` 的路径（如 ``/v2/60s``），拼接规则同 ``httpx.AsyncClient``
            params: 查询参数

        Returns:
            第一个可用站点的响应。4xx（429 除外）视为站点可用，原样返回。

        Raises:
            AllSitesUnavailableError: 所有站点都在冷却中，或逐个尝试后全部不可用
        """
        available = [site for site in self._sites if not _cooling_down(site, utc_now())]
        if not available:
            waiting = "、".join(
                f"{site.base_url}（{site.cooldown_reason}，{_fmt(site.cooldown_until)} 重试）"
                for site in self._sites
                if site.cooldown_until is not None
            )
            raise AllSitesUnavailableError(f"60s API 所有站点都在冷却中：{waiting}")

        causes: list[str] = []
        last_error: Exception | None = None
        for site in available:
            now = utc_now()
            try:
                response = await site.client.get(path, params=params)
            except httpx.HTTPError as e:
                last_error = e
                cause = self._on_outage(site, f"{type(e).__name__}: {e}", now)
            else:
                cause = self._classify(site, response, now)
                if cause is None:
                    return response

            causes.append(f"{site.base_url}（{cause}）")
            if not _cooling_down(site, now):
                logger.info(f"60s API 站点 {site.base_url} {cause}，本次改用其他站点")

        raise AllSitesUnavailableError(
            f"60s API 所有站点均不可用：{'、'.join(causes)}"
        ) from last_error

    def _classify(self, site: _Site, response: httpx.Response, now: datetime) -> str | None:
        """按站点响应更新状态：不可用时返回原因描述，可用（含 4xx）时返回 None"""
        if response.status_code == 429:
            return self._on_rate_limited(site, response, now)
        if response.status_code >= 500:
            return self._on_outage(site, f"HTTP {response.status_code}", now)
        self._reset(site)
        return None

    def _on_rate_limited(self, site: _Site, response: httpx.Response, now: datetime) -> str:
        """记录一次 429 并更新站点状态，返回原因描述"""
        if CF_DAILY_LIMIT_PATTERN.search(response.content):
            cause = "Cloudflare Workers 日额度耗尽"
            self._trip(site, _next_midnight(now, UTC), cause, warn=True)
            return cause

        retry_after = _parse_retry_after(response.headers.get("retry-after"), now)
        if retry_after is not None:
            cause = f"被限流（{retry_after.total_seconds():.0f} 秒后恢复）"
            self._trip(site, now + retry_after, cause, warn=False)
            return cause

        # 只有与上一次计入的 429 间隔够久才计入：密集的 429 更可能是瞬时限流
        last = site.last_rate_limited_at
        if last is None or now - last >= RATE_LIMIT_MIN_INTERVAL:
            site.rate_limit_streak += 1
            site.last_rate_limited_at = now
        streak = site.rate_limit_streak
        if streak >= RATE_LIMIT_THRESHOLD:
            cause = f"持续返回 429（已连续 {streak} 次）"
            self._trip(site, _next_midnight(now, LOCAL_DAY_TZ), cause, warn=True)
        else:
            cause = f"返回 429（连续第 {streak} 次，满 {RATE_LIMIT_THRESHOLD} 次才停用）"
        return cause

    def _on_outage(self, site: _Site, cause: str, now: datetime) -> str:
        """请求异常 / 5xx：短暂冷却并指数退避"""
        site.outage_streak += 1
        self._trip(site, now + _outage_cooldown(site.outage_streak), cause, warn=False)
        return cause

    def _trip(self, site: _Site, until: datetime, cause: str, *, warn: bool) -> None:
        """把站点停用到 ``until``

        只有真正延长了冷却才记日志：并发请求撞上同一个故障时，后续的判定结果相同。
        """
        if site.cooldown_until is not None and until <= site.cooldown_until:
            return
        site.cooldown_until = until
        site.cooldown_reason = cause
        message = f"60s API 站点 {site.base_url} {cause}，已停用至 {_fmt(until)}"
        if warn:
            logger.warning(message)
        else:
            logger.info(message)

    def _reset(self, site: _Site) -> None:
        """站点正常响应：清空故障计数，此前被停用过则记录恢复"""
        if site.cooldown_until is not None:
            logger.info(f"60s API 站点 {site.base_url} 已恢复，重新按优先级选用")
        site.cooldown_until = None
        site.cooldown_reason = ""
        site.rate_limit_streak = 0
        site.last_rate_limited_at = None
        site.outage_streak = 0
