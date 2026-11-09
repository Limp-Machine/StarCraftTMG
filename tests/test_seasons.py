import copy
import os
import unittest
from unittest.mock import patch

os.environ['APP_WARMUP_ON_STARTUP'] = '0'

from app import database as db
from app.main import app


BETA = {'id': 1, 'name': 'Season 0 Beta', 'slug': 'season-0-beta',
        'starts_at': '2026-03-27', 'ends_at': '2026-09-21'}
NEXT = {'id': 2, 'name': 'Season 1', 'slug': 'season-1',
        'starts_at': '2026-09-21', 'ends_at': ''}
PLAYERS = [{'id': 1, 'name': 'Alpha', 'current_elo': 1100, 'priority_race': 'Terran'},
           {'id': 2, 'name': 'Beta', 'current_elo': 1000, 'priority_race': 'Zerg'}]
MATCHES = [dict(id=i, played_at='2026-09-21T12:00:00', player1_id=1, player2_id=2,
                winner_player_id=1, player1_race='Terran', player2_race='Zerg',
                result_type='win', league_id=league, is_ranked=ranked)
           for i, league, ranked in [(1, 1, True), (2, 2, True), (3, None, False), (4, None, True)]]


class SeasonTests(unittest.TestCase):
    def setUp(self):
        self.current = NEXT
        db._PAGE_CACHE.clear()
        db._LEAGUE_SUMMARY_CACHE.clear()
        badge_cache = patch.dict(db._DATA_CACHE, {'player_league_badges': []})
        badge_cache.start()
        self.addCleanup(badge_cache.stop)
        mocks = {
            '_fetch_all_matches_raw': lambda: copy.deepcopy(MATCHES),
            '_fetch_all_players_raw': lambda: copy.deepcopy(PLAYERS),
            '_fetch_all_rating_history_raw': lambda: [],
            'fetch_current_league': lambda **kwargs: self.current,
            'fetch_all_leagues': lambda **kwargs: copy.deepcopy([NEXT, BETA]),
        }
        for name, replacement in mocks.items():
            patcher = patch.object(db, name, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def ids(self, **kwargs):
        return {r['id'] for r in db.fetch_game_reports_page(**kwargs)['items']}

    def test_reports_default_includes_past_current_and_unassigned(self):
        self.assertEqual(self.ids(), {1, 2, 3, 4})

    def test_season_and_ranked_filters_are_independent_and_cached_separately(self):
        self.assertEqual(self.ids(season='current'), {2})
        self.assertEqual(self.ids(season='past'), {1})
        self.assertEqual(self.ids(ranked_only=True), {1, 2, 4})
        self.assertEqual(self.ids(season='past', ranked_only=True), {1})
        self.assertEqual(self.ids(season='invalid'), {1, 2, 3, 4})

    def test_pagination_search_and_historical_names(self):
        result = db.fetch_game_reports_page(season='past', search='Alpha', page=50, per_page=1)
        self.assertEqual(result['total_count'], 1)
        self.assertEqual(result['page'], 1)
        self.assertEqual(result['items'][0]['league_name'], 'Season 0 Beta')

    def test_offseason_has_no_current_reports_and_keeps_history(self):
        self.current = None
        self.assertEqual(self.ids(season='current'), set())
        self.assertEqual(self.ids(season='past'), {1})
        self.assertEqual(self.ids(), {1, 2, 3, 4})
        self.assertEqual(db._select_featured_leagues(), [BETA])
        self.assertEqual(db.fetch_league_season_state()['upcoming_league'], NEXT)
        self.assertIsNone(db._resolve_match_league_id(ranked_match=True))
        self.assertEqual(db._resolve_match_league_id(ranked_match=True, existing_league_id=1), 1)

    def test_explicit_offseason_overrides_legacy_setting(self):
        with patch.object(db, '_rest_select', return_value=[
            {'setting_key': 'current_league_id', 'setting_value': 'offseason'},
            {'setting_key': 'current_league', 'setting_value': '1'},
        ]), patch.object(db, '_fetch_league_by_setting_value') as lookup:
            self.assertIsNone(db._fetch_current_league_uncached())
            lookup.assert_not_called()

    def test_editing_offseason_ranked_match_after_launch_preserves_no_season(self):
        self.assertIsNone(db._resolve_match_league_id(ranked_match=True, existing_ranked_match=True))
        self.assertEqual(db._resolve_match_league_id(ranked_match=True), NEXT['id'])

    def test_completed_awards_are_never_resynchronized(self):
        with patch.object(db, '_rest_delete') as delete, patch.object(db, '_rest_insert') as insert:
            self.assertEqual(db._sync_league_badges_for_league(BETA), [])
            delete.assert_not_called()
            insert.assert_not_called()

    def test_new_award_keeps_previous_season_award(self):
        with patch.object(db, '_rest_select', return_value=[]) as select, \
             patch.object(db, '_rest_insert', side_effect=lambda table, row: [row]), \
             patch.object(db, '_rest_delete') as delete:
            db._ensure_player_league_badge(player_id=1, league=NEXT, badge_code='contender_terran')
            delete.assert_not_called()
            self.assertEqual(select.call_count, 1)

    def test_profiles_show_awards_from_multiple_seasons(self):
        badges = [{'id': 1, 'player_id': 1, 'league_id': 1, 'badge_code': 'champion_terran'},
                  {'id': 2, 'player_id': 1, 'league_id': 2, 'badge_code': 'contender_terran'}]
        with patch.dict(db._DATA_CACHE, {'player_league_badges': badges}):
            self.assertEqual(len(db.fetch_player_badges(1)), 2)

    def test_previous_winners_follow_awarded_race_even_after_player_changes(self):
        badges = [{'id': 1, 'player_id': 1, 'league_id': 1, 'badge_code': 'champion_protoss'},
                  {'id': 2, 'player_id': 2, 'league_id': 1, 'badge_code': 'contender_zerg'},
                  {'id': 3, 'player_id': 2, 'league_id': 2, 'badge_code': 'champion_zerg'}]
        with patch.dict(db._DATA_CACHE, {'player_league_badges': badges}):
            for current in (None, NEXT):
                self.current = current
                result = db._build_league_results_summary(BETA)
                self.assertEqual(len(result['champions']), 1)
                champion = result['champions'][0]
                self.assertEqual(champion['player']['id'], 1)
                self.assertEqual(champion['race'], 'Protoss')
                self.assertEqual(champion['player']['priority_race'], 'Protoss')
                self.assertEqual(champion['player']['profile_url'], '/players/1')
                self.assertEqual(result['race_leaders'][1], champion)
                self.assertIsNone(result['race_leaders'][0]['player'])

    def test_no_awards_does_not_promote_computed_leaders_to_champions(self):
        result = db._build_league_results_summary(BETA)
        self.assertEqual(result['champions'], [])
        self.assertTrue(all(entry['player'] is None for entry in result['race_leaders']))

    def test_api_and_template_contract(self):
        with patch('app.modules.factory.sync_application_cache_from_shared_snapshot'), \
             patch('app.modules.routes.public.fetch_current_league', return_value=NEXT):
            client = app.test_client()
            result = client.get('/api/reports?season=past&ranked_only=1').get_json()
            self.assertTrue(result['ok'], result)
            self.assertEqual([m['id'] for m in result['matches']], [1])
            html = client.get('/reports').get_data(as_text=True)
            self.assertIn('data-reports-season', html)
            self.assertIn('value="all" selected', html)
            self.current = None
            result = client.get('/api/leagues').get_json()
            self.assertTrue(result['is_offseason'])
            self.assertEqual(result['upcoming_league']['id'], 2)
            self.assertFalse(result['league_sections'][0]['is_current_league'])
            self.assertEqual(result['league_sections'][0]['badge_kind'], 'champion')


if __name__ == '__main__':
    unittest.main()
