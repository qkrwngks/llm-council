import asyncio
import json
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import experience
import proof_orchestrator as research
import storage
from proof_types import Plan, RunRequest


def plan(lemmas, goal_deps, formal="∀ n : ℕ, n + 0 = n"):
    return Plan.model_validate({"interpretation": "x", "formal_statement": formal, "strategies": ["s"],
                                "lemmas": [{"id": i, "title": i, "statement": st} for i, st in lemmas],
                                "goal_dependencies": goal_deps})


class StorageCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_db = storage.DB_PATH
        storage.DB_PATH = os.path.join(self.temp.name, 'test.db')
        storage.init_db(); storage.init_research()

    def tearDown(self):
        storage.DB_PATH = self.old_db
        self.temp.cleanup()

    def project(self, nodes=(), **extra):
        return storage.save_project({**dict(id='t', title='t', problem='x', assumptions='', nodes=list(nodes),
                                            plan=None, sources=[], reviews=[], runs=[], events=[], status='ready'),
                                     **extra}, new=True)


class MergeTests(unittest.TestCase):
    def test_plans_share_identical_lemmas_and_the_goal_keeps_one_route_per_plan(self):
        a = plan([("lemma_base", "True"), ("lemma_step", "1 = 1")], ["lemma_base", "lemma_step"])
        b = plan([("lemma_base", "True"), ("lemma_other", "2 = 2")], ["lemma_base", "lemma_other"])
        nodes, records = research.merge_plans({}, [a, b])
        ids = [n["id"] for n in nodes]
        self.assertEqual(ids, ["lemma_base", "lemma_step", "lemma_b_other", "goal"])
        self.assertEqual(nodes[0]["plans"], ["a", "b"])                       # shared, proved once
        goal = nodes[-1]
        self.assertEqual(goal["alternatives"], [{"plan": "a", "depends_on": ["lemma_base", "lemma_step"]},
                                                {"plan": "b", "depends_on": ["lemma_base", "lemma_b_other"]}])
        self.assertEqual(records[1]["lemma_ids"], ["lemma_base", "lemma_b_other"])


def node(node_id, deps=(), status="unverified", plans=("a",), attempts=0, **extra):
    n = research.new_node(node_id, node_id, "True", list(deps))
    n.update(confirmed=True, status=status, plans=list(plans), attempts=[{}] * attempts,
             proof="by\n  trivial" if status == "verified" else None, **extra)
    return n


class ReadinessTests(unittest.TestCase):
    def test_goal_is_ready_when_any_plan_is_complete(self):
        goal = node("goal", ["lemma_a1"], plans=("a", "b"), alternatives=[
            {"plan": "a", "depends_on": ["lemma_a1"]}, {"plan": "b", "depends_on": ["lemma_b1"]}])
        p = {"nodes": [node("lemma_a1"), node("lemma_b1", status="verified", plans=("b",)), goal]}
        self.assertEqual(research.dep_ids(p, goal), ["lemma_b1"])
        self.assertEqual([d["id"] for d in research.dependencies(p, goal)], ["lemma_b1"])
        self.assertIn(goal, research.ready_nodes(p))
        p["nodes"][1]["status"] = "unverified"
        self.assertIsNone(research.dep_ids(p, goal))
        with self.assertRaises(ValueError):
            research.dependencies(p, goal)

    def test_schedule_goal_then_progress_then_shared_then_weak_plans_last(self):
        nodes = [node("lemma_c1", plans=("c",)),                       # plan c: counterexample candidate
                 node("lemma_a_done", status="verified"), node("lemma_a2"),  # plan a: half done
                 node("lemma_b1", plans=("b",)), node("lemma_shared", plans=("b", "c")),
                 node("goal", plans=("a", "b", "c"))]
        plans = [{"tag": "a", "lemma_ids": ["lemma_a_done", "lemma_a2"]},
                 {"tag": "b", "lemma_ids": ["lemma_b1", "lemma_shared"]},
                 {"tag": "c", "lemma_ids": ["lemma_c1", "lemma_shared"]}]
        p = {"nodes": nodes, "plans": plans, "numeric_screens": [
            {"target": "lemma_c1", "statement": "True", "result": {"status": "counterexample_candidate"}}]}
        order = [n["id"] for n in research.schedule(p, [n for n in nodes if n["status"] != "verified"])]
        self.assertEqual(order, ["goal", "lemma_a2", "lemma_shared", "lemma_b1", "lemma_c1"])


class ProofPhaseTests(StorageCase):
    async def run_phase(self, nodes, outcome, **req):
        p = self.project(nodes)
        self.active, self.peak, self.order = 0, 0, []

        async def fake_prove(p, run, req, node, *args):
            self.order.append(node["id"])
            self.active += 1
            self.peak = max(self.peak, self.active)
            await asyncio.sleep(0.02)
            self.active -= 1
            if outcome(node["id"]):
                node.update(status="verified", proof="by\n  trivial")
        claude = type('Client', (), {'is_mock': False, 'model_id': 'claude', 'name': 'Claude'})()
        with patch('proof_orchestrator.get_clients', return_value={'claude': claude}), \
             patch('lean_runner.availability', AsyncMock(return_value={'available': True})), \
             patch('proof_orchestrator.prove_node', fake_prove):
            research.launch(p, RunRequest(critic='claude', survey_first=False, **req))
            await research.TASKS['t']
        return storage.get_project('t')

    async def test_ready_nodes_run_together_and_newly_ready_ones_join_the_run(self):
        p = await self.run_phase([node("lemma_x"), node("lemma_y"), node("goal", ["lemma_x", "lemma_y"])],
                                 lambda _id: True, parallel_nodes=3)
        self.assertEqual(self.order, ["lemma_x", "lemma_y", "goal"])
        self.assertEqual(self.peak, 2)
        self.assertEqual(p['status'], 'verified')
        self.assertEqual(p['runs'][-1]['targets'], ["lemma_x", "lemma_y", "goal"])

    async def test_parallel_limit_is_respected(self):
        await self.run_phase([node(f"lemma_{i}") for i in range(4)] + [node("goal", [f"lemma_{i}" for i in range(4)])],
                             lambda _id: True, parallel_nodes=2)
        self.assertEqual(self.peak, 2)

    async def test_a_failed_node_is_not_retried_and_its_dependents_wait(self):
        p = await self.run_phase([node("lemma_x"), node("lemma_y"), node("goal", ["lemma_x", "lemma_y"])],
                                 lambda node_id: node_id != "lemma_x")
        self.assertEqual(sorted(self.order), ["lemma_x", "lemma_y"])
        self.assertEqual(p['status'], 'blocked')


class AlternativePlanTests(StorageCase):
    async def test_alternative_plans_take_other_routes_to_the_same_goal(self):
        p = self.project(status='draft')
        a = {"interpretation": "x", "formal_statement": "∀ n : ℕ, n + 0 = n", "strategies": ["직접"],
             "lemmas": [{"id": "lemma_direct", "title": "직접", "statement": "True"}], "goal_dependencies": ["lemma_direct"]}
        b = {**a, "strategies": ["귀납"], "lemmas": [{"id": "lemma_induct", "title": "귀납", "statement": "1 = 1"}],
             "goal_dependencies": ["lemma_induct"]}
        answers = {"b": [json.dumps({**b, "formal_statement": "∀ n : ℕ, 0 + n = n"}), json.dumps(b)]}
        prompts = []

        def handler(system, prompt):
            if system == research.REFORMULATE_SYSTEM:
                return json.dumps({"reformulations": [{"field": "귀납법", "restatement": "r"}]})
            if system == research.PLAN_SYSTEM:
                prompts.append(json.loads(prompt.split("\n\nYour previous answer")[0]))
                return answers["b"].pop(0) if "alternative_to" in prompts[-1] else json.dumps(a)
            return "검토"
        claude = type('Client', (), {'is_mock': False, 'model_id': 'claude', 'name': 'Claude'})()
        claude.complete = AsyncMock(side_effect=handler)
        with patch('proof_orchestrator.get_clients', return_value={'claude': claude}), \
             patch('numeric_screen.screen', return_value={'status': 'no_violation_found'}):
            research.launch(p, RunRequest(critic='claude', survey_first=False, plans=2, cross_critique=False))
            await research.TASKS['t']
        p = storage.get_project('t')
        self.assertEqual(p['status'], 'awaiting_review')
        self.assertEqual([x['tag'] for x in p['plans']], ['a', 'b'])
        self.assertEqual([n['id'] for n in p['nodes']], ['lemma_direct', 'lemma_b_induct', 'goal'])
        goal = p['nodes'][-1]
        self.assertEqual(goal['statement'], "∀ n : ℕ, n + 0 = n")
        self.assertEqual([alt['depends_on'] for alt in goal['alternatives']], [['lemma_direct'], ['lemma_b_induct']])
        self.assertEqual(prompts[1]['lens'], '귀납법')
        self.assertEqual(prompts[1]['required_formal_statement'], "∀ n : ℕ, n + 0 = n")
        self.assertEqual(sum(e['kind'] == 'format_retry' for e in p['events']), 1)   # wrong goal sent back


def seat(model_id, handler, log):
    client = type('Client', (), {'is_mock': False, 'model_id': model_id, 'name': model_id})()

    async def complete(system, prompt):
        log.append((model_id, system, prompt))
        return handler(model_id, system, prompt)
    client.complete = complete
    return client


PLAN_A = {"interpretation": "x", "formal_statement": "∀ n : ℕ, n + 0 = n", "strategies": ["직접"],
          "lemmas": [{"id": "lemma_direct", "title": "직접", "statement": "True"}], "goal_dependencies": ["lemma_direct"]}
PLAN_B = {**PLAN_A, "strategies": ["귀납"], "lemmas": [{"id": "lemma_induct", "title": "귀납", "statement": "1 = 1"}],
          "goal_dependencies": ["lemma_induct"]}


class CrossCritiqueTests(StorageCase):
    async def plan(self, handler, **req):
        p = self.project(status='draft', **req.pop('extra', {}))
        self.log = []
        clients = {m: seat(m, handler, self.log) for m in ('claude', 'gpt')}
        with patch('proof_orchestrator.get_clients', return_value=clients), \
             patch('numeric_screen.screen', return_value={'status': 'no_violation_found'}):
            research.launch(p, RunRequest(critic='claude', survey_first=False, search_writers=['gpt'], **req))
            await research.TASKS['t']
        return storage.get_project('t')

    async def test_plans_are_reviewed_by_another_seat_and_revised_by_their_author(self):
        def handler(model, system, prompt):
            if system == research.REFORMULATE_SYSTEM:
                return json.dumps({"reformulations": [{"field": "귀납법", "restatement": "r"}]})
            if system == research.CROSS_CRITIQUE_SYSTEM:
                return json.dumps({"score": 8 if model == "gpt" else 3, "suspect_lemmas": [],
                                   "advice": f"{model}의 조언"})
            if system == research.PLAN_SYSTEM:
                data = json.loads(prompt.split("\n\nYour previous answer")[0])
                if data.get("revise"):
                    plan = data["your_plan"]
                    plan["lemmas"][0]["statement"] = plan["lemmas"][0]["statement"] + " ∧ True"
                    return json.dumps(plan)
                return json.dumps(PLAN_B if "alternative_to" in data else PLAN_A)
            return "검토"
        p = await self.plan(handler, plans=2)
        a, b = p['plans']
        self.assertEqual((a['model'], a['critique']['by'], a['critique']['score']), ('claude', 'gpt', 8))
        self.assertEqual((b['model'], b['critique']['by'], b['critique']['score']), ('gpt', 'claude', 3))
        self.assertTrue(a['revised'] and b['revised'])
        self.assertEqual([n['statement'] for n in p['nodes'][:2]], ["True ∧ True", "1 = 1 ∧ True"])
        revisions = [json.loads(x[2]) for x in self.log if x[1] == research.PLAN_SYSTEM and '"revise"' in x[2]]
        by_author = {x[0] for x in self.log if x[1] == research.PLAN_SYSTEM and '"revise"' in x[2]}
        self.assertEqual(by_author, {'claude', 'gpt'})
        self.assertIn("gpt의 조언", json.dumps(revisions, ensure_ascii=False))
        self.assertTrue(all(len(r['other_plans']) == 1 for r in revisions))   # each sees the other plan
        self.assertEqual(experience.stats()['plan'], 2)

    async def test_a_failed_critique_keeps_the_plan(self):
        def handler(model, system, prompt):
            if system == research.PLAN_SYSTEM:
                return json.dumps(PLAN_B if "alternative_to" in prompt else PLAN_A)
            return "not json"
        p = await self.plan(handler, plans=2)
        self.assertEqual(p['status'], 'awaiting_review')
        self.assertFalse(any(x.get('revised') for x in p['plans']))
        self.assertEqual([n['statement'] for n in p['nodes'][:2]], ["True", "1 = 1"])

    async def test_a_fixed_formal_statement_binds_plan_a_and_experience_reaches_the_next_planner(self):
        experience.record("plan", "x", {"problem": "x", "lens": "귀납법", "progress": 1.0, "proved_goal": True})
        wrong = {**PLAN_A, "formal_statement": "∀ n : ℕ, 0 + n = n"}
        answers = [json.dumps(wrong), json.dumps(PLAN_A)]

        def handler(model, system, prompt):
            if system == research.PLAN_SYSTEM:
                return answers.pop(0)
            return "검토"
        p = await self.plan(handler, plans=1, extra={"formal_statement": "∀ n : ℕ, n + 0 = n"})
        self.assertEqual(p['nodes'][-1]['statement'], "∀ n : ℕ, n + 0 = n")
        first = json.loads(next(x[2] for x in self.log if x[1] == research.PLAN_SYSTEM))
        self.assertEqual(first['required_formal_statement'], "∀ n : ℕ, n + 0 = n")
        self.assertEqual(first['experience'][0]['lens'], "귀납법")

    def test_critique_score_breaks_progress_ties_in_the_schedule(self):
        nodes = [node("lemma_a1"), node("lemma_b1", plans=("b",)), node("goal", plans=("a", "b"))]
        p = {"nodes": nodes, "plans": [{"tag": "a", "lemma_ids": ["lemma_a1"], "critique": {"score": 3}},
                                       {"tag": "b", "lemma_ids": ["lemma_b1"], "critique": {"score": 9}}]}
        order = [n["id"] for n in research.schedule(p, nodes[:2])]
        self.assertEqual(order, ["lemma_b1", "lemma_a1"])


class BudgetTests(StorageCase):
    async def test_the_cost_cap_ends_the_run_and_keeps_its_work(self):
        p = self.project(status='draft')
        claude = type('Client', (), {'is_mock': False, 'model_id': 'claude', 'name': 'Claude'})()
        claude.complete = AsyncMock(return_value="{}")
        with patch('proof_orchestrator.get_clients', return_value={'claude': claude}), \
             patch('proof_orchestrator.run_cost', return_value=5.0):
            research.launch(p, RunRequest(critic='claude', survey_first=False, max_cost_usd=2))
            await research.TASKS['t']
        p = storage.get_project('t')
        self.assertEqual(p['runs'][-1]['status'], 'budget')
        claude.complete.assert_not_awaited()
        self.assertTrue(any(e['kind'] == 'budget' for e in p['events']))


class DirectFirstTests(StorageCase):
    """Easy goals and lemmas end with a plain proof, before any plan, review or sketch."""

    async def launch(self, p, handler, verdict, **req):
        self.log = []
        claude = seat('claude', handler, self.log)
        verify = AsyncMock(side_effect=lambda statement, proof, deps=None: {
            'status': 'verified' if verdict(proof) else 'failed', 'log': 'error: nope', 'axioms': []})
        with patch('proof_orchestrator.get_clients', return_value={'claude': claude}), \
             patch('lean_runner.availability', AsyncMock(return_value={'available': True})), \
             patch('lean_runner.verify', verify), \
             patch('theorem_retrieval.search', return_value={'mode': 't', 'past_proofs': [], 'theorems': []}), \
             patch('numeric_screen.screen', return_value={'status': 'no_violation_found'}):
            research.launch(p, RunRequest(critic='claude', survey_first=False, **req))
            await research.TASKS['t']
        return storage.get_project('t')

    def systems(self):
        return [x[1] for x in self.log]

    async def test_an_easy_lemma_is_proved_directly_without_review_or_sketch(self):
        p = self.project([node("lemma_x"), node("goal", ["lemma_x"])])
        answer = json.dumps({"proof": "by\n  trivial"})
        # explain_proof=False: this counts the search's calls, not the reading that follows it
        p = await self.launch(p, lambda m, system, prompt: answer if system == research.PROOF_SYSTEM else "검토",
                              lambda proof: True, explain_proof=False)
        self.assertEqual(p['status'], 'verified')
        self.assertEqual(self.systems(), [research.PROOF_SYSTEM, research.PROOF_SYSTEM])   # one call per node
        self.assertTrue(all(a.get('direct') for n in p['nodes'] for a in n['attempts']))

    async def test_a_fixed_goal_proved_directly_needs_no_plan(self):
        p = self.project(status='draft', formal_statement="∀ n : ℕ, n + 0 = n")
        answer = json.dumps({"proof": "by\n  simp"})
        p = await self.launch(p, lambda m, system, prompt: answer if system == research.PROOF_SYSTEM else "{}",
                              lambda proof: True, plans=2)
        self.assertEqual(p['status'], 'verified')
        self.assertNotIn(research.PLAN_SYSTEM, self.systems())
        self.assertEqual([n['id'] for n in p['nodes']], ['goal'])

    async def test_a_failed_direct_attempt_informs_the_plan_and_is_not_repeated(self):
        p = self.project(status='draft', formal_statement="∀ n : ℕ, n + 0 = n")

        def handler(model, system, prompt):
            if system == research.PROOF_SYSTEM:
                first = not json.loads(prompt)["previous_attempts"]
                return json.dumps({"proof": "by\n  simp" if first else "by\n  omega"})
            if system == research.PLAN_SYSTEM:
                return json.dumps({**PLAN_A, "lemmas": [], "goal_dependencies": []})
            return "검토"
        p = await self.launch(p, handler, lambda proof: False, plans=1)
        plan_prompt = json.loads(next(x[2] for x in self.log if x[1] == research.PLAN_SYSTEM))
        self.assertEqual(len(plan_prompt['direct_attempts']), 2)
        self.assertIn('nope', plan_prompt['direct_attempts'][0]['lean'])
        goal = p['nodes'][-1]
        self.assertEqual(len(goal['attempts']), 2)
        self.assertTrue(research.tried_directly(goal))


if __name__ == '__main__':
    unittest.main()
