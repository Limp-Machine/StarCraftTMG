# TMG Stats

A community match archive and ELO rating project for StarCraft TMG, built with Flask.

With Archon Studio's official rating system available, TMG Stats has moved to archive
mode. Thank you to everyone who played and reported their games — your participation
made this project worthwhile.

[Visit TMG Stats](https://tmg-stats.org)

## Archive mode

Archive mode is enabled by default. Home shows the closing announcement and a static
snapshot of the observed TvP, TvZ and PvZ cards from `/statistics` (all matches,
all leagues and formats, captured on 14 December 2026). Reports and ratings remain available.
The original Home sections and submission forms are retained in the code.
Public web and TTS match submissions are blocked before any match write.

The switch lives only in the source code, in [`app/modules/config.py`](app/modules/config.py):

```python
ARCHIVE_MODE = True
```

There is no switch in the website interface. To restore the original Home, header
logo and public match submissions, change this constant to `False` and restart the app.
The final statistics image is `app/static/final-statistics-2026-12-14.png`.

## About the project

TMG Stats is a website for:

- browsing the preserved match results
- viewing the global player leaderboard
- viewing the list of played matches
- viewing player profiles
- administratively editing players and matches

The original reporting workflow is preserved in the code and can be re-enabled with
the archive-mode constant above. Existing reports, ratings and player profiles remain accessible.

## Main Features
- ELO rating for 1v1 matches
- automatic player creation on first match submission when archive mode is disabled
- race selection for both players
- automatic determination of a player’s primary race based on the number of matches played
- leaderboard table
- game reports list
- player profile with statistics
- admin mode
- player editing
- match editing and deletion
- rating recalculation after match changes
- player-owned rating resets preserved during recalculation
- faction statistics with league, match type, format and date filters
- optional Bayesian faction estimates that track player strength over time and show uncertainty

Before deploying rating resets, apply `Tools/add_player_rating_resets.sql`.

## Supabase cache webhook

The app exposes `POST /api/supabase/cache-webhook` to refresh the in-memory, page, league and disk caches after direct Supabase changes.

Server env required:

- `SUPABASE_WEBHOOK_SECRET` - shared secret used by the webhook request.
- `APP_CACHE_REFRESH_BACKGROUND=1` - coalesce bursts of Supabase webhook calls and refresh without making Supabase wait.
- `APP_HEALTH_CHECK_DB=1` - make `/health` verify Supabase access instead of only checking that Flask is running.

Recommended cache env:

- `APP_BLOCKING_CACHE_LOAD_ON_MISS=1` - load live data synchronously on a cold process instead of serving an empty first response.
- `APP_ALLOW_EMPTY_CACHE_ON_MISS=0` - keep cold processes from returning empty pages while a background refresh is still running.
- `APP_USE_DISK_CACHE_ON_MISS=0` - do not use `app/.cache/application_data.json` as a startup data source unless you explicitly want an offline fallback.
- `APP_SHARED_CACHE_SYNC_INTERVAL_SECONDS=5` - each Namecheap worker checks the shared local snapshot at most once every five seconds.
- `APP_CACHE_REFRESH_AFTER_WRITE_BACKGROUND=0` - finish rebuilding the shared snapshot before a successful write request returns.
- `APP_DISPLAY_VERSION=v2` - optional label shown in the site header; use it to confirm every page is running the same deployed build.

Supabase setup:

1. Set the same secret in the app env and in the webhook Authorization header as `Bearer <secret>`.
2. Run `Tools/supabase_cache_webhook.sql` in Supabase SQL editor after replacing `REPLACE_WITH_SUPABASE_WEBHOOK_SECRET`.
3. Test with `POST https://tmg-stats.org/api/supabase/cache-webhook` and the same Authorization header.

Leaderboard, reports, and league pages request their API again every five seconds while the browser tab is visible. Those requests read the Namecheap cache; they do not download the full database from Supabase every five seconds.
The browser sends the current cache token, so an unchanged response is very small. Requests never overlap, hidden tabs pause polling, and failures progressively back off to one request per minute.

Default application rate limits:

- `APP_LIVE_API_RATE_LIMIT_PER_MINUTE=600` - about 50 polling tabs behind one public IP at the five-second interval.
- `APP_MATCH_SUBMIT_RATE_LIMIT_PER_HOUR=20`
- `APP_TTS_SUBMIT_RATE_LIMIT_PER_HOUR=120`
- `APP_FEEDBACK_RATE_LIMIT_PER_HOUR=10`
- `APP_SUPPORT_CHECKOUT_RATE_LIMIT_PER_MINUTE=20`
- `APP_WEBHOOK_RATE_LIMIT_PER_MINUTE=120`
- `APP_AUTH_RATE_LIMIT_PER_TEN_MINUTES=30`
- `APP_PROTECTED_WRITE_RATE_LIMIT_PER_FIVE_MINUTES=60`

These in-process limits protect against accidental bursts and basic abuse. Put Cloudflare or another edge WAF in front of the shared hosting for DDoS protection and globally enforced limits.

## Stripe project support

The site exposes `/support` with one-time EUR support options and redirects payment details to Stripe Checkout.

Required server env:

```dotenv
STRIPE_SECRET_KEY=sk_live_replace_me
STRIPE_WEBHOOK_SECRET=whsec_replace_me
SITE_URL=https://tmg-stats.org
```

Supporter badge setup:

1. Run `Tools/add_supporter_badges.sql` in the Supabase SQL editor.
2. In Stripe Dashboard, add `https://tmg-stats.org/api/stripe/webhook` as a webhook endpoint.
3. Subscribe it to `checkout.session.completed` and `checkout.session.async_payment_succeeded`.
4. Put the endpoint signing secret in `STRIPE_WEBHOOK_SECRET`.

After a paid Checkout session, the selected existing player receives the planet supporter badge. If the donor is signed in with a Google account linked to a player, that linked player is selected automatically.
The server must use `SUPABASE_SERVICE_ROLE_KEY`; the public anon key cannot call the badge-award database function.

Configure payout bank details only in Stripe Dashboard. Never store the Stripe secret key or bank account details in the repository.

## Player accounts and Google login

Run `Tools/add_user_accounts_profile_features.sql` in Supabase before enabling player registration.
It adds Google-backed user accounts, player aliases, nickname color choices, ladder display preferences, and per-race offrace ELO storage.

Required env:

```dotenv
GOOGLE_CLIENT_ID=your_google_oauth_client_id
GOOGLE_CLIENT_SECRET=your_google_oauth_client_secret
GOOGLE_REDIRECT_URI=https://tmg-stats.org/auth/google/callback
DISCORD_CLIENT_ID=your_discord_application_client_id
DISCORD_CLIENT_SECRET=your_discord_application_client_secret
DISCORD_REDIRECT_URI=https://tmg-stats.org/auth/discord/callback
```

Add the Google redirect URI in Google Cloud Console and the Discord redirect URI in the Discord Developer Portal. After login, users open `/account`, link their Google account to a player, then manage flag, nickname color, Discord profile, public aliases, offrace ELO, and ladder visibility.

## Firebase app auth

The site can authenticate against Firebase Auth and read roles from Firestore `users/{firebase_uid}` documents.
When Firebase env is complete, `/login` expects email/password and creates a normal site session for users whose Firestore `role` is in `FIREBASE_LOGIN_ROLES`.
Admin tools still require a role from `ADMIN_ALLOWED_ROLES`.
The login page uses Firebase Auth in the browser and then sends the Firebase ID token to Flask, where the role is checked again before the session cookie is created.
If Firebase env is not set at all, the legacy `ADMIN_USERNAME` / `ADMIN_PASSWORD` login remains active for local use.

Do not package `app/.cache` or `__pycache__`; those files can make hosting serve stale data from an old snapshot.

## Screenshots

### Home before archive mode

The original Home layout is retained in the code. Archive mode replaces its ranked
guidelines and news with a closing announcement and final statistics.

![Original Home with ranked game guidelines](docs/screenshots/home-before-archive.png)

### Player profile

![Player profile with a custom banner, match statistics and ELO history](docs/screenshots/player-profile.png)

### Game reports

![Game report archive with season filters, results, scores and missions](docs/screenshots/game-reports.png)

### Final statistics

Observed TvP, TvZ and PvZ results captured on 14 December 2026. Win rates exclude draws.

![Final faction matchup statistics](app/static/final-statistics-2026-12-14.png)

