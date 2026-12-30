"""按请求结算 capability 的单元测试

被测模块无项目内依赖（仅 pydantic_ai / harness），按文件独立加载，避开
`kanade_bot.plugins.chat` 包 `__init__` 连带启动 nonebot 插件运行时。
端到端行为（经 `ChatSession` 的逐请求回调、异常与中断）见
`test_pai_agent.py::RequestBillingTest`。
"""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

from pydantic_ai import BinaryContent, ModelRequest, ModelResponse, RunUsage, TextPart, ThinkingPart
from pydantic_ai.messages import CompactionPart, ToolCallPart, ToolReturnPart, UserPromptPart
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

MODEL = "test-model"
SCHEMA_TOKENS = 25_240
"""系统提示词 + 工具 schema 的量级（生产会话库实测：无历史的首个请求 25240 token）"""


def resp(
    *parts,
    input_tokens: int = 100,
    output_tokens: int = 10,
    model_name: str | None = MODEL,
    reasoning_tokens: int = 0,
    cache_read_tokens: int = 0,
) -> ModelResponse:
    """以给定部件构造响应，并带上指定的usage"""
    return ModelResponse(
        parts=list(parts),
        usage=RequestUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache_read_tokens,
            output_reasoning_tokens=reasoning_tokens,
        ),
        model_name=model_name,
    )


def text(content: str = "hi") -> TextPart:
    return TextPart(content=content)


def tool(call_id: str = "c1") -> ToolCallPart:
    return ToolCallPart(tool_name="t", args={"i": 1}, tool_call_id=call_id)


def user(content) -> ModelRequest:
    return ModelRequest(parts=[UserPromptPart(content=content)])


def tool_return(content="结果", call_id: str = "c1") -> ModelRequest:
    return ModelRequest(
        parts=[ToolReturnPart(tool_name="t", content=content, tool_call_id=call_id)]
    )


def anchored_history(*, input_tokens: int = SCHEMA_TOKENS + 900, output_tokens: int = 50) -> list:
    """一段以带 usage 的响应结尾的历史：锚点 input+output 即当前上下文大小"""
    return [
        user("之前的问题"),
        resp(text("之前的回答"), input_tokens=input_tokens, output_tokens=output_tokens),
    ]


def make_ctx(
    *,
    on_usage=None,
    prev: tuple[int, int] | None = None,
    usage: RunUsage | None = None,
    session_id: str = "g1",
) -> SimpleNamespace:
    """构造最小 ctx 桩：capability 只读写 deps 的这几个槽位"""
    deps = SimpleNamespace(
        session_info=SimpleNamespace(session_id=session_id),
        on_usage=on_usage,
        prev_request_usage=prev,
    )
    return SimpleNamespace(deps=deps, usage=usage if usage is not None else RunUsage())


class RequestBillingCapabilityTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cap = rb.RequestBillingCapability()
        self.billed: list[RunUsage] = []
        self.bill = self.billed.append

    async def _after_model(self, ctx, response, messages):
        return await self.cap.after_model_request(
            ctx, request_context=SimpleNamespace(messages=messages), response=response
        )

    def _tuples(self) -> list[tuple[int, int]]:
        return [(u.input_tokens, u.output_tokens) for u in self.billed]

    # ===== 首个请求：锚定法 =====

    async def test_first_request_bills_only_new_input_regardless_of_cache(self):
        """历史无论缓存是否命中都不计费：冷/热缓存下同一请求结算完全一致

        冷缓存（cache_read=0）时整段上下文都是「未命中」，旧口径会把系统提示词 +
        历史两万多 token 全算给用户；新口径只收用户新增的那几十 token。
        """
        history = anchored_history()
        baseline = SCHEMA_TOKENS + 900 + 50
        for cache_read in (0, baseline):
            self.billed.clear()
            ctx = make_ctx(on_usage=self.bill)
            response = resp(
                text(), input_tokens=baseline + 70, output_tokens=20, cache_read_tokens=cache_read
            )
            returned = await self._after_model(ctx, response, [*history, user("问题")])
            self.assertIs(returned, response)
            self.assertEqual(self._tuples(), [(70, 20)])
            self.assertEqual(self.billed[0].cache_read_tokens, 0, "可计费用量不携带缓存命中")

    async def test_in_run_differential_bills_only_what_was_added(self):
        """run 内第二个请求：新增输入 = 两次请求的 input 之差减去上一响应的 output（精确）"""
        ctx = make_ctx(on_usage=self.bill, prev=(SCHEMA_TOKENS + 970, 3))
        await self._after_model(
            ctx,
            resp(text(), input_tokens=SCHEMA_TOKENS + 970 + 3 + 128, output_tokens=1),
            [user("问题"), tool_return()],
        )
        self.assertEqual(self._tuples(), [(128, 1)])

    async def test_each_request_settled_separately(self):
        """工具调用与最终文本是两次请求：各结算一次，输入都是各自的新增"""
        history = anchored_history()
        ctx = make_ctx(on_usage=self.bill)
        messages = [*history, user("问题")]
        await self._after_model(
            ctx, resp(tool(), input_tokens=SCHEMA_TOKENS + 1020, output_tokens=3), messages
        )
        messages = [
            *messages,
            resp(tool(), input_tokens=SCHEMA_TOKENS + 1020, output_tokens=3),
            tool_return(),
        ]
        await self._after_model(
            ctx, resp(text(), input_tokens=SCHEMA_TOKENS + 1151, output_tokens=1), messages
        )
        self.assertEqual(self._tuples(), [(70, 3), (128, 1)])

    async def test_negative_differential_falls_back_to_anchor(self):
        """两次请求之间历史被压缩（差分为负）：改用锚定法，不会算出负数或整段历史"""
        history = anchored_history()  # 压缩后的新历史，锚点 26190
        ctx = make_ctx(on_usage=self.bill, prev=(SCHEMA_TOKENS + 10_000, 500))
        response = resp(text(), input_tokens=SCHEMA_TOKENS + 950 + 40)
        await self._after_model(ctx, response, [*history, user("问题")])
        self.assertEqual(self._tuples(), [(40, 10)])

    async def test_zero_prev_input_is_not_trusted(self):
        """上一请求没有回报输入用量时差分无意义（会把整段上下文当新增）：退回锚定法"""
        history = anchored_history()
        ctx = make_ctx(on_usage=self.bill, prev=(0, 10))
        await self._after_model(
            ctx, resp(text(), input_tokens=SCHEMA_TOKENS + 950 + 40), [*history, user("问题")]
        )
        self.assertEqual(self._tuples(), [(40, 10)])

    async def test_stripped_reasoning_is_removed_from_anchor_baseline(self):
        """锚点响应的思考已被剥离（或提供方不回传）：其 reasoning output 不在后续上下文里，要从基线扣掉"""
        history = [
            user("之前的问题"),
            resp(
                text("之前的回答"),
                input_tokens=SCHEMA_TOKENS + 900,
                output_tokens=50,
                reasoning_tokens=30,
            ),
        ]
        ctx = make_ctx(on_usage=self.bill)
        # 上下文 = 锚点 input + 非思考 output(50-30) + 新增 40
        await self._after_model(
            ctx, resp(text(), input_tokens=SCHEMA_TOKENS + 900 + 20 + 40), [*history, user("问题")]
        )
        self.assertEqual(self._tuples(), [(40, 10)])

    async def test_kept_reasoning_is_not_removed_from_baseline(self):
        """锚点响应仍带思考部件（会随后续请求重发、计入 input）：基线不扣 reasoning"""
        history = [
            user("之前的问题"),
            resp(
                ThinkingPart(content="思考中"),
                text("之前的回答"),
                input_tokens=SCHEMA_TOKENS + 900,
                output_tokens=50,
                reasoning_tokens=30,
            ),
        ]
        ctx = make_ctx(on_usage=self.bill)
        await self._after_model(
            ctx, resp(text(), input_tokens=SCHEMA_TOKENS + 900 + 50 + 40), [*history, user("问题")]
        )
        self.assertEqual(self._tuples(), [(40, 10)])

    async def test_anchor_after_compaction_part_is_the_fresh_response(self):
        """历史含压缩摘要：锚点规则与 harness 一致——只认摘要之后的新响应"""
        history = [
            user("很早的问题"),
            resp(text("很早的回答"), input_tokens=50_000, output_tokens=20),
            ModelRequest(parts=[CompactionPart(content="摘要")]),
            user("摘要后的问题"),
            resp(text("摘要后的回答"), input_tokens=SCHEMA_TOKENS + 300, output_tokens=20),
        ]
        ctx = make_ctx(on_usage=self.bill)
        await self._after_model(
            ctx, resp(text(), input_tokens=SCHEMA_TOKENS + 320 + 40), [*history, user("问题")]
        )
        self.assertEqual(self._tuples(), [(40, 10)])

    async def test_anchor_from_another_model_is_not_trusted(self):
        """换过模型：旧模型量的 token 数不适用于新模型，退回字符估算（只估当前消息）"""
        history = anchored_history()
        history[1] = resp(
            text("之前的回答"),
            input_tokens=SCHEMA_TOKENS + 900,
            output_tokens=50,
            model_name="old-model",
        )
        current = user("这次的问题")
        ctx = make_ctx(on_usage=self.bill)
        await self._after_model(
            ctx, resp(text(), input_tokens=SCHEMA_TOKENS + 970), [*history, current]
        )
        self.assertEqual(self._tuples(), [(rb.estimate_message_tokens(current), 10)])

    # ===== 无锚点：字符估算 =====

    async def test_new_session_estimates_user_message_only(self):
        """新会话首条请求（无历史）：系统提示词 + 工具 schema 不计，只估用户消息"""
        current = user("下面是这次用户对你的消息：\n你好，今天天气怎么样？")
        ctx = make_ctx(on_usage=self.bill)
        await self._after_model(ctx, resp(text(), input_tokens=SCHEMA_TOKENS + 60), [current])
        estimated = rb.estimate_message_tokens(current)
        self.assertEqual(self._tuples(), [(estimated, 10)])
        self.assertLess(estimated, SCHEMA_TOKENS, "两万多 token 的 schema 不能算给用户")

    async def test_history_without_usage_estimates_user_message_only(self):
        """历史里的响应都没有 usage（无从锚定）：同样只估当前消息"""
        history = [
            user("之前的问题"),
            ModelResponse(parts=[TextPart(content="之前的回答")], model_name=MODEL),
        ]
        current = user("这次的问题")
        ctx = make_ctx(on_usage=self.bill)
        await self._after_model(
            ctx, resp(text(), input_tokens=SCHEMA_TOKENS + 100), [*history, current]
        )
        self.assertEqual(self._tuples(), [(rb.estimate_message_tokens(current), 10)])

    async def test_summary_compaction_without_fresh_response_estimates_user_message(self):
        """摘要压缩后的首条请求：摘要是历史、不计费；无新响应可锚定，只估用户消息"""
        history = [
            user("很早的问题"),
            resp(text("很早的回答"), input_tokens=50_000, output_tokens=20),
            ModelRequest(parts=[CompactionPart(content="摘要" * 500)]),
        ]
        current = user("这次的问题")
        ctx = make_ctx(on_usage=self.bill)
        await self._after_model(
            ctx, resp(text(), input_tokens=SCHEMA_TOKENS + 900), [*history, current]
        )
        self.assertEqual(self._tuples(), [(rb.estimate_message_tokens(current), 10)])

    def test_estimate_counts_images_per_piece(self):
        """估算时图片按张计（用户图片与工具返回的图片），文本照常估算"""
        image = BinaryContent(data=b"x", media_type="image/jpeg")
        file = BinaryContent(data=b"x", media_type="application/octet-stream")
        plain = user("看这张图")
        with_image = user(["看这张图", image])
        self.assertEqual(
            rb.estimate_message_tokens(with_image),
            rb.estimate_message_tokens(plain) + rb.IMAGE_TOKEN_ESTIMATE,
        )
        self.assertEqual(
            rb.estimate_message_tokens(tool_return([image])),
            rb.estimate_message_tokens(tool_return([file])) + rb.IMAGE_TOKEN_ESTIMATE,
            "二进制内容在估算里都渲染成同一句文件引用，差别只能是图片按张计的那部分",
        )
        self.assertEqual(
            rb.estimate_message_tokens(with_image, image_tokens_per_image=512),
            rb.estimate_message_tokens(plain) + 512,
        )

    # ===== 结算边界 =====

    async def test_tool_calls_count_as_output(self):
        """没有文本、只有工具调用的请求同样结算"""
        history = anchored_history()
        ctx = make_ctx(on_usage=self.bill)
        await self._after_model(
            ctx,
            resp(tool(), input_tokens=SCHEMA_TOKENS + 1020, output_tokens=3),
            [*history, user("问题")],
        )
        self.assertEqual(self._tuples(), [(70, 3)])

    async def test_empty_responses_are_not_billed(self):
        """空响应（无部件 / 空白文本 / 仅思考）没有产出，不结算"""
        history = anchored_history()
        ctx = make_ctx(on_usage=self.bill)
        messages = [*history, user("问题")]
        for response in (
            ModelResponse(parts=[], model_name=MODEL),
            resp(text("   ")),
            resp(ThinkingPart(content="思考中")),
        ):
            await self._after_model(ctx, response, messages)
        self.assertEqual(self.billed, [])

    async def test_empty_response_advances_pointer(self):
        """空响应不结算，但上下文确实增长了：下一请求的差分以它为基准"""
        ctx = make_ctx(on_usage=self.bill)
        await self._after_model(
            ctx, resp(text(""), input_tokens=800, output_tokens=0), [user("问题")]
        )
        self.assertEqual(self.billed, [])
        self.assertEqual(ctx.deps.prev_request_usage, (800, 0))
        await self._after_model(
            ctx, resp(text("ok"), input_tokens=930, output_tokens=5), [user("问题"), tool_return()]
        )
        self.assertEqual(self._tuples(), [(130, 5)])

    async def test_missing_input_usage_bills_output_only(self):
        """提供方没回报输入用量：输入按 0，输出照常结算"""
        ctx = make_ctx(on_usage=self.bill)
        await self._after_model(ctx, resp(text(), input_tokens=0, output_tokens=7), [user("问题")])
        self.assertEqual(self._tuples(), [(0, 7)])

    async def test_in_run_summary_usage_is_not_billed(self):
        """run 内应急压缩的摘要用量只并入运行总 usage：没有 after_run 补收，整轮不结算它"""
        history = anchored_history()
        ctx = make_ctx(on_usage=self.bill, usage=RunUsage(input_tokens=999_999, output_tokens=999))
        await self._after_model(
            ctx, resp(text(), input_tokens=SCHEMA_TOKENS + 1020), [*history, user("问题")]
        )
        self.assertEqual(self._tuples(), [(70, 10)])
        # 运行总 usage 里另有摘要请求的 99 万 token：after_run 不得补收
        await self.cap.after_run(ctx, result=None)
        self.assertEqual(self._tuples(), [(70, 10)], "应急压缩的摘要请求不计费")

    async def test_unbilled_run_is_noop(self):
        """deps.on_usage 为 None（主动回复）：不结算，也不维护差分指针"""
        deps = SimpleNamespace(session_info=SimpleNamespace(session_id="g1"), on_usage=None)
        ctx = SimpleNamespace(deps=deps, usage=RunUsage(input_tokens=100))
        response = resp(text(), input_tokens=500)
        await self.cap.before_run(ctx)
        self.assertIs(await self._after_model(ctx, response, [user("问题")]), response)
        self.assertEqual(self.billed, [])
        self.assertFalse(hasattr(deps, "prev_request_usage"), "不计费的运行不该给 deps 挂指针")

    async def test_foreign_deps_is_noop(self):
        """deps 没有结算槽位（非聊天 agent 场景）：原样放行"""
        ctx = SimpleNamespace(deps=SimpleNamespace(), usage=RunUsage(input_tokens=100))
        response = resp(text())
        await self.cap.before_run(ctx)
        self.assertIs(await self._after_model(ctx, response, [user("问题")]), response)

    async def test_before_run_resets_pointer_per_run(self):
        """续写/重发各开一个新 run：差分指针逐 run 清零，否则新 run 的首个请求会拿上个 run 的数字做差"""
        ctx = make_ctx(on_usage=self.bill, prev=(SCHEMA_TOKENS + 970, 3))
        await self.cap.before_run(ctx)
        self.assertIsNone(ctx.deps.prev_request_usage)

    def test_has_output_matches_framework_empty_response_notion(self):
        self.assertTrue(rb.has_output(resp(text("回答"))))
        self.assertTrue(rb.has_output(resp(tool())))
        self.assertFalse(rb.has_output(ModelResponse(parts=[])))
        self.assertFalse(rb.has_output(resp(text("\n\t"))))
        self.assertFalse(rb.has_output(resp(ThinkingPart(content="只思考"))))

    def test_anchor_entry_is_available(self):
        """pydantic-ai 私有锚点入口消失即第 2 级整体停用：依赖升级后这里先报，提示重新适配"""
        assert rb._harness_usage_anchor is not None, (
            "pydantic_ai._token_estimate._latest_usage_anchor 不可用，"
            "锚定法已退化为恒走字符估算，需按新版 pydantic-ai 重新适配"
        )


if __name__ == "__main__":
    unittest.main()
