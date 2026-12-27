"""Gear the recording left empty gets its name from what else is known (user, 2026-12-27): first the recorder's equipment
messages (gear_from_equipment.py: all three slots), then the player's own kills for a weapon still empty
(gear_from_kills.py). This module is where the two are used:

- at_save: every match as it is saved (persist.save_match; a remote PC's results come that way too);
- backfill: the matches saved before, in the background after every start (Backfill). The equipment messages are looked
  at once per match: `gear_fill_equipment_through` in app_settings is the highest match id done, and a match saved
  later was looked at when it was saved. The kills are cheap (stored events only) and looked at after every start.
  Once (`gear_fill_kill_files`): the position files of the matches 2026.12.27.1 named from kills, in the database only.

Both also name the gear in the match's position file (tracks.fill_gear): the replay viewer's player list and the heatmaps
by gear read that file. When that changed a file the all-time map heat had already counted, the heat is told
(map_heat.set_refills; `gear_fill_refills` in app_settings) and counts again from nothing."""

import json
import logging
import math
import os
import threading
from datetime import datetime
from pathlib import Path

from sqlalchemy import Engine, text
from sqlalchemy.exc import OperationalError

from . import cache, gear_from_equipment, gear_from_kills, map_heat, tracks
from .db import utcnow

log = logging.getLogger(__name__)

THROUGH = "gear_fill_equipment_through"  # app_settings: the highest match id whose equipment messages were looked at
REFILLS = "gear_fill_refills"  # app_settings: position files of stored matches named so far (map_heat counts again when it grows)
KILL_FILES = "gear_fill_kill_files"  # app_settings: 1 once the matches 2026.12.27.1 named (database only) are named in their files
SAVE_EVERY = 50  # matches between two notes of how far the backfill is

_events_dir: Path | None = None
_processed_dir: Path | None = None


def configure(events_dir: Path | None, processed_dir: Path | None) -> None:
    """Where the recorder's events files and the position files are (the app's start). Without it at_save names from the
    kills only and touches no file."""
    global _events_dir, _processed_dir
    _events_dir, _processed_dir = events_dir, processed_dir


def events_file(folder: Path, session_id: str) -> Path | None:
    for name in dict.fromkeys((session_id, session_id.upper(), session_id.lower())):
        path = folder / f"{name}.json"
        if path.is_file():
            return path
    return None


def _kill_spans(known: dict[tuple[str, str], str]) -> list[gear_from_equipment.Span]:
    """Wherever the tac mod and ordnance are these and no weapon is named: the weapon the kills gave."""
    return [(0.0, math.inf, (weapon, tacmod, ordnance)) for (tacmod, ordnance), weapon in known.items()]


def at_save(stats, session_id: str, replay_id: int) -> None:
    """Names what can be named in a match about to be saved, and in its position file (written before the save)."""
    spans: dict[str, list] = {}
    if _events_dir is not None and hasattr(stats, "started_at"):
        try:
            if (path := events_file(_events_dir, session_id)) is not None:
                spans = gear_from_equipment.fill(stats, gear_from_equipment.read_messages(path, stats.started_at, stats.duration_s))
        except Exception:  # noqa: BLE001 - the recorder's file is an extra: whatever is wrong with it, the match is saved
            log.exception("Equipment messages of %s not used", session_id)
    for user_id, known in gear_from_kills.fill(stats).items():
        spans.setdefault(user_id, []).extend(_kill_spans(known))
    if spans and _processed_dir is not None:
        try:
            tracks.fill_gear(tracks.tracks_path(_processed_dir, replay_id),
                             [(user_id, *span) for user_id, found in spans.items() for span in found])
        except Exception:  # noqa: BLE001
            log.exception("Gear not named in the position file of replay %s", replay_id)


def _setting(conn, key: str) -> int:
    value = conn.execute(text("SELECT value FROM app_settings WHERE key = :k"), {"k": key}).scalar()
    return int(value) if value and value.isdigit() else 0


def _set(conn, key: str, value: int) -> None:
    conn.execute(text("INSERT INTO app_settings (key, value, updated_at) VALUES (:k, :v, :at) "
                      "ON CONFLICT (key) DO UPDATE SET value = :v, updated_at = :at"), {"k": key, "v": str(value), "at": utcnow()})


def refills(engine: Engine) -> int:
    with engine.connect() as conn:
        return _setting(conn, REFILLS)


def _touch(conn, match_ids) -> None:
    """Kept answers with these matches in them are built again (cache.data_stamp)."""
    now = utcnow()
    conn.execute(text("UPDATE replays SET processed_at = :now WHERE id = (SELECT replay_id FROM matches WHERE id = :m)"),
                 [{"now": now, "m": m} for m in sorted(match_ids)])


def _equipment(engine: Engine, events_dir: Path, processed_dir: Path | None, stop: threading.Event | None) -> tuple[int, int]:
    """Stored matches with something empty, not looked at yet. Returns (matches changed, position files changed)."""
    try:
        files = {name[:-5].upper(): name for name in os.listdir(events_dir) if name.lower().endswith(".json")}
    except OSError:
        return 0, 0  # no such folder, or the share is away: the next start looks again
    with engine.connect() as conn:
        through = _setting(conn, THROUGH)
        top = conn.execute(text("SELECT max(id) FROM matches")).scalar() or 0
        todo = conn.execute(text(
            "SELECT m.id, m.session_id, m.replay_id, m.started_at, m.duration_s FROM matches m WHERE m.id > :a AND m.id <= :b "
            "AND EXISTS (SELECT 1 FROM match_player_loadouts l WHERE l.match_id = m.id "
            "AND (l.weapon = '' OR l.tacmod = '' OR l.ordnance = '')) ORDER BY m.id"), {"a": through, "b": top}).all()
    changed = patched = 0
    done = through
    for n, (match_id, session_id, replay_id, started_at, duration_s) in enumerate(todo, 1):
        if stop is not None and stop.is_set():
            break
        name = files.get((session_id or "").upper())
        spans = {}
        if name:
            messages = gear_from_equipment.read_messages(events_dir / name, datetime.fromisoformat(started_at), duration_s or 0.0)
            if messages:
                with engine.begin() as conn:
                    spans = gear_from_equipment.fill_stored(conn, match_id, messages)
                    if spans:
                        _touch(conn, [match_id])
        if spans:
            changed += 1
            if processed_dir is not None:
                patched += bool(tracks.fill_gear(tracks.tracks_path(processed_dir, replay_id),
                                                 [(user_id, *span) for user_id, found in spans.items() for span in found]))
        done = match_id
        if n % SAVE_EVERY == 0:
            with engine.begin() as conn:
                _set(conn, THROUGH, done)
    else:
        done = max(done, top)
    if done != through:
        with engine.begin() as conn:
            _set(conn, THROUGH, done)
    return changed, patched


def _name_in_files(engine: Engine, processed_dir: Path, filled, stop: threading.Event | None = None) -> int:
    """The weapons the kills gave ((match, player, {(tac mod, ordnance): weapon})), in the matches' position files.
    Returns the files changed."""
    patched = set()
    with engine.connect() as conn:
        for match_id, player_id, known in filled:
            if stop is not None and stop.is_set():
                break
            replay_id = conn.execute(text("SELECT replay_id FROM matches WHERE id = :m"), {"m": match_id}).scalar()
            # the position file has the account that played: the player's own id, or one merged into it
            user_ids = conn.execute(text(
                "SELECT user_id FROM players WHERE id = :p UNION SELECT a.alias_user_id FROM player_aliases a "
                "JOIN players p ON p.user_id = a.main_user_id WHERE p.id = :p"), {"p": player_id}).scalars().all()
            if tracks.fill_gear(tracks.tracks_path(processed_dir, replay_id),
                                [(user_id, *span) for user_id in user_ids for span in _kill_spans(known)]):
                patched.add(match_id)
    return len(patched)


def _kills(engine: Engine, processed_dir: Path | None) -> tuple[int, int]:
    filled = gear_from_kills.backfill(engine)
    if not filled:
        return 0, 0
    return len({match_id for match_id, _, _ in filled}), _name_in_files(engine, processed_dir, filled) if processed_dir is not None else 0


def _kill_files(engine: Engine, processed_dir: Path, stop: threading.Event | None) -> int:
    """Once: 2026.12.27.1 named weapons from kills in the database only (it was on the site for a few hours), so those
    matches' position files still have them empty. Returns the files changed."""
    with engine.connect() as conn:
        if _setting(conn, KILL_FILES):
            return 0
        rows = conn.execute(text("SELECT match_id, player_id, data FROM events WHERE type = 'loadout_change' "
                                 "AND data LIKE :mark ORDER BY match_id"), {"mark": f'%"{gear_from_kills.SOURCE}"%'}).all()
    known: dict[tuple[int, int], dict[tuple[str, str], str]] = {}
    for match_id, player_id, data in rows:
        data = json.loads(data)
        if data.get(gear_from_kills.SOURCE) == "kills":
            # as the file has it: without what the equipment messages named since
            key = tuple("" if data.get(f"{slot}_from") else data.get(slot) or "" for slot in ("tacmod", "ordnance"))
            known.setdefault((match_id, player_id), {})[key] = data["weapon"]
    if not known:
        return 0  # nothing to do, and no note of it: a start with nothing to name writes nothing
    patched = _name_in_files(engine, processed_dir, [(m, p, found) for (m, p), found in known.items()], stop)
    if stop is None or not stop.is_set():
        with engine.begin() as conn:
            _set(conn, KILL_FILES, 1)
    return patched


def backfill(engine: Engine, events_dir: Path | None, processed_dir: Path | None, stop: threading.Event | None = None) -> dict:
    """The matches saved before: the equipment messages first, then the kills for what is still empty. Returns
    {"equipment": matches changed, "kills": matches changed, "files": position files changed}."""
    by_equipment, files = _equipment(engine, events_dir, processed_dir, stop) if events_dir is not None else (0, 0)
    if stop is not None and stop.is_set():
        return {"equipment": by_equipment, "kills": 0, "files": files}
    if processed_dir is not None:
        files += _kill_files(engine, processed_dir, stop)  # before _kills: what that names now is in the files at once
    by_kills, more = _kills(engine, processed_dir)
    files += more
    if files:
        with engine.begin() as conn:
            _set(conn, REFILLS, _setting(conn, REFILLS) + files)
        map_heat.set_refills(refills(engine))
    if by_equipment or by_kills:
        cache.bump_generation()
    return {"equipment": by_equipment, "kills": by_kills, "files": files}


class Backfill:
    """backfill() in a thread of its own, once per start: the first start after this update reads a few hundred of the
    recorder's files (minutes on the NAS), and the site must not wait for that."""

    def __init__(self, engine: Engine, events_dir: Path | None, processed_dir: Path | None):
        self.engine, self.events_dir, self.processed_dir = engine, events_dir, processed_dir
        self.result: dict | None = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="gear-fill", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join()

    def wait(self, timeout: float = 60.0) -> dict | None:
        self._thread.join(timeout)
        return self.result

    def _run(self) -> None:
        try:
            self.result = backfill(self.engine, self.events_dir, self.processed_dir, self._stop)
            if any(self.result.values()):
                log.warning("Gear named in stored matches: %s by equipment messages, %s by kills; %s position files",
                            self.result["equipment"], self.result["kills"], self.result["files"])
        except OperationalError as e:  # the database was busy: nothing is lost, the next start goes on
            log.warning("Naming gear in stored matches postponed: %s", str(e).splitlines()[0][:160])
        except Exception:  # noqa: BLE001
            log.exception("Naming gear in stored matches failed")
