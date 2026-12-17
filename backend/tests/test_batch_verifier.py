import sys
from pathlib import Path
import unittest
from unittest.mock import AsyncMock,patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'training'))
from batch_verify import verify_many


class BatchVerifierTests(unittest.IsolatedAsyncioTestCase):
    async def test_each_goal_requires_its_own_allowed_axiom_report(self):
        pairs=[('True','by\n  trivial'),('True','by\n  trivial')]
        log="'batch_0.council_goal' does not depend on any axioms\n' batch missing report'"
        command=AsyncMock(side_effect=[(0,'sha256:image'),(0,log),(0,'')])
        with patch('lean_runner._command',command):
            result=await verify_many(pairs)
        self.assertEqual([r['status'] for r in result],['verified','failed'])

    async def test_error_in_batch_never_certifies_unaffected_goal(self):
        command=AsyncMock(side_effect=[(0,'sha256:image'),(1,'/tmp/Main.lean:7:4: error: bad proof\n'),(0,'')])
        individual=AsyncMock(return_value={'status':'verified','axioms':[],'log':'individual check'})
        with patch('lean_runner._command',command),patch('lean_runner.verify',individual):
            result=await verify_many([('True','by\n  trivial'),('True','by\n  trivial')])
        self.assertEqual([r['status'] for r in result],['failed','verified'])
        individual.assert_awaited_once()

    async def test_disallowed_axioms_are_not_certified(self):
        command=AsyncMock(side_effect=[(0,'sha256:image'),(0,"'batch_0.council_goal' depends on axioms: [sorryAx]"),(0,'')])
        with patch('lean_runner._command',command):
            result=await verify_many([('True','by\n  trivial')])
        self.assertEqual(result[0]['status'],'rejected')
