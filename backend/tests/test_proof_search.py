"""Tests for theorem_retrieval (premise search) and proof_search (failure actions)."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import proof_search
import theorem_retrieval
from proof_search import classify, diagnostic_key, next_action, proof_key
from theorem_retrieval import extract_file, search, statement_key, strip_comments


class StripComments(unittest.TestCase):
    def test_removes_nested_and_line_comments_preserving_lines(self):
        text = "theorem a /- outer /- inner -/ still -/ : True\n-- gone\ntheorem b : True"
        out = strip_comments(text)
        self.assertNotIn("inner", out)
        self.assertNotIn("gone", out)
        self.assertEqual(out.count("\n"), text.count("\n"))
        self.assertIn("theorem a", out)
        self.assertIn("theorem b", out)

    def test_comment_markers_inside_strings_are_kept(self):
        self.assertIn("--x", strip_comments('example : s = "--x" := rfl'))


class ExtractFile(unittest.TestCase):
    def extract(self, text):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            f = root / "Mathlib" / "A.lean"
            f.parent.mkdir()
            f.write_text(text)
            return extract_file(f, root, "rev123")

    def test_namespace_prefix_and_variables_context(self):
        records = self.extract(
            "namespace Nat\nvariable (n : ℕ)\ntheorem my_lemma : n + 0 = n := by simp\nend Nat\n")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["name"], "Nat.my_lemma")
        self.assertEqual(records[0]["context"], ["variable (n : ℕ)"])
        self.assertIn("n + 0 = n", records[0]["declaration"])
        self.assertNotIn(":=", records[0]["declaration"])

    def test_multiline_signature_and_root_prefix(self):
        records = self.extract(
            "namespace X\ntheorem _root_.top (a : ℕ) :\n    a = a := rfl\nend X\n")
        self.assertEqual(records[0]["name"], "top")
        self.assertIn("a = a", records[0]["declaration"])

    def test_private_and_malformed_are_skipped(self):
        records = self.extract("private theorem hidden : True := trivial\ntheorem ok : True := trivial\n")
        self.assertEqual([r["name"] for r in records], ["ok"])

    def test_section_scoping_drops_variables(self):
        records = self.extract(
            "section\nvariable (m : ℕ)\nend\ntheorem after : True := trivial\n")
        self.assertEqual(records[0]["context"], [])


class SearchModes(unittest.TestCase):
    def test_bootstrap_mode_without_index(self):
        with mock.patch.dict(os.environ, {"COUNCIL_THEOREM_INDEX": "/nonexistent/index.json"}):
            result = search("a + b = b + a over Nat addition comm", include_projects=False)
        self.assertEqual(result["mode"], "bootstrap_hints")
        self.assertTrue(any(h["name"] == "Nat.add_comm" for h in result["theorems"]))
        self.assertIn("hints", result["notice"].lower() + result["notice"])

    def test_source_index_mode_and_ranking(self):
        records = [
            {"name": "Poly.deriv_eval", "declaration": "theorem deriv_eval : deriv p = q", "context": []},
            {"name": "Group.mul_comm", "declaration": "theorem mul_comm : a * b = b * a", "context": []},
        ]
        payload = {"format_version": 1, "toolchain": theorem_retrieval.PINNED_TOOLCHAIN,
                   "mathlib_version": theorem_retrieval.PINNED_MATHLIB, "records": records}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "index.json"
            path.write_text(json.dumps(payload))
            with mock.patch.dict(os.environ, {"COUNCIL_THEOREM_INDEX": str(path)}):
                theorem_retrieval._CACHE.clear()
                result = search("deriv of polynomial eval", include_projects=False)
        self.assertEqual(result["mode"], "source_index")
        self.assertEqual(result["theorems"][0]["name"], "Poly.deriv_eval")

    def test_mismatched_index_version_is_rejected(self):
        payload = {"format_version": 1, "toolchain": "leanprover/lean4:v4.0.0",
                   "mathlib_version": theorem_retrieval.PINNED_MATHLIB, "records": []}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "index.json"
            path.write_text(json.dumps(payload))
            with mock.patch.dict(os.environ, {"COUNCIL_THEOREM_INDEX": str(path)}):
                theorem_retrieval._CACHE.clear()
                with self.assertRaises(ValueError):
                    search("anything", include_projects=False)

    def test_diagnostic_names_boost_matches(self):
        with mock.patch.dict(os.environ, {"COUNCIL_THEOREM_INDEX": "/nonexistent/index.json"}):
            result = search("x = x", "unknown identifier 'Nat.mul_comm'", include_projects=False)
        self.assertTrue(any(h["name"] == "Nat.mul_comm" for h in result["theorems"]))

    def test_statement_key_ignores_whitespace(self):
        self.assertEqual(statement_key("a +  b = c"), statement_key("a + b = c"))
        self.assertNotEqual(statement_key("a + b = c"), statement_key("a + b = d"))


class Classify(unittest.TestCase):
    def check(self, expected, **result):
        self.assertEqual(classify(result), expected)

    def test_statuses(self):
        self.check("unavailable", status="unavailable", log="")
        self.check("protocol", status="invalid_output", log="")
        self.check("unsupported_syntax", status="rejected", log="whatever")
        self.check("timeout", status="timeout", log="")
        self.check("verified", status="verified", log="")

    def test_log_patterns(self):
        self.check("unknown_lemma", status="failed", log="unknown identifier 'Nat.foo'")
        self.check("type_mismatch", status="failed", log="application type mismatch at ...")
        self.check("syntax", status="failed", log="unexpected token ':='")
        self.check("unsolved", status="failed", log="unsolved goals\n⊢ False")
        self.check("unknown", status="failed", log="mystery")


class NextAction(unittest.TestCase):
    def test_initial_uses_plan_strategy(self):
        action = next_action([], attempt_index=0, strategies=["plan A"])
        self.assertEqual(action["action"], "initial_strategy")
        self.assertEqual(action["strategy"], "plan A")

    def test_strategy_rotation_is_bounded(self):
        strategies = ["plan A"]
        total = len(strategies) + len(proof_search.STRATEGIES)
        picked = {next_action([], attempt_index=i, strategies=strategies)["strategy_index"]
                  for i in range(total + 3)}
        self.assertEqual(picked, set(range(total)))

    def test_unknown_lemma_triggers_retrieval(self):
        action = next_action([{"status": "failed", "log": "unknown constant 'Foo.bar'"}])
        self.assertEqual(action["action"], "retrieve")

    def test_repeated_identical_diagnostic_changes_strategy(self):
        failure = {"status": "failed", "log": "Main.lean:3:2 unsolved goals"}
        again = {"status": "failed", "log": "Main.lean:9:7 unsolved goals"}  # same after location masking
        action = next_action([failure, again])
        self.assertEqual(action["action"], "change_strategy")
        self.assertEqual(action["failure_kind"], "repeated")

    def test_unavailable_stops(self):
        self.assertEqual(next_action([{"status": "unavailable", "log": ""}])["action"], "stop")

    def test_protocol_asks_for_format_repair(self):
        self.assertEqual(next_action([{"status": "invalid_output", "log": "no json"}])["action"], "repair_format")

    def test_type_mismatch_requests_local_repair(self):
        action = next_action([{"status": "failed", "log": "type mismatch\n  h : ℕ"}])
        self.assertEqual(action["action"], "local_repair")

    def test_proof_key_normalizes_whitespace(self):
        self.assertEqual(proof_key("by\n  simp"), proof_key("by   simp"))

    def test_diagnostic_key_masks_locations(self):
        a = diagnostic_key({"log": "Main.lean:3:2: error X"})
        b = diagnostic_key({"log": "Main.lean:12:9: error X"})
        self.assertEqual(a, b)


if __name__ == "__main__":
    unittest.main()
