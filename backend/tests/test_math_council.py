import asyncio
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from dotenv import dotenv_values

import orchestrator
from models import ModelClient
from orchestrator import (CHAIRMAN_SYSTEM, REPAIR_SYSTEM, SOLVER_SYSTEM, VERIFY_SYSTEM,
                          _answer_groups, extract_boxed, normalize_answer, parse_review, run_council)


def verdict(v, first_error=""):
    return json.dumps({"verdict": v, "first_error": first_error, "comment": ""}, ensure_ascii=False)


def scripted(model_id, name, *, solve=(), repair=(), review=None, chair=(), fail=None):
    """Fake panelist routed by prompt type, so parallel call order doesn't matter.
    review(label, text) -> verdict json; label 'F' is the chair's write-up."""
    queues = {"solve": list(solve), "repair": list(repair), "chair": list(chair)}

    async def complete(system, user, tools=False):
        kind = ("repair" if system == REPAIR_SYSTEM else "solve" if system == SOLVER_SYSTEM
                else "review" if system == VERIFY_SYSTEM else "chair")
        assert system != CHAIRMAN_SYSTEM or kind == "chair"
        if fail and kind in fail:
            raise RuntimeError(fail[kind])
        if kind == "review":
            label = user.split("=== Solution ", 1)[1][0]
            return review(label, user)
        return queues[kind].pop(0)

    client = SimpleNamespace(model_id=model_id, name=name, is_mock=False)
    client.complete = AsyncMock(side_effect=complete)
    return client


def kinds(client):
    out = []
    for call in client.complete.call_args_list:
        system = call.args[0]
        out.append("repair" if system == REPAIR_SYSTEM else "solve" if system == SOLVER_SYSTEM
                   else "review" if system == VERIFY_SYSTEM else "chair")
    return out


class ParsingTests(unittest.TestCase):
    def test_boxed_nested_and_last(self):
        self.assertEqual(extract_boxed(r"x \boxed{1} then \boxed{\frac{1}{2}}"), r"\frac{1}{2}")
        self.assertIsNone(extract_boxed("no answer"))
        self.assertIsNone(extract_boxed(r"\boxed{unclosed"))

    def test_normalize(self):
        self.assertEqual(normalize_answer(r"\text{증명 완료}"), "증명완료")
        self.assertEqual(normalize_answer(r" 2\,n + 1 . "), "2n+1")

    def test_review_tolerates_prose_and_bad_verdicts(self):
        parsed = parse_review('Here:\n```json\n{"verdict":"great","first_error":"x"}\n```')
        self.assertEqual(parsed["verdict"], "incomplete")
        self.assertEqual(parsed["first_error"], "x")
        self.assertIsNone(parse_review("not json"))


class CouncilFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_each_solution_gets_a_focused_review_from_every_other_model(self):
        a = scripted("claude", "Claude", solve=[r"풀이 A \boxed{3}"], chair=[r"**검증 요약** A \boxed{3}"],
                     review=lambda lab, _: verdict("wrong", "2단계 부호 오류") if lab == "B" else verdict("correct"))
        b = scripted("gpt", "GPT", solve=[r"풀이 B \boxed{4}"], review=lambda lab, _: verdict("correct"))
        c = scripted("gemini", "Gemini", solve=[r"풀이 C \boxed{3}"], review=lambda lab, _: verdict("correct"))
        events = []

        async def progress(e):
            events.append(e["stage"])

        with patch.object(orchestrator, "get_clients", return_value={"claude": a, "gpt": b, "gemini": c}):
            result = await run_council("문제", chairman_id="claude", progress=progress)

        s = {x["label"]: x for x in result["summary"]}
        self.assertTrue(s["A"]["passed"])
        self.assertFalse(s["B"]["passed"])            # claude flagged it
        self.assertEqual(len(s["A"]["verdicts"]), 2)   # one per other model, never self
        self.assertEqual({v["by"] for v in s["A"]["verdicts"]}, {"R2", "R3"})
        self.assertNotIn("repair", events)
        # Each review call carries exactly one solution.
        for call in a.complete.call_args_list:
            if call.args[0] == VERIFY_SYSTEM:
                self.assertEqual(call.args[1].count("=== Solution"), 1)
                self.assertTrue(call.kwargs["tools"])
        # The chair sees anonymized labels, not model names, and its write-up is checked by another model.
        chair_prompt = next(c.args[1] for c in a.complete.call_args_list if c.args[0] == CHAIRMAN_SYSTEM)
        self.assertIn("passed=True", chair_prompt)
        self.assertNotIn("GPT", chair_prompt)
        self.assertEqual(result["final"]["final_check"]["verdict"], "correct")
        self.assertNotIn("revised", result["final"]["final_check"])
        self.assertEqual(extract_boxed(result["final"]["answer"]), "3")

    async def test_chair_fixes_write_up_when_final_check_finds_an_error(self):
        a = scripted("claude", "Claude", solve=[r"A \boxed{3}"],
                     chair=[r"초안 \boxed{3}", r"수정본 \boxed{3}"], review=lambda lab, _: verdict("correct"))
        b = scripted("gpt", "GPT", solve=[r"B \boxed{3}"],
                     review=lambda lab, _: verdict("incomplete", "정리본 3단계 누락") if lab == "F" else verdict("correct"))
        with patch.object(orchestrator, "get_clients", return_value={"claude": a, "gpt": b}):
            result = await run_council("문제", chairman_id="claude")
        self.assertIn("수정본", result["final"]["answer"])
        self.assertTrue(result["final"]["final_check"]["revised"])
        fix_call = a.complete.call_args_list[-1]
        self.assertIn("정리본 3단계 누락", fix_call.args[1])

    async def test_repair_round_when_nothing_survives(self):
        a = scripted("claude", "Claude", solve=[r"A \boxed{1}"], repair=[r"A 수정 \boxed{2}"], chair=[r"\boxed{2}"],
                     review=lambda lab, text: verdict("wrong", "x"))
        b = scripted("gpt", "GPT", solve=[r"B \boxed{5}"], repair=[r"B 수정 \boxed{5}"],
                     review=lambda lab, text: verdict("correct") if "A 수정" in text or lab == "F"
                     else verdict("incomplete", "귀납 단계 누락"))
        with patch.object(orchestrator, "get_clients", return_value={"claude": a, "gpt": b}), \
                patch.dict(os.environ, {"COUNCIL_REPAIR_ROUNDS": "1"}):
            result = await run_council("문제")
        repair_prompt = next(c.args[1] for c in a.complete.call_args_list if c.args[0] == REPAIR_SYSTEM)
        self.assertIn("귀납 단계 누락", repair_prompt)
        s = {x["label"]: x for x in result["summary"]}
        self.assertEqual(s["A"]["revisions"], 1)
        self.assertTrue(s["A"]["passed"])
        self.assertEqual(s["A"]["answer"], "2")

    async def test_failed_model_is_excluded_not_fatal(self):
        a = scripted("claude", "Claude", solve=[r"A \boxed{7}"], chair=[r"\boxed{7}"],
                     review=lambda lab, _: verdict("correct"))
        b = scripted("gpt", "GPT", fail={"solve": "no credit", "review": "no credit"})
        with patch.object(orchestrator, "get_clients", return_value={"claude": a, "gpt": b}):
            result = await run_council("문제")
        s = {x["label"]: x for x in result["summary"]}
        self.assertIn("no credit", s["B"]["error"])
        # Its only other referee failed, so A is unreviewed rather than waved through.
        self.assertFalse(s["A"]["passed"])
        self.assertIsNone(result["final"]["final_check"])

    async def test_lone_model_referees_itself(self):
        a = scripted("claude", "Claude", solve=[r"A \boxed{7}"], chair=[r"\boxed{7}"],
                     review=lambda lab, _: verdict("correct"))
        with patch.object(orchestrator, "get_clients", return_value={"claude": a}):
            result = await run_council("문제")
        self.assertTrue(result["summary"][0]["passed"])

    async def test_multiple_samples_per_model_vote(self):
        ok = lambda lab, _: verdict("correct")  # noqa: E731
        a = scripted("claude", "Claude", solve=[r"A \boxed{6}", r"C \boxed{6}"], chair=[r"\boxed{6}"], review=ok)
        b = scripted("gpt", "GPT", solve=[r"B \boxed{5}", r"D \boxed{ 6 }"], review=ok)
        with patch.object(orchestrator, "get_clients", return_value={"claude": a, "gpt": b}), \
                patch.dict(os.environ, {"COUNCIL_SAMPLES_PER_MODEL": "2", "COUNCIL_REPAIR_ROUNDS": "0"}):
            result = await run_council("문제")
        self.assertEqual([s["model_id"] for s in result["summary"]], ["claude", "gpt", "claude", "gpt"])
        groups = _answer_groups(result["summary"])
        self.assertEqual(groups[0]["labels"], ["A", "C", "D"])
        self.assertEqual(groups[1]["labels"], ["B"])

    async def test_chair_failure_is_an_error_not_an_answer(self):
        a = scripted("claude", "Claude", solve=[r"A \boxed{1}"], review=lambda lab, _: verdict("correct"),
                     fail={"chair": "chair down"})
        with patch.object(orchestrator, "get_clients", return_value={"claude": a}):
            with self.assertRaisesRegex(RuntimeError, "chair down"):
                await run_council("문제")

    async def test_no_rereview_when_every_repair_fails(self):
        a = scripted("claude", "Claude", solve=[r"A \boxed{1}"], chair=[r"\boxed{1}"],
                     review=lambda lab, _: verdict("correct") if lab == "F" else verdict("wrong", "x"),
                     fail={"repair": "repair down"})
        with patch.object(orchestrator, "get_clients", return_value={"claude": a}), \
                patch.dict(os.environ, {"COUNCIL_REPAIR_ROUNDS": "2"}):
            result = await run_council("문제")
        self.assertEqual(kinds(a), ["solve", "review", "repair", "chair", "review"])
        self.assertFalse(result["final"]["verified_by_panel"])


class ProviderRequestTests(unittest.IsolatedAsyncioTestCase):
    async def test_claude_uses_adaptive_thinking_fallback_and_resumes_pause(self):
        paused = SimpleNamespace(stop_reason="pause_turn", content=["partial"],
                                 usage=SimpleNamespace(input_tokens=1, output_tokens=1))
        done = SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text="답")],
                               usage=SimpleNamespace(input_tokens=1, output_tokens=2))
        calls = []

        def stream(**kwargs):
            calls.append(kwargs)
            ctx = MagicMock()
            s = SimpleNamespace(get_final_message=AsyncMock(return_value=[paused, done][len(calls) - 1]))
            ctx.__aenter__ = AsyncMock(return_value=s)
            ctx.__aexit__ = AsyncMock(return_value=False)
            return ctx

        sdk = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(stream=stream)))
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "k"}, clear=True), \
                patch("anthropic.AsyncAnthropic", return_value=sdk):
            self.assertEqual(await ModelClient("claude").complete("s", "u", tools=True), "답")
        first = calls[0]
        self.assertEqual(first["model"], "claude-fable-5-2")
        self.assertEqual(first["thinking"], {"type": "adaptive"})
        self.assertEqual(first["output_config"], {"effort": "high"})  # planned default: Fable at high
        self.assertEqual(first["fallbacks"], "default")
        self.assertNotIn("budget_tokens", json.dumps(first, default=str))
        self.assertEqual(first["tools"][0]["type"], "code_execution_20260521")
        self.assertEqual(calls[1]["messages"][1], {"role": "assistant", "content": ["partial"]})

    async def test_openai_preferred_over_groq_with_reasoning(self):
        resp = SimpleNamespace(output_text="풀이", status="completed", usage=SimpleNamespace(total_tokens=9))
        raw = SimpleNamespace(parse=lambda: resp, headers={})
        create = AsyncMock(return_value=raw)
        sdk = SimpleNamespace(responses=SimpleNamespace(with_raw_response=SimpleNamespace(create=create)))
        env = {"OPENAI_API_KEY": "o", "GROQ_API_KEY": "g"}
        with patch.dict(os.environ, env, clear=True), patch("openai.AsyncOpenAI", return_value=sdk) as ctor:
            self.assertEqual(await ModelClient("gpt").complete("s", "u", tools=True), "풀이")
        self.assertNotIn("base_url", ctor.call_args.kwargs)
        kw = create.call_args.kwargs
        self.assertEqual(kw["model"], "gpt-6.2-astra")
        self.assertEqual(kw["reasoning"], {"effort": "medium"})  # planned default: Astra at medium
        self.assertEqual(kw["tools"][0]["type"], "code_interpreter")

    async def test_tools_can_be_disabled(self):
        resp = SimpleNamespace(output_text="x", status="completed", usage=None)
        create = AsyncMock(return_value=SimpleNamespace(parse=lambda: resp, headers={}))
        sdk = SimpleNamespace(responses=SimpleNamespace(with_raw_response=SimpleNamespace(create=create)))
        with patch.dict(os.environ, {"OPENAI_API_KEY": "o", "COUNCIL_CODE_TOOLS": "0"}, clear=True), \
                patch("openai.AsyncOpenAI", return_value=sdk):
            await ModelClient("gpt").complete("s", "u", tools=True)
        self.assertNotIn("tools", create.call_args.kwargs)

    async def test_gemini_thinking_level_and_code_tool(self):
        generate = AsyncMock(return_value=SimpleNamespace(text="g", usage_metadata=None))
        sdk = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate)))
        with patch.dict(os.environ, {"GOOGLE_API_KEY": "k"}, clear=True), \
                patch("google.genai.Client", return_value=sdk):
            self.assertEqual(await ModelClient("gemini").complete("s", "u", tools=True), "g")
        kw = generate.call_args.kwargs
        self.assertEqual(kw["model"], "gemini-4-argon")
        self.assertEqual(kw["config"].thinking_config.thinking_level.value.lower(), "high")
        self.assertIsNotNone(kw["config"].tools[0].code_execution)
        self.assertEqual(kw["config"].max_output_tokens, 64000)


class CompleteLayerTests(unittest.IsolatedAsyncioTestCase):
    async def test_truncation_notice_and_output_cap_applied_once_for_every_provider(self):
        choice = SimpleNamespace(message=SimpleNamespace(content="부분 풀이"), finish_reason="length")
        resp = SimpleNamespace(choices=[choice], usage=None)
        create = AsyncMock(return_value=SimpleNamespace(parse=lambda: resp, headers={}))
        sdk = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(
            with_raw_response=SimpleNamespace(create=create))))
        with patch.dict(os.environ, {"GROQ_API_KEY": "g"}, clear=True), \
                patch("openai.AsyncOpenAI", return_value=sdk):
            text = await ModelClient("gpt").complete("s", "u")
        self.assertTrue(text.startswith("부분 풀이"))
        self.assertIn("COUNCIL_MAX_OUTPUT_TOKENS", text)
        self.assertEqual(create.call_args.kwargs["max_completion_tokens"], 32000)

    async def test_call_timeout_enforced_in_complete(self):
        client = ModelClient("claude")

        async def slow(*args):
            await asyncio.sleep(5)

        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "k", "COUNCIL_CALL_TIMEOUT": "0"}, clear=True), \
                patch.object(client, "_claude", slow):
            with self.assertRaises(TimeoutError):
                await client.complete("s", "u")


class EnvTemplateTests(unittest.TestCase):
    def test_inline_comments_leave_keys_empty(self):
        path = os.path.join(os.path.dirname(__file__), "..", ".env.example")
        values = dotenv_values(path)
        for key in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GOOGLE_API_KEY", "GROQ_API_KEY"):
            self.assertFalse(values[key], key)
        self.assertEqual(values["CHAIRMAN"], "claude")


if __name__ == "__main__":
    unittest.main()


class BenchmarkAccountingTests(unittest.IsolatedAsyncioTestCase):
    def test_cost_uses_output_price_for_reasoning_and_flags_unknown_models(self):
        from pricing import cost_of
        usage = [{"model": "gpt-6-astra", "input_tokens": 1_000_000, "output_tokens": 100_000}]
        self.assertEqual(cost_of(usage), 15.0)  # $10 in + $5 out
        self.assertIsNone(cost_of([{"model": "mystery", "input_tokens": 1, "output_tokens": 1}]))

    async def test_usage_log_survives_parallel_calls(self):
        from models import track_usage

        def make(model_out):
            resp = SimpleNamespace(output_text="x", status="completed",
                                   usage=SimpleNamespace(input_tokens=10, output_tokens=model_out))
            create = AsyncMock(return_value=SimpleNamespace(parse=lambda: resp, headers={}))
            return SimpleNamespace(responses=SimpleNamespace(with_raw_response=SimpleNamespace(create=create)))

        async def call(out_tokens):
            with patch("openai.AsyncOpenAI", return_value=make(out_tokens)):
                await ModelClient("gpt").complete("s", "u")

        with patch.dict(os.environ, {"OPENAI_API_KEY": "o"}, clear=True):
            with track_usage() as outer:
                with track_usage() as inner:
                    await asyncio.gather(call(100), call(200))
                await call(300)
            await call(400)  # outside any block: not recorded
        self.assertEqual(sorted(u["output_tokens"] for u in inner), [100, 200])
        self.assertEqual(sorted(u["output_tokens"] for u in outer), [100, 200, 300])
        self.assertEqual({u["model"] for u in outer}, {"gpt-6.2-astra"})

    def test_unpriced_model_exhausts_the_budget(self):
        from pricing import budget_cost
        self.assertEqual(budget_cost([]), 0)
        self.assertEqual(budget_cost([{"model": "mystery", "input_tokens": 1, "output_tokens": 1}]), float("inf"))
