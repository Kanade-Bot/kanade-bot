"""pai_runtime 的 /models 元数据获取（context_window / max_output_tokens）与 profile 填充"""

from unittest import mock

import httpx
import pytest
from nonebot import logger

from kanade_bot.utils import pai_runtime
from kanade_bot.utils.schema import BaseAgentConfig, ProviderConfig

PROVIDER = ProviderConfig(base_url="https://api.example.com", api_key="sk-test")


def setup_function(_):
    # get_model / _fetch_model_metadata 均有按 (client, model) 的缓存，逐用例清空避免串扰
    pai_runtime._model_cache.clear()
    pai_runtime._models_metadata_cache.clear()


@pytest.fixture
def warning_log():
    """收集用例期间的 WARNING 及以上日志（nonebot 的 loguru logger）"""
    records: list[str] = []
    handler = logger.add(lambda message: records.append(str(message)), level="WARNING")
    yield records
    logger.remove(handler)


class TestExtractModelMetadata:
    def test_match(self):
        payload = {
            "data": [
                {"id": "deepseek-flash", "context_window": 1048576, "max_output_tokens": 393216}
            ]
        }
        assert pai_runtime._extract_model_metadata(payload, "deepseek-flash") == (1048576, 393216)

    def test_other_model_ignored(self):
        payload = {"data": [{"id": "deepseek-reasoner", "context_window": 65536}]}
        assert pai_runtime._extract_model_metadata(payload, "deepseek-flash") == (None, None)

    def test_missing_fields(self):
        payload = {"data": [{"id": "deepseek-flash"}]}
        assert pai_runtime._extract_model_metadata(payload, "deepseek-flash") == (None, None)

    def test_non_positive_values(self):
        payload = {"data": [{"id": "m", "context_window": 0, "max_output_tokens": -1}]}
        assert pai_runtime._extract_model_metadata(payload, "m") == (None, None)

    def test_partial_fields(self):
        payload = {"data": [{"id": "m", "context_window": 128000}]}
        assert pai_runtime._extract_model_metadata(payload, "m") == (128000, None)

    def test_non_dict_entries(self):
        payload = {
            "data": ["oops", None, {"id": "m", "context_window": 128, "max_output_tokens": 64}]
        }
        assert pai_runtime._extract_model_metadata(payload, "m") == (128, 64)

    def test_openrouter_style_fields(self):
        # SenseNova 等 OpenRouter 风格：context_length / max_output_length
        payload = {
            "data": [
                {
                    "id": "deepseek-v4-flash",
                    "context_length": 1048576,
                    "max_output_length": 65536,
                }
            ]
        }
        assert pai_runtime._extract_model_metadata(payload, "deepseek-v4-flash") == (
            1048576,
            65536,
        )

    def test_deepseek_style_wins_when_both_present(self):
        payload = {
            "data": [
                {
                    "id": "m",
                    "context_window": 111,
                    "context_length": 222,
                    "max_output_tokens": 333,
                    "max_output_length": 444,
                }
            ]
        }
        assert pai_runtime._extract_model_metadata(payload, "m") == (111, 333)


class TestFetchModelMetadata:
    def test_no_base_url_returns_none(self):
        provider = ProviderConfig(api_key="sk-test")
        assert pai_runtime._fetch_model_metadata(provider, "any") == (None, None)

    def test_result_is_cached(self):
        pai_runtime._models_metadata_cache[(pai_runtime._client_key(PROVIDER), "m")] = (111, 222)
        assert pai_runtime._fetch_model_metadata(PROVIDER, "m") == (111, 222)


class TestUnresolvedWindowWarning:
    """窗口解析失败必须可见（2026-12-04 事故：静默失败，事后才从 184000 这个阈值反推出回退 200k）"""

    @pytest.fixture(autouse=True)
    def _clean_metadata_cache(self):
        # 模块级 setup_function 不覆盖类内用例；这里会真实走 _fetch_model_metadata，须避开前面用例写入的缓存
        pai_runtime._models_metadata_cache.clear()

    def test_http_failure_warns_once_without_secret(self, monkeypatch, warning_log):
        """火山方舟 Plan 端点的 /models 返回 401：告警带状态码，且不泄露密钥"""
        monkeypatch.setattr(
            pai_runtime.httpx,
            "get",
            lambda url, **_: httpx.Response(401, request=httpx.Request("GET", url)),
        )

        assert pai_runtime._fetch_model_metadata(PROVIDER, "m") == (None, None)
        assert pai_runtime._fetch_model_metadata(PROVIDER, "m") == (None, None)

        hits = [r for r in warning_log if "模型元数据获取失败" in r]
        assert len(hits) == 1, "失败结果有缓存，只应告警一次"
        assert "HTTP 401" in hits[0]
        assert "sk-test" not in hits[0]

    def test_network_failure_warns(self, monkeypatch, warning_log):
        def _boom(url, **_):
            raise httpx.ConnectTimeout("timed out", request=httpx.Request("GET", url))

        monkeypatch.setattr(pai_runtime.httpx, "get", _boom)
        pai_runtime._fetch_model_metadata(PROVIDER, "m")
        assert any("ConnectTimeout" in r for r in warning_log)

    def test_unresolvable_window_warns(self, monkeypatch, warning_log):
        monkeypatch.setattr(pai_runtime, "_fetch_model_metadata", lambda _p, _m: (None, None))
        fake_model = mock.MagicMock()
        fake_model.context_window = None
        fake_model.model_id = "m"
        monkeypatch.setattr(pai_runtime, "get_model", lambda _c: fake_model)
        cfg = BaseAgentConfig(model="m", provider=PROVIDER)

        assert pai_runtime.resolve_model_context_window(cfg, label="主模型") is None

        assert any("主模型上下文窗口无法解析" in r for r in warning_log)
        assert any("context_window" in r for r in warning_log)

    def test_resolvable_window_is_silent(self, monkeypatch, warning_log):
        monkeypatch.setattr(pai_runtime, "_fetch_model_metadata", lambda _p, _m: (1048576, None))
        cfg = BaseAgentConfig(model="m", provider=PROVIDER)
        assert pai_runtime.resolve_model_context_window(cfg) == 1048576
        assert warning_log == []


class TestGetModelProfile:
    def test_config_window_takes_priority(self, monkeypatch):
        # 显式配置时不应发 /models 查询
        def _boom(_p, _m):
            raise AssertionError("配置了 context_window 时不应查询 /models")

        monkeypatch.setattr(pai_runtime, "_fetch_model_metadata", _boom)
        model = pai_runtime.get_model(
            BaseAgentConfig(model="any-model", provider=PROVIDER, context_window=131072)
        )
        assert model.context_window == 131072

    def test_config_window_without_provider(self, monkeypatch):
        monkeypatch.setattr(pai_runtime, "_fetch_model_metadata", lambda _p, _m: (None, None))
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        model = pai_runtime.get_model(BaseAgentConfig(model="gpt-4o", context_window=128000))
        assert model.context_window == 128000

    def test_fetched_window_overrides_snapshot(self, monkeypatch):
        monkeypatch.setattr(pai_runtime, "_fetch_model_metadata", lambda _p, _m: (1048576, None))
        model = pai_runtime.get_model(BaseAgentConfig(model="deepseek-chat", provider=PROVIDER))
        assert model.context_window == 1048576

    def test_fetch_failure_falls_back_to_snapshot(self, monkeypatch):
        monkeypatch.setattr(pai_runtime, "_fetch_model_metadata", lambda _p, _m: (None, None))
        provider = ProviderConfig(base_url="https://api.deepseek.com", api_key="sk-test")
        model = pai_runtime.get_model(BaseAgentConfig(model="deepseek-chat", provider=provider))
        # 快照填充兜底（deepseek-chat 条目为 64000）
        assert model.context_window == 64000


class TestBuildModelSettings:
    def test_explicit_config_takes_priority(self, monkeypatch):
        monkeypatch.setattr(pai_runtime, "_fetch_model_metadata", lambda _p, _m: (None, 999999))
        settings = pai_runtime.build_model_settings(
            BaseAgentConfig(model="m", provider=PROVIDER, max_output_tokens=4096)
        )
        assert settings["max_tokens"] == 4096

    def test_fetched_max_output_when_unconfigured(self, monkeypatch):
        monkeypatch.setattr(pai_runtime, "_fetch_model_metadata", lambda _p, _m: (None, 393216))
        settings = pai_runtime.build_model_settings(BaseAgentConfig(model="m", provider=PROVIDER))
        assert settings["max_tokens"] == 393216

    def test_no_provider_no_limit(self, monkeypatch):
        monkeypatch.setattr(pai_runtime, "_fetch_model_metadata", lambda _p, _m: (None, 999))
        settings = pai_runtime.build_model_settings(BaseAgentConfig(model="gpt-4o"))
        assert "max_tokens" not in settings

    def test_endpoint_without_field_no_limit(self, monkeypatch):
        monkeypatch.setattr(pai_runtime, "_fetch_model_metadata", lambda _p, _m: (None, None))
        settings = pai_runtime.build_model_settings(BaseAgentConfig(model="m", provider=PROVIDER))
        assert "max_tokens" not in settings

    def test_resolve_output_tokens_prefers_explicit_config(self, monkeypatch):
        monkeypatch.setattr(pai_runtime, "_fetch_model_metadata", lambda _p, _m: (None, 393216))
        config = BaseAgentConfig(model="m", provider=PROVIDER, max_output_tokens=65536)
        assert pai_runtime.resolve_model_output_tokens(config) == 65536

    def test_resolve_output_tokens_uses_provider_metadata(self, monkeypatch):
        monkeypatch.setattr(pai_runtime, "_fetch_model_metadata", lambda _p, _m: (None, 393216))
        config = BaseAgentConfig(model="m", provider=PROVIDER)
        assert pai_runtime.resolve_model_output_tokens(config) == 393216
