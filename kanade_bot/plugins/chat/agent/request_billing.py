"""按请求结算：每个模型请求完成时把该次请求的usage交给计费回调"""

from __future__ import annotations

from typing import Any, Protocol

from pydantic_ai import AgentRunResult, ModelRequestContext, ModelResponse, RunContext, RunUsage
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import BaseToolCallPart, TextPart


def has_output(response: ModelResponse) -> bool:
    """模型响应是否带有产出（非空白文本，或工具调用）

    与 pydantic-ai 判定空响应的口径一致：无部件、空文本、仅思考都算没有产出。
    """
    return any(
        isinstance(part, BaseToolCallPart)
        or (isinstance(part, TextPart) and bool(part.content.strip()))
        for part in response.parts
    )


class FreeRequestRegistry(Protocol):
    """首请求免费名额登记器（`FirstRequestFreeCapability`）供结算侧查询的接口"""

    def is_armed(self, session_id: str) -> bool: ...


class RequestBillingCapability(AbstractCapability[Any]):
    """按请求结算：每个模型请求完成时，把该次请求的usage交给 `deps.on_usage`

    结算单位是单个模型请求（HTTP 请求粒度）：工具调用后的后续请求、截断续写、
    框架重发各算一次。请求完成即结算，之后轮次异常或被中断也不回滚。

    不结算的请求：
    - 首请求免费名额兑现的那次请求（名额由 `registry` 提供）
    - 空响应（没有文本也没有工具调用，见 `has_output`）：模型没有给出任何产出
    - 未完成的请求：轮次异常或中断时在途，框架不触发钩子
    - 不计费的运行：`deps.on_usage` 为 `None`（主动回复）

    另有一类用量不经模型请求钩子、只并入运行总usage（run 内应急压缩的摘要
    请求）：在 `after_run` 里合并成一笔结算，否则逐请求结算会把它们漏掉。

    钩子由框架侧任务驱动：消费方在收到某请求的最后一个事件后同一步内就离开
    事件流（投递立刻失败），该请求的钩子被取消、不结算。

    挂载顺序：多个 capability 的 `after_model_request` 逆序执行（后挂载者先
    跑），本 capability 必须挂在名额登记器之后——先于 `FirstRequestFreeCapability`
    看到「已登记、尚未兑现」的名额，据此跳过即将被豁免的请求。
    `tests/chat/test_pai_agent.py::RequestBillingTest` 用真实 Agent 固定这一顺序。
    """

    def __init__(self, registry: FreeRequestRegistry):
        self._registry = registry

    async def before_run(self, ctx: RunContext[Any]) -> None:
        if getattr(ctx.deps, "on_usage", None) is not None:
            # 「运行总usage − 响应usage」只对当前 run 有意义，开始前清零
            ctx.deps.response_usage = RunUsage()

    async def after_model_request(
        self,
        ctx: RunContext[Any],
        *,
        request_context: ModelRequestContext,
        response: ModelResponse,
    ) -> ModelResponse:
        bill = getattr(ctx.deps, "on_usage", None)
        if bill is None:
            return response

        ctx.deps.response_usage.incr(response.usage)

        info = getattr(ctx.deps, "session_info", None)
        session_id = info.session_id if info is not None else None
        if session_id is not None and self._registry.is_armed(session_id):
            # 首请求免费：本请求即将被名额登记器豁免，不结算
            return response
        if has_output(response):
            bill(response.usage)
        return response

    async def after_run(
        self, ctx: RunContext[Any], *, result: AgentRunResult[Any]
    ) -> AgentRunResult[Any]:
        bill = getattr(ctx.deps, "on_usage", None)
        if bill is None:
            return result

        extra = ctx.usage - ctx.deps.response_usage
        if extra.input_tokens or extra.output_tokens:
            bill(extra)
        return result
