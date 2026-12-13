"""60s API 多站点故障转移（kanade_bot/plugins/api60s/failover.py、config.py）

被测模块无相对导入（仅 nonebot / httpx），按文件独立加载。用 httpx.MockTransport 伪造
多个站点、替换 failover.utc_now 推进时间，不发出任何真实请求。
"""

import asyncio
import importlib.util
import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

REPO_ROOT = Path(__file__).parents[2]
PLUGIN_DIR = REPO_ROOT / "kanade_bot/plugins/api60s"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


failover = _load_module("api60s_failover", PLUGIN_DIR / "failover.py")
config = _load_module("api60s_config", PLUGIN_DIR / "config.py")

type Behavior = Callable[[httpx.Request], httpx.Response]

CF_1027_PLAIN = b"error code: 1027"
"""默认站点日额度耗尽时的纯文本错误页（text/plain，无 Retry-After）"""

CF_1027_HTML = b"""<!DOCTYPE html>
<html lang="en-US">
<head>
  <title>This website has been temporarily rate limited | 60s.viki.moe | Cloudflare</title>
</head>
<body>
  <div id="cf-error-details" class="cf-error-details-wrapper">
    <div class="cf-wrapper cf-header cf-error-overview">
      <h1>
        <span class="cf-error-type" data-translate="please check back later">Please check back later</span>
      </h1>
      <h2 class="cf-subheadline">Error 1027</h2>
    </div>
    <div class="cf-section cf-wrapper">
      <p>You cannot access this site because the owner has reached their plan limits. Check back later once traffic has gone down.</p>
    </div>
  </div>
</body>
</html>
"""
"""同一个错误的 HTML 形态（节选自实测响应，无 Retry-After）：bot 使用的 httpx 拿到的就是这种"""

CF_1015_HTML = b"""<!doctype html>
<html lang="en-US">
<head>
  <title>Access denied | 60s.viki.moe used Cloudflare to restrict access | 60s.viki.moe | Cloudflare</title>
</head>
<body>
  <header>
    <h1 class="inline-block md:block mr-2 md:mb-2 font-light text-60 md:text-3xl text-black-dark leading-tight">
      <span data-translate="error">Error</span>
      <span>1015</span>
    </h1>
    <h2 class="text-gray-600 leading-1.3 text-3xl lg:text-2xl font-light">
      You are being rate limited
    </h2>
  </header>
</body>
</html>
"""
"""Cloudflare 短时限流页（节选自实测响应），带几秒的 Retry-After，与日额度无关"""

CF_DAILY_LIMIT_PAGES = {"plain": CF_1027_PLAIN, "html": CF_1027_HTML}

START = datetime(2026, 12, 12, 7, 30, tzinfo=UTC)
"""2026-12-12 15:30（北京时间）"""
UTC_MIDNIGHT = datetime(2026, 12, 13, tzinfo=UTC)
"""Workers 日额度重置时刻，即 2026-12-13 08:00（北京时间）"""
LOCAL_MIDNIGHT = datetime(2026, 12, 12, 16, tzinfo=UTC)
"""2026-12-13 00:00（北京时间）"""


class Clock:
    """可手动推进的时钟"""

    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += timedelta(seconds=seconds)


class Site:
    """脚本化站点：依次返回预设行为，预设用完后一直重复最后一个"""

    def __init__(self, *behaviors: Behavior) -> None:
        self.behaviors = list(behaviors)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        behavior = self.behaviors.pop(0) if len(self.behaviors) > 1 else self.behaviors[0]
        return behavior(request)

    @property
    def hits(self) -> int:
        return len(self.requests)


def ok(tag: str) -> Behavior:
    return lambda request: httpx.Response(200, text=tag)


def cf_error(body: bytes) -> Behavior:
    """Cloudflare 边缘节点的 429 错误页"""
    content_type = (
        "text/plain; charset=UTF-8" if body == CF_1027_PLAIN else "text/html; charset=UTF-8"
    )

    def behavior(request: httpx.Request) -> httpx.Response:
        headers = {"server": "cloudflare", "content-type": content_type}
        return httpx.Response(429, headers=headers, content=body)

    return behavior


def rate_limited(retry_after: str | None = None) -> Behavior:
    """非 Cloudflare 部署的普通 429"""

    def behavior(request: httpx.Request) -> httpx.Response:
        headers = {} if retry_after is None else {"retry-after": retry_after}
        return httpx.Response(429, headers=headers, text="Too Many Requests")

    return behavior


def server_error(status: int) -> Behavior:
    return lambda request: httpx.Response(status, text="bad gateway")


def refused(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("All connection attempts failed")


class Harness:
    """按主机名把请求分发给脚本化站点的 FailoverClient"""

    def __init__(self, sites: dict[str, Site]) -> None:
        self.sites = sites

        def handler(request: httpx.Request) -> httpx.Response:
            return sites[request.url.host](request)

        self.client = failover.FailoverClient(
            [f"https://{host}" for host in sites], transport=httpx.MockTransport(handler)
        )

    def get(self, path: str = "/v2/hitokoto", **params: str) -> httpx.Response:
        return asyncio.run(self.client.get(path, params=params or None))

    def cooldown_until(self, host: str) -> datetime | None:
        """站点停用截止时刻；未停用时为 None"""
        return next(s for s in self.client._sites if s.base_url == f"https://{host}").cooldown_until


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(failover, "utc_now", clock)
    return clock


def test_healthy_sites_always_use_the_highest_priority(clock: Clock):
    a, b = Site(ok("a")), Site(ok("b"))
    h = Harness({"a.test": a, "b.test": b})

    assert [h.get().text for _ in range(3)] == ["a", "a", "a"]
    assert b.hits == 0
    assert h.cooldown_until("a.test") is None


@pytest.mark.parametrize("body", CF_DAILY_LIMIT_PAGES.values(), ids=CF_DAILY_LIMIT_PAGES.keys())
def test_cf_daily_limit_switches_without_retry_and_skips_until_utc_midnight(
    clock: Clock, body: bytes
):
    a, b = Site(cf_error(body)), Site(ok("b"))
    h = Harness({"a.test": a, "b.test": b})

    assert h.get().text == "b"  # 同一次请求内切换，用户无感
    assert a.hits == 1  # 不在同一次请求里重试：1027 是确定性错误
    # 额度在 UTC 0 点重置，而不是本地零点
    assert h.cooldown_until("a.test") == UTC_MIDNIGHT

    assert h.get().text == "b"
    assert a.hits == 1  # 停用期间不再请求

    clock.now = UTC_MIDNIGHT - timedelta(seconds=1)
    assert h.get().text == "b"
    assert a.hits == 1

    a.behaviors = [ok("a")]  # UTC 0 点额度重置
    clock.now = UTC_MIDNIGHT
    assert h.get().text == "a"  # 冷却到期即回到最高优先级
    assert h.get().text == "a"
    assert h.cooldown_until("a.test") is None
    assert (a.hits, b.hits) == (3, 3)


def test_cf_daily_limit_re_trips_on_first_probe_if_still_exhausted(clock: Clock):
    a, b = Site(cf_error(CF_1027_HTML)), Site(ok("b"))
    h = Harness({"a.test": a, "b.test": b})

    h.get()
    clock.now = UTC_MIDNIGHT
    assert h.get().text == "b"
    assert a.hits == 2
    assert h.cooldown_until("a.test") == UTC_MIDNIGHT + timedelta(days=1)


def test_cf_short_rate_limit_page_follows_retry_after_not_daily_limit(clock: Clock):
    """1015 是几秒级的短时限流（请求过密时出现），不能当成日额度耗尽停用一整天"""

    def short_rate_limit(request: httpx.Request) -> httpx.Response:
        headers = {"server": "cloudflare", "retry-after": "10"}
        return httpx.Response(429, headers=headers, content=CF_1015_HTML)

    a, b = Site(short_rate_limit), Site(ok("b"))
    h = Harness({"a.test": a, "b.test": b})

    assert h.get().text == "b"
    assert h.cooldown_until("a.test") == START + timedelta(seconds=10)

    clock.advance(9)
    assert h.get().text == "b"
    assert a.hits == 1

    clock.advance(1)
    assert h.get().text == "b"  # Retry-After 一到就恢复探测
    assert a.hits == 2
    assert h.cooldown_until("a.test") == START + timedelta(seconds=20)


def test_retry_after_is_honored_as_is(clock: Clock):
    a, b = Site(rate_limited("120")), Site(ok("b"))
    h = Harness({"a.test": a, "b.test": b})

    assert h.get().text == "b"
    assert h.cooldown_until("a.test") == START + timedelta(seconds=120)

    clock.advance(119)
    assert h.get().text == "b"
    assert a.hits == 1

    a.behaviors = [ok("a")]
    clock.advance(1)
    assert h.get().text == "a"  # 服务端说的时间一到就回到最高优先级，不会被停用一整天
    assert h.cooldown_until("a.test") is None


def test_retry_after_accepts_http_date(clock: Clock):
    reset_at = datetime(2026, 12, 12, 9, tzinfo=UTC)
    a, b = Site(rate_limited("Sat, 12 Dec 2026 09:00:00 GMT")), Site(ok("b"))
    h = Harness({"a.test": a, "b.test": b})

    assert h.get().text == "b"
    assert h.cooldown_until("a.test") == reset_at


def test_expired_retry_after_falls_back_to_generic_rule(clock: Clock):
    """Retry-After 指向过去时视为没有，走通用 429 规则"""
    a, b = Site(rate_limited("Sat, 12 Dec 2026 00:00:00 GMT")), Site(ok("b"))
    h = Harness({"a.test": a, "b.test": b})

    assert h.get().text == "b"
    assert h.cooldown_until("a.test") is None


def test_generic_429_needs_spaced_evidence_before_day_ban(clock: Clock):
    a, b = Site(rate_limited()), Site(ok("b"))
    h = Harness({"a.test": a, "b.test": b})

    for _ in range(3):  # 密集的 429 可能只是瞬时限流，不计满
        assert h.get().text == "b"
    assert a.hits == 3
    assert h.cooldown_until("a.test") is None

    clock.advance(31)  # 距上一次计入已超过 RATE_LIMIT_MIN_INTERVAL：第 2 次证据
    assert h.get().text == "b"
    assert h.cooldown_until("a.test") is None

    clock.advance(30)  # 第 3 次证据
    assert h.get().text == "b"
    assert h.cooldown_until("a.test") == LOCAL_MIDNIGHT  # 停用到本地次日零点

    assert h.get().text == "b"
    assert a.hits == 5  # 停用期间不再请求


def test_generic_429_re_trips_on_first_probe_after_local_midnight(clock: Clock):
    """服务端额度的重置时刻不在本地零点：本地零点后的首次探测仍 429 就立即重新停用"""
    a, b = Site(rate_limited()), Site(ok("b"))
    h = Harness({"a.test": a, "b.test": b})
    for at in (0, 31, 61):
        clock.now = START + timedelta(seconds=at)
        h.get()
    assert h.cooldown_until("a.test") == LOCAL_MIDNIGHT

    clock.now = LOCAL_MIDNIGHT
    assert h.get().text == "b"
    assert a.hits == 4
    assert h.cooldown_until("a.test") == LOCAL_MIDNIGHT + timedelta(days=1)


def test_success_resets_429_evidence(clock: Clock):
    a, b = Site(rate_limited(), ok("a"), rate_limited()), Site(ok("b"))
    h = Harness({"a.test": a, "b.test": b})

    assert h.get().text == "b"  # t+0：证据 1
    clock.advance(31)
    assert h.get().text == "a"  # t+31：站点恢复过，证据清零
    clock.advance(31)
    assert h.get().text == "b"  # t+62：证据重新从 1 开始
    clock.advance(30)
    assert h.get().text == "b"  # t+92：证据 2
    assert h.cooldown_until("a.test") is None
    clock.advance(30)
    assert h.get().text == "b"  # t+122：证据 3
    assert h.cooldown_until("a.test") == LOCAL_MIDNIGHT


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_server_error_switches_and_cools_down_briefly(clock: Clock, status: int):
    a, b = Site(server_error(status)), Site(ok("b"))
    h = Harness({"a.test": a, "b.test": b})

    assert h.get().text == "b"
    assert h.cooldown_until("a.test") == START + timedelta(minutes=1)

    clock.advance(30)
    assert h.get().text == "b"
    assert a.hits == 1


def test_transport_error_cooldown_backs_off_and_recovers(clock: Clock):
    a, b = Site(refused), Site(ok("b"))
    h = Harness({"a.test": a, "b.test": b})

    assert h.get().text == "b"
    assert h.cooldown_until("a.test") == START + timedelta(minutes=1)

    clock.advance(60)  # 冷却到期，下一个请求就是探测；仍然失败则冷却翻倍
    assert h.get().text == "b"
    assert h.cooldown_until("a.test") == START + timedelta(minutes=3)

    a.behaviors = [ok("a")]
    clock.advance(120)
    assert h.get().text == "a"
    assert h.cooldown_until("a.test") is None
    assert h.get().text == "a"  # 恢复后照常参与优先级排序
    assert (a.hits, b.hits) == (4, 2)  # 两次失败 + 两次成功


def test_outage_cooldown_doubles_then_caps():
    minutes = [failover._outage_cooldown(n).total_seconds() / 60 for n in (1, 2, 3, 5, 6, 7, 1000)]
    assert minutes == [1, 2, 4, 16, 30, 30, 30]


@pytest.mark.parametrize("status", [400, 403, 404, 422])
def test_client_errors_are_returned_as_is_without_switching(clock: Clock, status: int):
    """请求本身的问题：原样返回，不切换站点，也不影响站点状态"""
    a, b = Site(lambda request: httpx.Response(status, text="nope")), Site(ok("b"))
    h = Harness({"a.test": a, "b.test": b})

    assert h.get().status_code == status
    assert b.hits == 0
    assert h.cooldown_until("a.test") is None
    assert h.get().status_code == status
    assert (a.hits, b.hits) == (2, 0)


def test_requests_cascade_through_every_available_site(clock: Clock):
    a, b = Site(rate_limited()), Site(server_error(503))
    c = Site(ok("c"))
    h = Harness({"a.test": a, "b.test": b, "c.test": c})

    assert h.get().text == "c"
    assert (a.hits, b.hits, c.hits) == (1, 1, 1)


def test_all_sites_failing_raises_http_error_listing_each_cause(clock: Clock):
    a, b = Site(rate_limited()), Site(refused)
    h = Harness({"a.test": a, "b.test": b})

    with pytest.raises(failover.AllSitesUnavailableError) as exc_info:
        h.get()
    assert (a.hits, b.hits) == (1, 1)

    # 插件公共后处理器只处理 httpx.HTTPError
    assert isinstance(exc_info.value, httpx.HTTPError)
    message = str(exc_info.value)
    assert "https://a.test" in message and "429" in message
    assert "https://b.test" in message and "ConnectError" in message
    assert isinstance(exc_info.value.__cause__, httpx.ConnectError)  # 保留最后一个异常的因果链


def test_all_sites_cooling_down_fails_fast_without_requests(clock: Clock):
    a, b = Site(cf_error(CF_1027_HTML)), Site(cf_error(CF_1027_PLAIN))
    h = Harness({"a.test": a, "b.test": b})

    with pytest.raises(failover.AllSitesUnavailableError):
        h.get()
    assert (a.hits, b.hits) == (1, 1)

    with pytest.raises(failover.AllSitesUnavailableError) as exc_info:
        h.get()
    assert (a.hits, b.hits) == (1, 1)  # 冷却期内直接失败，不再发请求
    message = str(exc_info.value)
    assert "https://a.test" in message and "https://b.test" in message
    assert "12-13 08:00" in message  # 以北京时间提示何时重试


def test_path_and_params_are_merged_like_httpx_base_url(clock: Clock):
    seen: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        return httpx.Response(200)

    client = failover.FailoverClient(
        ["https://api.test/60s-api"], transport=httpx.MockTransport(handler)
    )

    response = asyncio.run(client.get("/v2/60s", params={"encoding": "text", "limit": 10}))

    assert response.status_code == 200
    assert seen == [httpx.URL("https://api.test/60s-api/v2/60s?encoding=text&limit=10")]


def test_duplicate_urls_are_deduplicated_and_empty_is_rejected():
    client = failover.FailoverClient(["https://a.test", "https://a.test", "https://b.test"])
    assert [site.base_url for site in client._sites] == ["https://a.test", "https://b.test"]

    with pytest.raises(ValueError):
        failover.FailoverClient([])


def test_config_defaults_to_a_single_default_site():
    assert config.Config().api60s_base_urls == ["https://60s.viki.moe"]


def test_config_accepts_url_list_single_string_and_legacy_key():
    urls = ["https://a.test", "https://b.test"]

    assert config.Config.model_validate({"api60s_base_urls": urls}).api60s_base_urls == urls
    assert config.Config.model_validate(
        {"api60s_base_urls": "https://a.test"}
    ).api60s_base_urls == ["https://a.test"]
    # 旧配置键继续可用，不会被静默忽略
    assert config.Config.model_validate({"api60s_base_url": "https://a.test"}).api60s_base_urls == [
        "https://a.test"
    ]
    assert config.Config.model_validate({"api60s_base_url": urls}).api60s_base_urls == urls


def test_config_rejects_empty_list():
    with pytest.raises(ValidationError):
        config.Config.model_validate({"api60s_base_urls": []})
