-- Apply before deploying the rating-reset feature. Safe to run again.
begin;

alter table public.players
    add column if not exists rating_reset_after_match_id bigint not null default 0,
    add column if not exists rating_reset_at timestamp with time zone;

create table if not exists public.player_rating_resets (
    id bigint generated always as identity primary key,
    player_id bigint not null references public.players(id),
    account_id bigint references public.user_accounts(id) on delete set null,
    request_id uuid not null unique,
    -- A durable boundary, deliberately NOT a foreign key: matches can be deleted.
    after_match_id bigint not null check (after_match_id >= 0),
    created_at timestamp with time zone not null default now()
);
create index if not exists player_rating_resets_player_idx
    on public.player_rating_resets(player_id, id);
alter table public.player_rating_resets enable row level security;
revoke all on public.player_rating_resets from public, anon, authenticated;
grant select on public.player_rating_resets to service_role;

create or replace function public.reset_player_ratings(p_account_id bigint, p_request_id uuid)
returns bigint
language plpgsql security definer set search_path = public
as $$
declare
    target_player_id bigint;
    boundary bigint;
    reset_id bigint;
begin
    if p_request_id is null then
        raise exception 'A reset request ID is required.';
    end if;
    select player_id into target_player_id from public.user_accounts
    where id = p_account_id and is_active = true for update;
    if target_player_id is null then
        raise exception 'Link an active account to a player first.';
    end if;
    perform 1 from public.players where id = target_player_id for update;

    select id into reset_id from public.player_rating_resets
    where request_id = p_request_id and account_id = p_account_id and player_id = target_player_id;
    if reset_id is not null then
        return reset_id;
    end if;

    select greatest(coalesce((select max(id) from public.matches), 0),
                    coalesce((select max(after_match_id) from public.player_rating_resets), 0)) into boundary;
    insert into public.player_rating_resets(player_id, account_id, request_id, after_match_id)
    values (target_player_id, p_account_id, p_request_id, boundary) returning id into reset_id;

    update public.players set current_elo = 1000, rating_reset_after_match_id = boundary,
        rating_reset_at = now(), updated_at = now() where id = target_player_id;
    update public.player_race_ratings set current_elo = 1000, updated_at = now()
    where player_id = target_player_id;
    return reset_id;
end;
$$;
revoke all on function public.reset_player_ratings(bigint, uuid) from public, anon, authenticated;
grant execute on function public.reset_player_ratings(bigint, uuid) to service_role;
notify pgrst, 'reload schema';
commit;
