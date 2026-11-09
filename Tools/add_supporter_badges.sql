-- Run once in the Supabase SQL editor before enabling supporter badges.

alter table public.players
    add column if not exists supporter_since timestamp with time zone;

create table if not exists public.supporter_payments (
    id bigint generated always as identity primary key,
    stripe_checkout_session_id text not null unique,
    stripe_payment_intent_id text,
    player_id bigint not null references public.players(id),
    account_id bigint references public.user_accounts(id) on delete set null,
    amount_total integer not null check (amount_total >= 0),
    currency character varying(3) not null,
    customer_email text,
    payment_status character varying not null default 'paid'
        check (payment_status in ('paid')),
    confirmed_at timestamp with time zone not null default now(),
    created_at timestamp with time zone not null default now()
);

create index if not exists supporter_payments_player_id_idx
    on public.supporter_payments(player_id);

alter table public.supporter_payments enable row level security;

revoke all on table public.supporter_payments from anon, authenticated;

create or replace function public.confirm_supporter_payment(
    p_checkout_session_id text,
    p_payment_intent_id text,
    p_player_id bigint,
    p_account_id bigint,
    p_amount_total integer,
    p_currency text,
    p_customer_email text,
    p_confirmed_at timestamp with time zone
)
returns table (
    awarded_player_id bigint,
    awarded_player_name character varying,
    awarded_supporter_since timestamp with time zone,
    already_recorded boolean
)
language plpgsql
security definer
set search_path = public
as $$
declare
    existing_payment public.supporter_payments%rowtype;
    target_player public.players%rowtype;
    effective_confirmed_at timestamp with time zone;
    inserted_payment_id bigint;
begin
    if nullif(trim(p_checkout_session_id), '') is null then
        raise exception 'Stripe checkout session id is required.';
    end if;
    if p_amount_total not in (200, 500, 1000) then
        raise exception 'Unexpected Stripe payment amount.';
    end if;
    if lower(trim(coalesce(p_currency, ''))) <> 'eur' then
        raise exception 'Unexpected Stripe payment currency.';
    end if;

    select *
    into existing_payment
    from public.supporter_payments
    where stripe_checkout_session_id = p_checkout_session_id;

    if found then
        select *
        into target_player
        from public.players
        where id = existing_payment.player_id;

        return query
        select
            target_player.id,
            target_player.name,
            target_player.supporter_since,
            true;
        return;
    end if;

    select *
    into target_player
    from public.players
    where id = p_player_id
    for update;

    if not found then
        raise exception 'Selected player does not exist.';
    end if;

    effective_confirmed_at := coalesce(p_confirmed_at, now());

    insert into public.supporter_payments (
        stripe_checkout_session_id,
        stripe_payment_intent_id,
        player_id,
        account_id,
        amount_total,
        currency,
        customer_email,
        payment_status,
        confirmed_at
    )
    values (
        p_checkout_session_id,
        nullif(trim(coalesce(p_payment_intent_id, '')), ''),
        p_player_id,
        p_account_id,
        p_amount_total,
        'eur',
        nullif(trim(coalesce(p_customer_email, '')), ''),
        'paid',
        effective_confirmed_at
    )
    on conflict (stripe_checkout_session_id) do nothing
    returning id into inserted_payment_id;

    if inserted_payment_id is null then
        select *
        into existing_payment
        from public.supporter_payments
        where stripe_checkout_session_id = p_checkout_session_id;

        select *
        into target_player
        from public.players
        where id = existing_payment.player_id;

        return query
        select
            target_player.id,
            target_player.name,
            target_player.supporter_since,
            true;
        return;
    end if;

    update public.players
    set
        supporter_since = coalesce(supporter_since, effective_confirmed_at),
        updated_at = now()
    where id = p_player_id
    returning * into target_player;

    return query
    select
        target_player.id,
        target_player.name,
        target_player.supporter_since,
        false;
end;
$$;

revoke all on function public.confirm_supporter_payment(
    text, text, bigint, bigint, integer, text, text, timestamp with time zone
) from public, anon, authenticated;

grant execute on function public.confirm_supporter_payment(
    text, text, bigint, bigint, integer, text, text, timestamp with time zone
) to service_role;

notify pgrst, 'reload schema';
