import os
import unittest
from unittest.mock import patch

os.environ['APP_WARMUP_ON_STARTUP'] = '0'

from app.main import app


class ArchiveModeTests(unittest.TestCase):
    def setUp(self):
        self.config = patch.dict(app.config, ARCHIVE_MODE=True, TESTING=True)
        self.config.start()
        self.addCleanup(self.config.stop)
        self.cache = patch('app.modules.factory.sync_application_cache_from_shared_snapshot')
        self.cache.start()
        self.addCleanup(self.cache.stop)
        self.client = app.test_client()

    def test_public_writes_are_rejected_before_submission_handlers(self):
        with patch('app.modules.routes.interactions.submit_match_result') as web_submit, \
             patch('app.modules.routes.api.submit_tts_match_result') as tts_submit:
            self.assertEqual(self.client.post('/submit', data={'winner_name': 'Test'}).status_code, 410)
            response = self.client.post('/api/tts/submit-match', json={'winner_name': 'Test'})
            self.assertEqual(response.status_code, 410)
            self.assertIs(response.get_json()['ok'], False)
            web_submit.assert_not_called()
            tts_submit.assert_not_called()

    def test_old_form_links_lead_to_announcement(self):
        for method in ('get', 'head'):
            response = getattr(self.client, method)('/submit')
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.location, '/#project-update')

    def test_home_and_original_sections_can_be_restored(self):
        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)
        archived = response.get_data(as_text=True)
        self.assertIn('Final statistics', archived)
        self.assertNotIn('Ranked game guidelines', archived)
        self.assertNotIn('href="/submit"', archived)
        with patch.dict(app.config, ARCHIVE_MODE=False):
            active = self.client.get('/').get_data(as_text=True)
        self.assertIn('Ranked game guidelines', active)
        self.assertIn('How ranked match reporting works', active)
        self.assertIn('From developer', active)
        self.assertIn('Ranked TTS module', active)
        self.assertIn('href="/submit"', active)
        self.assertNotIn('Final statistics', active)

    def test_disabling_archive_mode_restores_submission_routes(self):
        with patch.dict(app.config, ARCHIVE_MODE=False), \
             patch('app.modules.routes.interactions._render_submit_page', return_value='form restored'), \
             patch('app.modules.routes.interactions.submit_match_result', return_value={}) as submit, \
             patch('app.modules.routes.api.get_tts_submit_token', return_value=''):
            self.assertEqual(self.client.get('/submit').get_data(as_text=True), 'form restored')
            self.assertEqual(self.client.post('/submit').status_code, 200)
            submit.assert_called_once()
            # Empty TTS payload reaches ordinary validation instead of the archive gate.
            self.assertEqual(self.client.post('/api/tts/submit-match', json={}).status_code, 400)


if __name__ == '__main__':
    unittest.main()
