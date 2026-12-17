import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import proof_orchestrator as po


class Seat:
    def __init__(self, name):
        self.name = self.model_id = name


class SeatRotationTests(unittest.IsolatedAsyncioTestCase):
    """Parallel nodes are led by different seats, each criticized by another family."""

    async def test_seats_take_turns_leading_nodes(self):
        seats = [Seat(n) for n in ("Claude", "GPT", "Gemini")]
        clients = {s.name.lower(): s for s in seats}
        nodes = [{"id": f"case_{i}", "title": f"c{i}", "attempts": [], "kind": "case"} for i in range(4)]
        p = {"nodes": nodes, "events": []}
        req = SimpleNamespace(parallel_nodes=4, target=None, search_writers=["gpt", "gemini"])
        led = []

        async def prove(p, run, req, node, lead, critic, crew, context):
            led.append((node["id"], lead.name, critic.name, [s.name for s in crew]))

        with patch.object(po.lean_runner, "availability", AsyncMock(return_value={"available": True})), \
             patch.object(po, "ready_nodes", lambda p, cases: [n for n in p["nodes"]]), \
             patch.object(po, "schedule", lambda p, c: c), patch.object(po, "quota_blocked", lambda w: False), \
             patch.object(po, "prove_node", prove), patch.object(po, "checkpoint", lambda p: None):
            await po.proof_phase(p, {}, req, clients, clients["claude"], clients["gpt"], "{}", cases=True)
        self.assertEqual([(l, c) for _, l, c, _ in sorted(led)],
                         [("Claude", "GPT"), ("GPT", "Gemini"), ("Gemini", "Claude"), ("Claude", "GPT")])
        self.assertEqual(sorted(led)[1][3], ["GPT", "Gemini", "Claude"])

    async def test_a_seat_out_of_credit_leaves_the_rotation_and_none_left_stops_new_nodes(self):
        seats = [Seat(n) for n in ("Claude", "GPT", "Gemini")]
        clients = {s.name.lower(): s for s in seats}
        nodes = [{"id": f"case_{i}", "title": f"c{i}", "attempts": [], "kind": "case"} for i in range(5)]
        p = {"nodes": nodes, "events": []}
        req = SimpleNamespace(parallel_nodes=1, target=None, search_writers=["gpt", "gemini"])
        blocked, led = set(), []

        async def prove(p, run, req, node, lead, critic, crew, context):
            led.append(lead.name)
            blocked.add({"case_0": "GPT", "case_1": "Claude", "case_2": "Gemini"}.get(node["id"], ""))

        with patch.object(po.lean_runner, "availability", AsyncMock(return_value={"available": True})), \
             patch.object(po, "ready_nodes", lambda p, cases: [n for n in p["nodes"]]), \
             patch.object(po, "schedule", lambda p, c: c), patch.object(po, "quota_blocked", lambda w: w in blocked), \
             patch.object(po, "prove_node", prove), patch.object(po, "checkpoint", lambda p: None):
            await po.proof_phase(p, {}, req, clients, clients["claude"], clients["gpt"], "{}", cases=True)
        self.assertNotIn("GPT", led[1:])                      # out of credit after case_0
        self.assertEqual(len(led), 3)                         # nothing starts once every seat is out
        self.assertEqual(sum(e["kind"] == "budget" for e in p["events"]), 1)


if __name__ == "__main__":
    unittest.main()
