// Isolated PostgreSQL/WASM integration test. No connection to Supabase.
// npm install --prefix .season-test --ignore-scripts @electric-sql/pglite@0.5.8
// node tests/season_sql.mjs
import { PGlite } from '../.season-test/node_modules/@electric-sql/pglite/dist/index.js';
import { readFileSync } from 'node:fs';
import assert from 'node:assert/strict';

const db = new PGlite();
await db.exec(`
create role anon; create role authenticated;
create table players (id bigint primary key, name text, priority_race text, current_elo integer);
create table leagues (id bigint generated always as identity primary key, name text not null,
    slug text unique, starts_at date not null, ends_at date);
create table matches (id bigint generated always as identity primary key, player1_id bigint references players,
    player2_id bigint references players, winner_player_id bigint references players,
    played_at timestamp, result_type text, is_ranked boolean, league_id bigint references leagues);
create table player_league_badges (id bigint generated always as identity primary key,
    player_id bigint references players, league_id bigint references leagues, badge_code text,
    awarded_at timestamp default now(), awarded_match_id bigint references matches);
create table system_settings (setting_key text unique not null, setting_value text not null, updated_at timestamp default now());
insert into leagues(name,slug,starts_at) values ('Season 0 Beta','season-1','2026-03-27');
insert into system_settings values ('current_league_id','1',now()), ('current_league','1',now());
insert into players values (1,'Alpha','Терран',1100), (2,'Beta','Зерг',1000), (3,'Gamma','Протосс',1200), (4,'Delta','Терран',1000);
insert into matches(player1_id,player2_id,winner_player_id,played_at,result_type,is_ranked,league_id)
values (1,2,1,'2026-04-01','win',true,1), (1,2,1,'2026-04-02','win',true,1),
       (1,2,null,'2026-04-03','draw',true,1), (1,2,2,'2026-04-04','win',true,1),
       (1,3,1,'2026-04-05','win',true,1), (3,4,3,'2026-04-06','win',true,1);
insert into player_league_badges(player_id,league_id,badge_code) values (1,1,'contender_terran');
`);
const sql = readFileSync(new URL('../Tools/season_0_to_1.sql', import.meta.url), 'utf8');
await db.exec(sql);
const rows = async q => (await db.query(q)).rows;
const awards = await rows('select player_id,badge_code,awarded_at from player_league_badges order by player_id');
assert.deepEqual(awards.map(x=>x.badge_code), ['champion_terran','champion_zerg','champion_protoss']);
assert.equal((await rows("select setting_value from system_settings where setting_key='current_league_id'"))[0].setting_value, 'offseason');
const standings = await rows('select player_id,points from tmg_season_standings(1) order by player_id');
assert.deepEqual(standings.map(x=>[x.player_id,x.points]), [[1,4],[2,2],[3,-1],[4,0]]);
// Repeat closing: no new awards, no re-dating.
await db.exec(sql);
assert.deepEqual(await rows('select player_id,badge_code,awarded_at from player_league_badges order by player_id'), awards);
await db.exec(`insert into matches(player1_id,player2_id,winner_player_id,played_at,result_type,is_ranked,league_id)
values(1,2,1,now(),'win',true,1)`);
assert.equal((await rows('select league_id from matches order by id desc limit 1'))[0].league_id, null);
assert.equal((await rows('select start_season_1() as result'))[0].result, 'Season 1 started');
assert.equal((await rows('select start_season_1() as result'))[0].result, 'Season 1 is already active');
// Even rerunning the closing script after launch must leave Season 1 active.
await db.exec(sql);
assert.equal((await rows("select setting_value from system_settings where setting_key='current_league_id'"))[0].setting_value,'2');
await db.exec(`insert into matches(player1_id,player2_id,winner_player_id,played_at,result_type,is_ranked,league_id)
values(1,2,1,now(),'win',true,1)`);
assert.equal((await rows('select league_id from matches order by id desc limit 1'))[0].league_id,2);
await db.exec('update matches set league_id=1 where id=1');
assert.equal((await rows('select league_id from matches where id=1'))[0].league_id,1);
assert.deepEqual(await rows('select player_id,badge_code,awarded_at from player_league_badges order by player_id'),awards);
// Public roles cannot start a season.
assert.equal((await rows("select has_function_privilege('anon','start_season_1()','execute') as allowed"))[0].allowed,false);
console.log('SQL integration OK: scoring, awards, off-season, stale cache, one-command start, retries and privileges.');
await db.close();
