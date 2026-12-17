import json
import shutil
import subprocess
import unittest
from unittest.mock import AsyncMock, patch

import cert_track
import lean_runner
import proof_orchestrator as po
import storage
from proof_types import LemmaProposal
from tests.test_survey import StorageCase

GOOD = '''from flint import arb
cells, ok = 0, True
for i in range(64):
    x = arb(-1) + arb(2) * arb(i) / 64 + arb(0, 1) / 64 * 0  # left end
    lo = arb(-1) + arb(2) * arb(i) / 64
    box = lo.union(lo + arb(2) / 64)
    ok = ok and (box * box + 1 > 0)
    cells += 1
import json
print(json.dumps({"certified": bool(ok), "cells": cells, "detail": "x^2+1 > 0 on [-1,1]"}))
'''


def docker_ready():
    if not shutil.which("docker"):
        return False
    try:
        return subprocess.run(["docker", "image", "inspect", cert_track.IMAGE], capture_output=True, timeout=10).returncode == 0
    except Exception:
        return False


class Seat:
    def __init__(self, name, answers):
        self.name, self.model_id, self.is_mock = name.upper(), name, False
        self.complete = AsyncMock(side_effect=answers)


class CertTrackTests(StorageCase):
    def test_a_certify_lemma_needs_a_claim_and_cannot_be_cited(self):
        base = dict(id="lemma_box", title="t", statement="True", method="certify")
        with self.assertRaises(ValueError):
            LemmaProposal(**base)
        LemmaProposal(**base, claim="x^2+1>0 on [-1,1]")

    def test_the_verdict_is_the_last_json_line(self):
        self.assertEqual(cert_track.verdict_of('noise\n{"certified": true, "cells": 3}\n')["cells"], 3)
        self.assertIsNone(cert_track.verdict_of('{"x": 1}'))

    @unittest.skipUnless(docker_ready(), "certification image not built")
    async def test_programs_run_in_the_sandbox_without_network(self):
        verdict, _ = await cert_track.run_program(GOOD, timeout=120)
        self.assertTrue(verdict["certified"])
        verdict, output = await cert_track.run_program("import urllib.request\nurllib.request.urlopen('http://example.com')",
                                                       timeout=120)
        self.assertIsNone(verdict)                                   # no network: the program fails

    async def certify(self, verdicts, faithful=True, project_id='t'):
        node = po.new_node("lemma_box", "상자 검사", "∀ x : ℝ, x ^ 2 + 1 > 0")
        node.update(confirmed=True, status="unverified", method="certify", claim="x^2+1>0 on [-1,1]")
        p = self.project(id=project_id, nodes=[node])
        program = json.dumps({"code": "print(1)", "explanation": "e"})
        a, b = Seat("claude", [program] * 2), Seat("gpt", [program] * 2)
        reviewer = Seat("gemini", [json.dumps({"faithful": faithful, "issues": []})])
        runs = iter(verdicts)
        with patch("cert_track.run_program", AsyncMock(side_effect=lambda code: (next(runs), "out"))):
            ok = await cert_track.certify_node(p, {"calls": [], "config": {}}, node, [a, b, reviewer], reviewer)
        return ok, node

    async def test_two_independent_programs_and_a_faithful_review_certify(self):
        ok, node = await self.certify([{"certified": True}, {"certified": True}])
        self.assertTrue(ok)
        self.assertEqual((node["kind"], node["status"]), ("certified", "certified"))
        self.assertTrue(po.settled(node))
        self.assertEqual(len(node["certificate"]["programs"]), 2)

    async def test_one_failing_program_or_an_unfaithful_review_is_not_enough(self):
        ok, node = await self.certify([{"certified": True}, {"certified": False}, {"certified": False}])
        self.assertFalse(ok)
        self.assertNotEqual(node.get("kind"), "certified")
        ok, node = await self.certify([{"certified": True}, {"certified": True}], faithful=False, project_id='t2')
        self.assertFalse(ok)

    def test_a_certified_lemma_is_a_hypothesis_of_the_lean_goal(self):
        dep = {"id": "lemma_box", "statement": "∀ x : ℝ, x ^ 2 + 1 > 0", "kind": "certified", "depends_on": []}
        source = lean_runner.source_for("(2:ℝ) ^ 2 + 1 > 0", "by\n  exact lemma_box 2", [dep])
        self.assertIn("theorem council_goal (lemma_box : ∀ x : ℝ, x ^ 2 + 1 > 0)", source)
        self.assertNotIn("theorem lemma_box", source)


if __name__ == "__main__":
    unittest.main()
