-- Run in Supabase SQL Editor AFTER deploying the accompanying application changes.
-- This transaction closes Season 0 Beta, awards its race Champions, creates
-- Season 1 in a waiting state and enters off-season. It does NOT start Season 1.
begin;

-- Same scoring and tie-breaks as app.database._build_league_results_summary.
create or replace function public.tmg_season_standings(p_league_id bigint)
returns table (player_id bigint, player_name text, race text, points bigint,
               matches_count bigint, wins bigint, losses bigint, draws bigint,
               win_rate numeric, current_elo integer, race_place bigint)
language sql stable set search_path = public
as $$
    with sides as (
        select m.id, m.played_at, s.player_id, s.opponent_id,
               m.result_type = 'draw' as is_draw,
               coalesce((m.result_type <> 'draw' and m.winner_player_id = s.player_id)::int, 0) as won,
               coalesce((m.result_type <> 'draw' and m.winner_player_id = s.opponent_id)::int, 0) as lost
        from public.matches m
        cross join lateral (values (m.player1_id, m.player2_id),
                                   (m.player2_id, m.player1_id)) s(player_id, opponent_id)
        where m.league_id = p_league_id and m.is_ranked
    ), counts as (
        select s.player_id, count(*) as games from sides s group by s.player_id
    ), scored as (
        select s.*, c.games as opponent_games,
               coalesce(sum(s.won - s.lost) over (
                   partition by s.player_id, s.opponent_id order by s.played_at, s.id
                   rows between unbounded preceding and 1 preceding), 0) >= 2 as favorite
        from sides s join counts c on c.player_id = s.opponent_id
    ), totals as (
        select s.player_id, count(*) as games, sum(s.won) as won, sum(s.lost) as lost,
               count(*) filter (where s.is_draw) as drawn,
               sum(case when s.opponent_games < 4 then 0
                        when s.is_draw then case when s.favorite then 0 else 1 end
                        when s.won = 1 then case when s.favorite then 1 else 3 end
                        when s.lost = 1 then case when s.favorite then -2 else -1 end
                        else 0 end)::bigint as points
        from scored s group by s.player_id
    ), rated as (
        select t.*, p.name::text as player_name, p.current_elo,
               case p.priority_race when 'Терран' then 'terran' when 'Terran' then 'terran'
                    when 'Протосс' then 'protoss' when 'Protoss' then 'protoss'
                    when 'Зерг' then 'zerg' when 'Zerg' then 'zerg' end as race,
               round((t.won + t.drawn * 0.5) * 100 / t.games, 1) as win_rate
        from totals t join public.players p on p.id = t.player_id
    )
    select r.player_id, r.player_name, r.race, r.points, r.games, r.won, r.lost, r.drawn,
           r.win_rate, r.current_elo,
           row_number() over (partition by r.race order by r.points desc, r.win_rate desc,
               r.won desc, r.games desc, r.current_elo desc, lower(r.player_name) collate "C", r.player_id)
    from rated r;
$$;
revoke all on function public.tmg_season_standings(bigint) from public, anon, authenticated;

-- Database-side assignment prevents a worker with an old cache from submitting
-- a new match into a completed season. Off-season ranked games still affect ELO.
create or replace function public.tmg_assign_match_season()
returns trigger language plpgsql set search_path = public
as $$
declare
    active_value text;
    active_id bigint;
begin
    if not new.is_ranked then
        new.league_id := null;
        return new;
    end if;
    if tg_op = 'UPDATE' then
        if new.league_id is not distinct from old.league_id then
            return new; -- Preserve the season of an edited historical report.
        end if;
    end if;
    select setting_value into active_value from public.system_settings
    where setting_key = 'current_league_id';
    if active_value = 'offseason' then
        new.league_id := null;
    else
        select id into active_id from public.leagues
        where id::text = active_value and ends_at is null;
        if active_id is null then
            raise exception 'No active season configured. Refresh the application cache.';
        end if;
        new.league_id := active_id;
    end if;
    return new;
end;
$$;
revoke all on function public.tmg_assign_match_season() from public, anon, authenticated;
drop trigger if exists tmg_assign_match_season on public.matches;
create trigger tmg_assign_match_season before insert or update of league_id, is_ranked
on public.matches for each row execute function public.tmg_assign_match_season();

-- One command to launch later: SELECT public.start_season_1();
create or replace function public.start_season_1()
returns text language plpgsql set search_path = public
as $$
declare
    next_season public.leagues%rowtype;
    active_value text;
begin
    lock table public.matches, public.players, public.leagues,
               public.player_league_badges, public.system_settings in share row exclusive mode;
    select * into next_season from public.leagues where slug = 'season-1' and name = 'Season 1';
    if next_season.id is null then
        raise exception 'Run Tools/season_0_to_1.sql first.';
    end if;
    select setting_value into active_value from public.system_settings where setting_key = 'current_league_id';
    if active_value = next_season.id::text then
        return 'Season 1 is already active';
    end if;
    if active_value is distinct from 'offseason' or next_season.ends_at is not null then
        raise exception 'Season 1 can only be started once, from off-season.';
    end if;
    update public.leagues set starts_at = (now() at time zone 'Europe/Warsaw')::date
    where id = next_season.id;
    insert into public.system_settings (setting_key, setting_value, updated_at)
    values ('current_league_id', next_season.id::text, now()),
           ('current_league', next_season.id::text, now())
    on conflict (setting_key) do update set setting_value = excluded.setting_value, updated_at = excluded.updated_at;
    return 'Season 1 started';
end;
$$;
revoke all on function public.start_season_1() from public, anon, authenticated;

do $$
declare
    beta public.leagues%rowtype;
    active_value text;
    close_date date := (now() at time zone 'Europe/Warsaw')::date;
begin
    lock table public.matches, public.players, public.leagues,
               public.player_league_badges, public.system_settings in share row exclusive mode;
    -- A retry must not re-award prizes, reset dates, or stop an already launched Season 1.
    if exists (select 1 from public.system_settings where setting_key = 'season_0_beta_finalized') then
        return;
    end if;
    select * into strict beta from public.leagues
    where lower(trim(name)) in ('season 0 beta', 'season beta 0');
    select setting_value into active_value from public.system_settings
    where setting_key in ('current_league_id', 'current_league')
    order by case setting_key when 'current_league_id' then 0 else 1 end limit 1;
    if (active_value is distinct from beta.id::text and active_value is distinct from beta.slug
        and active_value is distinct from beta.name) or beta.ends_at is not null then
        raise exception 'Season 0 Beta must be the active, unfinished season.';
    end if;
    if close_date < beta.starts_at then raise exception 'Closing date precedes the season start.'; end if;
    if exists (select 1 from public.matches where league_id = beta.id and played_at::date > close_date) then
        raise exception 'Season 0 contains future-dated matches. Correct them before closing.';
    end if;
    -- The existing beta can have slug season-1; its ID and all match links stay intact.
    update public.leagues set slug = 'season-0-beta' where id = beta.id;
    if exists (select 1 from public.leagues where slug = 'season-1' or name = 'Season 1') then
        raise exception 'A separate Season 1 already exists; inspect it before continuing.';
    end if;

    -- Replace temporary Contenders with final Champions of the three primary races.
    delete from public.player_league_badges where league_id = beta.id;
    insert into public.player_league_badges (player_id, league_id, badge_code, awarded_match_id)
    select s.player_id, beta.id, 'champion_' || s.race,
           (select m.id from public.matches m where m.league_id = beta.id and m.is_ranked
            and s.player_id in (m.player1_id, m.player2_id) order by m.played_at desc, m.id desc limit 1)
    from public.tmg_season_standings(beta.id) s where s.race is not null and s.race_place = 1;

    update public.leagues set ends_at = close_date where id = beta.id;
    -- starts_at is a required date in the supplied schema; start_season_1()
    -- replaces this provisional date with the actual launch day.
    insert into public.leagues (name, slug, starts_at) values ('Season 1', 'season-1', close_date);
    insert into public.system_settings (setting_key, setting_value, updated_at)
    values ('current_league_id', 'offseason', now()), ('current_league', 'offseason', now()),
           ('season_0_beta_finalized', beta.id::text, now())
    on conflict (setting_key) do update set setting_value = excluded.setting_value, updated_at = excluded.updated_at;
end;
$$;
commit;

-- The result grid lists the actual recipients. No hardcoded player IDs.
select p.name as player, l.name as season, b.badge_code as award, b.awarded_at
from public.player_league_badges b
join public.players p on p.id = b.player_id
join public.leagues l on l.id = b.league_id
where l.slug = 'season-0-beta' order by b.badge_code;
