import asyncio
import csv
import json
import os
import re
import tempfile
import unittest
from fractions import Fraction
from unittest import mock

import faithfulness_bench as fb

TAIL = ("∀ (n h : ℕ), 1 ≤ h → h < n → 4 * (n - h) ≤ h * (n - 1) → ∃ s : ℕ, 2 ≤ s ∧ s ≤ h ∧ "
        "(3 : ℝ) / 4 ≤ ((h.choose s : ℝ) / (n.choose s : ℝ))")
WEIGHTS = ("∀ (n h : ℕ) (D : ℕ → ℝ), 1 ≤ h → h < n → (∀ i, D i = (h.choose i : ℝ)) → "
           "(∀ i, 1 ≤ i → i ≤ h → D (i + 1) ≤ D i) ∧ ∀ s, 1 ≤ s → s ≤ h + 1 → D s = D s")
PROOF = """by
  intro x hx
  have hpos : 0 < x := by
    positivity
  have hbound : x ^ 4 / 24 ≤ 23 / 100
  · nlinarith
  obtain ⟨S, hS⟩ : ∃ S : ℝ, S = x := ⟨_, rfl⟩
  by_cases hsmall : x ≤ 1
  · exact lemma_a x hsmall
  rcases lt_or_le x 2 with h1 | h2
  · simp
  · simp
  rcases lemma_b x with ⟨y, hy⟩
  exact hy"""
NODE = {"id": "n1", "title": "t", "statement": "∀ x : ℝ, 0 ≤ x → x ≤ 3 / 4 → x ^ 2 ≤ 9 / 16 ∧ x < 5",
        "proof": PROOF, "depends_on": ["lemma_a", "lemma_b", "lemma_unused"]}


class StatementTests(unittest.TestCase):
    def test_hypotheses_stop_at_an_inner_quantifier(self):
        hyps, concl = fb.statement_parts(TAIL)
        self.assertEqual(hyps, ["1 ≤ h", "h < n", "4 * (n - h) ≤ h * (n - 1)"])
        self.assertEqual(len(concl), 1)
        self.assertTrue(concl[0].startswith("∃ s : ℕ"))

    def test_parenthesized_hypotheses_and_conjunct_with_forall(self):
        hyps, concl = fb.statement_parts(WEIGHTS)
        self.assertEqual(hyps, ["1 ≤ h", "h < n", "∀ i, D i = (h.choose i : ℝ)"])
        self.assertEqual(concl[0], "∀ i, 1 ≤ i → i ≤ h → D (i + 1) ≤ D i")
        self.assertTrue(concl[1].startswith("∀ s, 1 ≤ s"))
        self.assertEqual(len(concl), 2)

    def test_plain_binder_and_conjunctions(self):
        hyps, concl = fb.statement_parts(NODE["statement"])
        self.assertEqual(hyps, ["0 ≤ x", "x ≤ 3 / 4"])
        self.assertEqual(concl, ["x ^ 2 ≤ 9 / 16", "x < 5"])


class UnitTests(unittest.TestCase):
    def test_units_in_proof_order(self):
        units = fb.lean_units(NODE)
        kinds = [(u["kind"], u["lean"]) for u in units]
        self.assertIn(("have", "0 < x"), kinds)
        self.assertIn(("have", "x ^ 4 / 24 ≤ 23 / 100"), kinds)
        self.assertIn(("have", "∃ S : ℝ, S = x"), kinds)          # obtain with a type
        cases = [u["lean"] for u in units if u["kind"] == "case"]
        self.assertEqual(len(cases), 2)                           # by_cases and rcases … | …
        self.assertFalse(any("lemma_b" in c for c in cases))      # ⟨y, hy⟩ is no split
        self.assertEqual([u["lean"] for u in units if u["kind"] == "cites"], ["lemma_a", "lemma_b"])
        self.assertEqual([u["id"] for u in units], [f"U{k}" for k in range(1, len(units) + 1)])
        lines = [u["line"] for u in units]
        self.assertEqual(lines, sorted(lines))

    def test_constants_split_statement_from_proof(self):
        c = fb.lean_constants(NODE)
        self.assertEqual(set(c["statement"]), {Fraction(3, 4), Fraction(9, 16), Fraction(5)})
        self.assertIn(Fraction(23, 100), c["proof"])
        self.assertNotIn(Fraction(4, 24), c["proof"])             # x ^ 4 / 24 is no fraction 4/24
        self.assertIn(Fraction(24), c["proof"])

    def test_text_numbers_read_latex_and_pdf_math(self):
        values = fb.text_numbers("상수 $\\frac{3}{4}$ 와 𝑢 = 0.23, 그리고 9/16 < 5")
        self.assertTrue({Fraction(3, 4), Fraction(23, 100), Fraction(9, 16), Fraction(5)} <= values)
        m = fb.constants_measure(fb.lean_constants(NODE), "x ≤ 3/4 이면 x² ≤ 9/16, x < 5. 23/100")
        self.assertEqual((m["statement_constants_found"], m["statement_constants"]), (3, 3))
        self.assertEqual(m["statement_constants_missing"], [])
        self.assertNotIn("proof_constants", m)

    def test_sentences(self):
        s = fb.sentences("첫 문장이다. 둘째\n줄에 걸친 문장이다.\n\n- 항목 하나\n- 항목 둘")
        self.assertEqual(s, ["첫 문장이다.", "둘째 줄에 걸친 문장이다.", "- 항목 하나", "- 항목 둘"])
        self.assertTrue(all(len(x) <= fb.MAX_SENTENCE for x in fb.sentences("가" * 1500)))

    def test_goal_scope_follows_dependencies(self):
        p = {"nodes": [{"id": "goal", "depends_on": ["a"]}, {"id": "a", "depends_on": ["b"]},
                       {"id": "b", "depends_on": []}, {"id": "other", "depends_on": []}]}
        self.assertEqual(fb.goal_scope(p), {"goal", "a", "b"})


class FakeJudge:
    """Answers from the prompt: every unit gets `label(unit_id)`."""
    is_mock, model_id, name = False, "fake-judge", "fake"

    def __init__(self, label=None, bad_first=False, fail=False):
        self.label = label or (lambda uid: ("same", [1], False))
        self.bad_first, self.fail, self.prompts = bad_first, fail, []

    async def complete(self, system, prompt):
        self.prompts.append(prompt)
        if self.fail:
            raise RuntimeError("provider down")
        if self.bad_first:
            self.bad_first = False
            return "not json"
        assert system == fb.UNIT_SYSTEM
        ids = re.findall(r"^(U\d+) \[", prompt.split("Units to find:")[1], re.M)
        out = []
        for uid in ids:
            rel, sents, tech = self.label(uid)
            out.append({"id": uid, "relation": rel, "sentences": sents, "technical": tech, "note": ""})
        return json.dumps({"units": out})


SIMPLE = {"id": "s", "title": "simple", "statement": "∀ x : ℝ, 0 ≤ x → x ≤ 3 / 4 → x ^ 2 ≤ 1",
          "proof": "by\n  intro x h0 h1\n  have ha : x * x ≤ 1 := by nlinarith\n  have hb : x ^ 2 = x * x := by ring\n  nlinarith",
          "depends_on": []}
TEXT = "x는 0 이상이다. x ≤ 3/4 라 하자. x·x ≤ 1 이다. 따라서 x² ≤ 1 이다. 이것은 동기 설명이다."


class EvaluateTests(unittest.TestCase):
    def run_eval(self, judge, docs=None):
        return asyncio.run(fb.evaluate(docs or [("doc", TEXT, [SIMPLE])], judge))

    def test_mechanical_only_without_a_judge(self):
        report = self.run_eval(None)
        self.assertIsNone(report["summary"])
        self.assertEqual(report["calls"], 0)
        self.assertEqual(report["mechanical"]["statement_constants_found"], 1)

    def test_measures_from_the_judge(self):
        # U1 0≤x, U2 x≤3/4, U3 x^2≤1, U4 have ha, U5 have hb
        labels = {"U1": ("same", [1], False), "U2": ("minor", [2], False), "U3": ("same", [4], False),
                  "U4": ("wrong", [3], False), "U5": ("absent", [], True)}
        report = self.run_eval(FakeJudge(lambda u: labels[u]))
        s = report["summary"]
        self.assertEqual((s["core"], s["technical"], s["absent"]), (4, 1, 0))
        self.assertEqual((s["same"], s["minor"], s["wrong"]), (2, 1, 1))
        self.assertAlmostEqual(s["omission_rate"], 0.0)
        self.assertAlmostEqual(s["meaning_same_rate"], 0.5)
        self.assertAlmostEqual(s["meaning_wrong_rate"], 0.25)
        self.assertAlmostEqual(s["statement_constants_rate"], 1.0)
        self.assertNotIn("extra_rate", s)
        self.assertEqual(report["calls"], 1)
        md = fb.markdown(report)
        self.assertIn("| 누락률 | 0.0%", md)
        self.assertIn("**wrong** `s` U4", md)
        self.assertNotIn("추가", md)

    def test_absent_core_unit_counts_as_omission(self):
        report = self.run_eval(FakeJudge(lambda u: ("absent", [], False) if u == "U4" else ("same", [1], False)))
        self.assertAlmostEqual(report["summary"]["omission_rate"], 0.2)    # 1 of 5 core units

    def test_malformed_answer_is_retried_once(self):
        judge = FakeJudge(bad_first=True)
        report = self.run_eval(judge)
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["calls"], 2)
        self.assertTrue(any("It was rejected" in p for p in judge.prompts))

    def test_a_failing_judge_is_reported_not_raised(self):
        report = self.run_eval(FakeJudge(fail=True))
        self.assertEqual(len(report["errors"]), 1)
        self.assertEqual(report["summary"]["nodes"], 0)

    def test_parse_rejects_incomplete_or_out_of_range_answers(self):
        units = [{"id": "U1"}, {"id": "U2"}]
        parse = fb.parse_units(units, 3)
        with self.assertRaises(ValueError):
            parse(json.dumps({"units": [{"id": "U1", "relation": "same", "sentences": [1]}]}))
        with self.assertRaises(ValueError):
            parse(json.dumps({"units": [{"id": "U1", "relation": "same", "sentences": [9]},
                                        {"id": "U2", "relation": "absent", "sentences": []}]}))
        with self.assertRaises(ValueError):
            parse(json.dumps({"units": [{"id": "U1", "relation": "same", "sentences": []},
                                        {"id": "U2", "relation": "absent", "sentences": []}]}))

    def test_prompts_carry_the_lean_proof_and_numbered_text(self):
        judge = FakeJudge()
        self.run_eval(judge)
        unit_prompt = next(p for p in judge.prompts if "Units to find:" in p)
        self.assertIn("have ha : x * x ≤ 1", unit_prompt)
        self.assertIn("[3] x·x ≤ 1 이다.", unit_prompt)

    def test_spend_cap_stops_the_calls(self):
        spend = fb.Spend(cap=0.0)
        report = asyncio.run(fb.evaluate([("doc", TEXT, [SIMPLE])], FakeJudge(), spend))
        self.assertEqual(report["calls"], 0)
        self.assertTrue(all("비용 한도" in e for e in report["errors"]))


class ExplanationTextTests(unittest.TestCase):
    def test_lean_quotes_are_left_out(self):
        e = {"statement_ko": "뜻", "idea": "아이디어", "roadmap": "큰 그림", "reader_checks": ["확인"],
             "steps": [{"lean": "nlinarith [h]", "text": "제곱이 음이 아니다", "uses": []}]}
        text = fb.explanation_text(e)
        self.assertIn("1. 제곱이 음이 아니다", text)
        self.assertNotIn("nlinarith", text)


class CalibrationTests(unittest.TestCase):
    def test_kappa_and_score(self):
        self.assertEqual(fb.cohen_kappa(["a", "b"], ["a", "b"]), 1.0)
        self.assertAlmostEqual(fb.cohen_kappa(["a", "a", "b", "b"], ["a", "b", "a", "b"]), 0.0)
        report = asyncio.run(fb.evaluate([("doc", TEXT, [SIMPLE])], FakeJudge()))
        rows = fb.calibration_rows(report, 50)
        self.assertEqual(len(rows), 5)
        for k, row in enumerate(rows):
            row["human_relation"] = "same" if k else "wrong"
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "c.csv")
            with open(path, "w", newline="") as f:
                w = csv.DictWriter(f, fieldnames=fb.CALIBRATION_FIELDS)
                w.writeheader()
                w.writerows(rows)
            score = fb.score_calibration(path)
        self.assertEqual(score["labeled"], 5)
        self.assertAlmostEqual(score["agreement"], 0.8)
        self.assertEqual(score["confusion"], {"same->same": 4, "same->wrong": 1})


class CliTests(unittest.TestCase):
    def test_without_spend_no_model_is_touched(self):
        with tempfile.TemporaryDirectory() as d:
            pairs = os.path.join(d, "pairs.json")
            with open(pairs, "w") as f:
                json.dump([dict(SIMPLE, nl=TEXT)], f)
            with mock.patch.object(fb, "resolve_judge", side_effect=AssertionError("judge resolved")), \
                    mock.patch("models.ModelClient.complete", side_effect=AssertionError("model called")), \
                    mock.patch("sys.stdout"), mock.patch("sys.stderr"):
                fb.main(["--pairs", pairs, "--out", os.path.join(d, "r")])
            with open(os.path.join(d, "r.json")) as f:
                report = json.load(f)
            self.assertIsNone(report["summary"])
            self.assertTrue(os.path.exists(os.path.join(d, "r.md")))
            self.assertFalse(os.path.exists(os.path.join(d, "r.calibration.csv")))


if __name__ == "__main__":
    unittest.main()
