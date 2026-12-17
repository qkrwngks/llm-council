"""No provider, database or Lean worker is used by these lifecycle checks."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import proof_orchestrator  # initialize the existing circular module dependency
from sketch_engine import Hole, Sketch


class CancellationTests(unittest.IsolatedAsyncioTestCase):
    def sketch(self):
        search = SimpleNamespace(node={}, stop=asyncio.Event())
        sketch = Sketch(search, 0, SimpleNamespace(model_id="test"), None)
        sketch.save = Mock()
        sketch.write = AsyncMock(return_value=True)
        sketch.template = [Hole(2, 0), Hole(2, 0)]
        return sketch

    async def test_error_waits_for_sibling_cleanup_before_returning(self):
        sketch = self.sketch()
        started, cleaned = asyncio.Event(), asyncio.Event()
        failure = RuntimeError("worker unavailable")

        async def solve(hole):
            if hole is sketch.template[0]:
                await started.wait()
                raise failure
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)
                cleaned.set()

        sketch.solve = solve
        with self.assertRaises(RuntimeError) as caught:
            await asyncio.wait_for(sketch.run(), 2)
        self.assertIs(caught.exception, failure)
        self.assertTrue(cleaned.is_set())
        self.assertEqual(sketch.record["status"], "failed")

    async def test_parent_cancellation_drains_recursive_holes(self):
        sketch = self.sketch()
        parent = sketch.template[0]
        sketch.template = [parent]
        children = [Hole(4, 1), Hole(4, 1)]
        sketch.automate = AsyncMock(return_value=None)
        sketch.local = AsyncMock(return_value=None)
        sketch.fill = AsyncMock(return_value=None)
        sketch.split = AsyncMock(return_value=(SimpleNamespace(name="test"), children))
        started, cleaned = set(), set()
        ready = asyncio.Event()
        original_solve = sketch.solve

        async def solve(hole):
            if hole is parent:
                return await original_solve(hole)
            started.add(hole.id)
            if len(started) == 2:
                ready.set()
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)
                cleaned.add(hole.id)

        sketch.solve = solve
        task = asyncio.create_task(sketch.run())
        try:
            await asyncio.wait_for(ready.wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 2)
            self.assertEqual(cleaned, started)
            self.assertEqual(sketch.record["status"], "stopped")
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
