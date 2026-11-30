"""Echo Combat George League, both the Rookie and the Varsity League (user, 2026-11-28: every George League Special counts
Varsity players too; until then Rookie only, user 2026-11-27): who is in it, on a team, has played and won a match, and
who is a League Sub who has played a match, read from the league's public site, ecgleague.com, for its Specials
(profile_achievements.py).

The site serves both leagues at the same addresses and picks one by the X-ECGL-League header ("main" = Varsity, the default,
or "rookie"; its own pages send it from the league chosen in the menu). Teams, team pages, the leaderboard and player pages
follow it; the player list (/api/players) is shared by both leagues. Every POLL_S (an hour) the server reads the player
list once (League Subs), then for each league the player leaderboard (/api/leaderboard/players: this season's matches and
wins), the team list and each team's roster (/api/team/<id>: current and former members), one request a second. Earlier
seasons are read once per player and league from their own page (/api/player/<id>, archived_stats).

What counts, in either league (user, 2026-11-28: "only real players, that actually played and was on a team"): joined and
team = on a team's roster (now or before) and at least one match played; played / won = at least one match (any season);
sub = the League Sub role and at least one match played (user, same day: "they must have subbed/played an actual match").
A sign-up on the leaderboard who never played counts for nothing. Only the Discord ids and the date each thing was first
seen are kept (models.LeagueMember); the cards are worked out from them (settle). Nothing is sent to the league site but
plain GETs."""

import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

import httpx
from sqlalchemy import select

from . import outbound
from .models import LeagueMember

log = logging.getLogger(__name__)

BASE = "https://ecgleague.com"
POLL_S = 3600  # every hour (user, 2026-11-27: 6 hours was too long); ~45 small requests a read. First read a minute after start
FIRST_S = 60
PACE_S = 1.0  # between requests to the league site
TIMEOUT_S = 20
MAX_BYTES = 2_000_000
MAX_TEAMS = 200  # a sane cap on requests per league and read (Rookie had 6 teams, Varsity 32, 2026-11-28)
MAX_ARCHIVES = 400  # player pages read per run and league for earlier seasons (Varsity leaderboard: 277 on 2026-11-28)
MAX_BACKOFF_S = 24 * 3600
# the X-ECGL-League values read, with the LeagueMember column that marks a player's earlier seasons in it as read
LEAGUES = {"rookie": "archive_checked", "main": "varsity_checked"}  # "main" = the Varsity League
SUB_ROLE = "League Sub"


@dataclass
class Rosters:
    on_team: set[str] = field(default_factory=set)  # on a team's roster, current or former
    played: set[str] = field(default_factory=set)  # at least one match
    won: set[str] = field(default_factory=set)  # at least one match won
    subs: set[str] = field(default_factory=set)  # the League Sub role (the Special also needs a match played, store)
    ranked: dict[str, set[str]] = field(default_factory=dict)  # league -> everyone on its leaderboard (earlier seasons readable)


def _is_discord_id(value) -> bool:
    return isinstance(value, str) and value.isdigit() and 15 <= len(value) <= 21


def _count(value) -> int:
    return value if isinstance(value, int) and value > 0 else 0


def _get(path: str, league: str):
    r = outbound.get("league", BASE + path, timeout=TIMEOUT_S, headers={"User-Agent": "EchoVR-Replay-Stats", "X-ECGL-League": league},
                     follow_redirects=False)
    r.raise_for_status()
    if len(r.content) > MAX_BYTES:
        raise ValueError("league answer too large")
    return r.json()


def _people(answer) -> list[dict]:
    if not isinstance(answer, list):
        raise ValueError("unexpected league answer")
    return [p for p in answer if isinstance(p, dict) and _is_discord_id(p.get("id"))]


def _read_league(get, pause, league: str, out: Rosters) -> None:
    """One league's leaderboard and every team's roster, added to `out`."""
    ranked = out.ranked.setdefault(league, set())
    for p in _people(get("/api/leaderboard/players", league)):
        ranked.add(p["id"])
        if _count(p.get("matches")):
            out.played.add(p["id"])
        if _count(p.get("wins")):
            out.won.add(p["id"])
    pause(PACE_S)
    teams = get("/api/teams", league)
    if not isinstance(teams, list):
        raise ValueError("unexpected team list")
    for t in [t for t in teams if isinstance(t, dict) and isinstance(t.get("id"), int)][:MAX_TEAMS]:
        pause(PACE_S)
        team = get(f"/api/team/{t['id']}", league)
        if not isinstance(team, dict):
            continue
        for member in (team.get("roster") or []) + (team.get("former_roster") or []):
            if isinstance(member, dict) and _is_discord_id(member.get("id")):
                out.on_team.add(member["id"])


def read_rosters(get=_get, pause=time.sleep) -> Rosters:
    """Both leagues: the shared player list (subs), then each league's leaderboard and team rosters (`get(path, league)`
    sends X-ECGL-League)."""
    out = Rosters()
    for p in _people(get("/api/players", "rookie")):  # shared by both leagues
        if p.get("role") == SUB_ROLE:
            out.subs.add(p["id"])
    for league in LEAGUES:
        pause(PACE_S)
        _read_league(get, pause, league, out)
    return out


def read_archive(get, discord_id: str, league: str) -> tuple[bool, bool]:
    """(played, won) a match of this league in an earlier season, from the player's own page."""
    page = get(f"/api/player/{discord_id}", league)
    seasons = page.get("archived_stats") if isinstance(page, dict) else None
    seasons = [s for s in seasons or [] if isinstance(s, dict)]
    return any(_count(s.get("archive_matches")) for s in seasons), any(_count(s.get("archive_wins")) for s in seasons)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def settle(m: LeagueMember, now: str) -> None:
    """The cards that need a match played, from what was seen: Join and Team = on a roster and a match played, Sub = the
    role and a match played, dated when both were first true. A card given by an older rule (Rookie only, leaderboard or
    role alone, before 2026-11-28) without a match played is taken back until they play one; rows from before the raw
    dates were kept get them from those cards."""
    if m.roster_at is None and m.team_at:  # before 2026-11-28 team_at was the roster alone
        m.roster_at = m.team_at
    if m.sub_role_at is None and m.sub_at:  # and sub_at the role alone
        m.sub_role_at = m.sub_at
    real = bool(m.played_at)
    for raw, cards in ((m.roster_at, ("joined_at", "team_at")), (m.sub_role_at, ("sub_at",))):
        for column in cards:
            if not (raw and real):
                setattr(m, column, None)
            elif getattr(m, column) is None:
                setattr(m, column, now)


def store(sessionmaker, r: Rosters, now: str | None = None) -> int:
    """Adds who is new and dates what each did first; returns how many accounts were added. Nothing is ever taken away:
    a player who left the league or a team keeps what they did. Everyone on a leaderboard gets a row, so their earlier
    seasons can be read (store_archives); a row with no match played completes no card."""
    now = now or _now()
    added = 0
    ranked = set().union(*r.ranked.values())
    with sessionmaker() as db:
        known = {m.discord_id: m for m in db.scalars(select(LeagueMember))}
        for discord_id in ranked | r.on_team | r.played | r.won | r.subs:
            m = known.get(discord_id)
            if m is None:
                m = known[discord_id] = LeagueMember(discord_id=discord_id, last_seen_at=now)
                db.add(m)
                added += 1
            m.last_seen_at = now
            for flag, column in ((r.on_team, "roster_at"), (r.played, "played_at"), (r.won, "won_at"), (r.subs, "sub_role_at")):
                if discord_id in flag and getattr(m, column) is None:
                    setattr(m, column, now)
        for m in known.values():
            settle(m, now)
        db.commit()
    return added


def store_archives(sessionmaker, get, ranked: dict[str, set[str]], pause=time.sleep, now: str | None = None) -> int:
    """Earlier seasons, read once for each leaderboard player and league not read yet; returns how many pages were read.
    A first match found here completes the cards waiting on one (settle)."""
    read = 0
    for league, checked in LEAGUES.items():
        flag = getattr(LeagueMember, checked)
        with sessionmaker() as db:
            todo = sorted(db.scalars(select(LeagueMember.discord_id).where(
                LeagueMember.discord_id.in_(list(ranked.get(league, ()))), flag.is_not(True))))[:MAX_ARCHIVES]
        for discord_id in todo:
            if read:
                pause(PACE_S)
            read += 1
            played, won = read_archive(get, discord_id, league)
            stamp = now or _now()
            with sessionmaker() as db:
                m = db.get(LeagueMember, discord_id)
                if played and m.played_at is None:
                    m.played_at = stamp
                if won and m.won_at is None:
                    m.won_at = stamp
                settle(m, stamp)
                setattr(m, checked, True)
                db.commit()
    return read


class LeagueSync:
    """Reads the league every POLL_S in its own thread (started with the other pollers, main.py)."""

    def __init__(self, sessionmaker, get=_get):
        self.sessionmaker, self.get = sessionmaker, get
        self.last_ok: float | None = None
        self.last_error: str | None = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="league-sync", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def sync(self) -> int:
        def pause(s):
            self._stop.wait(s)

        rosters = read_rosters(self.get, pause)
        added = store(self.sessionmaker, rosters)
        pause(PACE_S)
        store_archives(self.sessionmaker, self.get, rosters.ranked, pause)
        self.last_ok, self.last_error = time.time(), None
        return added

    def _run(self) -> None:
        wait = FIRST_S
        while not self._stop.wait(wait):
            try:
                added = self.sync()
                log.info("league roster read: %d new", added)
                wait = POLL_S
            except Exception as e:  # league site down or changed: try again later, less often
                wait = min(max(wait, POLL_S) * 2, MAX_BACKOFF_S)
                self.last_error = f"{type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''}"[:160]
                log.warning("league roster read failed (%s); next try in %d s", e, wait)
