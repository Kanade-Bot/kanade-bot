"""会话压缩：分层策略构造、压缩事件 mark 与轮末压缩落库"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal

from nonebot import logger
from pydantic_ai import (
    ModelMessage,
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelRequestContext,
    ModelResponse,
    ModelSettings,
    RunContext,
    SystemPromptPart,
)
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.exceptions import FallbackExceptionGroup, ModelAPIError, UnexpectedModelBehavior
from pydantic_ai.messages import CompactionPart, ThinkingPart, repair_messages
from pydantic_ai.models import Model, ModelRequestParameters
from pydantic_ai.models.test import TestModel
from pydantic_ai.usage import RunUsage
from pydantic_ai_harness import ClearToolResults, SummarizingCompaction
from pydantic_ai_harness.compaction import (
    DEFAULT_CONTEXT_WINDOW,
    compact_now,
    estimate_context_tokens,
    estimate_token_count,
    resolve_context_window,
)

# 摘要 metadata 标记常量：私有模块但带版本号（summary.v1），是 harness 官方
# 认定摘要的唯一标记；harness 若迁移路径会在升级时以 ImportError 显性暴露
from pydantic_ai_harness.compaction._summary import SUMMARY_METADATA_KEY

from kanade_bot.utils.session import SessionInfo

from ...config import CompactionConfig
from .blobs import blob_marker_messages
from .budget import (
    RequestBudgetCapability,
    context_safety_margin,
    estimate_message_list_bytes,
)

if TYPE_CHECKING:
    # 仅类型标注使用；运行时导入会造成 compaction 和 store 循环导入
    from .store import SessionStore

type CompactionStrategy = Literal["clear_tool_results", "remove_thinking", "summarizing"]

SUMMARY_FAILURES = (UnexpectedModelBehavior, ModelAPIError, FallbackExceptionGroup)
"""摘要档的模型侧故障：在线应急阀遇到时跳过而不中断轮次

与 harness 0.79 `TieredCompaction.skip_on` 的默认集一致——模型故障只结束这次
压缩；编程错误与用量限制不在其内，照常抛出。
"""


@dataclass
class CompactionMark:
    """压缩事件

    记录历史已按 (strategy, params) 压缩过"""

    strategy: CompactionStrategy
    """压缩策略"""

    params: dict[str, Any] = field(default_factory=dict)
    """压缩参数"""

    result: bytes | None = None
    """不可重放策略的产物，可重放策略为 None"""

    fingerprint: str = ""
    """参数指纹，用于检测配置漂移"""

    applied_at: float = 0.0
    """记录时间戳"""

    up_to_seq: int = -1
    """本条 mark 覆盖到 DB 的消息 seq（含）；-1 表示覆盖全部"""


def build_clear(params: CompactionConfig, *, online: bool) -> ClearToolResults:
    """构造旧清理档策略（迁移重放专用；重放时忽略 `min_clear_tokens`）

    harness ≥0.81 起策略只管「怎么压」：触发参数（`max_fraction` /
    `context_window`）传入即抛 `TypeError`，故不再传入。
    """

    return ClearToolResults(
        keep_pairs=params.keep_pairs,
        min_clear_tokens=params.min_clear_tokens if online else None,
    )


def build_clear_mark(params: CompactionConfig) -> CompactionMark:
    """按当前参数构造一条清理档 mark（迁移重放专用：存量 marks 补写与参数漂移后的全量重放）"""
    return CompactionMark(
        strategy="clear_tool_results",
        params=params.model_dump(),
        result=None,
        fingerprint=params.fingerprint(),
        applied_at=time.time(),
    )


@dataclass
class RemoveThinking:
    """删除思考档：移除历史中全部思考输出（`ThinkingPart`），其余内容原样保留

    推理模型的思考输出随 `reasoning_content` 字段在每次请求中重发，是长会话
    上下文的主要增长源之一。本策略是确定性 + 幂等的纯函数，mark 只存参数
    即可重放：

    - 用户输入、assistant 文本输出、工具调用/结果全部原样保留；
    - 含其它内容的响应仅摘除思考 part（消息位置不变，前缀缓存自首个
      被改写消息起失效——由触发阈值保证只在确有回收时执行）；
    - 仅含思考的响应整条删除（思考之外无任何保留物）；
    - 不设保留名额，最近一轮的思考同样删除；不适用于需要回放 signature
      才能续接工具链的签名思考（Anthropic / Gemini）。

    触发判断由调用方负责（`EscalatingCompaction` 的升级循环与恢复重放
    `apply_strategy` 都直接调用 `compact`）。本档刻意不实现 core 的
    `compact_history` 处理器契约：该契约要求产物携带一个模型可见的
    `CompactionPart`，并经 core 的压缩提交路径改写历史；零成本档不注入
    任何可见内容、消息位置不变，重放才能逐字节复现在线历史。选型背景
    （为何取代 `ClearToolResults`、签名思考为何不适用）见
    docs/agent_design/COMPACTION_DESIGN.md §2。
    """

    min_reclaim_tokens: int | None = field(default=None, kw_only=True)
    """在线清理收益下限：删除思考预计回收不足此 token 数则跳过

    仅在线路径生效；恢复重放（`online=False` 构造）恒为 None——mark
    记录的是「确实删除过」的事实，无条件重放。
    """

    def __post_init__(self) -> None:
        if self.min_reclaim_tokens is not None and self.min_reclaim_tokens < 0:
            raise ValueError("min_reclaim_tokens must be non-negative.")

    def compact(self, messages: list[ModelMessage]) -> list[ModelMessage]:
        """删除全部思考输出；无思考可删（或收益不足）时返回 `messages` 本身"""
        if not any(
            isinstance(part, ThinkingPart)
            for msg in messages
            if isinstance(msg, ModelResponse)
            for part in msg.parts
        ):
            return messages

        rebuilt: list[ModelMessage] = []
        for msg in messages:
            if not (
                isinstance(msg, ModelResponse)
                and any(isinstance(part, ThinkingPart) for part in msg.parts)
            ):
                rebuilt.append(msg)
                continue
            kept = [part for part in msg.parts if not isinstance(part, ThinkingPart)]
            if kept:
                # 保留响应消息本身：usage 锚点、finish_reason 等随之保留
                rebuilt.append(replace(msg, parts=kept))
            # 仅含思考的响应：整条删除
        if self.min_reclaim_tokens is not None:
            reclaimed = estimate_token_count(messages) - estimate_token_count(rebuilt)
            if reclaimed < self.min_reclaim_tokens:
                return messages
        return rebuilt


def build_remove_thinking(params: CompactionConfig, *, online: bool) -> RemoveThinking:
    """构造删除思考档策略（现行零成本档；恢复重放时忽略 `min_clear_tokens`）"""

    return RemoveThinking(min_reclaim_tokens=params.min_clear_tokens if online else None)


def build_remove_thinking_mark(params: CompactionConfig) -> CompactionMark:
    """按当前参数构造一条删除思考档 mark（重放结果与参数无关，参数仅随指纹口径记录）"""
    return CompactionMark(
        strategy="remove_thinking",
        params=params.model_dump(),
        result=None,
        fingerprint=params.fingerprint(),
        applied_at=time.time(),
    )


def _summary_prompt_template(params: CompactionConfig) -> str | None:
    """读入摘要档提示词模板文件；缺失或非法时返回 None（不覆盖，用 harness 默认）"""
    path = params.summary_prompt_file_path
    if not path.is_file():
        logger.warning(f"摘要档提示词文件不存在，使用 harness 默认模板：{path.absolute()}")
        return None
    template = path.read_text(encoding="utf-8")
    try:
        if not template.strip() or "{messages}" not in template:
            raise ValueError("模板为空或缺少 {messages} 占位符")
        template.format(messages="")  # 干跑校验：无其它未转义花括号
    except (KeyError, IndexError, ValueError) as e:
        logger.warning(f"摘要档提示词模板非法（{e}），已回退 harness 默认：{path}")
        return None
    return template


SUMMARY_OUTPUT_RESERVE_TOKENS = 16_384
"""未配置输出上限时，摘要请求为输出预留的 token 数

pydantic-ai-harness ≥ 0.78 按请求的 `max_tokens` 设置切分摘要输入
（`_summary_input_budget`：窗口 − `max_tokens` − 指令），这里只是它切分时
假定的预留值；真正发出的 `max_tokens` 由挂在摘要 Agent 上的
`RequestBudgetCapability`（`summary_request_budget`）逐请求收缩。
"""


def _summary_budget_window(
    params: CompactionConfig,
    base: ModelSettings | None,
    output_upper_tokens: int | None,
) -> int | None:
    """摘要请求预算所用的上下文窗口

    窗口已固化、且主模型设置与输出上限至少已知其一才算得出预算；否则返回
    `None`，调用方既不写输出预留也不挂逐请求预算。
    """
    window = params.context_window
    if window is None or (base is None and output_upper_tokens is None):
        return None
    return window


def summary_model_settings(
    params: CompactionConfig,
    base: ModelSettings | None,
    output_upper_tokens: int | None,
) -> ModelSettings | None:
    """摘要档的静态设置：继承主模型设置，并写明分块摘要切分输入时假定的输出预留

    必须是普通字典而非可调用对象：harness ≥ 1.1 把它当普通设置合并进嵌套
    摘要 Agent（`_scope_summary_settings`），可调用形态不再被求值；逐请求收缩
    `max_tokens` 与预算校验由 `summary_request_budget` 挂载的 capability 负责。
    """
    settings = ModelSettings(base or {})
    if (window := _summary_budget_window(params, base, output_upper_tokens)) is None:
        return settings or None

    # 未配置输出上限时不能缺省：harness 的兜底预留（8,192）低于请求时的安全
    # 余量，满块输入会被逐请求预算 capability 拒绝
    settings["max_tokens"] = output_upper_tokens or (
        context_safety_margin(window) + SUMMARY_OUTPUT_RESERVE_TOKENS
    )
    return settings


def summary_request_budget(
    params: CompactionConfig,
    base: ModelSettings | None,
    output_upper_tokens: int | None,
) -> RequestBudgetCapability | None:
    """摘要请求的逐请求预算：把 `max_tokens` 收缩到窗口内的可用输出，放不下时拒绝请求

    与主模型请求共用 `RequestBudgetCapability`，经
    `SummarizingCompaction.summarization_capabilities` 挂到嵌套摘要 Agent 上
    （外层 agent 的 capability 不在摘要请求上运行）。启用条件与
    `summary_model_settings` 写入 `max_tokens` 的条件一致：发出的
    `max_tokens = min(预留, 窗口 − 估算输入 − 安全余量)`，可用输出低于
    `MIN_OUTPUT_TOKENS` 时抛 `ContextBudgetError`，不发必败的请求。
    """
    if (window := _summary_budget_window(params, base, output_upper_tokens)) is None:
        return None
    return RequestBudgetCapability(
        context_window=window,
        output_upper_tokens=output_upper_tokens,
    )


def build_summary(
    params: CompactionConfig,
    *,
    model_settings: ModelSettings | None = None,
    output_upper_tokens: int | None = None,
) -> SummarizingCompaction:
    """构造摘要档策略（轮末、应急阀与手动压缩共用）

    harness ≥0.81 起策略不再自带触发（`max_fraction` 传入即抛 `TypeError`，
    何时压由调用方决定），也不再接受 `preserve_first_user_message`：首条
    用户消息与其余消息一同被摘要，与本项目此前显式设为 `False` 的行为一致。
    """
    # 模板文件缺失/非法时不覆盖提示词字段，回退 harness 默认
    prompt_kwargs: dict[str, Any] = {}
    if (template := _summary_prompt_template(params)) is not None:
        prompt_kwargs = {"summary_prompt": template}
    budget = summary_request_budget(params, model_settings, output_upper_tokens)
    return SummarizingCompaction(
        model=params.summary_model,
        keep_messages=params.summary_keep_messages,
        keep_user_messages=params.summary_keep_user_messages,
        model_settings=summary_model_settings(params, model_settings, output_upper_tokens),
        # harness ≥ 1.1 只把 model_settings 当普通字典合并，逐请求预算只能经此挂载
        summarization_capabilities=() if budget is None else (budget,),
        **prompt_kwargs,
    )


@dataclass
class EscalatingCompaction[AgentDepsT](AbstractCapability[AgentDepsT]):
    """分层压缩：先删除思考，仍超目标再摘要（本地实现，替代 harness `TieredCompaction`）

    harness ≥0.81 把「何时压缩」从策略里拿走：`TieredCompaction` 不再有
    `before_model_request` 触发，各档必须是产出 `CompactionPart` 的
    `compact_history` 处理器。本项目的零成本档不注入可见内容（见
    `RemoveThinking`），落库又需要压缩前后完整历史的快照，所以升级循环在
    本地实现，语义与 harness 0.79 的 `TieredCompaction` 一致：

    - `compact`：逐档执行，每档之前先看估算、之后重估，降到目标以内即停
      （首档亦受此约束：估算已达标就不动历史）。摘要档经
      `compact_now` 执行（`'manual'` 语义：产物必然应用；摘要失败默认抛出，
      在线应急阀传入 `tolerate_summary_failure` 改为跳过——模型故障只结束
      这次压缩，不结束轮次）；
    - `before_model_request`：仅当估算超过目标才触发，压缩结果同时写回
      持久历史与本次请求（与 harness 自家 `ClampOversizedMessages` 同一
      写法）。

    重估沿用 harness 的补偿口径：usage 锚点看不见对旧消息的改写，以
    「锚定基线 − 启发式口径的回收量」估算，并以产物自身的启发式计数为下限。
    """

    remove_thinking: RemoveThinking
    """零成本档"""

    summary: SummarizingCompaction | None
    """摘要档；`None` 表示不启用"""

    target_fraction: float
    """停止预算（上下文占用比例）"""

    context_window: int | None = field(default=None, kw_only=True)
    """窗口覆盖值；`None` 时按请求模型解析，解析不出回退 200k"""

    def target(self, model: Model | str) -> int:
        """停止预算的绝对 token 数"""
        window = self.context_window or resolve_context_window(model) or DEFAULT_CONTEXT_WINDOW
        return max(1, int(window * self.target_fraction))

    async def compact(
        self,
        messages: list[ModelMessage],
        *,
        model: Model,
        conversation_id: str | None = None,
        usage: RunUsage | None = None,
        model_request_parameters: ModelRequestParameters | None = None,
        tolerate_summary_failure: bool = False,
    ) -> list[ModelMessage]:
        """逐档升级直到估算降到目标以内；估算达标或无可压缩内容时返回 `messages` 本身

        `usage` 接收摘要请求的用量：`compact_now` 是独立的内嵌运行，用量
        不并入外层 run，需要时由调用方自行并入。`tolerate_summary_failure`
        为真时，摘要档遇上 `SUMMARY_FAILURES` 不抛出，保留此前各档的结果。
        """
        heuristic_baseline = estimate_token_count(messages)
        estimate = baseline = estimate_context_tokens(
            messages, model_request_parameters=model_request_parameters
        )
        current = messages
        target = self.target(model)
        # 每档之前先看估算：已降到目标以内就不再动历史（首档亦然）
        if estimate > target and (removed := self.remove_thinking.compact(current)) is not current:
            current = removed
            after = estimate_token_count(current)
            estimate = max(baseline - (heuristic_baseline - after), after)
        if self.summary is not None and estimate > target:
            source = compactable_history(current)
            try:
                summarized = await compact_now(
                    self.summary,
                    source,
                    model=model,
                    conversation_id=conversation_id,
                    usage=usage,
                )
            except SUMMARY_FAILURES as e:
                if not tolerate_summary_failure:
                    raise
                logger.warning(f"在线应急压缩的摘要档失败，保留零成本档结果继续本轮：{e}")
                return current
            if summarized is not source:
                current = summarized
        return current

    async def before_model_request(
        self,
        ctx: RunContext[AgentDepsT],
        request_context: ModelRequestContext,
    ) -> ModelRequestContext:
        messages = list(ctx.messages)
        if estimate_context_tokens(
            messages, model_request_parameters=request_context.model_request_parameters
        ) <= self.target(request_context.model):
            return request_context
        nested = RunUsage()
        compacted = await self.compact(
            messages,
            model=request_context.model,
            conversation_id=ctx.conversation_id,
            usage=nested,
            model_request_parameters=request_context.model_request_parameters,
            tolerate_summary_failure=True,
        )
        if compacted is messages:
            return request_context
        # 摘要请求的用量并入本轮：不经模型请求钩子，由按请求结算在 run 结束时合并成一笔
        ctx.usage.incr(nested)
        ctx.messages[:] = compacted
        return replace(request_context, messages=compacted)


def build_escalating(
    params: CompactionConfig,
    *,
    target_fraction: float,
    model_settings: ModelSettings | None = None,
    output_upper_tokens: int | None = None,
) -> EscalatingCompaction[Any]:
    """构造分层策略（在线应急阀与轮末压缩共用同一构造，保证两路行为一致）

    `min_clear_tokens` 等在线收益下限在这两路都生效；恢复重放不经此处
    （`apply_strategy` 以 `online=False` 构造，无条件重放）。
    """
    return EscalatingCompaction(
        remove_thinking=build_remove_thinking(params, online=True),
        summary=(
            build_summary(
                params,
                model_settings=model_settings,
                output_upper_tokens=output_upper_tokens,
            )
            if params.summary_target_fraction
            else None
        ),
        target_fraction=target_fraction,
        context_window=params.context_window,
    )


def build_summary_mark(params: CompactionConfig, result: list[ModelMessage]) -> CompactionMark:
    """按当前参数与摘要产物构造一条摘要档 mark（`up_to_seq` 由调用方填写）"""
    return CompactionMark(
        strategy="summarizing",
        params=params.model_dump(),
        result=ModelMessagesTypeAdapter.dump_json(result),
        fingerprint=params.fingerprint(),
        applied_at=time.time(),
    )


_SUMMARY_PREFIX = "Summary of previous conversation:\n\n"
"""旧版摘要 Part 的前缀（harness ≥0.64 改用 CompactionPart + metadata 标记）"""


def extract_summary(messages: list[ModelMessage]) -> str | None:
    """从压缩后的历史中取出摘要文本（手动压缩命令预览用），无摘要返回 None

    兼容两种形态：新版 `CompactionPart`（metadata 标记，harness ≥0.64）与
    旧版带前缀的 `SystemPromptPart`（历史库已落盘的摘要快照）。
    """
    for msg in messages:
        if not isinstance(msg, ModelRequest):
            continue
        for part in msg.parts:
            if (
                isinstance(part, CompactionPart)
                and part.metadata is not None
                and part.metadata.get(SUMMARY_METADATA_KEY) is True
            ):
                return str(part.content).strip() or None
            if isinstance(part, SystemPromptPart) and part.content.startswith(_SUMMARY_PREFIX):
                text = part.content.removeprefix(_SUMMARY_PREFIX)
                return text.strip() or None
    return None


async def apply_strategy(
    messages: list[ModelMessage],
    mark: CompactionMark,
    *,
    model: Model | str | None = None,
) -> list[ModelMessage]:
    """把一条压缩事件应用到消息列表上（参数一律取自 `mark.params`）"""
    params = CompactionConfig.model_validate(mark.params)

    if mark.result is not None:
        # 摘要档：LLM 非确定性，直接用存下来的产物，不重新生成
        return ModelMessagesTypeAdapter.validate_json(mark.result)

    # 可重放档：确定性 + 幂等的纯函数，按 mark 策略用记录参数重跑
    if mark.strategy == "remove_thinking":
        # 删除思考档（现行零成本档）：删除全部思考，重放结果与参数无关。
        # 直接调用本地纯函数，不经 compact_now——后者经 Agent.compact_history
        # 执行，会归一化相邻请求，与在线压缩写回的历史形态对不上
        return build_remove_thinking(params, online=False).compact(messages)
    # 清理工具调用档（旧零成本档）：仅存量 marks 迁移重放，新压缩不再产生。
    # harness ≥0.81 的 compact_now 经 Agent.compact_history 执行：相邻请求
    # 被合并，并在历史开头写入一条清理说明（CompactionPart）——幸存的清理档
    # mark 重放结果因此与升级前不同，相关会话的下次请求前缀缓存失效一次
    strategy = build_clear(params, online=False)
    return await compact_now(strategy, messages, model=model if model is not None else TestModel())


def messages_fingerprint(messages: list[ModelMessage]) -> bytes:
    """消息列表指纹（blob 标记形态序列化，见 SESSION_STORE_DESIGN.md §5）"""
    return ModelMessagesTypeAdapter.dump_json(blob_marker_messages(messages))


def _session_id_of(ctx: RunContext[Any]) -> str | None:
    """从 RunContext.deps 尽力取会话 ID（无法识别时返回 None）"""
    session_info: SessionInfo | None = getattr(ctx.deps, "session_info", None)
    return session_info.session_id if session_info else None


@dataclass
class CompactionEvent:
    """run 内一次在线压缩的前后快照"""

    pre: list[ModelMessage]
    """压缩发生前的完整历史（含本轮已产生的消息）"""

    post: list[ModelMessage]
    """压缩后的完整历史"""


@dataclass
class RecordingCompaction[AgentDepsT](AbstractCapability[AgentDepsT]):
    """包住分层压缩策略，按会话记录 run 内发生的每次压缩"""

    strategy: AbstractCapability[AgentDepsT]
    """在线压缩策略"""

    params: CompactionConfig
    """当前压缩参数"""

    events: dict[str, list[CompactionEvent]] = field(default_factory=dict)
    """会话 → 本 run 内的压缩事件"""

    on_compacted: Callable[[str], None] | None = field(default=None)
    """在线压缩实际发生时的回调（参数为会话ID）：重置/压缩后首请求免费的登记"""

    async def before_model_request(
        self,
        ctx: RunContext[AgentDepsT],
        request_context: ModelRequestContext,
    ) -> ModelRequestContext:
        session_id = _session_id_of(ctx)
        before = list(ctx.messages)
        result = await self.strategy.before_model_request(ctx, request_context)
        if session_id is not None and messages_fingerprint(before) != messages_fingerprint(
            list(ctx.messages)
        ):
            self.events.setdefault(session_id, []).append(
                CompactionEvent(pre=before, post=list(ctx.messages))
            )
            if self.on_compacted is not None:
                self.on_compacted(session_id)
        return result

    def take_events(self, session_id: str) -> list[CompactionEvent]:
        """取出并清空该会话本 run 内的压缩事件"""
        return self.events.pop(session_id, [])


def _common_prefix_len(a: list[ModelMessage], b: list[ModelMessage]) -> int:
    """两个消息列表的逐字节公共前缀长度"""
    n = min(len(a), len(b))
    for i in range(n):
        if messages_fingerprint([a[i]]) != messages_fingerprint([b[i]]):
            return i
    return n


async def persist_run(
    store: SessionStore,
    session_id: str,
    capability: RecordingCompaction[Any],
    base: list[ModelMessage],
    all_messages: list[ModelMessage],
    new_messages: list[ModelMessage],
) -> None:
    """把一次 run 的新增消息与压缩事件落库

    base: 本 run 开始时的历史；all_messages: run 结束时的完整历史；
    new_messages: `stream.new_messages()`（仅无压缩时可靠）。
    """
    events = capability.take_events(session_id)

    if not events:
        if new_messages:
            await store.append(session_id, new_messages)
        return

    # 1. 补写各事件压缩前尚未落库的消息，使 DB 行覆盖到最后一个 pre
    boundary: list[ModelMessage] = base
    rewritten = False
    for event in events:
        c = _common_prefix_len(boundary, event.pre)
        rewritten = rewritten or c < len(boundary)
        if pre_delta := event.pre[c:]:
            await store.append(session_id, pre_delta)
        boundary = event.pre

    # 2. mark 区间覆盖 post 及其后至 run 结束；尾部被 repair 改写时以改写后形态为准
    last_post = events[-1].post
    c_tail = _common_prefix_len(last_post, all_messages)
    rewritten = rewritten or c_tail < len(last_post)
    snapshot = all_messages[:c_tail]

    mark = build_summary_mark(capability.params, snapshot)
    if not rewritten and len(events) == 1:
        # 自验证：零成本档（删除思考）重放能复现快照则只存参数（零额外存储）
        candidate = build_remove_thinking_mark(capability.params)
        if messages_fingerprint(await apply_strategy(events[0].pre, candidate)) == (
            messages_fingerprint(snapshot)
        ):
            mark = candidate
    mark.up_to_seq = await store.count(session_id) - 1
    await store.add_compaction_mark(session_id, mark)
    logger.debug(
        f"会话{session_id}记录压缩事件：策略={mark.strategy}，"
        f"up_to_seq={mark.up_to_seq}，可重放={mark.result is None}"
    )

    # 3. 压缩后新产生的消息 → mark 之后的尾部行
    if tail := all_messages[c_tail:]:
        await store.append(session_id, tail)


def estimate_post_compaction_tokens(
    before: Sequence[ModelMessage],
    after: Sequence[ModelMessage],
    *,
    baseline: int | None = None,
) -> int:
    """压缩后历史的上下文估算（复刻 TieredCompaction 升级循环的回收补偿）

    ``estimate_context_tokens`` 锚定最近一次带 usage 的响应，而该响应位于摘要档
    保留尾部内、其 usage 度量的是压缩前的请求——压缩改写对锚点不可见，直接对
    压缩产物估算会得到与压缩前完全相同的数值。补偿方式与 harness 一致：锚定
    基线减去启发式口径的回收量；指令/工具定义等固定开销不计入回收，偏保守。
    """
    base = estimate_context_tokens(before) if baseline is None else baseline
    reclaimed = estimate_token_count(before) - estimate_token_count(after)
    return max(base - reclaimed, 0)


def compactable_history(messages: list[ModelMessage]) -> list[ModelMessage]:
    """整理成 `compact_now` 可接受的历史（无需整理时返回 `messages` 本身）

    harness ≥0.81 的 `compact_now` 经 `Agent.compact_history` 执行，拒绝以
    未处理工具调用结尾的历史（轮次在工具执行中被中断的形态），抛
    `UserError`。这里按框架下一轮请求前的同一规则补全合成返回，摘要才
    能进行；补全只存在于本次压缩的输入里，落库的是压缩产物快照。
    """
    last = messages[-1] if messages else None
    if isinstance(last, ModelResponse) and last.tool_calls:
        return repair_messages(list(messages))
    return messages


async def compact_by_message_list_budget(
    store: SessionStore,
    session_id: str,
    params: CompactionConfig,
    messages: list[ModelMessage],
    *,
    model: Model | str,
    model_settings: ModelSettings | None = None,
    output_upper_tokens: int | None = None,
    extra_bytes: int = 0,
) -> tuple[list[ModelMessage], dict[str, Any]] | None:
    """消息列表请求体超过字节预算时执行一次摘要级压缩

    `extra_bytes` 用于把尚未进入历史的当前轮用户内容计入预算；压缩只作用于
    已落库的 `messages`，返回 `(压缩后历史, 统计信息)`。未超预算、无可压缩
    内容或压缩前后无变化时返回 None。
    """
    budget = params.message_list_byte_budget
    if budget is None or not messages:
        return None

    before_bytes = estimate_message_list_bytes(messages) + extra_bytes
    if before_bytes <= budget:
        return None

    source = compactable_history(messages)
    compacted = await compact_now(
        build_summary(
            params,
            model_settings=model_settings,
            output_upper_tokens=output_upper_tokens,
        ),
        source,
        model=model,
        conversation_id=session_id,
    )
    if compacted is source or messages_fingerprint(compacted) == messages_fingerprint(source):
        return None

    mark = build_summary_mark(params, compacted)
    mark.up_to_seq = await store.count(session_id) - 1
    await store.add_compaction_mark(session_id, mark)

    after_bytes = estimate_message_list_bytes(compacted) + extra_bytes
    est_before = estimate_context_tokens(messages)
    info: dict[str, Any] = {
        "strategy": mark.strategy,
        "trigger": "bytes",
        "before": len(messages),
        "after": len(compacted),
        "request_bytes_before": before_bytes,
        "request_bytes_after": after_bytes,
        "tokens_before": est_before,
        "tokens_after": estimate_post_compaction_tokens(messages, compacted, baseline=est_before),
    }
    logger.info(
        f"会话{session_id}消息列表字节预算触发摘要压缩："
        f"{before_bytes / 1024 / 1024:.1f}MiB → {after_bytes / 1024 / 1024:.1f}MiB，"
        f"{len(messages)}条→{len(compacted)}条"
    )
    return compacted, info


async def compact_between_turns(
    store: SessionStore,
    session_id: str,
    params: CompactionConfig,
    messages: list[ModelMessage],
    *,
    model: Model | str,
    model_settings: ModelSettings | None = None,
    output_upper_tokens: int | None = None,
) -> dict[str, Any] | None:
    """轮末自动压缩：最终回复落库后、下一轮开始前执行（常规压缩唯一路径）

    消息列表字节预算与 token 比例闸门任一命中都会触发；未触发 / 窗口未固化返回 None。
    """
    if not messages:
        return None

    # 消息列表字节预算优先：它约束的是模型服务的请求体硬限制，token 闸门看不到图片字节
    if (
        byte_result := await compact_by_message_list_budget(
            store,
            session_id,
            params,
            messages,
            model=model,
            model_settings=model_settings,
            output_upper_tokens=output_upper_tokens,
        )
    ) is not None:
        return byte_result[1]

    if params.context_window is None:
        # 窗口未固化时比例闸门无从计算；应急阀仍会自行回退解析，此处保守跳过
        return None

    gate = params.summary_target_fraction or params.trigger_fraction
    est = estimate_context_tokens(messages)
    if est <= gate * params.context_window:
        return None

    strategy = build_escalating(
        params,
        target_fraction=gate,
        model_settings=model_settings,
        output_upper_tokens=output_upper_tokens,
    )
    compacted = await strategy.compact(messages, model=model, conversation_id=session_id)
    if compacted is messages or messages_fingerprint(compacted) == messages_fingerprint(messages):
        return None

    # mark 类型自验证（与 persist_run 同一判定）
    mark: CompactionMark = build_summary_mark(params, compacted)
    if messages_fingerprint(await apply_strategy(messages, build_remove_thinking_mark(params))) == (
        messages_fingerprint(compacted)
    ):
        mark = build_remove_thinking_mark(params)
    total = await store.count(session_id)
    mark.up_to_seq = total - 1
    await store.add_compaction_mark(session_id, mark)
    est_after = estimate_post_compaction_tokens(messages, compacted, baseline=est)
    logger.debug(
        f"会话{session_id}轮末压缩：策略={mark.strategy}，"
        f"{len(messages)}条→{len(compacted)}条，估算{est}→{est_after}tokens"
    )
    return {
        "strategy": mark.strategy,
        "before": len(messages),
        "after": len(compacted),
        "tokens_before": est,
        "tokens_after": est_after,
    }


class _NoopCapability(AbstractCapability[Any]):
    """在线压缩完全关闭时的空策略，使记录路径保持统一"""

    async def before_model_request(
        self,
        ctx: RunContext[Any],
        request_context: ModelRequestContext,
    ) -> ModelRequestContext:
        return request_context


def build_compaction_capability(
    params: CompactionConfig = CompactionConfig(),
    *,
    output_upper_tokens: int | None = None,
    model_settings: ModelSettings | None = None,
    on_compacted: Callable[[str], None] | None = None,
):
    """构造 run 内应急压缩 capability（仅防单轮内上下文暴涨击穿窗口）"""
    if params.online_valve_fraction is None:
        strategy: AbstractCapability[Any] = _NoopCapability()
        return RecordingCompaction(strategy=strategy, params=params, on_compacted=on_compacted)

    if params.online_valve_fraction is None:
        strategy: AbstractCapability[Any] = _NoopCapability()
    else:
        strategy = build_escalating(
            params,
            target_fraction=params.online_valve_fraction,
            model_settings=model_settings,
            output_upper_tokens=output_upper_tokens,
        )
    return RecordingCompaction(strategy=strategy, params=params, on_compacted=on_compacted)
