"""Public Echo Arena matches per player, counted from the live Nakama match list (user, 2026-11-04). Completely
separate from the Combat stats: own tables (arena_players, arena_counted), own module, own endpoint.

The list (https://g.echovrce.com/status/matches) only shows the matches running right now, so this polls it and
remembers who is in which public Arena match. A player counts once per match after MIN_PRESENT_S (4 minutes) in it.
Polling is kept very low (user, 2026-11-04): one small GET per `arena_poll_s` (60 s again since 2026-11-30, user: "every 60 seconds"; 10 s from 2026-11-05), the database is only written
when a match is counted, a failed request backs off (x2, up to 5 minutes), and the rest of the state is in memory.

Combat games the list missed (a restart, an outage) are added every hour from the match reports and replays
(combat_check.py; user, 2026-12-01). The time each player has been seen in a match is kept in `counted-timers.json`
beside the database, so a restart does not start the 4 minutes again (same day).

Every counted (match, player) is kept for good, with its time, inside the Mega Prize period or not (user, 2026-11-27: "count the
amount of arena games from the start day/time of the Mega Prize Period ... keep the history of arena games"). The period is
only a filter when the totals are read (api/arena.py arena_totals / combat_totals), so moving its dates recounts at once."""

import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
from sqlalchemy import select

from . import combat_check, counted_journal, discord_links, outbound
from .admin_actions import mega_window, window_active
from .models import ArenaCounted, ArenaPlayer, NakamaAccount, NakamaCombatCounted, NakamaCombatPlayer

URL = "https://g.echovrce.com/status/matches"
MIN_PRESENT_S = 240.0  # time spent in one match before it counts (user, 2026-11-04)
# Players per team a match needs when it would count, or enough players seen in it (not spectators: teams not set yet on
# the list): twice that many, and never fewer than MIN_SEEN. User, 2026-11-29: the Arena Mega Prize needs 4v4 or bigger (was
# 3v3 since 2026-11-04), from the update on: what was counted before stays counted (no team sizes were kept of a counted
# Arena match until then). The Echo Combat one stays at 2v2 or bigger (user, 2026-11-27: "for ONLY the combat mega prizes";
# 3v3 for a few minutes on 2026-11-29, then "move Combat one back to 2v2").
MIN_TEAM = 4
COMBAT_MIN_TEAM = 2
MIN_SEEN = 6
TIMEOUT_S = 5
MAX_BYTES = 5_000_000
MAX_BACKOFF_S = 300.0
DEDUPE_S = 2 * 86400  # counted (match, player) pairs kept in memory against counting twice: a match never lasts this long
TRIM_EVERY_S = 3600
ACCOUNT_REFRESH_S = 600  # an account already stored is written again at most this often (last seen)
WINDOW_CHECK_S = 300  # the Mega Prize period is looked up at most this often (Console status line only)
NON_PLAYER_TEAMS = {"spectator", "moderator"}  # on the match list's "team" field: watching, not playing, so never counted (user, 2026-11-04)
CHECK_FIRST_S = 300  # the first look for missed Combat games after a start
CHECK_EVERY_S = 3600
CHECK_DAYS = 7  # how far back it looks: older games were checked then, and a whole prize period would grow to minutes of NAS CPU
CHECK_SETTLE_S = 900  # a game that ended less than this ago is left to the live list
TIMERS_FILE = "counted-timers.json"
TIMER_KEEP_S = 900  # a saved time older than this is not taken up again after a restart
STATUS_OK_POLLS = 3  # the Console says "working" when the list was read within this many polls
log = logging.getLogger("uvicorn.error")


def _stamp(t: float | None) -> str | None:
    """With its zone: the Console shows it in the viewer's own time."""
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="seconds") if t is not None else None


def is_public_arena(label: dict) -> bool:
    mode = str(label.get("mode") or "")
    return label.get("lobby_type") == "public" and mode.startswith("echo_arena") and "private" not in mode


def is_public_combat(label: dict) -> bool:
    mode = str(label.get("mode") or "")
    return label.get("lobby_type") == "public" and mode.startswith("echo_combat") and "private" not in mode


class _Kind:
    """One game type counted from the same list (Arena, Combat): its own tables and in-memory state, same rules
    (user, 2026-11-05: the Echo Combat Mega Prize is counted from the Nakama match list too, no longer from the replays)."""

    def __init__(self, name, is_match, player_model, counted_model, min_team=MIN_TEAM):
        self.min_team = min_team  # players per team a match needs
        self.min_seen = max(2 * min_team, MIN_SEEN)  # ... or this many players seen in it (Arena 8, Combat 6 as before)
        # the columns of the counted row besides its key and time: what the list showed when the match was counted (Combat:
        # sizes and time present; Arena since 2026-11-29 also the team, map, start time, score and region)
        self.audit_columns = {c.name for c in counted_model.__table__.columns} - {"match_id", "user_id", "counted_at"}
        self.name, self.is_match, self.player_model, self.counted_model = name, is_match, player_model, counted_model
        self.seen: dict[tuple[str, str], list[float]] = {}  # (match id, user id) -> [last seen, seconds present]
        self.counted: dict[tuple[str, str], float] = {}  # (match id, user id) -> counted at, the last DEDUPE_S only
        self.loaded = False
        self.trimmed = 0.0
        self.last_counted: float | None = None
        self.counted_since_start = 0
        self.matches_now = self.players_now = 0
        self.sizes: dict[str, tuple[int, int, int]] = {}  # match id -> (blue, orange, spectators) at the latest poll
        self.labels: dict[str, dict] = {}  # match id -> its entry on the list at the latest poll (for the audit columns)


class Tracker:
    def __init__(self, sessionmaker, settings, fetch=None):
        self.sessionmaker, self.interval = sessionmaker, settings.arena_poll_s
        self.fetch = fetch or self._fetch
        self.arena = _Kind("arena", is_public_arena, ArenaPlayer, ArenaCounted)
        self.combat = _Kind("combat", is_public_combat, NakamaCombatPlayer, NakamaCombatCounted, COMBAT_MIN_TEAM)
        self._kinds = (self.arena, self.combat)
        self._accounts: dict[str, tuple] = {}  # Nakama user id -> (discord id, username, display name, written at)
        self.accounts_seen = 0
        self._window: tuple[float, bool] = (0.0, False)  # (checked at, inside the Mega Prize period), for the status line
        self._timers_loaded = False
        # for the Console's status line; in memory, costs no request. Unix times.
        self._last_ok: float | None = None
        self._last_error: tuple[float, str] | None = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="arena-poll", daemon=True)

    def start(self) -> None:
        if self.interval > 0:
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    @staticmethod
    def _fetch() -> dict:
        r = outbound.get("arena", URL, timeout=TIMEOUT_S, headers={"User-Agent": "EchoVR-Replay-Stats"})  # kept connection: a poll costs no new TLS setup
        r.raise_for_status()
        if len(r.content) > MAX_BYTES:  # the list is a few KB: a huge answer is not it
            raise ValueError("match list too large")
        return r.json()

    def _run(self) -> None:
        wait = self.interval
        check_at = time.monotonic() + CHECK_FIRST_S
        while not self._stop.wait(wait):
            try:
                self.poll()
                wait = self.interval
            except Exception as e:  # network down, bad JSON...: ask less often until it works again
                wait = min(max(wait, self.interval) * 2, MAX_BACKOFF_S)
                # first line only: a database error carries its SQL statement, which the Console must not show (Review SEC-3)
                self._last_error = (time.time(), f"{type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''}"[:160])
                log.warning("arena poll failed (%s); next try in %d s", e, wait)
            if time.monotonic() >= check_at:  # also while the list cannot be read: that is when games get missed
                check_at = time.monotonic() + CHECK_EVERY_S
                try:  # in this thread, so only one thread ever writes the counts
                    self.check_combat()
                except Exception:  # noqa: BLE001 - tried again next hour
                    log.exception("check for missed Combat games failed")

    def check_combat(self, now: float | None = None) -> int:
        """Add the valid Combat games of the last CHECK_DAYS, inside the Mega Prize period, that were not counted (combat_check.py)."""
        now = time.time() if now is None else now
        with self.sessionmaker() as db:
            start, end = mega_window(db)
            if not start:
                return 0
            since = max(start, datetime.fromtimestamp(now - CHECK_DAYS * 86400).isoformat(timespec="seconds"))
            added = combat_check.add_missing(db, since, end, datetime.fromtimestamp(now - CHECK_SETTLE_S))
            db.commit()
            folder = Path(db.get_bind().url.database).parent
        counted_journal.append(folder, added)
        if added:
            log.warning("added %d missed Combat games from the match reports and replays", len(added))
        return len(added)

    def _timers_path(self) -> Path:
        return Path(self.sessionmaker.kw["bind"].url.database).parent / TIMERS_FILE

    def _load_timers(self, now: float) -> None:
        """The time seen per (match, player) from before a restart. The file is only a help: unreadable = start afresh."""
        self._timers_loaded = True
        try:
            data = json.loads(self._timers_path().read_text(encoding="utf-8"))
            for k in self._kinds:
                for match_id, user_id, last, secs in data.get(k.name, []):
                    if 0 <= now - float(last) <= TIMER_KEEP_S:
                        k.seen[(str(match_id), str(user_id))] = [float(last), float(secs)]
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, AttributeError) as e:
            log.warning("saved match timers not read (%s)", e)

    def _save_timers(self) -> None:
        data = {k.name: [[m, u, last, secs] for (m, u), (last, secs) in k.seen.items()] for k in self._kinds}
        path = self._timers_path()
        try:
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data), encoding="utf-8")
            os.replace(tmp, path)
        except OSError as e:
            log.warning("match timers not saved (%s)", e)

    def _in_period(self, now: float) -> bool:
        """Is today inside the Mega Prize period? Only for the Console's status line: matches are recorded either way and the
        period filters them when the totals are read (user, 2026-11-27). No start date set = outside."""
        if now - self._window[0] >= WINDOW_CHECK_S or self._window[0] == 0.0:
            with self.sessionmaker() as db:
                start, end = mega_window(db)
            self._window = (now, window_active((start, end), datetime.fromtimestamp(now)))
        return self._window[1]

    def poll(self, now: float | None = None) -> int:
        """One look at the list; returns how many player-matches were newly counted (Arena and Combat)."""
        now = time.time() if now is None else now
        data = self.fetch()
        self._collect_accounts(data, now)  # every poll, inside the period or not: who is playing, and their links
        self._last_ok = now
        self._in_period(now)  # the status line; recording never waits for the period (user, 2026-11-27)
        if not self._timers_loaded:
            self._load_timers(now)
        new = sum(self._poll_kind(k, data, now) for k in self._kinds)
        self._save_timers()
        return new

    def _collect_accounts(self, data: dict, now: float) -> None:
        """Every poll: store each account on the list (any lobby, spectators too: it is only who they are, no count) and link
        it to its replay player. The database is touched only for a new or changed account, or an old one gone stale."""
        seen: dict[str, dict] = {}
        for label in data.get("labels") or []:
            for p in label.get("players") or []:
                if p.get("user_id"):
                    seen[str(p["user_id"])] = p
        todo = []
        for uid, p in seen.items():
            row = (p.get("discord_id") or None, p.get("username") or "?", p.get("display_name") or None)
            old = self._accounts.get(uid)
            if old is None or old[:3] != row or now - old[3] >= ACCOUNT_REFRESH_S:
                todo.append((uid, row))
        self.accounts_seen = len(seen)
        if not todo:
            return
        stamp = datetime.fromtimestamp(now).isoformat(timespec="seconds")
        with self.sessionmaker() as db:
            for uid, (discord_id, username, display) in todo:
                acc = db.get(NakamaAccount, uid)
                if acc is None:
                    acc = NakamaAccount(user_id=uid, discord_id=discord_id, username=username, display_name=display,
                                        first_seen_at=stamp, last_seen_at=stamp)
                    db.add(acc)
                acc.discord_id, acc.username, acc.display_name, acc.last_seen_at = discord_id or acc.discord_id, username, display or acc.display_name, stamp
                self._link(db, acc)
                self._accounts[uid] = (discord_id, username, display, now)
            db.commit()

    @staticmethod
    def _link(db, acc: NakamaAccount) -> None:
        """Replay player of this account (discord_links.py: bot / admin links, admin unlinks)."""
        acc.replay_user_id, acc.link = discord_links.account_link(db, acc.discord_id)

    def _poll_kind(self, k: _Kind, data: dict, now: float) -> int:
        if not k.loaded:  # after a restart: what was counted lately (an older match id never comes back on the list)
            with self.sessionmaker() as db:
                k.counted = {(m, u): at for m, u, at in db.execute(
                    select(k.counted_model.match_id, k.counted_model.user_id, k.counted_model.counted_at)
                    .where(k.counted_model.counted_at >= now - DEDUPE_S))}
            k.loaded, k.trimmed = True, now
        elif now - k.trimmed >= TRIM_EVERY_S:  # the history stays in the database; memory keeps only the last DEDUPE_S
            # a match still on the list is never forgotten: counting it again would break the table's unique key
            k.counted = {key: at for key, at in k.counted.items() if at >= now - DEDUPE_S or key in k.seen}
            k.trimmed = now
        present: dict[tuple[str, str], dict] = {}
        small: set[tuple[str, str]] = set()  # in a match smaller than k.min_team per team right now: may not count yet
        k.sizes, k.labels = {}, {}
        for label in data.get("labels") or []:
            if k.is_match(label):
                teams = [p.get("team") for p in label.get("players") or []]
                k.sizes[str(label.get("id"))] = (teams.count("blue"), teams.count("orange"), sum(1 for t in teams if t in NON_PLAYER_TEAMS))
                k.labels[str(label.get("id"))] = label
                seen = sum(1 for t in teams if t not in NON_PLAYER_TEAMS)
                too_small = seen < k.min_seen and (teams.count("blue") < k.min_team or teams.count("orange") < k.min_team)
                for p in label.get("players") or []:
                    if not (p.get("user_id") and label.get("id")):
                        continue
                    if p.get("team") in NON_PLAYER_TEAMS:
                        continue  # watching: no time in this match; what was counted before stays (user, 2026-11-30)
                    present[(str(label["id"]), str(p["user_id"]))] = p
                    if too_small:
                        small.add((str(label["id"]), str(p["user_id"])))
        new: list[tuple[tuple[str, str], dict]] = []
        for key, p in present.items():
            if key in k.seen:
                last, secs = k.seen[key]
                # a gap (left and came back, or a missed poll) adds at most two intervals: only time in the match counts
                secs += min(now - last, 2 * self.interval)
            else:
                secs = 0.0
            k.seen[key] = [now, secs]
            if secs >= MIN_PRESENT_S and key not in k.counted and key not in small:  # needs 4+ per team for Arena (user, 2026-11-29), 2+ for Combat (2026-11-27)
                new.append((key, p))
        for key in [key for key, v in k.seen.items() if key not in present and now - v[0] > 2 * self.interval + 1]:
            del k.seen[key]  # gone from the list
        if new:
            new = self._save(k, new, now)
        k.matches_now = sum(1 for label in data.get("labels") or [] if k.is_match(label))
        k.players_now = len(present)
        if new:
            k.last_counted = now
            k.counted_since_start += len(new)
        return len(new)

    def status(self, now: float | None = None) -> dict:
        """The Console's status line. state: off, outside_period, waiting (no answer yet), working, failing."""
        now = time.time() if now is None else now
        recent = self._last_ok is not None and now - self._last_ok <= STATUS_OK_POLLS * self.interval
        if self.interval <= 0 or not self._thread.is_alive():
            state = "off"
        elif not self._window[1]:
            state = "outside_period" if self._window[0] else "waiting"
        elif recent:
            state = "working"
        else:
            state = "failing" if self._last_error else "waiting"
        a, c = self.arena, self.combat
        return {"state": state, "last_ok_at": _stamp(self._last_ok), "last_counted_at": _stamp(a.last_counted),
                "matches_now": a.matches_now, "players_now": a.players_now, "counted_since_start": a.counted_since_start,
                "accounts_now": self.accounts_seen,
                "combat": {"last_counted_at": _stamp(c.last_counted), "matches_now": c.matches_now,
                           "players_now": c.players_now, "counted_since_start": c.counted_since_start},
                "last_error": self._last_error[1] if self._last_error else None,
                "last_error_at": _stamp(self._last_error[0]) if self._last_error else None}

    @staticmethod
    def _audit(k: _Kind, match_id: str, user_id: str, p: dict) -> dict:
        """What the list showed about a match and a player when it is counted. The list is someone else's data: only short
        text and whole numbers are kept, anything else is left empty."""
        def text(v, limit=64):
            return v[:limit] if isinstance(v, str) and v else None

        def whole(v):
            return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and abs(v) < 1e9 else None
        blue, orange, spectators = k.sizes.get(match_id, (None, None, None))
        label = k.labels.get(match_id) or {}
        players = label.get("players") if isinstance(label.get("players"), list) else []
        state = label.get("game_state") if isinstance(label.get("game_state"), dict) else {}
        server = label.get("broadcaster") if isinstance(label.get("broadcaster"), dict) else {}
        return {
            "present_s": k.seen.get((match_id, user_id), [0, None])[1], "blue": blue, "orange": orange, "spectators": spectators,
            "seen": sum(1 for x in players if isinstance(x, dict) and x.get("team") not in NON_PLAYER_TEAMS) if label else None,
            "team": text(p.get("team"), 16), "level": text(label.get("level")), "match_started_at": text(label.get("start_time"), 40),
            "blue_score": whole(state.get("blue_score")), "orange_score": whole(state.get("orange_score")),
            "region": text(server.get("region")) or text(server.get("default_region")),
        }

    def _save(self, k: _Kind, new, now: float) -> list:
        """Returns the (key, player) pairs that were counted."""
        stamp = datetime.fromtimestamp(now).isoformat(timespec="seconds")
        saved, done = [], []
        with self.sessionmaker() as db:
            for (match_id, user_id), p in new:
                # already added from a report / replay, which name the match by its session alone (combat_check.py)
                if k is self.combat and db.get(k.counted_model, (match_id.split(".")[0].lower(), user_id)) is not None:
                    k.counted[(match_id, user_id)] = now
                    continue
                done.append(((match_id, user_id), p))
                audit = {name: value for name, value in self._audit(k, match_id, user_id, p).items() if name in k.audit_columns}
                counted = k.counted_model(match_id=match_id, user_id=user_id, counted_at=now, **audit)
                db.add(counted)
                row = db.get(k.player_model, user_id)
                if row is None:
                    row = k.player_model(user_id=user_id, username=p.get("username") or "?", display_name=p.get("display_name"),
                                         discord_id=p.get("discord_id") or None, matches=0, last_match_at=stamp)
                    db.add(row)
                row.matches += 1
                row.username = p.get("username") or row.username
                row.display_name = p.get("display_name") or row.display_name
                row.discord_id = p.get("discord_id") or row.discord_id
                row.last_match_at = stamp
                k.counted[(match_id, user_id)] = now
                saved.append((counted, row))
            db.commit()
            folder = Path(db.get_bind().url.database).parent
        counted_journal.append(folder, saved)  # the copy outside the database (user, 2026-11-30)
        return done
