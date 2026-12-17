import unittest
from unittest.mock import AsyncMock, patch

import proof_orchestrator as po
import storage
from proof_types import ExploreRequest
from tests.test_survey import StorageCase


class SurveyFirstTests(StorageCase):
    """A study starts by reading the literature, once per project."""

    async def run_explore(self, survey=None, **extra):
        self.project(status='ready', **extra)
        order = []
        survey = survey or AsyncMock(side_effect=lambda *a: order.append('survey'))
        explore = AsyncMock(side_effect=lambda p, *a: order.append(('explore', p['status'])))
        with patch('survey.run_survey', survey), patch('explore.run_round', explore):
            po.launch(storage.get_project('t'), ExploreRequest(), kind='explore')
            await po.TASKS['t']
        return order

    async def test_survey_runs_before_the_first_exploration(self):
        self.assertEqual(await self.run_explore(), ['survey', ('explore', 'running')])

    async def test_a_surveyed_project_is_not_surveyed_again(self):
        self.assertEqual(await self.run_explore(literature={'status': 'done'}), [('explore', 'running')])

    async def test_a_failed_survey_is_recorded_and_the_study_goes_on(self):
        self.assertEqual(await self.run_explore(AsyncMock(side_effect=ValueError('no papers'))), [('explore', 'running')])
        self.assertEqual(storage.get_project('t')['literature']['status'], 'failed')


    async def test_a_provider_error_is_retried_by_the_next_run(self):
        self.assertEqual(await self.run_explore(AsyncMock(side_effect=RuntimeError('usage limits'))), [('explore', 'running')])
        self.assertNotIn('literature', storage.get_project('t'))


if __name__ == '__main__':
    unittest.main()
