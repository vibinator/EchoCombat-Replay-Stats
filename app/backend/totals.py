"""Sums per player and month, kept ready in the database (docs/Decisions.MD D71), so the leaderboard and the home page add up
tens of thousands of rows instead of every player of every match.

- `player_totals`: one row per player, month, map, mode and private / public. `gear_totals`: one per month and gear set.
- Triggers on the match tables note every month in which anything changed (`totals_dirty`), in the same transaction as the
  change, whoever makes it: a saved or deleted replay, a duplicate, a merge of two ids, a correction at startup.
- Readers (player_rows, gear_rows) take the stored sums of the months without a note and count the others, and months that
  are only partly in the period asked for, from the matches themselves. One statement, so it sees one state of the database:
  an answer is never behind, it is only slower while months wait for their sums.
- refresh() works the noted months out again. Only the replay worker calls it (worker.py); readers never write.

The tables are not models (models.py): a table there that differs from the code makes db.py read every replay again. These are
dropped and filled again from the matches when SIGNATURE changes, i.e. whenever anything below is changed."""

import hashlib
import logging
import threading
from collections.abc import Callable
from datetime import date, timedelta

from sqlalchemy import Engine, Integer, String, column, text
from sqlalchemy.orm import Session, sessionmaker

log = logging.getLogger(__name__)

_METRES = "mp.speed_sum / nullif(m.frame_rate_hz, 0)"  # speed summed per frame / frames per second
_WON = "CASE WHEN m.winner = mp.team THEN 1 ELSE 0 END"
_LOST = "CASE WHEN m.winner IS NOT NULL AND m.winner != mp.team THEN 1 ELSE 0 END"


def _counted(expr: str) -> str:
    """Only matches that count for averages (stats/quality.py only_counted)."""
    return f"CASE WHEN m.counted_for_stats = 1 THEN {expr} ELSE 0 END"


# column -> what is added up for one player in one match (mp: match_players, m: matches). `_c`: counted matches only
SUMS = {
    "games": "1",
    "play_time": "mp.play_time_s",
    "deaths": "mp.deaths_est",
    "push": "mp.payload_push_s",
    "block": "mp.payload_block_s",
    "emotes": "mp.emote_count",
    "distance": _METRES,
    "present": "mp.frames_present",
    "upside": "mp.frames_upside_down",
    "left_arm": "mp.frames_left_arm",
    "right_arm": "mp.frames_right_arm",
    "left_early": "CASE WHEN mp.left_early THEN 1 ELSE 0 END",
    "games_c": _counted("1"),
    "wins_c": _counted(_WON),
    "losses_c": _counted(_LOST),
    "deaths_c": _counted("mp.deaths_est"),
    "speed_sum_c": _counted("mp.speed_sum"),
    "in_bounds_c": _counted("mp.frames_in_bounds"),
    "ping_sum_c": _counted("coalesce(mp.ping_capped_sum, mp.ping_sum)"),  # spikes capped once the replay was read again (DATA-5)
    "ping_frames_c": _counted("mp.ping_frames"),
    "stopped_c": _counted("mp.frames_stopped"),
    "upside_c": _counted("mp.frames_upside_down"),
    "mate_c": _counted("mp.frames_near_mate"),
    "enemy_c": _counted("mp.frames_near_enemy"),
    "push_c": _counted("mp.payload_push_s"),
    "block_c": _counted("mp.payload_block_s"),
    "emotes_c": _counted("mp.emote_count"),
    "distance_c": _counted(_METRES),
    "left_early_c": _counted("CASE WHEN mp.left_early THEN 1 ELSE 0 END"),
    "loss_c": _counted("mp.packet_loss_sum"),
    "present_c": _counted("mp.frames_present"),
}
TOP_SPEED = "CASE WHEN m.counted_for_stats = 1 THEN mp.top_speed ELSE NULL END"  # top_speed_c: the highest, not a sum
KEYS = ("player_id", "map", "mode", "private_match")
GEAR_KEYS = ("weapon", "ordnance", "tacmod")
GEAR_SECONDS = "l.frames / m.frame_rate_hz"
NOT_A_COPY = "m.id NOT IN (SELECT match_id FROM duplicate_matches)"  # duplicates.counted

TABLES = {
    "totals_dirty": "CREATE TABLE totals_dirty (month TEXT PRIMARY KEY) WITHOUT ROWID",
    "player_totals": "CREATE TABLE player_totals (player_id INTEGER NOT NULL, month TEXT NOT NULL, map TEXT NOT NULL, mode TEXT NOT NULL, "
    "private_match INTEGER NOT NULL, " + ", ".join(f"{name} NUMERIC" for name in SUMS) + ", top_speed_c REAL, "
    "PRIMARY KEY (player_id, month, map, mode, private_match)) WITHOUT ROWID",
    "gear_totals": "CREATE TABLE gear_totals (month TEXT NOT NULL, weapon TEXT NOT NULL, ordnance TEXT NOT NULL, tacmod TEXT NOT NULL, "
    "seconds REAL, PRIMARY KEY (month, weapon, ordnance, tacmod)) WITHOUT ROWID",
}


def _triggers() -> dict[str, str]:
    """name -> statement. A match notes its own month; a row of a match notes the month of that match (a match deleted with
    its rows has noted it already)."""
    out = {}
    for table in ("matches", "match_players", "match_player_loadouts", "duplicate_matches"):
        for event, rows in (("INSERT", ("NEW",)), ("UPDATE", ("OLD", "NEW")), ("DELETE", ("OLD",))):
            noted = " ".join(
                "INSERT OR IGNORE INTO totals_dirty " + (f"VALUES (substr({row}.started_at, 1, 7));" if table == "matches" else
                                                         f"SELECT substr(started_at, 1, 7) FROM matches WHERE id = {row}.match_id;")
                for row in rows)
            name = f"totals_{table}_{event.lower()}"
            out[name] = f"CREATE TRIGGER {name} AFTER {event} ON {table} BEGIN {noted} END"
    return out


TRIGGERS = _triggers()
MANY_WAITING = 4  # months to be added up again: this month at most, more only just after an update or a merge of two regulars
SIGNATURE = hashlib.sha256("\n".join((*SUMS.values(), TOP_SPEED, GEAR_SECONDS, NOT_A_COPY)).encode()).hexdigest()[:16]


def setup(engine: Engine) -> None:
    """At startup, when the match tables are there: make what is missing. Everything is as it should be when the sums were
    made by this code and every table and trigger is in place (dropping a match table, as db.py does for a rebuild, takes its triggers
    along): then nothing was missed. Otherwise the sums start again from nothing, with every month noted as changed."""
    with engine.begin() as conn:
        have = dict(conn.execute(text("SELECT name, sql FROM sqlite_master WHERE name LIKE 'totals\\_%' ESCAPE '\\' "
                                      "OR name IN ('player_totals', 'gear_totals')")).all())
        signed = have.get("totals_made_by") and conn.scalar(text("SELECT signature FROM totals_made_by"))
        if signed == SIGNATURE and all(have.get(name) == sql for name, sql in (TABLES | TRIGGERS).items()):
            return
        for name in have:
            kind = "TRIGGER" if have[name].startswith("CREATE TRIGGER") else "TABLE"
            conn.execute(text(f"DROP {kind} IF EXISTS {name}"))
        for sql in (*TABLES.values(), *TRIGGERS.values(), "CREATE TABLE totals_made_by (signature TEXT)"):
            conn.exec_driver_sql(sql)
        conn.execute(text("INSERT INTO totals_dirty SELECT DISTINCT substr(started_at, 1, 7) FROM matches"))
        conn.execute(text("INSERT INTO totals_made_by VALUES (:s)"), {"s": SIGNATURE})


def refresh(sessions: sessionmaker, stop: Callable[[], bool] = lambda: False) -> int:
    """Work out the sums of every changed month again, one short transaction per month (the busiest has 1,500 matches:
    ~60 ms on the dev PC), newest first. Returns how many months were done."""
    with sessions() as db:
        months = db.scalars(text("SELECT month FROM totals_dirty ORDER BY month DESC")).all()
    done = 0
    for month in months:
        if stop():
            break
        with sessions() as db:
            month_of = {"month": month}
            # the first statement writes, so no match can change between here and the commit
            db.execute(text("DELETE FROM totals_dirty WHERE month = :month"), month_of)
            db.execute(text("DELETE FROM player_totals WHERE month = :month"), month_of)
            db.execute(text("DELETE FROM gear_totals WHERE month = :month"), month_of)
            db.execute(text(
                f"INSERT INTO player_totals (player_id, month, map, mode, private_match, {', '.join(SUMS)}, top_speed_c) "
                f"SELECT mp.player_id, :month, m.map, m.mode, m.private_match, {', '.join(f'sum({x})' for x in SUMS.values())}, "
                f"max({TOP_SPEED}) FROM matches m CROSS JOIN match_players mp ON mp.match_id = m.id "
                f"WHERE m.started_at >= :month AND m.started_at < :month || '~' AND {NOT_A_COPY} "
                "GROUP BY mp.player_id, m.map, m.mode, m.private_match"), month_of)
            db.execute(text(
                f"INSERT INTO gear_totals (month, weapon, ordnance, tacmod, seconds) "
                f"SELECT :month, l.weapon, l.ordnance, l.tacmod, sum({GEAR_SECONDS}) "
                f"FROM matches m CROSS JOIN match_player_loadouts l ON l.match_id = m.id "
                f"WHERE m.started_at >= :month AND m.started_at < :month || '~' AND {NOT_A_COPY} "
                "GROUP BY l.weapon, l.ordnance, l.tacmod"), month_of)
            db.commit()
        done += 1
    return done


def _next_month(month: str) -> str:
    return (date.fromisoformat(month + "-01") + timedelta(days=32)).isoformat()[:7]


def split(since: str | None, until: str | None) -> tuple[str, str, list[tuple[str, str]]]:
    """A period [since, until) of started_at -> (first whole month, the month after the last whole one, the rest as
    [from, to) pieces). None: no limit on that side."""
    first, last, pieces = "0", "~", []
    if since is not None:
        first = since[:7]
        if since[7:] not in ("", "-01"):
            first = _next_month(first)
            pieces.append((since, first))
    if until is not None:
        last = until[:7]
        if until[7:] not in ("", "-01"):
            pieces.append((last, until))
    if since is not None and until is not None and first >= last:
        return "~", "0", [(since, until)]  # no whole month in it
    return first, last, pieces


def _union(stored: str, live: str, since: str | None, until: str | None) -> tuple[str, dict]:
    first, last, pieces = split(since, until)
    values = {"first_month": first, "end_month": last}
    parts = [
        f"{stored} WHERE t.month >= :first_month AND t.month < :end_month AND t.month NOT IN (SELECT month FROM totals_dirty)",
        # CROSS JOIN: SQLite keeps this order (the few changed months first, then their matches through the started_at index)
        live.format(matches="totals_dirty d CROSS JOIN matches m ON m.started_at >= d.month AND m.started_at < d.month || '~'")
        + " AND d.month >= :first_month AND d.month < :end_month",
    ]
    for i, (low, high) in enumerate(pieces):
        values |= {f"from{i}": low, f"to{i}": high}
        parts.append(live.format(matches="matches m") + f" AND m.started_at >= :from{i} AND m.started_at < :to{i}")
    return " UNION ALL ".join(parts), values


def player_rows(since: str | None = None, until: str | None = None, name: str = "totals"):
    """The rows to add up per player (a subquery with the columns KEYS, SUMS and top_speed_c): the stored sums of the period's
    unchanged whole months and one row per player and match for the rest of it. Duplicate recordings are left out (D13)."""
    columns = [*KEYS, *SUMS, "top_speed_c"]
    stored = f"SELECT {', '.join('t.' + c for c in columns)} FROM player_totals t"
    live = (f"SELECT mp.player_id, m.map, m.mode, m.private_match, {', '.join(f'{x} AS {c}' for c, x in SUMS.items())}, "
            f"{TOP_SPEED} AS top_speed_c FROM {{matches}} CROSS JOIN match_players mp ON mp.match_id = m.id WHERE {NOT_A_COPY}")
    sql, values = _union(stored, live, since, until)
    kinds = {"map": String, "mode": String}
    return text(sql).bindparams(**values).columns(*(column(c, kinds.get(c, Integer) if c in KEYS else None) for c in columns)).subquery(name)


def gear_rows(db: Session, name: str = "gear"):
    """(weapon, ordnance, tacmod, seconds) to add up, over all time."""
    stored = "SELECT t.weapon, t.ordnance, t.tacmod, t.seconds FROM gear_totals t"
    live = (f"SELECT l.weapon, l.ordnance, l.tacmod, {GEAR_SECONDS} AS seconds "
            f"FROM {{matches}} CROSS JOIN match_player_loadouts l ON l.match_id = m.id WHERE {NOT_A_COPY}")
    if db.scalar(text("SELECT count(*) FROM totals_dirty")) > MANY_WAITING:
        # the whole table in the order of ix_loadouts_gear: ~210 ms on the dev PC, match by match it is ~700
        sql, values = (f"SELECT l.weapon, l.ordnance, l.tacmod, {GEAR_SECONDS} AS seconds "
                       f"FROM match_player_loadouts l CROSS JOIN matches m ON m.id = l.match_id WHERE {NOT_A_COPY}"), {}
    else:
        sql, values = _union(stored, live, None, None)
    return text(sql).bindparams(**values).columns(*(column(c, String) for c in GEAR_KEYS), column("seconds")).subquery(name)
