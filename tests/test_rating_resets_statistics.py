import copy
import os
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from contextlib import ExitStack
from unittest.mock import patch

os.environ['APP_WARMUP_ON_STARTUP'] = '0'

from app import database as db
from app.main import app
from app.modules.auth import _sign_payload
from app.modules.statistics import build_faction_statistics, parse_statistics_filters
from app.modules import statistics
from app.rating_lock import rating_write_lock


class RatingLockTests(unittest.TestCase):
    def test_other_worker_cannot_enter_until_lock_is_released(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'APP_RATING_WRITE_LOCK_PATH': os.path.join(directory, 'write.lock')}):
            script = ('from app.rating_lock import rating_write_lock\n'
                      'import time, os\n'
                      'from pathlib import Path\n'
                      'with rating_write_lock():\n'
                      ' print("locked", flush=True)\n'
                      ' time.sleep(0.3)\n'
                      ' Path(os.environ["APP_RATING_WRITE_LOCK_PATH"]).with_suffix(".released").touch()\n'
                      ' print("released", flush=True)\n')
            process = subprocess.Popen([sys.executable, '-B', '-c', script], stdout=subprocess.PIPE, text=True)
            try:
                self.assertEqual(process.stdout.readline().strip(), 'locked')
                with rating_write_lock():
                    with rating_write_lock():
                        self.assertTrue(os.path.exists(os.path.join(directory, 'write.released')))
                        self.assertEqual(process.stdout.readline().strip(), 'released')
                self.assertEqual(process.wait(timeout=5), 0)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
                process.stdout.close()


def match(mid, left='Terran', right='Protoss', winner=1, **extra):
    return dict(id=mid, player1_id=1, player2_id=2, player1_race=left, player2_race=right,
                winner_player_id=winner, result_type='draw' if winner is None else 'win',
                played_at=f'2026-10-{mid:02d}T12:00:00', is_ranked=True, game_type='2к',
                league_id=1, **extra)


class RebuildResetTests(unittest.TestCase):
    def replay(self, matches, resets=(), players=None):
        players = players or [{'id': 1, 'offrace_terran_enabled': True}, {'id': 2}]
        output = {'players': {}, 'history': [], 'races': []}
        def update(table, payload, *, filters):
            if table == 'players':
                output['players'][filters[0][2]] = copy.deepcopy(payload)
        def insert(table, rows):
            output['history' if table == 'rating_history' else 'races'].extend(copy.deepcopy(rows))
        with ExitStack() as stack:
            stack.enter_context(patch.object(db, '_fetch_all_players_raw', return_value=copy.deepcopy(players)))
            stack.enter_context(patch.object(db, '_fetch_all_matches_raw', return_value=copy.deepcopy(matches)))
            stack.enter_context(patch.object(db, '_rest_fetch_all', return_value=copy.deepcopy(list(resets))))
            stack.enter_context(patch.object(db, '_rest_delete'))
            stack.enter_context(patch.object(db, '_rest_update', side_effect=update))
            stack.enter_context(patch.object(db, '_rest_insert', side_effect=insert))
            stack.enter_context(patch.object(db, '_sync_all_current_league_badges'))
            stack.enter_context(patch.object(db, 'refresh_application_cache_after_write'))
            db._rebuild_ratings_and_player_stats()
        for row in output['players'].values():
            row.pop('updated_at')
        for row in output['races']:
            row.pop('updated_at')
        return output

    def reset(self, cutoff, rid=1, player=1):
        return dict(id=rid, player_id=player, after_match_id=cutoff)

    def test_reset_preserves_opponent_and_all_historical_rating_rows(self):
        matches = [match(1), match(2, winner=2), match(3, winner=None)]
        before = self.replay(matches)
        after = self.replay(matches, [self.reset(3)])
        self.assertEqual(before['history'], after['history'])
        self.assertEqual(before['players'][2], after['players'][2])
        self.assertEqual(after['players'][1]['current_elo'], 1000)
        self.assertEqual(after['players'][1]['matches_count'], 3)
        self.assertEqual(after['players'][1]['wins'], 1)
        self.assertEqual(after['players'][1]['draws'], 1)

    def test_global_and_disabled_race_ratings_reset_and_resume(self):
        matches = [match(1), match(2, player1_rating_scope='race', player1_rating_race='Терран'), match(3)]
        result = self.replay(matches, [self.reset(2)], players=[{'id': 1}, {'id': 2}])
        self.assertEqual(next(r for r in result['races'] if r['player_id'] == 1)['current_elo'], 1000)
        later = next(r for r in result['history'] if r['match_id'] == 3 and r['player_id'] == 1)
        self.assertEqual(later['old_elo'], 1000)
        self.assertGreater(later['new_elo'], 1000)
        # An enabled rating with no games also starts at 1000.
        self.assertEqual(self.replay([], [self.reset(0)])['races'][0]['current_elo'], 1000)

    def test_multiple_resets_and_rebuild_idempotence(self):
        matches = [match(i) for i in range(1, 6)]
        resets = [self.reset(1), self.reset(3, 2), self.reset(5, 3)]
        first = self.replay(matches, resets)
        self.assertEqual(first, self.replay(matches, resets))
        for mid in (2, 4):
            self.assertEqual(next(r for r in first['history'] if r['match_id'] == mid and r['player_id'] == 1)['old_elo'], 1000)
        self.assertEqual(first['players'][1]['current_elo'], 1000)

    def test_backdated_new_match_stays_after_reset_and_deleted_boundary_is_safe(self):
        first, later = match(1), match(3)
        later['played_at'] = '2020-01-01T12:00:00'
        result = self.replay([later, first], [self.reset(2)])
        self.assertEqual([row['match_id'] for row in result['history']], [1, 1, 3, 3])
        self.assertEqual(result['history'][2]['old_elo'], 1000)
        self.assertEqual(self.replay([first], [self.reset(2)])['players'][1]['current_elo'], 1000)

    def test_provisional_k_factor_restarts_for_reset_player_only(self):
        matches = [match(i) for i in range(1, 18)]
        result = self.replay(matches, [self.reset(16)])
        last = {row['player_id']: row for row in result['history'] if row['match_id'] == 17}
        self.assertEqual(last[1]['k_factor'], db.BASE_RATING_K_FACTOR)
        self.assertEqual(last[2]['k_factor'], db.ESTABLISHED_PLAYER_K_FACTOR)

    def test_failed_event_read_never_deletes_history(self):
        with patch.object(db, '_fetch_all_players_raw', return_value=[]), patch.object(db, '_fetch_all_matches_raw', return_value=[]), patch.object(db, '_rest_fetch_all', side_effect=RuntimeError('offline')), patch.object(db, '_rest_delete') as delete:
            with self.assertRaises(RuntimeError):
                db._rebuild_ratings_and_player_stats()
            delete.assert_not_called()

    def test_submit_counts_since_reset_by_saved_scope(self):
        rows = [match(4), match(5, player1_rating_scope='race', player1_rating_race='Терран')]
        with patch.object(db, '_rest_fetch_all', return_value=rows) as fetch:
            player = {'id': 1, 'rating_reset_after_match_id': 3}
            self.assertEqual(db._count_player_global_ranked_matches_before_submit(player), 1)
            self.assertEqual(db._count_player_global_ranked_matches_before_submit(player, race='Терран'), 1)
            self.assertIn(('id', 'gt', 3), fetch.call_args.kwargs['filters'])

    def test_reset_uses_atomic_rpc_and_refreshes_cache(self):
        with patch.object(db, '_supabase_request') as rpc, patch.object(db, 'refresh_application_cache_after_write') as refresh:
            request_id = str(uuid.uuid4())
            db.reset_user_player_ratings(account_id=7, request_id=request_id)
            rpc.assert_called_once_with('POST', '/rest/v1/rpc/reset_player_ratings', payload={'p_account_id': 7, 'p_request_id': request_id}, require_service_role=True)
            refresh.assert_called_once()


class StatisticsTests(unittest.TestCase):
    def setUp(self):
        self.matches = [match(1), match(2, 'Протосс', 'Терран', 2), match(3, 'Terran', 'Protoss', None),
                        match(4, 'Zerg', 'Terran', 1), match(5, 'Protoss', 'Zerg', 2), match(6, 'Terran', 'Terran', 1)]
        self.matches[3].update(is_ranked=False, league_id=None, game_type='1к')

    def stats(self, **args):
        return build_faction_statistics(self.matches, parse_statistics_filters(args))

    def test_matchups_use_actual_races_both_sides_and_draws(self):
        stats = self.stats()
        self.assertEqual(stats['total_matches'], 5)
        tvp = stats['matchups'][0]
        self.assertEqual((tvp['left_wins'], tvp['right_wins'], tvp['draws']), (2, 0, 1))
        self.assertEqual(tvp['left_rate'], 66.7)
        self.assertEqual(stats['matchups'][1]['right_wins'], 1)
        self.assertEqual(stats['matchups'][2]['right_wins'], 1)

    def test_mirrors_never_count_even_with_legacy_filter_parameters(self):
        stats = self.stats()
        terran = stats['factions'][0]
        self.assertEqual((terran['matches'], terran['wins'], terran['losses'], terran['draws']), (4, 2, 1, 1))
        self.assertEqual(terran['win_rate'], 50.0)
        filtered = self.stats(exclude_mirrors='1')
        self.assertEqual(filtered['factions'][0]['matches'], 4)
        self.assertEqual(filtered['total_matches'], 5)
        self.assertEqual([row['matches'] for row in filtered['matchups']], [3, 1, 1])
        self.assertEqual(stats, self.stats(exclude_mirrors='0'))
        self.assertNotIn('mirror_matches', stats)
        self.matches = [match(1, 'Terran', 'Терран'), match(2, 'Zerg', 'Зерг', None)]
        empty = self.stats()
        self.assertEqual((empty['total_matches'], empty['players'], empty['draws']), (0, 0, 0))
        self.assertTrue(all(row['win_rate'] is None for row in empty['factions']))

    def test_combined_filters_and_inclusive_end_date(self):
        self.assertEqual(self.stats(league='none', match_type='friendly', game_type='1к', date_from='2026-10-04', date_to='2026-10-04')['total_matches'], 1)
        self.assertEqual(self.stats(league='1', match_type='ranked', game_type='2к')['total_matches'], 4)
        self.assertEqual(self.stats(league='999')['total_matches'], 0)
        self.assertEqual(self.stats(league='none', match_type='ranked')['total_matches'], 0)

    def test_empty_invalid_and_draw_only_records(self):
        self.matches = [match(1, winner=None), match(2, left='Unknown'), match(3, winner=999)]
        stats = self.stats()
        self.assertEqual((stats['total_matches'], stats['skipped']), (1, 2))
        self.assertEqual(stats['factions'][0]['win_rate'], 0)
        self.assertIsNone(stats['factions'][2]['win_rate'])
        self.assertIsNone(stats['matchups'][1]['left_rate'])

    def test_invalid_filters_and_sort(self):
        for args in [dict(league='x'), dict(match_type='x'), dict(game_type='x'), dict(date_from='bad'), dict(date_from='2026-11-01', date_to='2026-10-01')]:
            with self.assertRaises(ValueError):
                parse_statistics_filters(args)
        self.assertEqual(self.stats(sort='win_rate')['factions'][0]['slug'], 'zerg')

    def test_cache_hits_and_sorting_do_not_read_or_recalculate_match_history(self):
        db.invalidate_page_cache('faction_statistics')
        self.addCleanup(db.invalidate_page_cache, 'faction_statistics')
        with patch.object(statistics, 'ensure_application_cache_ready'), patch.object(statistics, 'get_application_cache_token', return_value='test-v1') as token, patch.object(statistics, '_fetch_all_matches_raw', return_value=self.matches) as read, patch.object(statistics, 'fetch_all_leagues', return_value=[]), patch.object(statistics, 'build_faction_statistics', wraps=build_faction_statistics) as build:
            first = statistics.fetch_faction_statistics(parse_statistics_filters({}))
            self.assertEqual(first, statistics.fetch_faction_statistics(parse_statistics_filters({})))
            ordered = statistics.fetch_faction_statistics(parse_statistics_filters({'sort': 'win_rate'}))
            self.assertEqual(ordered['factions'][0]['slug'], 'zerg')
            self.assertEqual(first['factions'][0]['slug'], 'terran')
            self.assertEqual(read.call_count, 1)
            self.assertEqual(build.call_count, 1)
            token.return_value = 'test-v2'
            statistics.fetch_faction_statistics(parse_statistics_filters({}))
            self.assertEqual(read.call_count, 2)
            statistics.fetch_faction_statistics(parse_statistics_filters({'match_type': 'friendly'}))
            self.assertEqual(build.call_count, 3)

    def test_cache_freshness_check_avoids_snapshot_copy_and_refreshes_stale_data(self):
        with patch.dict(db._DATA_CACHE, {'players': [], 'matches': [], 'rating_history': [], 'loaded_at': time.time()}), patch.object(db, '_cache_snapshot_from_memory') as copy_snapshot, patch.object(db, 'schedule_application_cache_refresh') as refresh, patch.object(db, 'warmup_application_cache') as warmup:
            db.ensure_application_cache_ready()
            copy_snapshot.assert_not_called()
            refresh.assert_not_called()
            db._DATA_CACHE['loaded_at'] = 1
            db.ensure_application_cache_ready()
            refresh.assert_called_once()
            db._DATA_CACHE['matches'] = None
            db.ensure_application_cache_ready()
            warmup.assert_called_once()


class PageTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch('app.modules.factory.sync_application_cache_from_shared_snapshot'))
        self.stack.enter_context(patch('app.modules.factory.consume_rate_limit', return_value=(True, 0)))
        self.client = app.test_client()
        self.account = dict(id=7, player_id=1, is_active=True, player=dict(id=1, name='Alpha', profile_url='/players/1'))
        self.token = _sign_payload(dict(account_id=7, player_id=1, request_id=str(uuid.uuid4()), exp=int(time.time()) + 3600), purpose='rating-reset')

    def auth(self):
        self.stack.enter_context(patch('app.modules.routes.account.current_user_session', return_value={'account_id': 7}))
        self.stack.enter_context(patch('app.modules.routes.account.fetch_user_account', return_value=self.account))

    def test_reset_requires_login_csrf_confirmation_and_ownership(self):
        with patch('app.modules.routes.account.current_user_session', return_value=None):
            self.assertEqual(self.client.post('/account/reset-ratings').status_code, 303)
        self.auth()
        with patch('app.modules.routes.account.reset_user_player_ratings') as reset:
            self.assertEqual(self.client.post('/account/reset-ratings', data={'confirm_reset': 'yes'}).status_code, 403)
            self.assertEqual(self.client.post('/account/reset-ratings', data={'reset_token': self.token}).status_code, 400)
            self.account['player_id'] = 2
            self.assertEqual(self.client.post('/account/reset-ratings', data={'reset_token': self.token, 'confirm_reset': 'yes'}).status_code, 403)
            reset.assert_not_called()

    def test_reset_success_and_retry_preserves_request_id(self):
        self.auth()
        data = {'reset_token': self.token, 'confirm_reset': 'yes', 'player_id': 999}
        with patch('app.modules.routes.account.reset_user_player_ratings') as reset:
            response = self.client.post('/account/reset-ratings', data=data)
            self.assertEqual(response.status_code, 303)
            self.assertEqual(response.location, '/account?ratings_reset=1')
            self.assertEqual(reset.call_args.kwargs['account_id'], 7)
        with patch('app.modules.routes.account.reset_user_player_ratings', side_effect=RuntimeError('timeout')), patch.object(app.logger, 'exception'):
            response = self.client.post('/account/reset-ratings', data=data)
            self.assertEqual(response.status_code, 503)
            self.assertIn(self.token, response.text)

    def test_reset_rejects_expired_token_and_inactive_account(self):
        self.auth()
        expired = _sign_payload(dict(account_id=7, player_id=1, exp=1), purpose='rating-reset')
        with patch('app.modules.routes.account.reset_user_player_ratings') as reset:
            self.assertEqual(self.client.post('/account/reset-ratings', data={'reset_token': expired, 'confirm_reset': 'yes'}).status_code, 403)
            self.account['is_active'] = False
            self.assertEqual(self.client.post('/account/reset-ratings', data={'reset_token': self.token, 'confirm_reset': 'yes'}).status_code, 403)
            reset.assert_not_called()

    def test_statistics_page_filters_empty_errors_and_navigation(self):
        stats = build_faction_statistics([match(1)], parse_statistics_filters({}))
        stats['leagues'] = [{'id': 1, 'name': 'Season <1>'}]
        with patch('app.modules.routes.public.fetch_faction_statistics', return_value=stats):
            response = self.client.get('/statistics?league=1')
            self.assertEqual(response.status_code, 200)
            self.assertIn('Season &lt;1&gt;', response.text)
            self.assertIn('TvP', response.text)
            self.assertIn('class="is-active" href="/statistics"', response.text)
            self.assertIn('value="1" selected', response.text)
            self.assertIn('profile-custom-select-menu', response.text)
            self.assertNotIn('mirror', response.text.lower())
            self.assertNotIn('Win rate =', response.text)
        self.assertEqual(self.client.get('/statistics?date_from=bad').status_code, 400)
        with patch('app.modules.routes.public.fetch_faction_statistics', side_effect=RuntimeError('offline')), patch.object(app.logger, 'exception'):
            self.assertEqual(self.client.get('/statistics').status_code, 503)

    def test_account_buttons_and_confirmation_form_render(self):
        self.auth()
        with patch('app.modules.routes.account.fetch_flag_options', return_value=[]):
            response = self.client.get('/account')
            self.assertEqual(response.status_code, 200)
            self.assertIn('account-profile-actions', response.text)
            self.assertIn('Save profile', response.text)
            self.assertIn('action="/account/reset-ratings"', response.text)


if __name__ == '__main__':
    unittest.main()
