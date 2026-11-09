// Isolated PostgreSQL/WASM test; never connects to Supabase.
// Set PGLITE_MODULE to an installed @electric-sql/pglite/dist/index.js.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';

const { PGlite } = await import(pathToFileURL(process.env.PGLITE_MODULE).href);
const db = new PGlite();
await db.exec(`
create role anon; create role authenticated; create role service_role;
create table players(id bigint primary key, current_elo integer, matches_count integer,
    wins integer, losses integer, draws integer, updated_at timestamp default now());
create table user_accounts(id bigint primary key, player_id bigint references players, is_active boolean default true);
create table matches(id bigint primary key);
create table rating_history(id bigint primary key, player_id bigint, old_elo integer, new_elo integer);
create table player_race_ratings(id bigint primary key, player_id bigint references players,
    race text, current_elo integer, matches_count integer, updated_at timestamp default now());
insert into players values(1,1300,20,15,4,1,now()),(2,1100,30,20,10,0,now());
insert into user_accounts values(7,1,true),(8,2,false),(9,null,true);
insert into matches values(1),(2),(3);
insert into rating_history values(1,1,1280,1300),(2,2,1120,1100);
insert into player_race_ratings values(1,1,'Terran',1050,2,now()),(2,1,'Protoss',900,5,now()),
    (3,1,'Zerg',1230,8,now()),(4,2,'Terran',1450,19,now());
`);
const sql = readFileSync(new URL('../Tools/add_player_rating_resets.sql', import.meta.url), 'utf8');
await db.exec(sql);
await db.exec(sql); // Migration is idempotent.
const rows = async q => (await db.query(q)).rows;
const beforeOther = await rows('select * from players where id=2');
const beforeOtherRace = await rows('select * from player_race_ratings where player_id=2');
const history = await rows('select * from rating_history order by id');
const request1 = '11111111-1111-4111-8111-111111111111';
const reset = async (account, request) => (await db.query('select reset_player_ratings($1,$2) as id', [account, request])).rows[0].id;
const firstId = await reset(7, request1);
assert.deepEqual(await rows('select current_elo,matches_count,wins,losses,draws,rating_reset_after_match_id from players where id=1'),
    [{current_elo:1000,matches_count:20,wins:15,losses:4,draws:1,rating_reset_after_match_id:3}]);
assert.deepEqual((await rows('select current_elo from player_race_ratings where player_id=1')).map(r=>r.current_elo), [1000,1000,1000]);
assert.deepEqual(await rows('select * from players where id=2'), beforeOther);
assert.deepEqual(await rows('select * from player_race_ratings where player_id=2'), beforeOtherRace);
assert.deepEqual(await rows('select * from rating_history order by id'), history);

// Retrying after a later game must not reset that game's gains.
await db.exec('insert into matches values(4); update players set current_elo=1016 where id=1');
assert.equal(await reset(7, request1), firstId);
assert.equal((await rows('select current_elo from players where id=1'))[0].current_elo,1016);
assert.equal((await rows('select count(*)::int as n from player_rating_resets'))[0].n,1);
await reset(7, '22222222-2222-4222-8222-222222222222');
await db.exec('delete from matches where id>=3');
await reset(7, '33333333-3333-4333-8333-333333333333');
assert.equal((await rows('select rating_reset_after_match_id from players where id=1'))[0].rating_reset_after_match_id,4);
await assert.rejects(reset(8, '44444444-4444-4444-8444-444444444444'), /active account/);
await assert.rejects(reset(9, '44444444-4444-4444-8444-444444444444'), /active account/);

// A mid-reset failure rolls back the event and every rating update together.
await db.exec(`update players set current_elo=1111 where id=1;
create function fail_race_update() returns trigger language plpgsql as $$begin raise exception 'test failure'; end$$;
create trigger fail_race before update on player_race_ratings for each row execute function fail_race_update();`);
await assert.rejects(reset(7, '55555555-5555-4555-8555-555555555555'), /test failure/);
assert.equal((await rows('select current_elo from players where id=1'))[0].current_elo,1111);
assert.equal((await rows('select count(*)::int as n from player_rating_resets'))[0].n,3);
for (const role of ['anon', 'authenticated']) {
    assert.equal((await rows(`select has_function_privilege('${role}','reset_player_ratings(bigint,uuid)','execute') as allowed`))[0].allowed,false);
    assert.equal((await rows(`select has_table_privilege('${role}','player_rating_resets','select') as allowed`))[0].allowed,false);
}
assert.equal((await rows("select has_function_privilege('service_role','reset_player_ratings(bigint,uuid)','execute') as allowed"))[0].allowed,true);
console.log('SQL OK: migration, atomic reset, every race, ownership, retries, deleted matches, rollback and privileges.');
await db.close();
