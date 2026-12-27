"""Gear the recording left empty, filled in from the recorder's equipment messages (user, 2026-12-27).

Since 2026-11-29 the recorder keeps the game's equipment messages: `events/<session id>.json`, list `loadouts`, one entry
each time a player picks a weapon, tac mod or ordnance (`time`, `userid`, `weapon`, `tacmod`, `ordnance`). The file is on
the share 0.1 to 21 s after the replay (300 matches), the site reads a replay 2 minutes after it at the earliest, so it is
there when the match is saved. An exception to D55 (the recorder's data apart from the replay data), by the user's choice.

The rule (D75): what a player holds from one respawn to the next is what they had picked last before that respawn (a pick
changes nothing until then; 0.4 s between two picks is usual, they flick through the list). A message sent up to LATE_S
after the respawn still counts. It is used only for a time in which the recording names at least one of the three, and
only when it agrees with every name the recording does give and names experimental gear for the rest (only that is ever
left empty). Measured on the 769 matches with messages to 2026-12-27, on slots the recording does name, as if it had not:
right for 99.90 % of the time (weapon), 99.99 % (tac mod), 99.99 % (ordnance); and 98.9 %, 97.4 % and 99.4 % of the empty
time in play gets a name. The kill record (gear_from_kills.py) names weapons only, 97.8 % right: it comes second, for what
is still empty (matches before 2026-11-29, or without an events file).

Not recovered: a life in which all three are experimental. The recording names nothing there, the stats count no gear time
for it and write no gear change, so there is nothing stored to put a name on; that needs the replay read again with the
messages at hand.

What is stored for a match changes in three places, the same for a match being saved (fill) and one saved before
(fill_stored): the gear-change events (a filled name keeps `<slot>_from: "equipment"`; where the pick differs from one life
to the next inside one recorded loadout, a change is added at the respawn), the gear time (a loadout's frames go to what
was held; shared out by the time in play when that differs between lives) and, by the caller, the position file."""

import json
import math
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from sqlalchemy import Connection, text

from .gear import ORDNANCES, TACMODS, WEAPONS
from .stats.results import EventRecord

Loadout = tuple[str, str, str]
Messages = dict[str, list[tuple[float, Loadout]]]  # user id -> (seconds since the match started, loadout picked)
Span = tuple[float, float, Loadout]  # from, to (seconds since the match started), loadout held: for the position file

SLOTS = ("weapon", "tacmod", "ordnance")
EXPERIMENTAL = tuple(frozenset(code for code, g in table.items() if g.cut) for table in (WEAPONS, TACMODS, ORDNANCES))
FOLDER = "events"
MAX_BYTES = 64 * 1024**2  # the largest of 1,853 files is 19 MB
LATE_S = 1.0
EARLY_S = 120.0  # a pick made before the match (the lobby) is at most this long before its start
SOURCE = "equipment"


def read_messages(path: Path, started_at: datetime, duration_s: float) -> Messages:
    """The picks of one events file, per player in time order. {} when the file is not there, is not an events file, its
    clock is not the recording's (`clock_quality`: all 747 files with messages say "exact") or no pick falls in the match
    (the clocks disagree after all: nothing is used)."""
    try:
        if path.stat().st_size > MAX_BYTES:
            return {}
        data = json.loads(path.read_bytes().decode("utf-8-sig"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or data.get("format") != "ecranked.events" or data.get("clock_quality") != "exact":
        return {}
    start = started_at.replace(tzinfo=None)
    found: Messages = defaultdict(list)
    for message in data["loadouts"] if isinstance(data.get("loadouts"), list) else ():
        try:
            at = (datetime.fromisoformat(str(message["time"])).replace(tzinfo=None) - start).total_seconds()
            user_id = str(message["userid"])
            picked = tuple(str(message.get(slot) or "") for slot in SLOTS)
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        found[user_id].append((at, picked))
    if not any(-EARLY_S <= at <= duration_s for picks in found.values() for at, _ in picks):
        return {}
    for picks in found.values():
        picks.sort()
    return dict(found)


@dataclass
class Plan:
    """What the messages change for one player in one match."""

    updates: dict[int, dict] = field(default_factory=dict)  # index of a recorded change -> its data with the names
    inserts: list[tuple[float, dict]] = field(default_factory=list)  # (time of a respawn, data): a change to add there
    rows: dict[Loadout, dict[Loadout, float]] = field(default_factory=dict)  # recorded loadout -> {held: seconds in play}
    spans: list[Span] = field(default_factory=list)


def _data(recorded: dict, seen: Loadout, held: Loadout) -> dict:
    data = {k: v for k, v in recorded.items() if not (k.endswith("_from") and v == SOURCE)} | dict(zip(SLOTS, held))
    return data | {f"{slot}_from": SOURCE for slot, was, now in zip(SLOTS, seen, held) if now and not was}


def plan(changes: list[tuple[float, dict]], respawns: list[float], outs: list[float], picks: list[tuple[float, Loadout]],
         duration_s: float) -> Plan | None:
    """`changes`: (time, data) of the player's recorded gear changes in time order; `respawns`, `outs`: when they came
    into play and when they left it (died, left the match). None when nothing gets a name."""
    if not changes or not picks:
        return None
    times = [t for t, _ in changes]
    recorded = [tuple(data.get(slot) or "" for slot in SLOTS) for _, data in changes]
    if all(all(seen) for seen in recorded):
        return None
    sent = [t for t, _ in picks]
    lives = sorted({times[0], *respawns})
    outs = sorted(outs)
    result = Plan()
    before: Loadout | None = None  # held in the piece before
    for n, born in enumerate(lives):
        end = lives[n + 1] if n + 1 < len(lives) else max(duration_s, born)
        out = bisect_right(outs, born)
        if out < len(outs):
            end = min(end, outs[out])
        # in the position file the names stay until the next respawn: the player waits for it with the same gear picked,
        # as the recording shows for gear it does name (the viewer's list would lose the name at every death)
        until = lives[n + 1] if n + 1 < len(lives) else math.inf
        last = bisect_right(sent, born + LATE_S) - 1
        picked = picks[last][1] if last >= 0 else None
        cuts = [born, *(t for t in times if born < t < end), end]
        for a, b in zip(cuts, cuts[1:]):
            c = bisect_right(times, a) - 1
            if c < 0 or b <= a:
                continue
            seen = held = recorded[c]
            seconds = b - a
            if "" in seen and picked:
                if all(picked[k] == seen[k] if seen[k] else picked[k] in EXPERIMENTAL[k] for k in range(3)):
                    held = picked
                elif all(picked[k] in EXPERIMENTAL[k] for k in range(3)):
                    seconds = 0.0  # the recording named nothing in this life: none of its time is in this loadout's
            if "" in seen:
                result.rows.setdefault(seen, {})
                result.rows[seen][held] = result.rows[seen].get(held, 0.0) + seconds
            if held != seen:
                result.spans.append((a, until if b == end else b, held))
            if times[c] == a:  # a recorded change starts here
                if held != seen:
                    result.updates[c] = _data(changes[c][1], seen, held)
            elif before is not None and held != before:  # a respawn inside one recorded loadout, with another pick
                result.inserts.append((a, _data(changes[c][1], seen, held)))
            before = held
    return result if result.spans else None


def shares(frames: int, seconds: dict[Loadout, float]) -> dict[Loadout, int]:
    """`frames` shared out by the seconds, to whole frames that add up to it again. {} when there is no time at all."""
    total = sum(seconds.values())
    if total <= 0:
        return {}
    exact = {k: frames * s / total for k, s in seconds.items()}
    whole = {k: int(x) for k, x in exact.items()}
    for k in sorted(exact, key=lambda k: exact[k] - whole[k], reverse=True)[: frames - sum(whole.values())]:
        whole[k] += 1
    return {k: n for k, n in whole.items() if n}


def fill(stats, messages: Messages) -> dict[str, list[Span]]:
    """A match about to be saved (MatchStats). Returns what to name in its position file: user id -> spans."""
    changes, respawns, outs = defaultdict(list), defaultdict(list), defaultdict(list)
    for e in stats.events:
        if e.user_id in messages:
            if e.type == "loadout_change" and e.data:
                changes[e.user_id].append(e)
            elif e.type == "respawn":
                respawns[e.user_id].append(e)
            elif e.type in ("death_est", "player_leave"):
                outs[e.user_id].append(e.t_s)
    spans: dict[str, list[Span]] = {}
    added = []
    players = {p.user_id: p for p in stats.players}
    for user_id, own in changes.items():
        found = plan([(e.t_s, e.data) for e in own], [e.t_s for e in respawns[user_id]], outs[user_id], messages[user_id],
                     stats.duration_s)
        if found is None:
            continue
        spans[user_id] = found.spans
        for index, data in found.updates.items():
            own[index].data = data
        at = {e.t_s: e for e in respawns[user_id]}
        for t_s, data in found.inserts:
            added.append(EventRecord(at[t_s].frame, t_s, "loadout_change", user_id, at[t_s].team, data))
        if (player := players.get(user_id)) is not None:
            for seen, seconds in found.rows.items():
                if seen in player.loadouts and (parts := shares(player.loadouts[seen], seconds)):
                    del player.loadouts[seen]
                    for held, frames in parts.items():
                        player.loadouts[held] = player.loadouts.get(held, 0) + frames
    if added:
        stats.events.extend(added)
        stats.events.sort(key=lambda e: e.frame)  # stable: a change added at a respawn comes after it
    return spans


ROW = "match_id = :m AND player_id = :p AND weapon = :w AND tacmod = :t AND ordnance = :o"


def fill_stored(conn: Connection, match_id: int, messages: Messages) -> dict[str, list[Span]]:
    """The same for a match saved before, from its stored events. The caller's transaction; the totals note the months of
    the changed gear time by trigger. Returns the spans per user id as the position file has them (a merged player's rows
    are the main player's, their positions the account's that played)."""
    duration_s = conn.execute(text("SELECT duration_s FROM matches WHERE id = :m"), {"m": match_id}).scalar()
    if duration_s is None:
        return {}
    in_match = {user_id: player_id for player_id, user_id in conn.execute(text(
        "SELECT p.id, p.user_id FROM match_players mp JOIN players p ON p.id = mp.player_id WHERE mp.match_id = :m"), {"m": match_id})}
    mains = dict(conn.execute(text("SELECT alias_user_id, main_user_id FROM player_aliases")).all()) if set(messages) - set(in_match) else {}
    users = defaultdict(list)  # player row -> the ids its messages come under
    for user_id in messages:
        row = in_match.get(user_id) or in_match.get(mains.get(user_id))
        if row is not None:
            users[row].append(user_id)
    if not users:
        return {}
    changes, respawns, outs = defaultdict(list), defaultdict(list), defaultdict(list)
    for event_id, frame, t_s, kind, player_id, team, data in conn.execute(text(
            "SELECT id, frame, t_s, type, player_id, team, data FROM events WHERE match_id = :m "
            "AND type IN ('loadout_change', 'respawn', 'death_est', 'player_leave') ORDER BY frame, id"), {"m": match_id}):
        if player_id in users:
            if kind == "loadout_change" and data:
                changes[player_id].append((event_id, t_s, json.loads(data)))
            elif kind == "respawn":
                respawns[player_id].append((t_s, frame, team))
            elif kind != "loadout_change":
                outs[player_id].append(t_s)
    spans: dict[str, list[Span]] = {}
    for player_id, own in changes.items():
        picks = sorted(pick for user_id in users[player_id] for pick in messages[user_id])
        found = plan([(t_s, data) for _, t_s, data in own], [t for t, _, _ in respawns[player_id]], outs[player_id], picks, duration_s)
        if found is None:
            continue
        for user_id in users[player_id]:
            spans[user_id] = found.spans
        for index, data in found.updates.items():
            conn.execute(text("UPDATE events SET data = :d WHERE id = :id"), {"d": json.dumps(data), "id": own[index][0]})
        at = {t: (frame, team) for t, frame, team in respawns[player_id]}
        for t_s, data in found.inserts:
            conn.execute(text("INSERT INTO events (match_id, frame, t_s, type, player_id, team, data) "
                              "VALUES (:m, :f, :t, 'loadout_change', :p, :team, :d)"),
                         {"m": match_id, "f": at[t_s][0], "t": t_s, "p": player_id, "team": at[t_s][1], "d": json.dumps(data)})
        for seen, seconds in found.rows.items():
            key = {"m": match_id, "p": player_id, "w": seen[0], "t": seen[1], "o": seen[2]}
            frames = conn.execute(text(f"SELECT frames FROM match_player_loadouts WHERE {ROW}"), key).scalar()
            parts = shares(frames, seconds) if frames else {}
            if not parts or set(parts) == {seen}:
                continue
            conn.execute(text(f"DELETE FROM match_player_loadouts WHERE {ROW}"), key)
            for held, n in parts.items():
                # not an upsert: its ON CONFLICT replaces the OR IGNORE in the totals' triggers (gear_from_kills.backfill)
                to = {"m": match_id, "p": player_id, "w": held[0], "t": held[1], "o": held[2], "n": n}
                if not conn.execute(text(f"UPDATE match_player_loadouts SET frames = frames + :n WHERE {ROW}"), to).rowcount:
                    conn.execute(text("INSERT INTO match_player_loadouts (match_id, player_id, weapon, tacmod, ordnance, frames) "
                                      "VALUES (:m, :p, :w, :t, :o, :n)"), to)
    return spans
