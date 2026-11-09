import copy
import os
import unittest
from contextlib import ExitStack
from unittest.mock import patch

os.environ['APP_WARMUP_ON_STARTUP'] = '0'

from app import database as db
from app.main import app
from app.modules import statistics
from app.modules.skill_statistics import build_skill_statistics, _fit, _match_day


def games(count, wins, swap=False, day='2026-10-01'):
    """Player 1 keeps the same strength when the two players swap factions."""
    return [('protoss' if swap else 'terran', 'terran' if swap else 'protoss',
             1, 2, 1 if i < wins else 2, day) for i in range(count)]


def match_rows(records):
    return [dict(id=i + 1, player1_race=a, player2_race=b, player1_id=p1,
                 player2_id=p2, winner_player_id=winner,
                 result_type='draw' if winner is None else 'win',
                 is_ranked=True, league_id=1, played_at=day, game_type='2к')
            for i, (a, b, p1, p2, winner, day) in enumerate(records)]


class SkillModelTests(unittest.TestCase):
    def test_strong_player_faction_selection_does_not_become_faction_advantage(self):
        # Strong player wins 90% whichever faction they use, plays Terran 90%.
        # Observed Terran wins = 81 + 1 = 82%, but the true faction effect is 0.
        records = games(90, 81) + games(10, 9, swap=True)
        estimate = build_skill_statistics(records)['matchups'][0]['left']
        self.assertLess(abs(estimate['rate'] - 50), 5)
        self.assertLess(estimate['low'], 50)
        self.assertGreater(estimate['high'], 50)

    def test_faction_advantage_survives_balanced_player_swaps(self):
        records = games(100, 80) + games(100, 20, swap=True)
        estimate = build_skill_statistics(records)['matchups'][0]['left']
        self.assertAlmostEqual(estimate['rate'], 80, delta=2)
        self.assertGreater(estimate['low'], 50)

    def test_repeated_same_pair_keeps_skill_faction_uncertainty(self):
        estimate = build_skill_statistics(games(200, 200))['matchups'][0]['left']
        self.assertGreater(estimate['high'] - estimate['low'], 50)
        self.assertLess(estimate['low'], 50)
        self.assertLess(estimate['rate'], 90)

    def test_small_sample_shrinks_extremes_and_has_wider_interval(self):
        small = build_skill_statistics(games(1, 1))['matchups'][0]['left']
        larger = build_skill_statistics(games(100, 50) + games(100, 50, True))['matchups'][0]['left']
        self.assertGreater(small['rate'], 50)
        self.assertLess(small['rate'], 70)
        self.assertGreater(small['high'] - small['low'], larger['high'] - larger['low'])
        self.assertEqual(larger['rate'], 50)

    def test_draws_missing_matchups_and_empty_selection(self):
        draw = ('terran', 'protoss', 1, 2, None, '2026-10-01')
        empty = build_skill_statistics([draw])
        self.assertFalse(empty['available'])
        self.assertEqual(empty['decisive_matches'], 0)
        result = build_skill_statistics(games(10, 6) + [draw])
        self.assertEqual(result['excluded_draws'], 1)
        self.assertEqual(result['matchups'], build_skill_statistics(games(10, 6))['matchups'])
        self.assertIsNone(result['matchups'][1]['left'])
        self.assertIsNone(result['factions']['terran'])
        self.assertIsNone(result['factions']['zerg'])

    def test_orientation_order_and_complementary_intervals(self):
        records = games(9, 8) + games(5, 4, True)
        expected = build_skill_statistics(records)
        reversed_rows = [(b, a, p2, p1, winner, day) for a, b, p1, p2, winner, day in reversed(records)]
        self.assertEqual(expected, build_skill_statistics(reversed_rows))
        left, right = expected['matchups'][0]['left'], expected['matchups'][0]['right']
        self.assertAlmostEqual(left['rate'] + right['rate'], 100)
        self.assertAlmostEqual(left['low'] + right['high'], 100)
        self.assertAlmostEqual(left['high'] + right['low'], 100)

    def test_overall_requires_both_opponents_and_weights_them_equally(self):
        records = games(100, 50) + games(100, 50, True)
        records += [('terran', 'zerg', 1, 3, 1, '2026-10-01'), ('terran', 'zerg', 1, 3, 3, '2026-10-01')] * 5
        result = build_skill_statistics(records)
        self.assertAlmostEqual(result['factions']['terran']['rate'], 50, delta=.2)
        self.assertIsNone(result['factions']['protoss'])
        self.assertIsNone(result['factions']['zerg'])
        self.assertEqual(result, build_skill_statistics(records))

    def test_work_limit_is_explicit_and_never_silently_samples(self):
        with patch('app.modules.skill_statistics.MAX_PLAYERS', 1):
            result = build_skill_statistics(games(10, 5))
        self.assertFalse(result['available'])
        self.assertIn('too large', result['reason'])
        self.assertEqual(result['decisive_matches'], 10)

    def test_player_strength_grows_when_later_results_improve(self):
        early, late = _match_day('2026-01-01'), _match_day('2026-11-01')
        comparisons = []
        for day, wins in [(early, 20), (late, 80)]:
            for index in range(100):
                # Same opponents, both faction orientations in each period.
                comparisons.append((0, 1, 2, index < wins, day))
                comparisons.append((0, 2, 1, index >= wins, day))
        fit = _fit(comparisons, [1, 2])
        early_difference = fit.strengths[1, early] - fit.strengths[2, early]
        late_difference = fit.strengths[1, late] - fit.strengths[2, late]
        self.assertLess(early_difference, -.8)
        self.assertGreater(late_difference, .8)
        self.assertGreater(fit.strengths[1, late], fit.strengths[1, early])
        self.assertAlmostEqual(fit.matchup_means[0], 0, delta=.02)

    def test_progress_and_faction_switching_do_not_create_false_advantage(self):
        # Player 1 improves from 20% to 80% and uses Terran more often later.
        # Terran wins 74% overall even though the faction has no advantage.
        early, late = '2026-01-01', '2026-11-01'
        records = (games(10, 2, day=early) + games(90, 18, True, early)
                   + games(90, 72, day=late) + games(10, 8, True, late))
        result = build_skill_statistics(records)
        estimate = result['matchups'][0]['left']
        self.assertLess(abs(estimate['rate'] - 50), 6)
        self.assertLess(estimate['low'], 50)
        self.assertGreater(estimate['high'], 50)
        self.assertEqual(result, build_skill_statistics(list(reversed(records))))

    def test_missing_dates_are_excluded_not_assigned_a_fake_chronology(self):
        records = games(10, 6) + games(3, 3, day=None) + games(2, 2, day='invalid')
        result = build_skill_statistics(records)
        self.assertEqual(result['excluded_dates'], 5)
        self.assertEqual(result['decisive_matches'], 10)
        self.assertEqual(result['matchups'], build_skill_statistics(games(10, 6))['matchups'])
        self.assertFalse(build_skill_statistics(games(2, 2, day=None))['available'])

    def test_timestamps_are_grouped_by_the_same_utc_day(self):
        self.assertEqual(_match_day('2026-10-02T01:00:00+02:00'), _match_day('2026-10-01T23:00:00Z'))
        self.assertEqual(_match_day('2026-10-01T12:00:00'), _match_day('2026-10-01'))

    def test_skill_history_work_limit_is_explicit(self):
        with patch('app.modules.skill_statistics.MAX_SKILL_STATES', 3):
            result = build_skill_statistics(games(2, 1, day='2026-01-01') + games(2, 1))
        self.assertFalse(result['available'])
        self.assertIn('too large', result['reason'])


class SkillIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.rows = match_rows(games(9, 8) + games(5, 4, True))
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch('app.modules.factory.sync_application_cache_from_shared_snapshot'))
        self.stack.enter_context(patch('app.modules.factory.consume_rate_limit', return_value=(True, 0)))

    def test_filters_and_mirrors_apply_to_model_and_observed_counts(self):
        rows = self.rows + match_rows([('terran', 'terran', 5, 6, 5, '2026-10-01')] * 30)
        friendly = dict(self.rows[0], player1_id=8, player2_id=9, winner_player_id=8, is_ranked=False)
        rows.append(friendly)
        filters = statistics.parse_statistics_filters({'mode': 'adjusted', 'match_type': 'ranked'})
        result = statistics.build_faction_statistics(rows, filters)
        self.assertEqual(result['total_matches'], 14)
        self.assertEqual(result['skill']['players'], 2)
        self.assertEqual(result['skill']['decisive_matches'], 14)
        self.assertEqual(result['matchups'][0]['adjusted']['matches'], 14)
        filters['date_from'] = '2026-11-01'
        self.assertFalse(statistics.build_faction_statistics(rows, filters)['skill']['available'])

    def test_mode_cache_sort_reuse_and_invalidation(self):
        db.invalidate_page_cache('faction_statistics')
        self.addCleanup(db.invalidate_page_cache, 'faction_statistics')
        for name, value in [('ensure_application_cache_ready', None), ('fetch_all_leagues', []),
                            ('_fetch_all_matches_raw', self.rows)]:
            self.stack.enter_context(patch.object(statistics, name, return_value=value))
        token = self.stack.enter_context(patch.object(statistics, 'get_application_cache_token', return_value='skill-v1'))
        fit = self.stack.enter_context(patch('app.modules.skill_statistics._fit', wraps=__import__('app.modules.skill_statistics', fromlist=['_fit'])._fit))
        observed = statistics.fetch_faction_statistics(statistics.parse_statistics_filters({}))
        self.assertNotIn('skill', observed)
        fit.assert_not_called()
        adjusted = statistics.fetch_faction_statistics(statistics.parse_statistics_filters({'mode': 'adjusted'}))
        self.assertTrue(adjusted['skill']['available'])
        sorted_result = statistics.fetch_faction_statistics(statistics.parse_statistics_filters({'mode': 'adjusted', 'sort': 'win_rate'}))
        self.assertEqual(adjusted['skill'], sorted_result['skill'])
        self.assertEqual(fit.call_count, 1)
        token.return_value = 'skill-v2'
        statistics.fetch_faction_statistics(statistics.parse_statistics_filters({'mode': 'adjusted'}))
        self.assertEqual(fit.call_count, 2)

    def test_pages_include_method_intervals_and_keep_mode_in_filters(self):
        for records in [self.rows, [], match_rows([('terran', 'protoss', 1, 2, None, '2026-10-01')])]:
            result = statistics.build_faction_statistics(records, statistics.parse_statistics_filters({'mode': 'adjusted'}))
            result['leagues'] = []
            with patch('app.modules.routes.public.fetch_faction_statistics', return_value=copy.deepcopy(result)):
                response = app.test_client().get('/statistics?mode=adjusted')
                self.assertEqual(response.status_code, 200)
                self.assertIn('Bayesian Bradley–Terry', response.text)
                self.assertIn('doi.org/10.3758/s13428-021-01714-2', response.text)
                self.assertIn('approximate 95%', response.text)
                self.assertIn('remi-coulom.fr/WHR/', response.text)
                self.assertIn('Player skill over time', response.text)
                self.assertNotIn('<small>95%:', response.text)
                self.assertNotIn('opponent pairs', response.text)
                self.assertNotIn('Observed:', response.text)
                self.assertNotIn('Strength is assumed constant', response.text)
                self.assertIn('name="mode" value="adjusted"', response.text)
                self.assertNotIn('mirror', response.text.lower())
        self.assertEqual(app.test_client().get('/statistics?mode=invalid').status_code, 400)


if __name__ == '__main__':
    unittest.main()
