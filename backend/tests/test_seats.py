import os
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

import models
import proof_orchestrator as research
import storage
from proof_types import RunRequest


class QuotaBlockTests(unittest.TestCase):
    def setUp(self):
        self.saved = dict(models.RATE_LIMITS)
        models.RATE_LIMITS.clear()

    def tearDown(self):
        models.RATE_LIMITS.clear()
        models.RATE_LIMITS.update(self.saved)

    def test_no_credit_and_zero_quota_messages_are_hard_quota(self):
        openai = RuntimeError("Error code: 429 - You have no credits remaining. Add credits to continue")
        gemini = RuntimeError("429 RESOURCE_EXHAUSTED ... Quota exceeded for metric ..., limit: 0, model: gemini-4-argon")
        per_minute = RuntimeError("429 RESOURCE_EXHAUSTED. Please check your plan and billing details. limit: 5")
        self.assertTrue(models._quota_exhausted(openai, True, None))
        self.assertTrue(models._quota_exhausted(gemini, True, None))
        self.assertFalse(models._quota_exhausted(per_minute, True, 30))
        depleted = RuntimeError("402 RESOURCE_EXHAUSTED. Your prepayment credits are depleted. Please go to AI Studio")
        self.assertTrue(models._quota_exhausted(depleted, False, None))

    def test_blocked_seat_is_retried_after_the_recheck_window(self):
        self.assertIsNone(models.quota_blocked("gpt"))
        models.ModelClient("gpt")._record(exhausted=True, hard_quota=True, message="no credits remaining")
        self.assertEqual(models.quota_blocked("gpt"), "no credits remaining")
        later = time.time() + models.QUOTA_RECHECK_SECONDS + 1
        with patch("models.time.time", return_value=later):
            self.assertIsNone(models.quota_blocked("gpt"))

    def test_rate_limited_seat_is_not_blocked(self):
        models.ModelClient("gemini")._record(exhausted=True, hard_quota=False, message="per minute")
        self.assertIsNone(models.quota_blocked("gemini"))



class BlockedSeatSearchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_db = storage.DB_PATH
        storage.DB_PATH = os.path.join(self.temp.name, 'test.db')
        storage.init_db(); storage.init_research()
        self.saved = dict(models.RATE_LIMITS)
        models.RATE_LIMITS.clear()

    def tearDown(self):
        storage.DB_PATH = self.old_db
        self.temp.cleanup()
        models.RATE_LIMITS.clear()
        models.RATE_LIMITS.update(self.saved)

    async def test_parallel_search_leaves_out_a_seat_without_credit(self):
        goal = research.new_node('goal', '목표', '1 + 1 = 2')
        goal.update(confirmed=True, status='unverified')
        p = storage.save_project(dict(id='t', title='t', problem='x', assumptions='', nodes=[goal], plan=None,
                                      sources=[], reviews=[], runs=[], events=[], status='ready'), new=True)
        def seat(mid):
            c = type('Client', (), {'is_mock': False, 'model_id': mid, 'name': mid})()
            c.complete = AsyncMock(return_value='검토 의견')
            return c
        claude, gpt = seat('claude'), seat('gpt')
        models.ModelClient('gpt')._record(exhausted=True, hard_quota=True, message='no credits remaining')
        search = AsyncMock()
        with patch('proof_orchestrator.get_clients', return_value={'claude': claude, 'gpt': gpt}), \
             patch('lean_runner.availability', AsyncMock(return_value={'available': True})), \
             patch('theorem_retrieval.search', return_value={'mode': 'test', 'past_proofs': [], 'theorems': []}), \
             patch('proof_orchestrator.parallel_repair', search):
            research.launch(p, RunRequest(critic='claude', survey_first=False, chains=4, search_writers=['claude', 'gpt'], engine='whole'))
            await research.TASKS['t']
        self.assertEqual(search.call_args.args[3], [claude])


if __name__ == "__main__":
    unittest.main()


class SpendCeilingTests(unittest.IsolatedAsyncioTestCase):
    """A seat at its prepaid-credit ceiling makes no further provider calls."""

    def setUp(self):
        import tempfile
        self.dir = tempfile.TemporaryDirectory()
        self.patches = [patch.object(models, "SPEND_FILE", self.dir.name + "/ledger.json"),
                        patch.dict(os.environ, {"COUNCIL_SPEND_CEILINGS": "gpt=1.0"})]
        for p in self.patches:
            p.start()
        self.saved = dict(models.RATE_LIMITS)

    def tearDown(self):
        for p in self.patches:
            p.stop()
        models.RATE_LIMITS.clear()
        models.RATE_LIMITS.update(self.saved)
        self.dir.cleanup()

    async def test_logged_spend_accumulates_and_the_ceiling_blocks_the_next_call(self):
        client = models.ModelClient("gpt")
        client._log_usage("gpt-6.2-astra", 0, 10_000)          # $0.50
        self.assertIsNone(models.over_ceiling("gpt"))
        client._log_usage("gpt-6.2-astra", 0, 10_000)          # $1.00 in all
        self.assertAlmostEqual(models.spent()["gpt"], 1.0)
        called = AsyncMock(return_value=("ok", False))
        with patch.object(client, "_gpt", called), patch.object(type(client), "is_mock", False):
            with self.assertRaises(models.ProviderUnavailable) as caught:
                await client.complete("s", "u")
        called.assert_not_awaited()
        self.assertTrue(caught.exception.exhausted)
        self.assertTrue(models.quota_blocked("gpt"))
        self.assertIsNone(models.over_ceiling("claude"))       # no ceiling set: never blocked
