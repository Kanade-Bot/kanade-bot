"""按请求结算 capability 的单元测试

被测模块无项目内依赖（仅 pydantic_ai），按文件独立加载，避开
`kanade_bot.plugins.chat` 包 `__init__` 连带启动 nonebot 插件运行时。
端到端行为（经 `ChatSession` 的逐请求回调、capability 挂载顺序、异常与中断）见
`test_pai_agent.py::RequestBillingTest`。
"""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

from pydantic_ai import ModelResponse, RunUsage, TextPart, ThinkingPart
from pydantic_ai.messages import NativeToolCallPart, ToolCallPart
from pydantic_ai.usage import RequestUsage

REPO_ROOT = Path(__file__).parents[2]
MODULE_PATH = REPO_ROOT / "kanade_bot/plugins/chat/agent/request_billing.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("kchat_request_billing", MODULE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


rb = _load_module()


def resp(*parts, input_tokens: int = 100, output_tokens: int = 10) -> ModelResponse:
    """以给定部件构造响应，并带上指定的usage"""
    return ModelResponse(
        parts=list(parts),
        usage=RequestUsage(input_tokens=input_tokens, output_tokens=output_tokens),
    )


def text(content: str = "hi") -> TextPart:
    return TextPart(content=content)


def tool(call_id: str = "c1") -> ToolCallPart:
    return ToolCallPart(tool_name="t", args={"i": 1}, tool_call_id=call_id)


class Registry:
    """首请求免费名额登记器的最小替身：只被查询，不被结算侧兑现"""

    def __init__(self, *armed: str):
        self.armed = set(armed)
        self.asked: list[str] = []

    def is_armed(self, session_id: str) -> bool:
        self.asked.append(session_id)
        return session_id in self.armed


def make_ctx(
    *,
    on_usage=None,
    usage: RunUsage | None = None,
    session_id: str = "g1",
) -> SimpleNamespace:
    """构造最小 ctx 桩：capability 只读写 deps 的这几个槽位"""
    deps = SimpleNamespace(
        session_info=SimpleNamespace(session_id=session_id),
        on_usage=on_usage,
        response_usage=RunUsage(),
    )
    return SimpleNamespace(deps=deps, usage=usage if usage is not None else RunUsage())


class RequestBillingCapabilityTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.registry = Registry()
        self.cap = rb.RequestBillingCapability(self.registry)
        self.billed: list[RunUsage] = []
        self.bill = self.billed.append

    async def _after_model(self, ctx, response):
        return await self.cap.after_model_request(ctx, request_context=None, response=response)

    def _tuples(self) -> list[tuple[int, int]]:
        return [(u.input_tokens, u.output_tokens) for u in self.billed]

    async def test_text_response_is_billed_with_its_usage(self):
        """有文本的请求：按该次请求的usage结算，响应原样放行"""
        ctx = make_ctx(on_usage=self.bill)
        response = resp(text(), input_tokens=500, output_tokens=20)
        self.assertIs(await self._after_model(ctx, response), response)
        self.assertEqual(self._tuples(), [(500, 20)])

    async def test_each_request_settled_separately(self):
        """工具调用与最终文本是两次请求：各结算一次，工具调用那次的usage不与后续请求合并"""
        ctx = make_ctx(on_usage=self.bill)
        await self._after_model(ctx, resp(tool(), input_tokens=500, output_tokens=3))
        await self._after_model(ctx, resp(text(), input_tokens=600, output_tokens=1))
        self.assertEqual(self._tuples(), [(500, 3), (600, 1)])

    async def test_tool_calls_count_as_output(self):
        """没有文本、只有工具调用（含原生工具）的请求同样结算"""
        ctx = make_ctx(on_usage=self.bill)
        await self._after_model(ctx, resp(tool("n1")))
        await self._after_model(
            ctx,
            resp(
                NativeToolCallPart(tool_name="tool_search", args={"query": "x"}, tool_call_id="n2"),
                input_tokens=200,
            ),
        )
        self.assertEqual(self._tuples(), [(100, 10), (200, 10)])

    async def test_empty_responses_are_not_billed(self):
        """空响应（无部件 / 空白文本 / 仅思考）没有产出，不结算"""
        ctx = make_ctx(on_usage=self.bill)
        for response in (
            ModelResponse(parts=[]),
            resp(text("   ")),
            resp(ThinkingPart(content="思考中")),
        ):
            await self._after_model(ctx, response)
        self.assertEqual(self.billed, [])

    async def test_empty_response_counts_toward_response_usage(self):
        """空响应不结算，但usage计入响应累计：不会被当成「不经钩子的用量」在after_run补收"""
        ctx = make_ctx(on_usage=self.bill)
        await self._after_model(ctx, resp(text(""), input_tokens=800, output_tokens=0))
        ctx.usage = RunUsage(input_tokens=800)  # 运行总usage只含这条空响应
        await self.cap.after_run(ctx, result=None)
        self.assertEqual(self.billed, [])

    async def test_armed_free_request_is_skipped_and_quota_kept(self):
        """名额已登记：该请求不结算；结算侧只查询、不兑现，名额留给登记器的钩子"""
        self.registry.armed.add("g1")
        ctx = make_ctx(on_usage=self.bill)
        await self._after_model(ctx, resp(text(), input_tokens=500))
        self.assertEqual(self.billed, [])
        self.assertEqual(self.registry.asked, ["g1"])
        self.assertTrue(self.registry.is_armed("g1"), "结算侧不应消耗名额")

        self.registry.armed.clear()  # 登记器已兑现：同一轮的后续请求正常结算
        await self._after_model(ctx, resp(text(), input_tokens=300))
        self.assertEqual(self._tuples(), [(300, 10)])

    async def test_unbilled_run_is_noop(self):
        """deps.on_usage 为 None（主动回复）：不结算，也不查询名额、不累计响应usage"""
        ctx = make_ctx(on_usage=None)
        response = resp(text(), input_tokens=500)
        self.assertIs(await self._after_model(ctx, response), response)
        self.assertIs(await self.cap.after_run(ctx, result=response), response)
        self.assertEqual(self.billed, [])
        self.assertEqual(ctx.deps.response_usage.input_tokens, 0)
        self.assertEqual(self.registry.asked, [])

    async def test_foreign_deps_is_noop(self):
        """deps 没有结算槽位（非聊天 agent 场景）：原样放行"""
        ctx = SimpleNamespace(deps=SimpleNamespace(), usage=RunUsage(input_tokens=100))
        response = resp(text())
        self.assertIs(await self._after_model(ctx, response), response)
        self.assertIs(await self.cap.after_run(ctx, result=response), response)

    async def test_after_run_settles_usage_not_from_model_responses(self):
        """run内应急压缩的摘要用量只并入运行总usage：after_run把差额合并成一笔结算"""
        ctx = make_ctx(on_usage=self.bill)
        await self._after_model(ctx, resp(text(), input_tokens=600, output_tokens=20))
        await self._after_model(ctx, resp(text(), input_tokens=400, output_tokens=5))
        ctx.usage = RunUsage(input_tokens=2100, output_tokens=50)  # 另含摘要请求 1100 / 25
        sentinel = object()
        self.assertIs(await self.cap.after_run(ctx, result=sentinel), sentinel)
        self.assertEqual(self._tuples(), [(600, 20), (400, 5), (1100, 25)])

    async def test_after_run_without_extra_usage_settles_nothing(self):
        """运行总usage全部来自已逐请求结算的响应：after_run不再产生结算"""
        ctx = make_ctx(on_usage=self.bill)
        await self._after_model(ctx, resp(text(), input_tokens=600, output_tokens=10))
        ctx.usage = RunUsage(input_tokens=600, output_tokens=10)
        await self.cap.after_run(ctx, result=None)
        self.assertEqual(self._tuples(), [(600, 10)])

    async def test_before_run_resets_response_usage_per_run(self):
        """续写/重发各开一个新run：响应累计逐run清零，否则上个run的响应会让本run的差额算成负数"""
        ctx = make_ctx(on_usage=self.bill)
        await self.cap.before_run(ctx)
        await self._after_model(ctx, resp(text(), input_tokens=600, output_tokens=10))
        ctx.usage = RunUsage(input_tokens=600, output_tokens=10)
        await self.cap.after_run(ctx, result=None)

        await self.cap.before_run(ctx)
        await self._after_model(ctx, resp(text(), input_tokens=300, output_tokens=4))
        ctx.usage = RunUsage(input_tokens=1400, output_tokens=14)  # 本run另含摘要 1100 / 10
        await self.cap.after_run(ctx, result=None)
        self.assertEqual(self._tuples(), [(600, 10), (300, 4), (1100, 10)])

    def test_has_output_matches_framework_empty_response_notion(self):
        self.assertTrue(rb.has_output(resp(text("回答"))))
        self.assertTrue(rb.has_output(resp(tool())))
        self.assertFalse(rb.has_output(ModelResponse(parts=[])))
        self.assertFalse(rb.has_output(resp(text("\n\t"))))
        self.assertFalse(rb.has_output(resp(ThinkingPart(content="只思考"))))


if __name__ == "__main__":
    unittest.main()
