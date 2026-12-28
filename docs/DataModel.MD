# Data Model

Last updated: 2026-10-30 — replays come from the read-only share (D25).

## Storage
- SQLite: `data/database/echovr-stats.db` (SQLAlchemy 2.x, WAL mode, foreign keys ON)
- Original files: **not copied**; read in place from the share (`Settings.source_dir`, default `Z:\ECRanked\Replays`, D25). `data/uploads/` is unused.
- Derived files: `data/processed/<replay_id>/tracks.json` (positions, Phase 7)
- Exports: `data/exports/` (temporary)
- IDs are SQLite rowids: a reprocessed match may get the same `id` back.
- Times: `TEXT` ISO-8601 (match times to milliseconds). `discovered_at` / `processed_at` are UTC; `matches.started_at` is the recorder's naive local time (ReplayData Q6).

## Tables

### replays — one per `.echoreplay` file in the share
| Column | Type | Notes |
|---|---|---|
| id | INTEGER PK | |
| source_path | TEXT UNIQUE NOT NULL | path relative to the share root, `/` separators (e.g. `surge/[2026-10-24 21-31-00] 9EF3….echoreplay`) |
| size_bytes | INTEGER NOT NULL | change → re-queue |
| source_mtime | REAL NOT NULL | file modified time (epoch s); change → re-queue; newest processed first |
| discovered_at | TEXT NOT NULL | UTC |
| container | TEXT NULL | `zip` \| `plain`, set when parsed |
| status | TEXT NOT NULL | `queued` \| `processing` \| `done` \| `failed` |
| error_code | TEXT NULL | `unsupported` (not Combat) \| `corrupt` (bad zip/lines, too big) \| `incomplete` (< 2 frames) \| `unreadable` (I/O error) \| `crashed` (killed the worker twice) \| `internal` (bug; logged) |
| error_message | TEXT NULL | human-readable |
| warnings | TEXT NULL | JSON list (e.g. truncated last line) |
| parser_version | TEXT NULL | set when parsed |
| stats_version | TEXT NULL | set when stats computed |
| processed_at | TEXT NULL | UTC |

Index: `(status, source_mtime)` for newest-first claiming. Files removed from the share keep their rows and match (download → `file_missing`).

### matches — one per successfully parsed replay
| Column | Type | Notes |
|---|---|---|
| id | INTEGER PK | |
| replay_id | INTEGER UNIQUE FK → replays ON DELETE CASCADE | |
| session_id | TEXT NOT NULL | indexed, not unique (D13) |
| map_code | TEXT NOT NULL | e.g. `mpl_combat_gauss` |
| map | TEXT NOT NULL | `combustion` \| `dyson` \| `fission` \| `surge` \| `unknown` |
| mode | TEXT NOT NULL | `capture_point` \| `payload`, fixed per map (D26); unknown map → from fields present |
| private_match | INTEGER NOT NULL | bool |
| tournament_match | INTEGER NOT NULL | bool |
| recorded_by | TEXT NULL | `client_name` |
| started_at | TEXT NOT NULL | first frame timestamp |
| ended_at | TEXT NOT NULL | last frame timestamp |
| duration_s | REAL NOT NULL | |
| frame_count | INTEGER NOT NULL | |
| frame_rate_hz | REAL NOT NULL | frame_count / duration |
| blue_rounds | INTEGER NOT NULL | final `blue_round_score` |
| orange_rounds | INTEGER NOT NULL | final `orange_round_score` |
| final_blue_points | REAL NULL | capture-point only |
| final_orange_points | REAL NULL | capture-point only |
| final_payload_checkpoint | INTEGER NULL | payload only |
| final_payload_distance | REAL NULL | payload only |
| contested_s | REAL NOT NULL | time `contested` = true |
| has_tracks | INTEGER NOT NULL | bool; position tracks file saved (Import page counts these instead of checking files) |
| blue_capture_s / orange_capture_s | REAL NOT NULL | capture point: time that team's progress was rising (0 when not recorded) |
| counted_for_stats | INTEGER NULL | 1 = counts for averages, rates and win rates (`stats/quality.py`: 2+ minutes and 2+ players per team present for half the match), 0 = totals only. Set on save; NULL rows (older databases) are filled by one UPDATE at startup (`db._backfill_counted`). Off in tests (`Settings.counted_stats`) |
| winner | TEXT NULL | `blue` \| `orange` \| NULL. Capture point: more rounds. Payload: attacking team if final checkpoint = 3, defending team if timer = 0, else NULL |
| attacking_team | TEXT NULL | payload only (ReplayData Payload semantics) |
| final_game_timer | REAL NULL | payload only; seconds left |

### players — one per `userid`
| Column | Type | Notes |
|---|---|---|
| id | INTEGER PK | |
| user_id | TEXT UNIQUE NOT NULL | platform userid as string (D8) |
| name | TEXT NOT NULL | latest name seen |
| first_seen_at | TEXT NOT NULL | match started_at |
| last_seen_at | TEXT NOT NULL | match started_at |

### match_players — per player per match (stats, D10)
| Column | Type | Notes |
|---|---|---|
| match_id | INTEGER FK → matches ON DELETE CASCADE | PK part |
| player_id | INTEGER FK → players | PK part |
| team | TEXT NOT NULL | `blue` \| `orange` (team of most frames) |
| name | TEXT NOT NULL | name in this match |
| slot | INTEGER | `playerid` |
| number | INTEGER | |
| level | INTEGER | |
| first_frame | INTEGER NOT NULL | |
| last_frame | INTEGER NOT NULL | |
| frames_present | INTEGER NOT NULL | |
| play_time_s | REAL NOT NULL | |
| left_early | INTEGER NOT NULL | bool; last seen > 45 s before end (old "crashed") |
| ping_sum | REAL NOT NULL | sum of real readings (ping 999 excluded, D24) |
| ping_frames | INTEGER NOT NULL | frames with a real reading; avg ping = ping_sum ÷ ping_frames |
| ping_capped_sum | REAL NULL | the same readings capped at 400 ms (`stats/player.py: PING_CAP`): profile / leaderboard / trend averages use `COALESCE(ping_capped_sum, ping_sum)`; the match page shows the raw average. Added in place (D57), NULL until the replay is read again (stats v11, 2026-11-07) |
| frames_in_bounds | INTEGER NOT NULL | denominator for below |
| speed_sum | REAL NOT NULL | ÷ frames_in_bounds = avg speed; a player frozen (head at exactly the same spot) for 0.5 s or longer adds nothing (`stats/player.py: FROZEN_S`, stats v17) |
| top_speed | REAL NOT NULL | fastest average speed over 1 s (stats v18): the lower of the velocity readings' average and the distance travelled, in quarter-second steps along the way; in-bounds samples, window resets on leaving the play area and after a recording gap > 0.5 s; only counts when the player ended up where the velocity takes them (`stats/player.py: TOP_SPEED_MISMATCH`); no second holding a reading over 100 m/s (v19, `TOP_SPEED_IMPOSSIBLE`), nor an instant launch (under 10 m/s, then 20+ m/s more within 0.05 s) or the coast after it, unless another player moving at 5+ m/s is within 2.5 m (a regrab; v20, `LAUNCH_GAIN`); a step back in the recorder's clock starts a new window (v20). Before v18: highest speed held all through 1 s |
| frames_stopped | INTEGER NOT NULL | speed < 1 m/s |
| frames_upside_down | INTEGER NOT NULL | body.up.y < 0 |
| frames_near_mate | INTEGER NOT NULL | dist² < 7 |
| frames_lone_wolf_near | INTEGER | dist² < 100 (10 m; 3.5 m before stats version 22, those rows set to NULL); Lone Echo only. Added in place, NULL until the replay is read again (D57) |
| frames_near_enemy | INTEGER NOT NULL | dist² < 7 |
| frames_left_arm | INTEGER NOT NULL | |
| frames_right_arm | INTEGER NOT NULL | |
| deaths_est | INTEGER NOT NULL | out-of-bounds heuristic (estimated) |
| payload_push_s | REAL NOT NULL | estimated; within 3 m of payload while attackers counted, attacking team only |
| packet_loss_sum | REAL NOT NULL | ÷ frames_present = avg packet loss ratio |
| emote_count | INTEGER NOT NULL | emotes started (`is_emote_playing` false → true) |
| point_s | REAL NULL | capture point maps: the player's own time inside the point's zone while a round is played (`stats/map_objects.py: CAPTURE_ZONES`, stats version 24); NULL until the replay is read again (D57) |
| point_contested_s | REAL NULL | the part of `point_s` with both teams on the point (the game's `contested` flag); NULL until the replay is read again |
| payload_block_s | REAL NOT NULL | estimated; within 3 m while defenders counted, defending team only |

### match_player_loadouts — loadout usage
| Column | Type | Notes |
|---|---|---|
| match_id | INTEGER FK → matches ON DELETE CASCADE | PK part |
| player_id | INTEGER FK → players | PK part |
| weapon | TEXT NOT NULL | PK part; `""` = not named by the recording. Named afterwards where it can be (`gear_fill.py`): from the recorder's equipment messages (D75; the `loadout_change` event then has `weapon_from: "equipment"`), else from the player's kills where they agree (D74; `weapon_from: "kills"`) |
| tacmod | TEXT NOT NULL | PK part; `""` as for the weapon, named from the equipment messages only (`tacmod_from: "equipment"`) |
| ordnance | TEXT NOT NULL | PK part; as the tac mod (`ordnance_from: "equipment"`) |
| frames | INTEGER NOT NULL | in-bounds frames using this combo |

### events — timeline
| Column | Type | Notes |
|---|---|---|
| id | INTEGER PK | |
| match_id | INTEGER FK → matches ON DELETE CASCADE | |
| frame | INTEGER NOT NULL | |
| t_s | REAL NOT NULL | seconds since match start |
| type | TEXT NOT NULL | see below |
| player_id | INTEGER NULL FK → players | |
| team | TEXT NULL | |
| data | TEXT NULL | JSON |

Event types (v1): `player_join` / `player_leave` (only mid-match: not at frame 0 / not in last frame), `loadout_change` (also the first loadout; data: weapon, tacmod, ordnance), `respawn` (out → in bounds), `death_est`, `respawn`, `loadout_change`, `death_est` (data: x, z of last in-bounds head position), `round_won` (data: blue/orange rounds), `payload_checkpoint` (data: checkpoint, time_left_s before the +120 s bonus), `contest_start`, `contest_end`.

### duplicate_matches — copies of a match recorded twice (D13)
| Column | Type | Notes |
|---|---|---|
| match_id | INTEGER PK FK → matches ON DELETE CASCADE | this copy does not count towards stats |
| counted_match_id | INTEGER FK → matches ON DELETE CASCADE, index | the copy that counts (same session, overlapping time) |

Derived like the tables above: recomputed for a session whenever one of its matches is saved or deleted, and for
the whole archive at startup (`duplicates.refresh_all`, ~0.05 s). Stat queries leave these rows out with
`duplicates.counted(<match id column>)`.

### player_totals, gear_totals — sums per month (D71)
Not in `models.py`: made by `backend/totals.py` at startup, rebuilt from the tables above whenever the way they are added up
changes. `player_totals`: one row per player, month (`YYYY-MM` of `started_at`), map, mode and private / public, duplicates
left out; a column ending in `_c` adds up the counted games only (`counted_for_stats = 1`). `gear_totals`: seconds per month
and loadout. `totals_dirty`: the months in which a match was added, changed or removed (written by triggers `totals_*`),
until the worker has added them up again. `totals_made_by`: which code made the sums.

## Derived (computed in API, not stored)
| Stat | Formula |
|---|---|
| avg_ping | ping_sum / ping_frames |
| avg_speed | speed_sum / frames_in_bounds |
| pct_stopped / pct_upside_down / pct_near_mate / pct_near_enemy | frames_x / frames_in_bounds |
| dominant_arm | larger of frames_left_arm / frames_right_arm |
| Player aggregates | SUM of counts / SUM of denominators across match_players (filtered by map, date range) |

### Player profile set (old site parity)
| Stat | Formula |
|---|---|
| total_games; games per map; capture_point_games / payload_games | COUNT(match_players), grouped by `matches.map` / `matches.mode` |
| total_deaths_est; deaths_per_game_est | SUM(deaths_est); ÷ total_games |
| avg_speed; top_speed | SUM(speed_sum) / SUM(frames_in_bounds); MAX(top_speed) |
| avg_ping | SUM(ping_sum) / SUM(ping_frames) |
| pct_idle / pct_inverted / pct_near_mate / pct_near_enemy | SUM(frames_x) / SUM(frames_in_bounds) |
| pct_left_arm / pct_right_arm | SUM(frames_*_arm) / SUM(frames_in_bounds) |
| pct_left_early | SUM(left_early) / total_games (old "percent crash") |
| level | match_players.level from latest match |
| wins / losses | matches with `winner` = / ≠ the player's team; matches with unknown winner count for neither |
| hours_played | SUM(play_time_s) / 3600 |
| loadout usage; top loadout | SUM(frames) per combo from match_player_loadouts |

Every profile stat takes a period: day / week / month / all (calendar, recorder local time).

Counted games (user, 2026-11-07): `total_games`, `hours_played`, `emote_count`, push / block are over every match; every
average, percentage, deaths/game and the win rate are over matches with `counted_for_stats = 1` (SUM(CASE WHEN … ) in one
scan); `counted_games` and `decided_games` (wins + losses) are returned so the pages can say "N of M games". The leaderboard,
trends, compare and the site averages follow the same rule; achievements keep their own (4+ minutes, 3+ per team).

Profile also: avg_packet_loss = SUM(packet_loss_sum) / SUM(frames_present); emote_count = SUM(emote_count).

Leaderboard = the same aggregates grouped by player, ranked in Python by the chosen stat (lower-is-better: ping, deaths/game, idle), players with < `min_games` excluded; optional `private_match` filter (old app had none). Loadout stat = SUM(frames / matches.frame_rate_hz) / 3600 for matching weapon/ordnance/tacmod.

### Achievements (Phase 8, D17, D31, D52)
No table: computed from `match_players` + loadouts + `matches` on request (`backend/achievements.py`). 122 rules (ids 5-126). Almost all are medal ladders (D52): `levels` = targets for bronze, gold, platinum, crown (gold crown with a pink diamond = completed; silver dropped 2026-11-06, ranges kept); `count` is evaluated per period group (game / day / week / all time) and the best group counts; progress = 25 % per medal. Single-step rules (Pew Pew Proof, gear sets) keep white 25 / bronze 50 / silver 75 / gold 100 %. Overall = mean progress; Medal Collector (id 126) counts gold-or-better medals of the others. Leaderboard `stat=achievements` ranks overall % (all time).

## Kept across rebuilds (not derived from the share)
| Table | Columns | Purpose |
|---|---|---|
| app_settings | key PK, value, updated_at | Admin settings: `challenge_start`, `challenge_end` (D33). Also two notes of `gear_fill.py` (D75): `gear_fill_equipment_through` (highest match id whose equipment messages were looked at; later matches were looked at when saved) and `gear_fill_refills` (position files of stored matches that got names; the map heat counts again when it grows), and `gear_fill_kill_files` (1 once the matches 2026.12.27.1 named from kills in the database only are named in their position files too) |
| player_aliases | alias_user_id PK, main_user_id (index), created_at | Player merges, applied in `save_match` (D34) |
| discord_link_blocks | user_id + discord_id PK, created_at | Discord accounts an admin took off a player: never linked again automatically (`discord_links.py`) |
| league_members | discord_id PK, joined_at, team_at, played_at, won_at, sub_at, roster_at, sub_role_at, last_seen_at, archive_checked, varsity_checked | Echo Combat George League, Rookie and Varsity League, read from ecgleague.com every hour (`league.py`, header `X-ECGL-League: rookie` / `main`): when each Discord account was first seen on a team roster (`roster_at`), with the League Sub role (`sub_role_at`), and with a match played / won (any season, either league). The cards for the five George League Specials come from those (`league.settle`): Join and Team = roster and a match played, Sub = role and a match played. `archive_checked` / `varsity_checked`: earlier Rookie / Varsity seasons read. Kept across rebuilds; no names stored |
| repair_requests | source_path PK, requested_at | Replays processed in repair mode (D36) |
| aggressive_repairs | source_path PK, requested_at | Replays processed in aggressive repair mode (D36b) |

## Tracks file (Phase 7, D11, D30)
`data/processed/<replay_id>/tracks.bin` = zlib( uint32 header length | header JSON | arrays ), little-endian.
- Header: `{version: 1, hz: 2, samples, weapons: [codes], players: [user_id…], series: {blue_points?, orange_points?, payload_distance?: [value|null per sample]}}`.
- Per player, in header order: `x` int16[samples], `z` int16[samples] (decimetres), `weapon` uint8 (index into `weapons`, 255 = none), `team` uint8 (0 absent, 1 blue, 2 orange); version 2 adds `tacmod`, `ordnance` uint8 (indexes into `tacmods` / `ordnances`). Version-1 files read with no tac mod / ordnance. Version 3 (2026-11-10) adds `flags` uint8 per sample: bit 0 = upside down (body up pointing down); older files have none (not known).
- First frame of each 0.5 s slot; written by the worker while processing; ≈ 9–26 KB per match (≈ 0.6 GB for the archive). Overwritten on reprocess; rebuildable.

## 3D tracks file (3D playback, docs/WebReplayer-Review.MD Phase 2)
`data/processed/<replay_id>/tracks3d.bin` = zlib( uint32 header length | header JSON | arrays ), little-endian (`app/backend/tracks3d.py`).
- Header: `{version: 2, hz: 5, samples, players: [user_id…], payload?: [[x, y, z] metres | null per sample]}`.
- Per player, in header order: `x`, `y`, `z` int16[samples] (head position, decimetres), `yaw` uint8 (256 steps, 0 = facing +z, 64 = +x), `pitch` int8 (degrees, + = up), `team` uint8 (0 absent, 1 blue, 2 orange); version 2 adds hands `lx, ly, lz, rx, ry, rz` int8[samples] (relative to the head, 2 cm steps, ±2.54 m clamped); version 3 adds `roll` uint8[samples] (256 steps, the head's turn around its facing direction: 0 = upright, 128 = upside down; from `head.up`). Files of an older version are rebuilt on first view (`backfill_tracks3d.bat --upgrade` does the whole archive).
- First frame of each 0.2 s slot; load-in spot samples absent. Written by the worker with `tracks.bin` for every replay it processes; for matches processed earlier (or in an older format) built on first view (`tracks3d.build`, ~1 s per 10-minute match). ≈ 140–210 KB per 10-minute match. Overwritten on reprocess; rebuildable.

## Heights file (3D player heatmaps, 2026-11-10)
`data/processed/<replay_id>/heights.bin` = zlib( uint32 header length | header JSON | arrays ), little-endian (`app/backend/heatmaps3d.py`).
- Header: `{version: 1, samples, source: [mtime_ns, size of tracks3d.bin], players: [user_id…]}`.
- Per player, in header order: int16[samples] = the head height (decimetres) at every 2 Hz sample of `tracks.bin` (the nearest 5 Hz sample of `tracks3d.bin`). Players without a 3D track are left out.
- Why: a 3D heatmap over a player's 2,000 matches needs only this, and unpacking 2,000 `tracks3d.bin` files for it took 18 s on the live server. A few KB per match.
- Written by the worker right after the two track files; for older matches on the first 3D heatmap that needs them, or all at once with `backfill_tracks3d.bat --heights`. Built again when `tracks3d.bin` has another time or size, or `tracks.bin` another number of samples. Safe to delete.

## Heatmap cache (D18)
In memory (`functools.lru_cache`, 64 entries) keyed by player, map, mode, period, last N and a data stamp (done count + latest `processed_at`), so any import change recomputes. Not persisted; cold requests read the player's tracks files (≈ 1–3 s for 200 matches).

### Player heatmaps (2026-11-10)
Cached more tightly than other answers (`cache.py`, `api/players.py`), because they are the costliest (seconds; 18 s for a 2,000-match history on the live server):
- **Own stamp** (`heatmap_stamp`): the player's ids and the number, newest id and last re-read of the player's matches on that map in that period. A heatmap is only worked out again when that player has a new, re-read or removed match, not when anybody's replay comes in. (A 3D heatmap that leaves matches out for lack of 3D tracks is looked at again once a day.) `HEATMAP_STAMP` in `api/players.py`: raise it when a heatmap is worked out differently; `TACMOD_NAMES_STAMP`: when a tac mod is renamed (only the heatmaps by tac mod and by loadout are built again).
- **No day in the key** for the period "all time".
- **On disk too**: `data/cache/answers/<hash>.bin` = uint32 header length | header JSON `{stamp, etag, name, built}` | the gzipped answer. Read back after a restart; over `ECHOVR_ANSWER_CACHE_MB` (1024; 4096 in the NAS YAML) the files not used for the longest are removed, and any not used for 60 days. Safe to delete.
- **Written ahead** (`heights_warm.py`): while no replay is being processed, the two long heatmaps (all time, all matches, by team: flat and 3D) of the 100 most active players on every map they played go to disk only; a request finds them there.

## Indexes
- replays.sha256 UNIQUE; replays.status
- matches.session_id; matches.started_at; matches.map; matches(private_match, started_at)
- players.user_id UNIQUE; players.name
- match_players(player_id); match_players(player_id, match_id): covering for per-player counts without duplicates (D13);
  match_players.top_speed (home "top 5 fastest players", D50)
- match_player_loadouts(weapon, ordnance, tacmod, match_id, frames): covering, home "most popular gear" (D50)
- events(match_id, t_s)

## Reprocessing
- The database is a cache of the share (D25): no migrations. On startup, a column mismatch in a derived table (matches, match_players, loadouts, events) drops those tables and clears `stats_version` (matches rebuilt); a mismatch in `replays`/`players` drops every table (the scanner re-imports all files, ≈ 3 h) — a last-resort fallback only: future changes to those tables come with a migration (D27).
- Reprocess (API, file change or version change): deletes the match row (cascades) and re-runs the pipeline from the original. `players` rows are kept.

## Retention
- Originals live only in the share and are never modified, moved or deleted by the app (D25).
- No delete in the app. Deleting the database file rebuilds everything from the share.
