"""沙箱工作区：mirage 官方 backend 的工作区根绑定与 capability 分发"""

import posixpath
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from mirage import Workspace
from mirage.agents.pydantic_ai import MirageWorkspaceBackend
from mirage.commands.config import Context
from mirage.runtime.sandlock import SandlockConfig, SandlockRuntime
from mirage.runtime.types import OutputFn, RunResult
from mirage.types import PathSpec
from pydantic_ai import RunContext
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.tools import AgentDepsT
from pydantic_ai.workspaces import WorkspaceBackend, WorkspaceRef

from ...config import cfg
from .host_env import SANDBOX_HOME_DIR, VENV_DIR, HostPrograms

if TYPE_CHECKING:
    from .session import SandboxSession


class KanadeWorkspace(MirageWorkspaceBackend):
    """mirage 官方 backend 的工作区根绑定版：相对路径统一挂到工作区根"""

    def __init__(self, workspace: Workspace, root: str, session_id: str | None = None) -> None:
        super().__init__(workspace, session_id)
        self._root = root

    def _bind(self, path: str) -> str:
        """相对路径挂到工作区根，绝对路径原样归一化"""
        if not path.startswith("/"):
            path = posixpath.join(self._root, path)
        return posixpath.normpath(path)

    async def read_bytes(self, path: str) -> bytes:
        return await super().read_bytes(self._bind(path))

    async def write_bytes(self, path: str, data: bytes) -> None:
        await super().write_bytes(self._bind(path), data)

    async def stat(self, path: str):
        return await super().stat(self._bind(path))

    async def list_dir(self, path: str):
        return await super().list_dir(self._bind(path))

    async def make_dir(self, path: str) -> None:
        await super().make_dir(self._bind(path))

    async def exists(self, path: str) -> bool:
        return await super().exists(self._bind(path))

    async def remove(self, path: str) -> None:
        await super().remove(self._bind(path))

    async def realpath(self, path: str) -> str:
        return await super().realpath(self._bind(path))


class HostCommandRuntime(SandlockRuntime):
    """沙箱运行时：已注册的宿主命令按真实文件路径执行

    venv 就位前沙箱 PATH 只有 venv bin（见 `sandbox_runtime_config`）：宿主程序目录
    和系统目录一样不能提前出现，否则其中的 python3 会抢在 venv 解释器之前被解析。
    所以宿主命令不走沙箱 PATH，交给 sandlock 前把命令名改写为启动时解析好的绝对
    路径（符号链接已解开，Landlock 授权落在同一个真实文件上）。
    """

    def __init__(
        self, *, real_paths: Mapping[str, str], captures: Sequence[str], config: SandlockConfig
    ) -> None:
        super().__init__(captures=captures, config=config)
        self._real_paths = dict(real_paths)

    async def run_process(
        self,
        engine: None,
        paths: list[PathSpec],
        texts: list[str],
        ctx: Context,
        output: OutputFn,
        errors: OutputFn,
    ) -> RunResult:
        argv = [self._real_paths.get(texts[0], texts[0]), *texts[1:]]
        return await super().run_process(engine, paths, argv, ctx, output, errors)


def sandbox_runtime_config(
    workspace_dir: Path,
    uv_python_dir: Path | None,
    font_dirs: tuple[str, ...] = (),
    host_programs: HostPrograms | None = None,
) -> SandlockConfig:
    """sandlock 受限子进程的统一授权与环境配置

    只授予工作区、uv 解释器目录、字体目录与配置的宿主程序路径，其余宿主路径一律拒绝。
    """
    readable = [str(workspace_dir)]
    if uv_python_dir is not None:
        readable.append(str(uv_python_dir))
    readable.extend(font_dirs)
    readable.extend((host_programs or HostPrograms()).fs_readable)
    sandbox_home = workspace_dir / SANDBOX_HOME_DIR
    return SandlockConfig(
        fs_readable=tuple(readable),
        # /dev/null 是空设备，写入即丢弃。Landlock 只认 inode，/dev 的只读授权不含写，
        # 不单独放开的话 `2>/dev/null`、subprocess.DEVNULL 这类惯用法在受限进程里全部 EACCES
        fs_writable=(str(workspace_dir), "/dev/null"),
        max_memory=cfg.sandbox.memory_limit,
        env={
            "PATH": str(workspace_dir / VENV_DIR / "bin"),
            "HOME": str(sandbox_home),
            "XDG_CACHE_HOME": str(sandbox_home / ".cache"),
            "XDG_CONFIG_HOME": str(sandbox_home / ".config"),
        },
    )


def sandbox_path(workspace_dir: Path, path_dirs: Sequence[str] = ()) -> str:
    """venv 就位后的沙箱 PATH：venv bin → 宿主程序目录 → 系统工具目录

    宿主程序目录与系统目录同一时机引入（venv 已在前位，`python3` 必然解析到 venv
    解释器）；venv 就位之前 PATH 只有 venv bin，宿主命令靠 `HostCommandRuntime`
    按绝对路径执行，不依赖 PATH。
    """
    venv_bin = str(workspace_dir / VENV_DIR / "bin")
    return ":".join(dict.fromkeys((venv_bin, *path_dirs, "/usr/bin", "/bin")))


class SandboxWorkspaceCapability(AbstractCapability[AgentDepsT]):
    """按运行时分发沙箱工作区的 capability"""

    def get_workspace(
        self, ctx: RunContext[AgentDepsT], *, ref: WorkspaceRef | None
    ) -> WorkspaceBackend | None:
        sandbox: SandboxSession | None = getattr(ctx.deps, "sandbox", None)
        if sandbox is None or sandbox.closed:
            return None
        return sandbox.backend
