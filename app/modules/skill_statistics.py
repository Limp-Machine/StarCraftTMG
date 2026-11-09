"""Dynamic Bradley–Terry regression with a strength history for each player.

For a decisive match, logit(P(left wins)) = skill[left, day] - skill[right, day]
+ matchup_effect. Effects are estimated jointly, not from current/reset Elo.
Initial skill ~ N(0, 1.5**2), matchup_effect ~ N(0, 1**2). Skill increments
follow N(0, elapsed_days * 0.1**2); evidence can support improvement or decline.
The full posterior Hessian (including skill uncertainty) gives a Laplace
approximation. These are approximate Bayesian intervals, not binomial CIs.

Model reference: https://doi.org/10.3758/s13428-021-01714-2
Time evolution: https://www.remi-coulom.fr/WHR/WHR.pdf (section 2.4)
Approximation: https://mc-stan.org/docs/reference-manual/laplace.html
"""
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timezone

import numpy as np
from scipy.sparse import coo_matrix
from scipy.sparse.linalg import splu

MATCHUPS = (('terran', 'protoss'), ('terran', 'zerg'), ('protoss', 'zerg'))
SKILL_SD = 1.5
SKILL_CHANGE_SD_PER_SQRT_DAY = .1
MATCHUP_SD = 1.0
# Bound public-request work without silently truncating the user's sample.
MAX_PLAYERS = 600
MAX_SKILL_STATES = 10000


@dataclass
class SkillFit:
    matchup_means: np.ndarray
    matchup_covariance: np.ndarray
    strengths: dict


def _match_day(value):
    """Use actual UTC match dates, never insertion IDs, today's date or Elo resets."""
    try:
        if isinstance(value, datetime):
            parsed = value
        elif isinstance(value, date):
            return value.toordinal()
        else:
            parsed = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(timezone.utc)
        return parsed.date().toordinal()
    except (ValueError, TypeError, OverflowError):
        return None


def _sigmoid(value):
    return np.exp(-np.logaddexp(0.0, -value))


def _fit(comparisons, player_ids):
    """One latent skill per active player/day, with Gaussian random-walk links.

    Simultaneous games share one state. Only identical player/day/matchup cells
    are aggregated; pooling results across dates would erase skill development.
    Sparse Newton solves keep memory linear in observations before factorization.
    """
    days_by_player = defaultdict(set)
    for _, left, right, _, day in comparisons:
        days_by_player[left].add(day)
        days_by_player[right].add(day)
    states = [(player, day) for player in player_ids for day in sorted(days_by_player[player])]
    state_index = {state: index + 3 for index, state in enumerate(states)}
    size = len(states) + 3
    prior_rows, prior_cols, prior_values = [], [], []

    def add_prior(row, column, value):
        prior_rows.append(row)
        prior_cols.append(column)
        prior_values.append(value)

    for index in range(3):
        add_prior(index, index, 1 / MATCHUP_SD ** 2)
    for player in player_ids:
        days = sorted(days_by_player[player])
        first = state_index[player, days[0]]
        add_prior(first, first, 1 / SKILL_SD ** 2)
        for previous, current in zip(days, days[1:]):
            left, right = state_index[player, previous], state_index[player, current]
            precision = 1 / ((current - previous) * SKILL_CHANGE_SD_PER_SQRT_DAY ** 2)
            add_prior(left, left, precision)
            add_prior(right, right, precision)
            add_prior(left, right, -precision)
            add_prior(right, left, -precision)
    prior = coo_matrix((prior_values, (prior_rows, prior_cols)), shape=(size, size)).tocsc()

    cells = defaultdict(lambda: [0, 0])
    for pair, left, right, won, day in comparisons:
        cell = cells[(pair, state_index[left, day], state_index[right, day])]
        cell[0] += 1
        cell[1] += int(won)
    keys = sorted(cells)
    indices = np.asarray(keys, dtype=int)
    counts, wins = np.asarray([cells[key] for key in keys], dtype=float).T
    signs = np.array([1., 1., -1.])
    hessian_rows = np.concatenate([indices[:, a] for a in range(3) for _ in range(3)])
    hessian_cols = np.concatenate([indices[:, b] for _ in range(3) for b in range(3)])

    def objective(beta):
        logits = beta[indices] @ signs
        return float(np.sum(counts * np.logaddexp(0, logits) - wins * logits)
                     + .5 * np.dot(prior @ beta, beta))

    def derivatives(beta):
        probability = _sigmoid(beta[indices] @ signs)
        residual = counts * probability - wins
        weights = counts * probability * (1 - probability)
        gradient = prior @ beta
        # Only three nonzero features per match: no games-by-states dense array.
        for a in range(3):
            np.add.at(gradient, indices[:, a], residual * signs[a])
        values = np.concatenate([weights * signs[a] * signs[b] for a in range(3) for b in range(3)])
        hessian = prior + coo_matrix((values, (hessian_rows, hessian_cols)), shape=(size, size)).tocsc()
        return gradient, hessian

    beta = np.zeros(size)
    for _ in range(50):
        gradient, hessian = derivatives(beta)
        if np.max(np.abs(gradient)) < 1e-7:
            break
        step = splu(hessian).solve(gradient)
        scale, current = 1., objective(beta)
        while scale > 1e-8:
            candidate = beta - scale * step
            if objective(candidate) <= current - 1e-4 * scale * np.dot(gradient, step):
                beta = candidate
                break
            scale *= .5
        else:
            raise ArithmeticError('Skill model did not converge.')
    else:
        raise ArithmeticError('Skill model did not converge.')
    _, hessian = derivatives(beta)
    # Marginalize ALL player abilities; inverting only the 3x3 faction block
    # would falsely treat estimated skills as certain and narrow the intervals.
    covariance = splu(hessian).solve(np.eye(size, 3))[:3]
    covariance = (covariance + covariance.T) / 2
    if not np.all(np.isfinite(beta)) or not np.all(np.isfinite(covariance)):
        raise ArithmeticError('Skill model produced non-finite estimates.')
    return SkillFit(beta[:3], covariance, dict(zip(states, beta[3:].tolist())))


def _estimate(median, low, high):
    return dict(rate=round(100 * float(median), 1), low=round(100 * float(low), 1),
                high=round(100 * float(high), 1))


def build_skill_statistics(records):
    """records are validated, filtered, non-mirror games from statistics.py.

    Draws stay in the observed view but are not binary wins/losses. All displayed
    adjusted probabilities explicitly condition on a decisive outcome.
    """
    comparisons = []
    excluded_dates = excluded_draws = 0
    player_races = defaultdict(set)
    participants = [set() for _ in MATCHUPS]
    opponents = [set() for _ in MATCHUPS]
    for left, right, player1, player2, winner, played_at in records:
        if winner is None:
            excluded_draws += 1
            continue
        day = _match_day(played_at)
        if day is None:
            excluded_dates += 1
            continue
        if (left, right) not in MATCHUPS:
            left, right, player1, player2 = right, left, player2, player1
        pair = MATCHUPS.index((left, right))
        comparisons.append((pair, player1, player2, winner == player1, day))
        player_races[player1].add(left)
        player_races[player2].add(right)
        participants[pair].update((player1, player2))
        opponents[pair].add(tuple(sorted((player1, player2))))
    counts = Counter(row[0] for row in comparisons)
    metadata = dict(decisive_matches=len(comparisons), players=len(player_races),
                    cross_faction_players=sum(len(races) > 1 for races in player_races.values()),
                    excluded_draws=excluded_draws, excluded_dates=excluded_dates)
    if not comparisons:
        return dict(available=False, reason='No matches with a winner and a valid date. Try another league or date range.', **metadata)
    state_count = len({(player, row[4]) for row in comparisons for player in row[1:3]})
    if len(player_races) > MAX_PLAYERS or state_count > MAX_SKILL_STATES:
        return dict(available=False, reason='This selection is too large for an interactive estimate. Choose a league or a shorter date range.', **metadata)

    fit = _fit(comparisons, sorted(player_races))
    means, covariance = fit.matchup_means, fit.matchup_covariance
    matchups = []
    for index, (left, right) in enumerate(MATCHUPS):
        row = dict(matches=counts[index], players=len(participants[index]),
                   opponent_pairs=len(opponents[index]), left=None, right=None)
        if counts[index]:
            spread = 1.959963984540054 * np.sqrt(covariance[index, index])
            median, low, high = _sigmoid(np.array([means[index], means[index] - spread, means[index] + spread]))
            row.update(left=_estimate(median, low, high), right=_estimate(1 - median, 1 - high, 1 - low))
        matchups.append(row)

    # Equal weight for the two opposing factions, preserving posterior covariance.
    # Seeded simulation of the Gaussian approximation is stable across page loads.
    normal = np.random.default_rng(7319).standard_normal((8192, 3))
    normal = np.concatenate((normal, -normal))  # symmetric draws reduce Monte Carlo noise
    probabilities = _sigmoid(means + normal @ np.linalg.cholesky(covariance).T)
    combinations = {'terran': ((0, False), (1, False)),
                    'protoss': ((0, True), (2, False)),
                    'zerg': ((1, True), (2, True))}
    factions = {}
    for race, terms in combinations.items():
        if any(not counts[index] for index, _ in terms):
            factions[race] = None  # Do not present a missing matchup's prior as data.
            continue
        draws = sum(1 - probabilities[:, index] if reverse else probabilities[:, index]
                    for index, reverse in terms) / 2
        low, median, high = np.quantile(draws, [.025, .5, .975])
        factions[race] = _estimate(median, low, high)
    return dict(available=True, matchups=matchups, factions=factions, **metadata)
