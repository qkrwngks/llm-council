import asyncio
import unittest
from unittest.mock import AsyncMock, patch

import lean_repl
import lean_runner

OK = "'council_goal' depends on axioms: [propext]"
SOURCE = "import Mathlib\nset_option autoImplicit false\ntheorem council_goal : True := by trivial\n#print axioms council_goal\n"


class OutputFormatTests(unittest.TestCase):
    def test_matches_the_one_shot_lean_output(self):
        response = {"env": 3, "messages": [
            {"severity": "info", "pos": {"line": 1, "column": 0}, "data": "Nat.add_comm : ∀ (n m : ℕ), n + m = m + n"},
            {"severity": "error", "pos": {"line": 2, "column": 7}, "data": "unknown constant 'Nat.nope'"},
            {"severity": "info", "pos": {"line": 3, "column": 0}, "data": "Goals accomplished!"},
            {"severity": "info", "pos": {"line": 4, "column": 0}, "data": OK}]}
        code, text = lean_repl.to_text(response, line_offset=1)
        self.assertEqual(code, 1)
        self.assertEqual(text, "Nat.add_comm : ∀ (n m : ℕ), n + m = m + n\n"
                               "/tmp/Main.lean:3:7: error: unknown constant 'Nat.nope'\n" + OK)

    def test_rejected_input_is_an_error(self):
        self.assertEqual(lean_repl.to_text({"message": "bad json"}), (1, "error: bad json"))


class FakeWorker:
    started = 0

    def __init__(self):
        self.uses, self.dead, self.reply = 0, False, (0, OK)

    async def start(self):
        FakeWorker.started += 1

    @property
    def alive(self):
        return not self.dead

    async def check(self, body, timeout):
        self.uses += 1
        if body.startswith("SLOW"):
            raise TimeoutError
        return {"env": 1, "messages": [{"severity": "info", "data": OK}]}

    async def kill(self):
        self.dead = True


class PoolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        FakeWorker.started = 0

    async def test_workers_are_reused_then_retired_and_a_timeout_kills_one(self):
        with patch("lean_repl.Worker", FakeWorker), patch.dict("os.environ", {"COUNCIL_LEAN_WORKERS": "1",
                                                                             "COUNCIL_LEAN_WORKER_USES": "2"}):
            pool = lean_repl.Pool()
            for _ in range(2):
                self.assertEqual(lean_repl.to_text(await pool.run(SOURCE, 5)), (0, OK))
            self.assertEqual(FakeWorker.started, 1)          # reused
            await pool.run(SOURCE, 5)
            self.assertEqual(FakeWorker.started, 2)          # retired after 2 uses
            with self.assertRaises(TimeoutError):
                await pool.run("import Mathlib\nSLOW", 5)
            await pool.run(SOURCE, 5)
            self.assertEqual(FakeWorker.started, 3)          # the timed-out worker is never reused

    async def test_only_files_starting_with_import_mathlib(self):
        with patch.object(lean_repl.Pool, "_acquire", new_callable=AsyncMock) as acquire:
            with self.assertRaises(ValueError):
                await lean_repl.Pool().run("theorem x : True := trivial", 5)
            acquire.assert_not_awaited()


class VerifyTrustTests(unittest.IsolatedAsyncioTestCase):
    async def verify(self, repl, container):
        with patch("lean_runner.availability", AsyncMock(return_value={"available": True})), \
             patch("lean_runner._command", AsyncMock(return_value=(0, "sha256:x"))), \
             patch("lean_repl.run", repl), patch("lean_runner.run_in_container", container):
            return await lean_runner.verify("True", "by\n  trivial")

    async def test_a_worker_failure_stands_without_a_container_run(self):
        container = AsyncMock()
        result = await self.verify(AsyncMock(return_value=(1, "/tmp/Main.lean:3:2: error: nope")), container)
        self.assertEqual((result["status"], result["checker"]), ("failed", "repl"))
        container.assert_not_called()

    async def test_success_is_reported_only_after_the_one_shot_checker_agrees(self):
        container = AsyncMock(return_value=(0, OK))
        result = await self.verify(AsyncMock(return_value=(0, OK)), container)
        self.assertEqual((result["status"], result["checker"], result["prechecked"]), ("verified", "lean", "verified"))
        container.assert_awaited_once()
        disagree = await self.verify(AsyncMock(return_value=(0, OK)), AsyncMock(return_value=(1, "error: x")))
        self.assertEqual(disagree["status"], "failed")       # the one-shot checker wins

    async def test_no_worker_falls_back_to_the_one_shot_checker(self):
        result = await self.verify(AsyncMock(side_effect=lean_repl.Unavailable("no image")),
                                   AsyncMock(return_value=(0, OK)))
        self.assertEqual((result["status"], result["checker"]), ("verified", "lean"))
        self.assertNotIn("prechecked", result)

    async def test_worker_timeout_is_a_timeout(self):
        result = await self.verify(AsyncMock(side_effect=TimeoutError), AsyncMock())
        self.assertEqual(result["status"], "timeout")



class SlotLeakTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_cancel_during_worker_cleanup_still_returns_the_slot(self):
        class SlowKill:
            uses, alive = 0, True
            async def start(self): pass
            async def kill(self):
                await asyncio.sleep(3600)          # cleanup that gets cancelled

        with patch.object(lean_repl, "Worker", SlowKill), patch.object(lean_repl, "pool_size", lambda: 1):
            pool = lean_repl.Pool()

            async def failing_check():
                async with pool.session():
                    raise RuntimeError("check failed")

            task = asyncio.create_task(failing_check())
            await asyncio.sleep(0.05)              # now inside kill()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            await asyncio.wait_for(pool.slots.acquire(), 1)   # the only slot is free again

if __name__ == "__main__":
    unittest.main()
