"""提示词渲染：会话层条件拼接与静态层兜底

`sandbox_python.md` 独立成段（`when=python_env_available`）：uv 与宿主
python3 全部缺失时不给模型任何 Python 环境的引导。

静态层配置了片段文件却一个都没读到时，用内置兜底提示词顶替
（`FALLBACK_PROMPT`）；显式配置空列表则不兜底。
"""

from __future__ import annotations

import importlib.util
import sys
import types
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).parents[2]
PROMPT_PATH = REPO_ROOT / "kanade_bot/plugins/chat/agent/prompt.py"
PROMPTS_DIR = REPO_ROOT / "config/chat/prompts"


def _load_prompt_module():
    """把 prompt.py 加载成 kchat.agent.prompt，桩掉重依赖"""
    for name in ("kchat", "kchat.agent", "kanade_bot", "kanade_bot.utils"):
        mod = types.ModuleType(name)
        mod.__path__ = []  # type: ignore[attr-defined]
        sys.modules[name] = mod

    parse_mod = types.ModuleType("kanade_bot.utils.parse")
    parse_mod.build_sender_info = lambda *a, **k: ""  # type: ignore[attr-defined]
    sys.modules["kanade_bot.utils.parse"] = parse_mod

    deps_mod = types.ModuleType("kchat.agent.deps")
    deps_mod.ChatDeps = object  # type: ignore[attr-defined]
    sys.modules["kchat.agent.deps"] = deps_mod

    cfg_module = types.ModuleType("kchat.config")
    cfg_module.cfg = types.SimpleNamespace(  # type: ignore[attr-defined]
        agent=types.SimpleNamespace(vision=False, model="", prompt=None),
        tts=types.SimpleNamespace(base_url=""),
        rag=types.SimpleNamespace(enabled=False),
    )
    cfg_module.chat_configs = types.SimpleNamespace(instance=types.SimpleNamespace(memes={}))  # type: ignore[attr-defined]
    cfg_module.ChatPromptConfig = object  # type: ignore[attr-defined]
    cfg_module.ScopedConfig = object  # type: ignore[attr-defined]
    sys.modules["kchat.config"] = cfg_module

    meme_mod = types.ModuleType("kchat.memes")
    meme_mod.memes_available = lambda: False  # type: ignore[attr-defined]
    sys.modules["kchat.memes"] = meme_mod

    spec = importlib.util.spec_from_file_location("kchat.agent.prompt", PROMPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["kchat.agent.prompt"] = module

    # prompt.py 顶层 `require("tts")` 并导入 tts 配置，依赖完整插件链：这里桩掉
    # require 并提供配置壳，使本文件能独立运行（不依赖其他测试先加载插件链）
    import nonebot

    tts_config_key = "kanade_bot.plugins.tts.config"
    tts_config = types.ModuleType(tts_config_key)
    tts_config.tts_configs = types.SimpleNamespace(  # type: ignore[attr-defined]
        instance=types.SimpleNamespace(tts_emotions={})
    )
    previous_tts_config = sys.modules.get(tts_config_key)
    real_require = nonebot.require
    sys.modules[tts_config_key] = tts_config
    nonebot.require = lambda *_args, **_kwargs: None  # type: ignore[assignment]
    try:
        spec.loader.exec_module(module)
    finally:
        nonebot.require = real_require  # type: ignore[assignment]
        if previous_tts_config is None:
            sys.modules.pop(tts_config_key, None)
        else:
            sys.modules[tts_config_key] = previous_tts_config
    return module


_NO_HOST_PROGRAMS = types.SimpleNamespace(commands=())
"""没有可直调宿主程序的沙箱会话"""

_HOST_PROGRAMS = types.SimpleNamespace(commands=("ffmpeg", "ffprobe"))
"""注册了 ffmpeg / ffprobe 的沙箱会话"""


class _Section:
    """PromptSectionConfig 的最小替身（PromptRenderer 只读 file/when）"""

    def __init__(self, file: str, when: str = ""):
        self.file = file
        self.when = when


class PromptSectionRenderTest(unittest.TestCase):
    def setUp(self):
        self.module = _load_prompt_module()

    def _render(self, **variables: str) -> str:
        cfg = types.SimpleNamespace(
            dir="prompts/",
            files=[],
            vars={},
            sections=[
                _Section("sandbox.md", "sandbox_enabled"),
                _Section("sandbox_python.md", "python_env_available"),
                _Section("sandbox_host_commands.md", "host_commands_available"),
                _Section("group_chat.md", "is_group"),
            ],
        )
        renderer = self.module.PromptRenderer(cfg, root=PROMPTS_DIR)  # type: ignore[arg-type]
        return renderer.render_sections(variables)

    def test_python_section_hidden_when_unavailable(self):
        """uv 与宿主 python3 全缺失时，Python 环境段不出现"""
        rendered = self._render(sandbox_enabled="true", python_env_available="false")
        self.assertIn("# 沙箱工作区", rendered)
        self.assertNotIn("setup_python_env", rendered)
        self.assertNotIn("Python 环境", rendered)

    def test_python_section_shown_when_available(self):
        rendered = self._render(sandbox_enabled="true", python_env_available="true")
        self.assertIn("# 沙箱工作区", rendered)
        self.assertIn("setup_python_env", rendered)

    def test_sandbox_disabled_hides_both(self):
        """沙箱整体关闭时两段都不出现

        渲染器对各段独立门控；生产语义由 `_session_vars` 保证：
        `python_env_available` 的计算已含 `deps.sandbox is not None`，
        沙箱关闭时该变量必为 false。
        """
        rendered = self._render(sandbox_enabled="false", python_env_available="false")
        self.assertNotIn("# 沙箱工作区", rendered)
        self.assertNotIn("setup_python_env", rendered)
        self.assertEqual(rendered, "")

    def test_host_commands_section_hidden_when_none(self):
        """未配置宿主程序时整段不出现，也不会留下空的占位符"""
        rendered = self._render(sandbox_enabled="true", host_commands_available="false")
        self.assertNotIn("# 宿主程序", rendered)
        self.assertNotIn("host_commands", rendered)

    def test_host_commands_section_lists_names(self):
        """配置了宿主程序时列出命令名"""
        rendered = self._render(
            sandbox_enabled="true", host_commands_available="true", host_commands="ffmpeg, ffprobe"
        )
        self.assertIn("ffmpeg, ffprobe", rendered)
        self.assertNotIn("{{host_commands", rendered)


class FallbackPromptTest(unittest.TestCase):
    """静态层片段配置了却全部缺失时，用内置兜底提示词顶替"""

    def setUp(self):
        self.module = _load_prompt_module()

    def _render_files(self, files: list[str]) -> list[Any]:
        cfg = types.SimpleNamespace(dir="prompts/", files=files, vars={}, sections=[])
        renderer = self.module.PromptRenderer(cfg, root=PROMPTS_DIR)  # type: ignore[arg-type]
        return renderer.render_files()

    def test_all_files_missing_uses_fallback(self):
        parts = self._render_files(["nonexistent.md"])
        self.assertEqual(
            [(part.name, part.content) for part in parts],
            [("fallback", self.module.FALLBACK_PROMPT)],
        )

    def test_partially_missing_only_skips_missing(self):
        """部分缺失只跳过缺失的片段，不触发兜底"""
        parts = self._render_files(["identity.md", "nonexistent.md"])
        self.assertEqual([part.name for part in parts], ["identity"])

    def test_existing_files_render_normally(self):
        parts = self._render_files(["identity.md"])
        self.assertEqual(len(parts), 1)
        self.assertNotEqual(parts[0].content, self.module.FALLBACK_PROMPT)

    def test_unconfigured_files_stay_empty(self):
        """显式配置空列表 = 不要静态层，不注入兜底"""
        self.assertEqual(self._render_files([]), [])


class PythonEnvVarTest(unittest.TestCase):
    """`ChatPrompt._session_vars` 的 python_env_available 耦合逻辑"""

    @classmethod
    def setUpClass(cls):
        import nonebot

        # 同进程重复初始化会抛错：已初始化则直接复用现有 driver
        try:
            nonebot.init(driver="~none")
        except Exception:  # noqa: S110 -- 复用已初始化的 nonebot，无需处理
            pass
        cls.module = _load_prompt_module()
        cls.prompt = cls.module.ChatPrompt(
            types.SimpleNamespace(  # type: ignore[arg-type]
                agent=types.SimpleNamespace(
                    vision=False,
                    model="",
                    prompt=types.SimpleNamespace(
                        dir_path=PROMPTS_DIR,
                        dir="prompts/",
                        files=[],
                        vars={},
                        sections=[],
                    ),
                )
            )
        )

    def _vars(self, sandbox: object | None) -> dict[str, str]:
        deps = types.SimpleNamespace(
            session_info=types.SimpleNamespace(
                platform="qq",
                session_id="test",
                nickname="tester",
                user_id="1",
                group_name=None,
                group_id=None,
            ),
            memory_context=None,
            sandbox=sandbox,
            sandbox_root=None,
        )
        return self.prompt._session_vars(deps)  # type: ignore[arg-type]

    def test_no_python_capability_disables_var(self):
        """uv 与宿主 python3 全缺失 → python_env_available=false"""
        sandbox = types.SimpleNamespace(
            uv_bin=None, host_python=None, host_programs=_NO_HOST_PROGRAMS
        )
        self.assertEqual(self._vars(sandbox)["python_env_available"], "false")

    def test_uv_or_host_python_enables_var(self):
        for sandbox in (
            types.SimpleNamespace(
                uv_bin="/usr/bin/uv", host_python=None, host_programs=_NO_HOST_PROGRAMS
            ),
            types.SimpleNamespace(
                uv_bin=None, host_python="/usr/bin/python3", host_programs=_NO_HOST_PROGRAMS
            ),
        ):
            self.assertEqual(self._vars(sandbox)["python_env_available"], "true")

    def test_host_commands_vars_follow_session_programs(self):
        """`host_commands` 列出命令名；没有可直调程序或沙箱关闭时整段条件为假"""
        none = self._vars(
            types.SimpleNamespace(
                uv_bin="/usr/bin/uv", host_python=None, host_programs=_NO_HOST_PROGRAMS
            )
        )
        self.assertEqual(none["host_commands_available"], "false")
        self.assertEqual(none["host_commands"], "")

        some = types.SimpleNamespace(
            uv_bin="/usr/bin/uv", host_python=None, host_programs=_HOST_PROGRAMS
        )
        variables = self._vars(some)
        self.assertEqual(variables["host_commands_available"], "true")
        self.assertEqual(variables["host_commands"], "ffmpeg, ffprobe")

        closed = self._vars(None)
        self.assertEqual(closed["host_commands_available"], "false")
        self.assertEqual(closed["host_commands"], "")

    def test_sandbox_none_disables_var(self):
        self.assertEqual(self._vars(None)["python_env_available"], "false")


if __name__ == "__main__":
    unittest.main()
