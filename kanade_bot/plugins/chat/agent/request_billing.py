"""按请求结算：每个模型请求完成时，把该请求「本轮新增」的用量交给 `deps.on_usage`

计费口径：只收本轮新进入上下文的内容——用户这条消息与 run 内的工具返回
（输入侧）、本轮全部输出（含 reasoning）。历史消息、系统提示词、工具
schema、压缩摘要无论前缀缓存是否命中都不计费，`cache_read_tokens` 不参与
计算。

某个请求的「新增输入」无法从 usage 直接读出（`input_tokens` 是整段上下文），
按下面三级公式取值，取到即停：

1. **run 内差分**（本 run 已有完成的请求）：
   `input_k − input_{k−1} − output_{k−1}`。两次请求之间上下文只多了上一响应
   与其后的工具返回，提供方报的数字相减即精确的新增（消息框架开销如实
   计入）。差分为负说明中间发生过压缩、历史被改写，转 2。
2. **锚定法**（历史里最近一个带 usage 的响应与本次响应出自同一模型）：
   `input_k − estimate_context_tokens(历史)`。锚点响应的 input+output 就是其
   请求之后的上下文大小（系统提示词、工具 schema、历史全部内含），相减后
   它们自然抵消。锚点判定复用 `estimate_context_tokens` 自己的实现：必须与
   它认同一个锚点，否则减数与被减数口径不一。
3. **字符估算**（无锚点：新会话首条、摘要压缩后首条；或换过模型）：只估
   当前这条请求消息（harness 字符启发式，图片按张）。系统提示词与历史同样
   不计，代价是用户消息本身按估算计（CJK 偏高约 1.6×）。

第 2 级里，锚点响应若不含思考部件却报了 reasoning 用量（思考被删除思考档
剥离，或提供方本就不回传），其 output 不会随后续请求重发，先从基线扣掉。

设计背景与实测数据见 `AGENT_DESIGN.md` §5。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from pydantic_ai import ModelRequestContext, ModelResponse, RunContext, RunUsage
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import (
    BaseToolCallPart,
    BinaryContent,
    ModelMessage,
    TextPart,
    ThinkingPart,
)
from pydantic_ai.usage import RequestUsage
from pydantic_ai_harness.compaction import estimate_context_tokens, estimate_token_count

try:
    # 私有入口：pydantic-ai 没有公开的锚点查询（harness 的 estimate_context_tokens
    # 只是对它的再导出），而第 2 级必须与它认同一个锚点。升级后若改名/搬走，这里
    # 退化为 None，第 2 级整体停用、恒走第 3 级（历史照旧不计费，只是首请求按
    # 估算）；tests/chat/test_request_billing.py 的入口检查用例会在升级时报出
    from pydantic_ai._token_estimate import (  # type: ignore[reportPrivateImportUsage]
        _latest_usage_anchor as _harness_usage_anchor,
    )
except ImportError:  # pragma: no cover - 仅在依赖升级后触发
    _harness_usage_anchor = None  # type: ignore[assignment]

IMAGE_TOKEN_ESTIMATE = 1024
"""第 3 级估算时每张图片的 token 数

与 `history.budget.IMAGE_TOKEN_ESTIMATE` 同值；本模块刻意不依赖项目内其它
模块，便于按文件独立加载做单测。
"""


def has_output(response: ModelResponse) -> bool:
    """模型响应是否带有产出（非空白文本，或工具调用）

    与 pydantic-ai 判定空响应的口径一致：无部件、空文本、仅思考都算没有产出。
    """
    return any(
        isinstance(part, BaseToolCallPart)
        or (isinstance(part, TextPart) and bool(part.content.strip()))
        for part in response.parts
    )


def _unresent_reasoning(anchor: ModelResponse) -> int:
    """锚点响应里不会随后续请求重发的 reasoning token 数

    锚点的 input+output 等于其请求之后的上下文大小，前提是响应内容会全部
    随下一次请求重发。响应不含 `ThinkingPart` 却报了 reasoning 用量时（思考
    已被删除思考档剥离，或提供方本就不回传），这部分 output 不在后续请求
    里，要从基线扣掉。
    """
    if any(isinstance(part, ThinkingPart) for part in anchor.parts):
        return 0
    usage = anchor.usage
    return max(0, usage.output_reasoning_tokens or usage.details.get("reasoning_tokens", 0))


def _image_count(message: ModelMessage) -> int:
    """单条消息里的图片数量（用户图片与工具返回的图片都按张计）"""
    count = 0
    for part in getattr(message, "parts", ()):
        content = getattr(part, "content", None)
        if isinstance(content, BinaryContent):
            count += content.is_image
        elif isinstance(content, list):
            count += sum(1 for item in content if isinstance(item, BinaryContent) and item.is_image)
    return count


def estimate_message_tokens(
    message: ModelMessage, *, image_tokens_per_image: int = IMAGE_TOKEN_ESTIMATE
) -> int:
    """第 3 级估算：单条请求消息的 token 数（harness 字符启发式 + 图片按张）"""
    return estimate_token_count([message]) + _image_count(message) * image_tokens_per_image


def new_input_tokens(
    sent: Sequence[ModelMessage],
    response: ModelResponse,
    prev: tuple[int, int] | None,
    *,
    image_tokens_per_image: int = IMAGE_TOKEN_ESTIMATE,
) -> int:
    """本次请求「本轮新增」的输入 token 数（三级公式见模块 docstring）

    :param sent: 本次请求实际发送的消息列表（历史 + 当前请求消息，后者在末尾）
    :param response: 本次请求的响应（取其 usage 与 model_name）
    :param prev: 本 run 内上一个已完成请求的 (input_tokens, output_tokens)；
        `None` 表示本请求是 run 的第一个请求
    :param image_tokens_per_image: 第 3 级估算时每张图片的 token 数
    """
    if not sent:
        return 0
    usage: RequestUsage = response.usage
    if not usage.input_tokens:
        # 提供方未回报输入用量：无从拆分，按 0 计（输出照常结算）
        return 0

    if prev is not None and prev[0] > 0:
        delta = usage.input_tokens - prev[0] - prev[1]
        if delta >= 0:
            return delta

    history = sent[:-1]
    if _harness_usage_anchor is not None:
        anchored = _harness_usage_anchor(history)
        if anchored is not None and anchored[1].model_name == response.model_name:
            baseline = estimate_context_tokens(history) - _unresent_reasoning(anchored[1])
            return max(0, usage.input_tokens - baseline)

    return estimate_message_tokens(sent[-1], image_tokens_per_image=image_tokens_per_image)


class RequestBillingCapability(AbstractCapability[Any]):
    """按请求结算：每个模型请求完成时，把该请求本轮新增的usage交给 `deps.on_usage`

    交给回调的是**可计费用量**：`input_tokens` 已是本轮新增输入（见
    `new_input_tokens`），`cache_read_tokens` 恒为 0，输出为该响应的全部输出
    token（含 reasoning）。

    结算单位是单个模型请求（HTTP 请求粒度）：工具调用后的后续请求、截断续写、
    框架重发各算一次。请求完成即结算，之后轮次异常或被中断也不回滚。

    不结算的请求：
    - 空响应（没有文本也没有工具调用，见 `has_output`）：模型没有给出任何产出
    - 未完成的请求：轮次异常或中断时在途，框架不触发钩子
    - 不计费的运行：`deps.on_usage` 为 `None`（主动回复）

    run 内应急压缩的摘要请求不经过本钩子（其用量只并入运行总 usage），也不在
    此补收：它的输入全是历史、输出是压缩摘要，都不是本轮对话的内容。

    钩子由框架侧任务驱动：消费方在收到某请求的最后一个事件后同一步内就离开
    事件流（投递立刻失败），该请求的钩子被取消、不结算。
    """

    def __init__(self, *, image_tokens_per_image: int = IMAGE_TOKEN_ESTIMATE):
        self.image_tokens_per_image = image_tokens_per_image

    async def before_run(self, ctx: RunContext[Any]) -> None:
        if getattr(ctx.deps, "on_usage", None) is not None:
            # 差分只在本 run 内有意义：续写/空响应重发各开新 run，开始前清掉上一 run 的指针
            ctx.deps.prev_request_usage = None

    async def after_model_request(
        self,
        ctx: RunContext[Any],
        *,
        request_context: ModelRequestContext,
        response: ModelResponse,
    ) -> ModelResponse:
        deps = ctx.deps
        bill = getattr(deps, "on_usage", None)
        if bill is None:
            return response

        usage = response.usage
        new_input = new_input_tokens(
            request_context.messages,
            response,
            getattr(deps, "prev_request_usage", None),
            image_tokens_per_image=self.image_tokens_per_image,
        )
        # 空响应不结算，但提供方确实处理了这次请求、上下文随之增长：指针照常前移
        deps.prev_request_usage = (usage.input_tokens, usage.output_tokens)

        if has_output(response):
            bill(
                RunUsage(
                    input_tokens=new_input,
                    output_tokens=usage.output_tokens,
                    details=dict(usage.details),
                )
            )
        return response
