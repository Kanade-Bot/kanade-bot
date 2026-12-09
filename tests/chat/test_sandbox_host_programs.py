"""宿主程序（`host_commands` / `host_readable`）：解析、授权与端到端直调。

模型要用宿主机的 ffmpeg 之类的程序，需要同时过三道门：

1. **路由**：mirage 只把 `SandlockRuntime` captures 里的命令交给 sandlock，其余命令
   落到内置 shell，返回 127
2. **文件授权**：Landlock 认的是符号链接解开后的真实文件。装在 `/opt` 等非系统目录的
   程序即使链接进 `/usr/local/bin`，真实文件未授权仍是 EACCES
3. **PATH**：venv 就位前沙箱 PATH 不能出现宿主程序目录（否则其中的 python3 会抢在
   venv 解释器之前被解析），所以直调按绝对路径执行，不走 PATH

`sandbox.py`/`manager.py` 依赖 nonebot 插件配置（模块级 `get_driver`），直接导入会
触发整个插件链，这里用假包链单独加载（与 `test_sandbox_fonts.py` 同一套路）。
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import shutil
import sys
import tempfile
import types
import unittest
from io import BytesIO
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).parents[2]
AGENT_DIR = REPO_ROOT / "kanade_bot/plugins/chat/agent"

HAVE_SANDLOCK = shutil.which("sandlock") is not None
HAVE_UV = shutil.which("uv") is not None


class FakeSandboxConfig:
    enabled = True
    memory_limit = "256M"
    environment: dict[str, str] = {}
    workspace_dir_path = Path(tempfile.gettempdir())
    landlock_degrade = "auto"
    landlock_real_binary = None
    uv_bin = "uv"
    uv_python_dir = None
    venv_python = "3.13"
    venv_timeout = 120
    host_commands: list[str] = []
    host_readable: list[str] = []


def _load_sandbox_module(workspace_root: Path | None = None):
    """把 sandbox 包加载成 kchat.agent.sandbox，注入可控的 cfg

    每次调用都新建 cfg 桩并弹出 sandbox 子模块缓存：包内 `from ...config import cfg`
    在首次 import 时绑定，复用缓存会拿到上一次注入的桩。
    """
    for name in ("kchat", "kchat.agent"):
        mod = types.ModuleType(name)
        mod.__path__ = [str(AGENT_DIR)] if name == "kchat.agent" else []  # type: ignore[attr-defined]
        sys.modules[name] = mod
    cfg_module = types.ModuleType("kchat.config")
    cfg_module.cfg = types.SimpleNamespace(sandbox=FakeSandboxConfig())  # type: ignore[attr-defined]
    if workspace_root is not None:
        cfg_module.cfg.sandbox.workspace_dir_path = workspace_root  # type: ignore[attr-defined]
    sys.modules["kchat.config"] = cfg_module
    for name in list(sys.modules):
        if name == "kchat.agent.sandbox" or name.startswith("kchat.agent.sandbox."):
            del sys.modules[name]
    return importlib.import_module("kchat.agent.sandbox")


def _make_manager(module, root: Path):
    """构造一个不注册 nonebot 生命周期钩子的 SandboxManager"""
    # SandboxManager 定义在 sandbox.manager 子模块，get_driver 按其定义模块解析
    manager_mod = sys.modules["kchat.agent.sandbox.manager"]
    manager_mod.get_driver = lambda: types.SimpleNamespace(  # type: ignore[attr-defined]
        on_startup=lambda fn: None, on_shutdown=lambda fn: None
    )
    return module.SandboxManager()


def _write_script(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)


def _build_fake_host(root: Path) -> dict[str, Path]:
    """模拟"装在 /opt、链接进 bin 目录"的宿主程序

    <root>/opt/prog/bin/hello    真实程序
    <root>/opt/prog/bin/helper   同目录的另一个程序，不注册、不授权
    <root>/opt/prog/lib/         程序自带的资源目录（经 host_readable 授权）
    <root>/outside/secret.txt    既不注册也不授权的宿主文件
    <root>/link/greet            指向 hello 的符号链接
    """
    bin_dir = root / "opt/prog/bin"
    lib_dir = root / "opt/prog/lib"
    outside = root / "outside/secret.txt"
    lib_dir.mkdir(parents=True)
    outside.parent.mkdir(parents=True)
    outside.write_text("host-secret\n", encoding="utf-8")
    (lib_dir / "resource.txt").write_text("resource\n", encoding="utf-8")
    # 只用 sh 内建命令探测读权限：venv 之前沙箱 PATH 里没有 cat/grep
    _write_script(
        bin_dir / "hello",
        'echo "hi from ${0##*/}"\n'
        'echo "path=$PATH"\n'
        f'if (read -r line < "{outside}") 2>/dev/null; then echo "secret: readable"; '
        'else echo "secret: denied"; fi\n'
        f'if (read -r line < "{lib_dir}/resource.txt") 2>/dev/null; then '
        'echo "resource: readable"; else echo "resource: denied"; fi',
    )
    _write_script(bin_dir / "helper", 'echo "helper ran"')
    link_dir = root / "link"
    link_dir.mkdir()
    os.symlink("../opt/prog/bin/hello", link_dir / "greet")
    return {
        "bin": bin_dir,
        "lib": lib_dir,
        "hello": bin_dir / "hello",
        "helper": bin_dir / "helper",
        "link": link_dir / "greet",
    }


# ===== 解析与校验（纯单元，无需 sandlock） =====


class ResolveHostProgramsTest(unittest.TestCase):
    """`resolve_host_programs`：命令解析、符号链接、校验与 bot 目录保护"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.host = _build_fake_host(self.root / "host")
        self.bin_dir = self.root / "on-path"
        _write_script(self.bin_dir / "tool", "")
        _write_script(self.bin_dir / "sleep", "")  # 与 mirage 内置命令同名
        (self.bin_dir / "noexec").write_text("", encoding="utf-8")
        self.path = str(self.bin_dir)
        self.module = _load_sandbox_module(self.root / "ws")
        self.resolve = self.module.resolve_host_programs

    def test_name_resolved_to_real_file(self):
        """命令名在 PATH 上解析；授权的是真实文件，PATH 目录取真实文件所在目录"""
        tool = self.bin_dir / "tool"
        programs = self.resolve(["tool"], [], path=self.path)
        self.assertEqual(programs.commands, ("tool",))
        self.assertEqual(programs.real_paths, {"tool": str(tool)})
        self.assertEqual(programs.path_dirs, (str(self.bin_dir),))
        self.assertEqual(programs.fs_readable, (str(tool),))

    def test_symlink_entry_resolves_real_file(self):
        """链接条目：命令名取条目末段，授权落在链接解开后的事实文件上"""
        link = self.host["link"]
        programs = self.resolve([str(link)], [], path=self.path)
        self.assertEqual(programs.commands, ("greet",))
        self.assertEqual(programs.real_paths, {"greet": str(self.host["hello"])})
        self.assertEqual(programs.path_dirs, (str(self.host["bin"]),))
        self.assertNotIn(str(link), programs.fs_readable)

    def test_absolute_path_entry_uses_basename(self):
        programs = self.resolve([str(self.host["hello"])], [], path=self.path)
        self.assertEqual(programs.commands, ("hello",))

    def test_malformed_entries_rejected(self):
        for entry in ("bin/hello", "~/bin/hello", "a b", "", "-flag", "@python", "a;b"):
            with self.subTest(entry=entry), self.assertRaises(ValueError):
                self.resolve([entry], [], path=self.path)

    def test_python_commands_rejected(self):
        """python/python3 固定由 venv 提供，不能被宿主程序占用"""
        _write_script(self.bin_dir / "python3", "")
        for entry in ("python3", "python", str(self.bin_dir / "python3")):
            with self.subTest(entry=entry), self.assertRaises(ValueError):
                self.resolve([entry], [], path=self.path)

    def test_missing_or_unexecutable_program_skipped(self):
        """宿主上找不到（或不可执行）的程序只跳过，不影响其它条目"""
        programs = self.resolve(["nope-xyz", "noexec", "tool"], [], path=self.path)
        self.assertEqual(programs.commands, ("tool",))

    def test_builtin_shadowed_name_skipped(self):
        """与 mirage 内置命令同名的条目注册了也会被内置实现遮蔽，直接跳过

        兼作 canary：mirage 升级后内部常量路径若变动，`_mirage_reserved` 会静默
        退化成"不冲突"，这里最先报出来。
        """
        programs = self.resolve(["sleep", "time", "tool"], [], path=self.path)
        self.assertEqual(programs.commands, ("tool",))

    def test_duplicate_names_registered_once(self):
        programs = self.resolve(["tool", str(self.bin_dir / "tool")], [], path=self.path)
        self.assertEqual(programs.commands, ("tool",))

    def test_readable_entries(self):
        """host_readable 接受文件与目录；不存在的跳过；相对路径报错"""
        lib = self.host["lib"]
        programs = self.resolve(
            [],
            [str(lib), str(lib / "resource.txt"), str(lib / "missing")],
            path=self.path,
        )
        self.assertEqual(programs.readable, (str(lib), str(lib / "resource.txt")))
        with self.assertRaises(ValueError):
            self.resolve([], ["opt/prog/lib"], path=self.path)

    def test_bot_root_is_repository_root(self):
        """bot 根由本文件位置推出（<根>/kanade_bot/plugins/chat/agent/sandbox/）"""
        host_env = sys.modules["kchat.agent.sandbox.host_env"]
        self.assertEqual(host_env.bot_root(), REPO_ROOT.resolve())

    def test_bot_directory_cannot_be_granted(self):
        """授权不能覆盖 bot 自身目录（密钥与会话记录所在）：祖先、自身、子孙都拒绝"""
        fake_bot = self.root / "bot"
        _write_script(fake_bot / "tool.sh", "")
        host_env = sys.modules["kchat.agent.sandbox.host_env"]
        original = host_env.bot_root
        host_env.bot_root = lambda: fake_bot
        try:
            for target in (self.root, fake_bot, fake_bot / "data"):
                with self.subTest(target=target), self.assertRaises(ValueError):
                    self.resolve([], [str(target)], path=self.path)
            with self.assertRaises(ValueError):
                self.resolve([str(fake_bot / "tool.sh")], [], path=self.path)
            # 与 bot 目录不相交的路径正常放行
            self.assertEqual(
                self.resolve([], [str(self.host["lib"])], path=self.path).readable,
                (str(self.host["lib"]),),
            )
        finally:
            host_env.bot_root = original
        with self.assertRaises(ValueError):
            self.resolve([], [str(REPO_ROOT)], path=self.path)


# ===== 运行时配置与 PATH（纯单元，无需 sandlock） =====


class HostProgramsRuntimeConfigTest(unittest.TestCase):
    def setUp(self):
        self.module = _load_sandbox_module()

    def test_runtime_config_grants_host_paths(self):
        programs = self.module.HostPrograms(
            programs=(self.module.HostProgram("hello", "/opt/prog/bin/hello"),),
            readable=("/opt/prog/lib",),
        )
        config = self.module.sandbox_runtime_config(Path("/tmp/ws"), None, (), programs)
        self.assertEqual(config.fs_readable, ("/tmp/ws", "/opt/prog/lib", "/opt/prog/bin/hello"))
        # 空设备可写（2>/dev/null、subprocess.DEVNULL），其余只有工作区可写
        self.assertEqual(config.fs_writable, ("/tmp/ws", "/dev/null"))
        # venv 之前沙箱 PATH 只有 venv bin：宿主程序目录不能提前出现
        self.assertEqual(config.env["PATH"], "/tmp/ws/.venv/bin")

    def test_runtime_config_without_host_programs(self):
        config = self.module.sandbox_runtime_config(Path("/tmp/ws"), None)
        self.assertEqual(config.fs_readable, ("/tmp/ws",))

    def test_sandbox_path_order(self):
        """venv 之后的 PATH：venv bin → 宿主程序目录 → 系统目录，重复的目录去重"""
        path = self.module.sandbox_path(Path("/tmp/ws"), ("/opt/prog/bin", "/usr/bin"))
        self.assertEqual(path, "/tmp/ws/.venv/bin:/opt/prog/bin:/usr/bin:/bin")
        self.assertEqual(
            self.module.sandbox_path(Path("/tmp/ws")), "/tmp/ws/.venv/bin:/usr/bin:/bin"
        )

    def test_runtime_rewrites_only_registered_names(self):
        """argv[0] 只对已注册的命令名改写成真实路径，其余原样交给 sandlock"""
        from mirage.runtime.sandlock import SandlockRuntime

        captured: list[list[str]] = []

        async def fake_run_process(self, engine, paths, texts, ctx, output, errors):
            captured.append(list(texts))
            return "result"

        original = SandlockRuntime.run_process
        SandlockRuntime.run_process = fake_run_process  # type: ignore[assignment, method-assign]
        try:
            runtime = self.module.HostCommandRuntime(
                real_paths={"hello": "/opt/prog/bin/hello"},
                captures=("python3", "hello"),
                config=None,
            )
            for argv in (["hello", "-x", "a b"], ["python3", "-V"]):
                result = asyncio.run(runtime.run_process(None, [], argv, None, None, None))
        finally:
            SandlockRuntime.run_process = original  # type: ignore[method-assign]
        self.assertEqual(result, "result")
        self.assertEqual(captured, [["/opt/prog/bin/hello", "-x", "a b"], ["python3", "-V"]])


# ===== 端到端：真实 sandlock 受限进程里的宿主程序直调 =====


@pytest.mark.skipif(not HAVE_SANDLOCK, reason="sandlock CLI 未安装")
class HostProgramsSandboxTest(unittest.IsolatedAsyncioTestCase):
    """注册的宿主命令在 venv 创建前后都能直调，且仍受沙箱约束"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.host = _build_fake_host(self.root / "host")
        self.module = _load_sandbox_module(self.root / "ws")
        cfg = self.module.cfg.sandbox
        # 裸名 hello 不在宿主 PATH 上：两个条目都用绝对路径，一个直指真实文件、一个经符号链接
        cfg.host_commands = [str(self.host["hello"]), str(self.host["link"])]
        cfg.host_readable = [str(self.host["lib"])]

    async def asyncSetUp(self):
        self.mgr = _make_manager(self.module, self.root / "ws")
        try:
            self.mgr._check_uv()  # 解析 uv 与解释器目录（正常由启动钩子执行）
        except self.module.UvUnavailableError as e:
            self.skipTest(f"uv 不可用: {e}")
        self.mgr._resolve_host_python()
        self.mgr._resolve_host_programs()
        self.session = await self.mgr.create("host")

    async def asyncTearDown(self):
        await self.session.close()

    async def test_registered_commands_run_before_venv(self):
        """venv 创建之前就能直接调用；链接条目也落到同一个真实文件"""
        for name in ("hello", "greet"):
            result = await self.session.backend.run(name, shell=True)
            self.assertEqual(result.exit_code, 0, result.stdout + result.stderr)
            self.assertIn("hi from hello", result.stdout)

    async def test_child_path_before_venv_excludes_host_dirs(self):
        """venv 之前宿主程序目录不进沙箱 PATH：直调成功靠的是按绝对路径执行"""
        result = await self.session.backend.run("hello", shell=True)
        self.assertIn(f"path={self.session.venv_bin_dir}\n", result.stdout)
        result = await self.session.backend.run("python3 -V", shell=True)
        self.assertNotEqual(result.exit_code, 0)

    async def test_direct_call_stays_sandboxed(self):
        """直调的宿主程序仍受 Landlock 约束：未授权的宿主文件读不到，授权的可读"""
        result = await self.session.backend.run("hello", shell=True)
        self.assertEqual(result.exit_code, 0, result.stdout + result.stderr)
        self.assertIn("secret: denied", result.stdout)
        self.assertIn("resource: readable", result.stdout)

    async def test_runtime_grants_and_captures(self):
        """命令名进 captures；只读授权的是真实文件与 host_readable，不含链接和整个目录"""
        runtime = self.mgr._build_runtime(self.session.workspace_dir)
        self.assertEqual(runtime.captures, ("python3", "python", "hello", "greet"))
        self.assertIn(str(self.host["hello"]), runtime.config.fs_readable)
        self.assertIn(str(self.host["lib"]), runtime.config.fs_readable)
        self.assertNotIn(str(self.host["link"]), runtime.config.fs_readable)
        self.assertNotIn(str(self.host["bin"]), runtime.config.fs_readable)

    async def test_unregistered_neighbor_stays_unreachable(self):
        """同目录未注册的程序：直接敲是 127；进了 PATH 也不等于能执行"""
        result = await self.session.backend.run("helper", shell=True)
        self.assertEqual(result.exit_code, 127)
        await self.session.setup_venv()
        helper = str(self.host["helper"])
        probe = (
            "import subprocess\n"
            f"for argv in (['helper'], [{helper!r}], ['hello']):\n"
            "    try:\n"
            "        r = subprocess.run(argv, capture_output=True, text=True)\n"
            "        print(argv, '->', 'rc=' + str(r.returncode), r.stdout.splitlines()[:1])\n"
            "    except OSError as e:\n"
            "        print(argv, '->', f'OSError errno={e.errno}')\n"
        )
        await self.session.write(Path("probe.py"), BytesIO(probe.encode()))
        result = await self.session.backend.run("python3 probe.py", shell=True)
        self.assertEqual(result.exit_code, 0, result.stdout + result.stderr)
        self.assertIn("['helper'] -> OSError errno=13", result.stdout)
        self.assertIn(f"[{helper!r}] -> OSError errno=13", result.stdout)
        self.assertIn("['hello'] -> rc=0 ['hi from hello']", result.stdout)

    async def test_path_after_venv_keeps_host_dirs(self):
        """venv 之后的 PATH：venv bin → 宿主程序目录 → 系统目录；python3 仍解析到 venv"""
        await self.session.setup_venv()
        result = await self.session.backend.run("echo $PATH", shell=True)
        expected = ":".join(
            [str(self.session.venv_bin_dir), str(self.host["bin"]), "/usr/bin", "/bin"]
        )
        self.assertEqual(result.stdout.strip(), expected)
        result = await self.session.backend.run(
            "python3 -c 'import sys; print(sys.executable)'", shell=True
        )
        self.assertEqual(result.exit_code, 0, result.stdout + result.stderr)
        self.assertIn(".venv", result.stdout)

    async def test_null_device_is_writable(self):
        """`/dev/null` 可写：shell 重定向与 subprocess.DEVNULL 这些惯用法在沙箱里照常可用"""
        await self.session.setup_venv()
        result = await self.session.backend.run(
            'python3 -c \'import os, subprocess; open(os.devnull, "w").close(); '
            'subprocess.run(["true"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); '
            'print("null-ok")\'',
            shell=True,
        )
        self.assertEqual(result.exit_code, 0, result.stdout + result.stderr)
        self.assertIn("null-ok", result.stdout)


if __name__ == "__main__":
    unittest.main()
