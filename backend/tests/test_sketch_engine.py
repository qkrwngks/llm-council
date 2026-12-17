import contextlib
import json
import os
import re
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import experience
import lean_repl
import proof_orchestrator as research
import sketch_engine
import storage
from proof_types import RunRequest

SKETCH = """by
  intro a b h
  have h1 : a + a ≤ b + a := by
    sorry
  have h2 : b + a ≤ b + b := by
    sorry
  exact le_trans h1 h2"""


def fake_lean(judge):
    """A stand-in for the REPL: a tactic line inside `have NAME ... := by` passes only
    if judge accepts (NAME, line); every `sorry` line is a hole whose goal names its have."""
    async def respond(source, timeout):
        lines = source.split("\n")
        start = next(i for i, l in enumerate(lines) if l.startswith("theorem council_goal"))
        stack, sorries, messages = [], [], []
        for i, line in enumerate(lines[start + 1:], start + 2):
            text = line.strip()
            if not text or text == "by" or text.startswith("#print"):
                continue
            indent = len(line) - len(line.lstrip())
            while stack and indent <= stack[-1][1]:
                stack.pop()
            have = re.match(r"have (\w+) :", text)
            if have:
                stack.append((have.group(1), indent))
                continue
            owner = stack[-1][0] if stack else None
            if text == "sorry":
                sorries.append({"goal": f"⊢ goal of {owner}", "pos": {"line": i, "column": indent}})
            elif owner is None:
                if "bad" in text:
                    messages.append({"severity": "error", "pos": {"line": i, "column": 0}, "data": "bad step"})
            elif text == "exact?" and judge.get((owner, text)):
                messages.append({"severity": "info", "pos": {"line": i, "column": 0}, "data": f"Try this: exact found_{owner}"})
            elif not judge.get((owner, text)):
                messages.append({"severity": "error", "pos": {"line": i, "column": 0}, "data": f"{text} failed"})
        return {"env": 1, "messages": messages, "sorries": sorries}
    return respond


class FakeWorker:
    """A held worker over fake_lean: each sorry gets a proof state; a tactic on it
    passes when judge accepts (owner, line) for every line."""
    def __init__(self, respond, judge, log):
        self.respond, self.judge, self.log, self.owners = respond, judge, log, {}

    async def check(self, body, timeout):
        response = await self.respond("import Mathlib\n" + body, timeout)
        for sorry in response.get("sorries") or []:
            sorry["proofState"] = len(self.owners)
            self.owners[len(self.owners)] = sorry["goal"].split()[-1]
        return response

    async def tactic(self, state, lines, timeout):
        owner = self.owners[state]
        self.log.append((owner, "\n".join(lines)))
        if lines == ["exact?"] and self.judge.get((owner, "exact?")):
            return {"closed": True, "messages": [{"severity": "info", "data": f"Try this: exact found_{owner}"}]}
        return {"closed": all(self.judge.get((owner, l)) for l in lines), "messages": []}


def fake_session(respond, judge, log):
    @contextlib.asynccontextmanager
    async def session():
        yield FakeWorker(respond, judge, log)
    return session


class TemplateTests(unittest.TestCase):
    def test_fills_and_sub_sketches_render_at_the_hole_indentation(self):
        template = sketch_engine.parse(SKETCH)
        h1, h2 = [x for x in template if isinstance(x, sketch_engine.Hole)]
        h1.fill = ["constructor", "  norm_num"]
        h2.sub = sketch_engine.parse("have h3 : b ≤ b := by\n  sorry\nexact h3", 1, h2.id)
        lines, open_ = sketch_engine.render(template)
        self.assertIn("    constructor\n      norm_num", "\n".join(lines))
        self.assertIn("    have h3 : b ≤ b := by\n      sorry\n    exact h3", "\n".join(lines))
        self.assertEqual([h.parent for h in open_], [h2.id])

    def test_sorry_is_only_a_whole_line_hole(self):
        with self.assertRaises(ValueError):
            sketch_engine.parse("by\n  exact sorry")
        with self.assertRaises(ValueError):
            sketch_engine.parse_sketch(json.dumps({"informal": "", "sketch": "by\n  simp ; sorry"}))


class SketchSearchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_db = storage.DB_PATH
        storage.DB_PATH = os.path.join(self.temp.name, 'test.db')
        storage.init_db(); storage.init_research()

    def tearDown(self):
        storage.DB_PATH = self.old_db
        self.temp.cleanup()

    async def run_search(self, judge, fills=(), splits=(), sketches=(SKETCH,), max_attempts=2, respond=None):
        goal = research.new_node('goal', '목표', '∀ a b : ℕ, a ≤ b → a + a ≤ b + b')
        goal.update(confirmed=True, status='unverified')
        p = storage.save_project(dict(id='t', title='t', problem='x', assumptions='', nodes=[goal], plan=None,
                                      sources=[], reviews=[], runs=[], events=[], status='ready'), new=True)
        fills, splits, sketches = list(fills), list(splits), list(sketches)
        self.prompts = {"sketch": [], "fill": [], "split": []}

        def handler(system, prompt):
            if system == sketch_engine.SKETCH_SYSTEM:
                self.prompts["sketch"].append(prompt)
                sketch = sketches.pop(0)
                if isinstance(sketch, Exception):
                    raise sketch
                return json.dumps({"informal": "증명", "sketch": sketch})
            if system == sketch_engine.FILL_SYSTEM:
                self.prompts["fill"].append(prompt)
                return json.dumps({"tactics": fills.pop(0) if fills else "exact nope"})
            if system == sketch_engine.SPLIT_SYSTEM:
                self.prompts["split"].append(prompt)
                return json.dumps({"informal": "분해", "tactics": splits.pop(0)})
            return '검토 의견'
        claude = type('Client', (), {'is_mock': False, 'model_id': 'claude', 'name': 'Claude'})()
        claude.complete = AsyncMock(side_effect=handler)
        self.verify = AsyncMock(return_value={'status': 'verified', 'log': 'ok', 'axioms': []})
        self.tactics = []
        respond = respond or fake_lean(judge)
        with patch('proof_orchestrator.get_clients', return_value={'claude': claude}), \
             patch('lean_runner.availability', AsyncMock(return_value={'available': True})), \
             patch('theorem_retrieval.search', return_value={'mode': 't', 'past_proofs': [], 'theorems': []}), \
             patch('lean_repl.respond', respond), \
             patch('lean_repl.session', fake_session(respond, judge, self.tactics)), \
             patch('lean_runner.verify', self.verify), \
             patch('sketch_engine.AUTOMATION', ('simp', 'norm_num', 'exact?')):
            research.launch(p, RunRequest(critic='claude', survey_first=False, fill_model='', max_attempts=max_attempts, max_seconds=60, direct_first=False))
            await research.TASKS['t']
        return storage.get_project('t')

    async def test_automation_closes_easy_holes_and_the_fill_model_the_rest(self):
        p = await self.run_search({("h1", "norm_num"): True, ("h2", "exact magic"): True},
                                  fills=["exact wrong", "exact magic"])
        node = p['nodes'][0]
        self.assertEqual(node['status'], 'verified')
        holes = node['sketches'][0]['holes']
        self.assertEqual([(h['status'], h['by']) for h in holes],
                         [('closed', 'automation:norm_num'), ('closed', 'model:Claude')])
        proof = self.verify.call_args.args[1]
        self.assertIn("    norm_num", proof)
        self.assertIn("    exact magic", proof)
        self.assertNotIn("sorry", proof)
        self.assertIn("exact wrong failed", self.prompts["fill"][1])   # Lean's error fed back
        self.assertIn("⊢ goal of h2", self.prompts["fill"][0])          # the hole's own goal

    async def test_exact_search_answer_becomes_the_fill(self):
        p = await self.run_search({("h1", "exact?"): True, ("h1", "exact found_h1"): True, ("h2", "simp"): True})
        holes = p['nodes'][0]['sketches'][0]['holes']
        self.assertEqual(holes[0]['fill'], 'exact found_h1')
        self.assertNotIn("exact?", self.verify.call_args.args[1])

    async def test_a_stuck_hole_is_split_into_easier_holes(self):
        p = await self.run_search({("h1", "simp"): True, ("h2", "exact h3"): True, ("h3", "norm_num"): True},
                                  splits=["have h3 : b ≤ b := by\n  sorry\nexact h3"], max_attempts=1)
        node = p['nodes'][0]
        self.assertEqual(node['status'], 'verified')
        by = {h['goal'].split()[-1]: (h['status'], h['by']) for h in node['sketches'][0]['holes']}
        self.assertEqual(by['h2'], ('closed', 'split:Claude'))
        self.assertEqual(by['h3'], ('closed', 'automation:norm_num'))
        self.assertIn("have h3 : b ≤ b := by", self.verify.call_args.args[1])

    async def test_a_sketch_lean_rejects_is_sent_back_with_the_errors(self):
        broken = SKETCH.replace("  exact le_trans h1 h2", "  bad step")
        p = await self.run_search({("h1", "simp"): True, ("h2", "simp"): True}, sketches=[broken, SKETCH])
        self.assertEqual(p['nodes'][0]['status'], 'verified')
        self.assertEqual(len(self.prompts["sketch"]), 2)
        self.assertIn("bad step", self.prompts["sketch"][1])

    async def test_an_empty_sketch_answer_is_one_failed_try_not_the_end_of_the_node(self):
        p = await self.run_search({("h1", "simp"): True, ("h2", "simp"): True},
                                  sketches=[ValueError("Gemini가 빈 응답을 반환했습니다."), SKETCH])
        self.assertEqual(p['nodes'][0]['status'], 'verified')
        self.assertIn("빈 응답", self.prompts["sketch"][1])
        self.assertFalse(any(e['kind'] == 'node_failed' for e in p['events']))

    async def test_a_hole_that_cannot_be_closed_kills_its_sketch(self):
        with patch('sketch_engine.MAX_DEPTH', 0):
            p = await self.run_search({("h2", "simp"): True}, max_attempts=1)
        node = p['nodes'][0]
        self.assertEqual(node['status'], 'unverified')
        self.assertEqual(node['sketches'][0]['status'], 'failed')
        self.verify.assert_not_awaited()

    async def test_a_sketch_that_burns_its_hole_budget_is_given_up(self):
        with patch('sketch_engine.HOLE_CALLS', 1):
            p = await self.run_search({("h2", "simp"): True}, max_attempts=3)
        self.assertEqual(len(self.prompts["fill"]), 1)                 # one call, then the skeleton is dropped
        self.assertTrue(any('뼈대를 접습니다' in e['text'] for e in p['events']))
        self.assertEqual(p['nodes'][0]['sketches'][0]['status'], 'failed')

    async def test_automation_runs_on_proof_states_and_learns_closers(self):
        p = await self.run_search({("h1", "norm_num"): True, ("h2", "exact magic"): True},
                                  fills=["exact magic"])
        self.assertIn(("h1", "norm_num"), self.tactics)                # tried on the proof state
        stats = experience.stats()
        self.assertEqual(stats["closer"], 2)                          # automation's and the model's
        self.assertEqual(stats["node"], 1)
        self.assertEqual(p['nodes'][0]['status'], 'verified')

    async def test_a_closer_from_experience_is_tried_before_fixed_automation(self):
        experience.record("closer", "⊢ goal of h2", {"goal": "⊢ goal of h2", "tactics": ["exact learned"], "by": "m"})
        p = await self.run_search({("h1", "simp"): True, ("h2", "exact learned"): True})
        holes = p['nodes'][0]['sketches'][0]['holes']
        self.assertEqual(holes[1]['by'], 'automation:exact learned')
        self.assertEqual([t for o, t in self.tactics if o == "h2"][0], "exact learned")
        self.assertEqual(self.prompts["fill"], [])                     # no model call needed

    async def test_dead_ends_are_remembered_and_shown_to_later_fills(self):
        with patch('sketch_engine.MAX_DEPTH', 0):
            await self.run_search({("h1", "simp"): True}, fills=["exact nope1"], max_attempts=1)
        self.assertEqual(experience.stats()["dead_end"], 1)
        context = experience.hole_context("⊢ goal of h2")
        self.assertIn("nope1 failed", json.dumps(context["dead_ends_on_similar_goals"]))

    async def test_without_lean_workers_the_whole_proof_search_runs(self):
        with patch('proof_orchestrator.repair_loop', AsyncMock()) as whole:
            p = await self.run_search({}, respond=AsyncMock(side_effect=lean_repl.Unavailable("no image")))
        whole.assert_awaited_once()
        self.assertTrue(any('증명 전체를 쓰는 방식' in e['text'] for e in p['events']))


class FillClientTests(unittest.TestCase):
    def test_the_fill_model_then_each_other_family_once_at_fallback_effort(self):
        import models
        req = RunRequest(fill_model='gemini-4-argon', fill_effort='high')
        writers = [models.ModelClient('claude'), models.ModelClient('gpt'), models.ModelClient('gemini')]
        with patch.object(models.ModelClient, 'is_mock', False):
            fillers = sketch_engine.fill_clients(req, writers)
        self.assertEqual([f.model_id for f in fillers], ['gemini', 'claude', 'gpt'])   # gemini not twice
        self.assertEqual([f._effort for f in fillers], ['high', sketch_engine.FALLBACK_EFFORT, sketch_engine.FALLBACK_EFFORT])
        self.assertEqual(fillers[2].api_model(), writers[1].api_model())

    def test_a_hole_gets_at_most_fill_tries_calls(self):
        self.assertLessEqual(sketch_engine.FILL_TRIES, 2)


if __name__ == '__main__':
    unittest.main()
