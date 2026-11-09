"""Faction statistics use match results, independently of rating resets."""
from datetime import date
from contextlib import nullcontext
from threading import Lock

from app.database import (
    GAME_TYPE_OPTIONS, _coerce_positive_int, _fetch_all_matches_raw,
    _get_page_cache, _make_page_cache_key, _normalize_game_type_label,
    _parse_datetime, _race_slug_from_value, _set_page_cache, fetch_all_leagues,
    ensure_application_cache_ready, get_application_cache_token,
)

FACTIONS = (('terran', 'Terran', 'T'), ('protoss', 'Protoss', 'P'), ('zerg', 'Zerg', 'Z'))
_MODEL_LOCKS = tuple(Lock() for _ in range(16))


def parse_statistics_filters(args):
    league = str(args.get('league', 'all'))
    if league not in {'all', 'none'} and not _coerce_positive_int(league):
        raise ValueError('Choose a valid league.')
    if league not in {'all', 'none'}:
        league = str(int(league))
    match_type = args.get('match_type', 'all')
    if match_type not in {'all', 'ranked', 'friendly'}:
        raise ValueError('Choose a valid match type.')
    game_type = args.get('game_type', '')
    if game_type and game_type not in GAME_TYPE_OPTIONS:
        raise ValueError('Choose a valid game format.')
    dates = {}
    for key in ('date_from', 'date_to'):
        value = str(args.get(key, '')).strip()
        try:
            dates[key] = date.fromisoformat(value).isoformat() if value else ''
        except ValueError:
            raise ValueError('Enter dates in YYYY-MM-DD format.') from None
    if dates['date_from'] and dates['date_to'] and dates['date_from'] > dates['date_to']:
        raise ValueError('The start date must be on or before the end date.')
    sort = args.get('sort', 'faction')
    if sort not in {'faction', 'win_rate', 'matches'}:
        raise ValueError('Choose a valid sort order.')
    mode = args.get('mode', 'observed')
    if mode not in {'observed', 'adjusted'}:
        raise ValueError('Choose a valid statistics mode.')
    return dict(league=league, match_type=match_type, game_type=game_type,
                sort=sort, mode=mode, **dates)


def build_faction_statistics(matches, filters):
    factions = {slug: dict(slug=slug, name=name, short=short, matches=0, wins=0, losses=0, draws=0)
                for slug, name, short in FACTIONS}
    pairs = {}
    for left, right in [('terran', 'protoss'), ('terran', 'zerg'), ('protoss', 'zerg')]:
        pairs[(left, right)] = dict(left=factions[left], right=factions[right],
                                    label=f"{factions[left]['short']}v{factions[right]['short']}",
                                    matches=0, left_wins=0, right_wins=0, draws=0)
    total = draws = skipped = 0
    participants = set()
    model_records = [] if filters.get('mode') == 'adjusted' else None
    for match in matches:
        league_id = _coerce_positive_int(match.get('league_id'))
        if filters['league'] == 'none' and league_id is not None:
            continue
        if filters['league'] not in {'all', 'none'} and league_id != int(filters['league']):
            continue
        ranked = bool(match.get('is_ranked'))
        if filters['match_type'] == 'ranked' and not ranked or filters['match_type'] == 'friendly' and ranked:
            continue
        if filters['game_type'] and _normalize_game_type_label(match.get('game_type')) != filters['game_type']:
            continue
        if filters['date_from'] or filters['date_to']:
            played_at = _parse_datetime(match.get('played_at'))
            if not played_at:
                continue
            played_date = played_at.date().isoformat()
            if filters['date_from'] and played_date < filters['date_from']:
                continue
            if filters['date_to'] and played_date > filters['date_to']:
                continue
        left = _race_slug_from_value(match.get('player1_race'))
        right = _race_slug_from_value(match.get('player2_race'))
        player1 = _coerce_positive_int(match.get('player1_id'))
        player2 = _coerce_positive_int(match.get('player2_id'))
        winner = _coerce_positive_int(match.get('winner_player_id'))
        result = match.get('result_type') or 'win'
        is_draw = result == 'draw'
        if (left not in factions or right not in factions or not player1 or not player2 or player1 == player2
                or result not in {'win', 'draw'} or not is_draw and winner not in {player1, player2}):
            skipped += 1
            continue
        # Faction balance always excludes mirror matches, including old filter URLs.
        if left == right:
            continue
        if model_records is not None:
            model_records.append((left, right, player1, player2, None if is_draw else winner,
                                  _parse_datetime(match.get('played_at'))))
        total += 1
        draws += int(is_draw)
        participants.update((player1, player2))
        for race, player in [(left, player1), (right, player2)]:
            row = factions[race]
            row['matches'] += 1
            row['draws' if is_draw else 'wins' if player == winner else 'losses'] += 1
        pair = pairs.get((left, right)) or pairs.get((right, left))
        if pair:
            pair['matches'] += 1
            winner_race = left if winner == player1 else right
            pair['draws' if is_draw else 'left_wins' if winner_race == pair['left']['slug'] else 'right_wins'] += 1
    for row in factions.values():
        row['win_rate'] = round(100 * row['wins'] / row['matches'], 1) if row['matches'] else None
    for row in pairs.values():
        for key in ('left', 'right'):
            row[f'{key}_rate'] = round(100 * row[f'{key}_wins'] / row['matches'], 1) if row['matches'] else None
        row['draw_rate'] = round(100 * row['draws'] / row['matches'], 1) if row['matches'] else None
    result = dict(factions=list(factions.values()), matchups=list(pairs.values()), total_matches=total,
                  draws=draws, players=len(participants), skipped=skipped)
    if model_records is not None:
        from app.modules.skill_statistics import build_skill_statistics
        result['skill'] = build_skill_statistics(model_records)
        if result['skill']['available']:
            for row, estimate in zip(result['matchups'], result['skill']['matchups']):
                row['adjusted'] = estimate
            for row in result['factions']:
                row['adjusted'] = result['skill']['factions'][row['slug']]
    return _sort_factions(result, filters['sort'])


def _sort_factions(result, sort):
    if sort == 'matches':
        result['factions'].sort(key=lambda row: -row['matches'])
    elif sort == 'win_rate':
        def rate(row):
            value = (row.get('adjusted') or {}).get('rate') if 'skill' in result else row['win_rate']
            return value if value is not None else -1
        result['factions'].sort(key=lambda row: -rate(row))
    return result


def fetch_faction_statistics(filters):
    ensure_application_cache_ready()
    # Sorting the three display rows must not scan/copy match history again.
    aggregate_filters = dict(filters, sort='faction')
    key = _make_page_cache_key('faction_statistics_v4_dynamic', cache_token=get_application_cache_token(), **aggregate_filters)
    cached = _get_page_cache(key)
    if cached is not None:
        return _sort_factions(cached, filters['sort'])
    # Concurrent requests for the same estimate share the first computation.
    lock = _MODEL_LOCKS[hash(key) % len(_MODEL_LOCKS)] if filters.get('mode') == 'adjusted' else nullcontext()
    with lock:
        cached = _get_page_cache(key)
        if cached is not None:
            return _sort_factions(cached, filters['sort'])
        matches = _fetch_all_matches_raw()
        result = build_faction_statistics(matches, aggregate_filters)
        result['leagues'] = fetch_all_leagues()
        _set_page_cache(key, result)
        return _sort_factions(result, filters['sort'])
