"""Weapons the recording left empty, filled in from the player's own kills (user, 2026-12-27).

Since April 2026 some recordings give "" for the experimental gear instead of its code. The game's kill record
(`last_kill`, in recordings from 2026-11-04 on) still names the weapon: of 2,531 weapon kills made while the replay named
none, every one was with Starburst, Quark, Protostar or Blazar. An empty weapon gets a name only when
- every experimental-weapon kill the player made in that match while no weapon was named is with the same weapon, and
- one of them was made with that same ordnance and tac mod.
Checked on the matches since 4 November that do name them, as if they had not: 97.8 % of the time filled in was right, and
69 % of the empty time gets a weapon. The rest stays empty and is shown as "Unknown (experimental)" (gear.UNKNOWN).
Empty ordnances and tac mods are left alone: too few kills name an ordnance, and none a tac mod.

Used for every match saved and, after every start, for the matches already stored (backfill): both from the stored
events, so no replay is read again and STATS_VERSION stays. A filled gear change keeps `weapon_from: "kills"`. Both are
called by gear_fill.py, after the recorder's equipment messages have named what they can (gear_from_equipment.py: all
three slots and more often right, but only for matches since 2026-11-29)."""

import json
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterable

from sqlalchemy import Engine, text

from parser.frames import gear_code

from .gear import WEAPONS

EXPERIMENTAL = frozenset(code for code, g in WEAPONS.items() if g.cut)
SOURCE = "weapon_from"  # key in a loadout_change event's data


def weapons_for(changes: list[tuple[int, dict]], kills: Iterable[tuple[int, str]]) -> dict[tuple[str, str], str]:
    """One player in one match -> {(tac mod, ordnance): weapon} for the combinations whose empty weapon is known.
    `changes`: (frame, loadout_change data) in frame order. `kills`: (frame, killed_with) of the player's own kills."""
    frames = [frame for frame, _ in changes]
    seen: dict[tuple[str, str], str] = {}
    weapons = set()
    for frame, code in kills:
        weapon = gear_code(code)
        at = bisect_right(frames, frame) - 1
        if weapon not in EXPERIMENTAL or at < 0 or changes[at][1].get("weapon"):
            continue
        weapons.add(weapon)
        seen[changes[at][1].get("tacmod") or "", changes[at][1].get("ordnance") or ""] = weapon
    return seen if len(weapons) == 1 else {}


def _fill_change(data: dict, known: dict[tuple[str, str], str]) -> dict | None:
    """The change with its weapon, None when there is nothing to fill in."""
    weapon = None if data.get("weapon") else known.get((data.get("tacmod") or "", data.get("ordnance") or ""))
    return {**data, "weapon": weapon, SOURCE: "kills"} if weapon else None


def fill(stats) -> dict[str, dict[tuple[str, str], str]]:
    """The same in a match about to be saved (MatchStats): the gear time per player and the gear-change events. Returns
    what was found, per user id (for the position file)."""
    changes, kills = defaultdict(list), defaultdict(list)
    for e in stats.events:
        if e.type == "loadout_change":
            changes[e.user_id].append((e.frame, e.data))
        elif e.type == "death_est" and e.data and e.data.get("by"):
            kills[e.data["by"]].append((e.frame, e.data.get("with")))
    known = {u: k for u, killed in kills.items() if (k := weapons_for(changes.get(u, []), killed))}
    for p in stats.players:
        if p.user_id in known:
            loadouts: dict[tuple[str, str, str], int] = {}
            for (weapon, tacmod, ordnance), frames in p.loadouts.items():
                key = (weapon or known[p.user_id].get((tacmod, ordnance), ""), tacmod, ordnance)
                loadouts[key] = loadouts.get(key, 0) + frames
            p.loadouts = loadouts
    for e in stats.events:
        if e.type == "loadout_change" and e.user_id in known:
            e.data = _fill_change(e.data, known[e.user_id]) or e.data
    return known


def backfill(engine: Engine) -> list[tuple[int, int, dict[tuple[str, str], str]]]:
    """The matches already stored, after every start: only those with an empty weapon and a kill record are looked at,
    and a match filled in once has nothing left to fill. Returns (match, player row, what was found) for each player
    whose gear time changed. Their replays get a new processed_at, so kept answers are built again (cache.data_stamp);
    the totals note their months by trigger."""
    with engine.begin() as conn:
        # ix_loadouts_gear starts with the weapon: only the rows without one are read
        empty = conn.execute(text("SELECT DISTINCT match_id, player_id FROM match_player_loadouts WHERE weapon = ''")).all()
        players = defaultdict(set)
        for match_id, player_id in empty:
            players[match_id].add(player_id)
        if not players:
            return []
        kills = defaultdict(list)
        # A merged player's kills carry the raw id of the account that played, their rows the main player's (aliases.py).
        # Both accounts in one match keep their own rows there: then a kill is only the account's own
        for match_id, frame, code, own_id, main_id, own_row in conn.execute(text(
                "SELECT e.match_id, e.frame, json_extract(e.data, '$.with'), p.id, m.id, "
                "EXISTS (SELECT 1 FROM match_players mp WHERE mp.match_id = e.match_id AND mp.player_id = p.id) "
                "FROM (SELECT DISTINCT match_id FROM match_player_loadouts WHERE weapon = '') l "
                "CROSS JOIN events e ON e.match_id = l.match_id "
                "LEFT JOIN players p ON p.user_id = json_extract(e.data, '$.by') "
                "LEFT JOIN player_aliases a ON a.alias_user_id = json_extract(e.data, '$.by') "
                "LEFT JOIN players m ON m.user_id = a.main_user_id "
                "WHERE e.type = 'death_est' AND json_extract(e.data, '$.by') IS NOT NULL")):
            player_id = own_id if own_row else main_id
            if player_id in players[match_id]:
                kills[match_id, player_id].append((frame, code))
        changed, named = set(), []
        for (match_id, player_id), killed in kills.items():
            who = {"m": match_id, "p": player_id}
            rows = conn.execute(text("SELECT id, frame, data FROM events WHERE type = 'loadout_change' AND player_id = :p "
                                     "AND match_id = :m AND data IS NOT NULL ORDER BY frame, id"), who).all()
            changes = [(frame, json.loads(data)) for _, frame, data in rows]
            known = weapons_for(changes, killed)
            for (tacmod, ordnance), weapon in known.items():
                combo = who | {"w": weapon, "t": tacmod, "o": ordnance}
                empty_row = "WHERE match_id = :m AND player_id = :p AND weapon = '' AND tacmod = :t AND ordnance = :o"
                # The combination may have a row with this weapon already: then its time is added there. Not an upsert: its
                # ON CONFLICT replaces the OR IGNORE in the totals' triggers, which then fail on a month already noted
                added = conn.execute(text(
                    f"UPDATE match_player_loadouts SET frames = frames + (SELECT frames FROM match_player_loadouts {empty_row}) "
                    f"WHERE match_id = :m AND player_id = :p AND weapon = :w AND tacmod = :t AND ordnance = :o "
                    f"AND EXISTS (SELECT 1 FROM match_player_loadouts {empty_row})"), combo).rowcount
                conn.execute(text(f"DELETE FROM match_player_loadouts {empty_row}" if added else
                                  f"UPDATE match_player_loadouts SET weapon = :w {empty_row}"), combo)
                changed.add(match_id)
            if known:
                named.append((match_id, player_id, known))
            for (event_id, _, _), (_, data) in zip(rows, changes):
                if (filled := _fill_change(data, known)) is not None:
                    conn.execute(text("UPDATE events SET data = :d WHERE id = :id"), {"d": json.dumps(filled), "id": event_id})
        if changed:
            from .db import utcnow
            now = utcnow()
            conn.execute(text("UPDATE replays SET processed_at = :now WHERE id = (SELECT replay_id FROM matches WHERE id = :m)"),
                         [{"now": now, "m": m} for m in sorted(changed)])
        return named
