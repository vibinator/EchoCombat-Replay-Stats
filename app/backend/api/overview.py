"""Home dashboard, archive activity and global search."""

import logging
from datetime import date, datetime, timedelta

from fastapi import APIRouter, Query, Request, Response
from sqlalchemy import case, func, select

from .. import map_heat, twitch, visibility
from ..cache import cached_response
from ..duplicates import counted
from ..errors import ApiError
from ..gear import ORDNANCES, TACMODS, WEAPONS
from ..models import Match, MatchPlayer, MatchPlayerLoadout, Player, PlayerAlias, Replay
from .derived import gear, match_summary, period_start, ratio, window_key
from .matches import CLOSENESS, match_cards
from .players import games_of

router = APIRouter(tags=["overview"])
log = logging.getLogger(__name__)


@router.get("/api/overview")
def overview(request: Request):
    """Archive totals, today / this week, most-played map, top players this week, latest matches."""
    v = visibility.view(request)
    return cached_response(request, "overview", (v, window_key("day")), lambda: _overview(request, v))  # rolling 24 h / 7 days


def _overview(request: Request, v: visibility.View = visibility.ALL_SHOWN) -> dict:
    wl = not v.everything
    today, week = period_start("day"), period_start("week")
    rolling_week = period_start("7d")  # "This week, most active": the last 7 x 24 hours (user, 2026-11-30), not from Monday
    m, mp = counted(Match.id), counted(MatchPlayer.match_id)  # duplicate recordings left out (D13)
    with request.app.state.sessionmaker() as db:
        matches, hours = db.execute(select(func.count(), func.sum(Match.duration_s)).where(m)).one()
        players = db.scalar(select(func.count()).select_from(Player))
        totals = _player_totals(db)
        play_hours = totals.play_time
        today_n = db.scalar(select(func.count()).select_from(Match).where(Match.started_at >= today, m))
        week_n = db.scalar(select(func.count()).select_from(Match).where(Match.started_at >= week, m))
        by_map = dict(db.execute(select(Match.map, func.count()).where(m).group_by(Match.map)).all())
        first = db.scalar(select(func.min(Match.started_at)))
        last = _last_ended(db)
        won = case((Match.winner == MatchPlayer.team, 1), else_=0)
        top_week = db.execute(
            select(Player.user_id, Player.name, func.count().label("games"), func.sum(won).label("wins"))
            .select_from(MatchPlayer).join(Match, Match.id == MatchPlayer.match_id).join(Player)
            .where(Match.started_at >= rolling_week, m).group_by(Player.id)
            .order_by(func.count().desc(), *([func.sum(won).desc()] if wl else []), Player.id).limit(WEEK_TOP)
        ).all()
        latest = match_cards(db, _latest_matches(db), with_players=True)
        newcomers = _newcomers(db, week)
        trend = _trend(db)
        globals_ = _global_stats(db, totals, request.app.state.settings.counted_stats)
        if not wl:  # team win rates too (user, 2026-11-02)
            globals_ = visibility.without(globals_, TEAM_WIN_KEYS)
    return {
        "global": globals_,
        "matches": matches or 0,
        "players": players or 0,
        "match_hours": round((hours or 0) / 3600, 1),
        "player_hours": round((play_hours or 0) / 3600, 1),
        "today": today_n,
        "this_week": week_n,
        "by_map": by_map,
        "most_played_map": max(by_map, key=by_map.get) if by_map else None,
        "first_match_at": first,
        "last_match_at": last,
        "top_this_week": [{"user_id": u, "name": n, "games": g} | ({} if v.hides(u) else {"wins": w or 0})
                          for u, n, g, w in top_week],
        "latest": latest,
        "newcomers": newcomers,
        "trend": trend,
    }


WEEK_TOP = 15  # "This week, most active" on the home page: it shows as many of them as its panel has room for (five at least)
RETURN_DAYS = 7  # "came back": played again on a later day, within this many days of the first match


def _newcomers(db, week: str) -> dict:
    """Players whose first match was this calendar week / last week, and how many players new 8-14 days ago played
    again on a later day within RETURN_DAYS of their first match (everyone in that group has had the full RETURN_DAYS).
    Merged ids (D34) are left out: the main player holds the earliest first match."""
    main = Player.user_id.not_in(select(PlayerAlias.alias_user_id))
    last_week = (date.fromisoformat(week[:10]) - timedelta(days=7)).isoformat()
    this_n = db.scalar(select(func.count()).select_from(Player).where(main, Player.first_seen_at >= week))
    last_n = db.scalar(select(func.count()).select_from(Player)
                       .where(main, Player.first_seen_at >= last_week, Player.first_seen_at < week))
    now = datetime.now()
    group, returned = _came_back(db, main, now, 0)
    prev_group, prev_returned = _came_back(db, main, now, RETURN_DAYS)  # the cohort a week earlier, for the trend
    return {"this_week": this_n or 0, "last_week": last_n or 0,
            "return_group": group, "returned": returned, "return_rate": ratio(returned, group), "return_days": RETURN_DAYS,
            "prev_return_rate": ratio(prev_returned, prev_group)}


def _came_back(db, main, now: datetime, shift_days: int) -> tuple[int, int]:
    """Players new 8-14 days ago (shifted back by shift_days) and how many of them played again on a later day within
    RETURN_DAYS of their first match."""
    since, until = ((now - timedelta(days=d + shift_days)).isoformat(timespec="seconds") for d in (2 * RETURN_DAYS, RETURN_DAYS))
    cohort = (Player.first_seen_at >= since, Player.first_seen_at < until, main)
    group = db.scalar(select(func.count()).select_from(Player).where(*cohort))
    again = (select(MatchPlayer.player_id).join(Match, Match.id == MatchPlayer.match_id)
             .where(MatchPlayer.player_id == Player.id, counted(Match.id),
                    Match.started_at >= func.date(Player.first_seen_at, "+1 day"),
                    Match.started_at < func.strftime("%Y-%m-%dT%H:%M:%S", Player.first_seen_at, f"+{RETURN_DAYS} days"))
             .exists())
    returned = db.scalar(select(func.count()).select_from(Player).where(*cohort, again))
    return group or 0, returned or 0


TREND_DAYS = 28  # the home strip's sparklines: matches and new players per day


def _trend(db, now: datetime | None = None) -> dict:
    """The home strip (user, 2026-11-16: a rolling week instead of the calendar week, which restarts every Monday):
    matches and new players in the last 7 days to the second, the 7 days before for comparison, and per day for the
    last TREND_DAYS days (recorder-local dates, empty days as 0, today so far last). New players leave merged ids out (D34)."""
    now = now or datetime.now()
    main = Player.user_id.not_in(select(PlayerAlias.alias_user_id))
    week, prev = ((now - timedelta(days=d)).isoformat(timespec="seconds") for d in (7, 14))
    days = [(now.date() - timedelta(days=n)).isoformat() for n in range(TREND_DAYS - 1, -1, -1)]
    m = counted(Match.id)

    def per_day(col, *where) -> list[int]:
        found = dict(db.execute(select(func.substr(col, 1, 10), func.count()).where(col >= days[0], *where)
                                .group_by(func.substr(col, 1, 10))).all())
        return [found.get(d, 0) for d in days]

    def between(col, lo, hi, *where) -> int:
        return db.scalar(select(func.count()).where(col >= lo, *([col < hi] if hi else []), *where)) or 0

    return {
        "days": days,
        "matches": per_day(Match.started_at, m),
        "new_players": per_day(Player.first_seen_at, main),
        "matches_7d": between(Match.started_at, week, None, m),
        "matches_prev_7d": between(Match.started_at, prev, week, m),
        "new_7d": between(Player.first_seen_at, week, None, main),
        "new_prev_7d": between(Player.first_seen_at, prev, week, main),
    }


LATEST_MATCHES = 8  # how many the home page's "Latest matches" list shows


def _latest_matches(db) -> list:
    """The newest matches as (Match, CLOSENESS) rows for match_cards (duplicate recordings left out), via the
    started_at index."""
    return db.execute(select(Match, CLOSENESS).where(counted(Match.id)).order_by(Match.started_at.desc()).limit(LATEST_MATCHES)).all()


@router.get("/api/overview/latest")
def latest_matches(request: Request):
    """The home page's "Latest matches" list on its own: the overview is rebuilt at most every cache_refresh_s (it is
    archive-wide and slow), this reads a handful of rows via an index, so a new match shows within a minute
    (Cloudflare keeps it ECHOVR_EDGE_CACHE_S). Same rows as overview["latest"]."""
    with request.app.state.sessionmaker() as db:
        return match_cards(db, _latest_matches(db), with_players=True)


@router.get("/api/overview/processing")
def processing(request: Request, response: Response):
    """Replays still waiting to be read, for the "processing" spinner in the top bar. Not cached: it is the live queue.
    No Cloudflare copy either (2026-11-28: the edge kept "Processing 9 replays" for minutes after the queue was empty);
    one indexed count per visitor a minute (PROCESSING_POLL_MS)."""
    response.headers.update(LIVE_HEADERS)
    with request.app.state.sessionmaker() as db:
        pending = db.scalar(select(func.count()).select_from(Replay).where(Replay.status.in_(("queued", "processing"))))
    return {"pending": pending or 0}


@router.get("/api/overview/last-match")
def last_match(request: Request):
    """When the newest match ended, for the home page's "Last match" card: the overview is rebuilt at most every
    cache_refresh_s, this reads a few rows via an index (Cloudflare still keeps it ECHOVR_EDGE_CACHE_S)."""
    with request.app.state.sessionmaker() as db:
        last = _last_ended(db)
    return {"last_match_at": last}


@router.get("/api/overview/map-heat")
def map_heat_cards(request: Request,
                   layer: str = Query(map_heat.TEAM_LAYER, pattern=map_heat.LAYER_PATTERN),
                   view: str = Query(map_heat.VIEWS[0], pattern="^(" + "|".join(map_heat.VIEWS) + ")$"),
                   against: str | None = Query(None, pattern=map_heat.LAYER_PATTERN),
                   days: int = Query(0, description="0 = all time, or the last 30 / 90 days")):
    """All-time heat per map for the "Matches per map" cards: PNG data URLs laid over the minimap thumbnails, and how
    many matches each holds. `layer`: both teams, or one weapon / ordnance / tac mod (`layers` lists them); for gear
    `view` = `favoured` (where it is held more often than on the map as a whole) or `all` (everywhere it was held).
    Also `hand:left` / `hand:right` (the players' arm setting) and `pose:upside` / `pose:upright` (from the 3D tracks,
    so only matches that have them). `against` = any other layer (`team:blue` and `team:orange` too): the two compared,
    each in its own colour where it is relatively more often than the other. `speed:<band>` and `death:all` (estimated deaths; its favoured view = deaths per time spent there).
    `payload:speed` / `payload:moving` / `payload:back` (payload maps): a band along the route, the payload's
    average speed at each metre (standing still counted as no progress), its speed only while it moves forward, or
    the share of time it rolled back; `scale` gives the values at
    the ends of the ramp and each map's `average` the value over its whole route. `days` = 30 or 90: only the
    matches started in the last so many days (brought up to date once a day). Counted once a month (map_heat.py); `building` while that pass runs, the cards then show what has been
    added so far. Cached per layer and state of the counts, so the four PNGs are encoded once."""
    if days not in map_heat.RANGES:
        raise ApiError(400, "bad_range", f"days must be one of {sorted(map_heat.RANGES)}")
    for key in (layer, against):
        if key and key != map_heat.TEAM_LAYER and key not in map_heat.LAYER_INDEX and key not in map_heat.PAYLOAD_LAYERS:
            raise ApiError(400, "bad_layer", f"Unknown layer '{key}'")
    if against == layer or layer in map_heat.PAYLOAD_LAYERS or against in map_heat.PAYLOAD_LAYERS:
        against = None  # the payload's movement is not where players are: nothing to compare
    heat = _map_heat(request.app, days)
    heat.ensure()
    if layer == map_heat.TEAM_LAYER or against or layer in map_heat.PAYLOAD_LAYERS:
        view = map_heat.VIEWS[0]  # one answer whatever was asked
    return cached_response(request, "map-heat", (layer, view, against, days, heat.revision),
                           lambda: heat.answer(layer, view, against))


def _map_heat(app, days: int = 0) -> map_heat.MapHeat:
    """The all-time heat (app.state.map_heat), or the one of a time range; ranges nobody looks at let go of their counts."""
    heats = getattr(app.state, "map_heats", None)
    if heats is None:
        heats = app.state.map_heats = {}
    for other in heats.values():
        other.release_if_idle()
    if days not in heats:
        heats[days] = map_heat.MapHeat(app.state.sessionmaker, app.state.settings, days)
        if not days:
            app.state.map_heat = heats[days]
    return heats[days]


LIVE_HEADERS = {"Cache-Control": "no-store", "Cloudflare-CDN-Cache-Control": "no-store"}


@router.get("/api/overview/live")
def live(request: Request, response: Response):
    """Is a game being played now (the spectator bot is live on Twitch)? The home page's "Game in progress" card
    (user 2026-11-01: never cached, always live): no browser or Cloudflare copy; the server asks Twitch at most every
    twitch.CHECK_S seconds, shared by all visitors, so decapi is not flooded."""
    response.headers.update(LIVE_HEADERS)
    return twitch.live(request.app.state.settings.twitch_channel)


def _last_ended(db) -> str | None:
    """When the most recent match ended. ended_at has no index: the latest end is among the latest starts (matches
    overlap only a little), so read those few via the started_at index instead of scanning every match."""
    newest = select(Match.ended_at).order_by(Match.started_at.desc()).limit(20).subquery()
    return db.scalar(select(func.max(newest.c.ended_at)))


@router.get("/api/overview/activity")
def activity(request: Request, bucket: str = Query("month", pattern="^(day|week|month|year)$")):
    """Matches per period over the whole archive (recorder-local dates), split by map for the stacked chart.
    `day`: only the last DAY_WINDOW days up to the newest match, empty days included (a bar per day of the whole
    archive would be too thin to read)."""
    return cached_response(request, "activity", (bucket,), lambda: _activity(request, bucket))


DAY_WINDOW = 90  # days shown by the per-day activity chart


def _activity(request: Request, bucket: str) -> dict:
    expr = {
        "day": func.substr(Match.started_at, 1, 10),
        "week": func.strftime("%Y-%W", Match.started_at),
        "month": func.substr(Match.started_at, 1, 7),
        "year": func.substr(Match.started_at, 1, 4),
    }[bucket]
    where = [counted(Match.id)]
    days: list[str] = []
    with request.app.state.sessionmaker() as db:
        if bucket == "day":
            newest = db.scalar(select(func.max(Match.started_at)).where(*where))
            if newest:  # the archive may stop before today: count back from its newest match
                last = date.fromisoformat(newest[:10])
                days = [(last - timedelta(days=n)).isoformat() for n in range(DAY_WINDOW - 1, -1, -1)]
                where.append(Match.started_at >= days[0])
        rows = db.execute(
            select(expr.label("period"), Match.map, func.count(), func.sum(Match.duration_s))
            .where(*where).group_by("period", Match.map).order_by("period")
        ).all()
    items: dict[str, dict] = {d: {"period": d, "matches": 0, "hours": 0.0, "maps": {}} for d in days}
    for period, map_, n, s in rows:
        item = items.setdefault(period, {"period": period, "matches": 0, "hours": 0.0, "maps": {}})
        item["matches"] += n
        item["hours"] += (s or 0) / 3600
        item["maps"][map_] = n
    for item in items.values():
        item["hours"] = round(item["hours"], 1)
    return {"bucket": bucket, "items": list(items.values())}


@router.get("/api/search")
def search(request: Request, q: str = Query(..., min_length=1, max_length=64), limit: int = Query(8, ge=1, le=25)):
    """Players by name, plus a match when q is a match id. Cached: the top bar asks as you type."""
    q = q.strip()
    return cached_response(request, "search", (q, limit), lambda: _search(request, q, limit))


def _search(request: Request, q: str, limit: int) -> dict:
    with request.app.state.sessionmaker() as db:
        games = games_of(Player.id)
        players = db.execute(
            select(Player.user_id, Player.name, games)
            .where(Player.name.ilike(f"%{q}%"), Player.user_id.not_in(select(PlayerAlias.alias_user_id)))  # merged ids (D34)
            .order_by(games.desc()).limit(limit)
        ).all()
        match = db.get(Match, int(q.lstrip("#"))) if q.lstrip("#").isdigit() else None
        found = [match] if match else []
        if not found and len(q) >= 6 and not q.startswith("#"):  # the replay's own match id (session id): whole or part, any letter case
            found = db.execute(
                select(Match).where(Match.session_id.icontains(q, autoescape=True)).order_by(Match.started_at.desc()).limit(5)
            ).scalars().all()
    return {
        "players": [{"user_id": u, "name": n, "games": g} for u, n, g in players],
        "matches": [match_summary(m) for m in found],
    }



def _top_gear(db, limit: int = 3) -> dict[str, list[dict]]:
    """Most-used weapons / ordnances / tac mods by time in use (frames / frame rate), empty code excluded.
    One pass over the loadout table, split per slot here."""
    rows = db.execute(
        select(MatchPlayerLoadout.weapon, MatchPlayerLoadout.ordnance, MatchPlayerLoadout.tacmod,
               func.sum(MatchPlayerLoadout.frames / Match.frame_rate_hz))
        .join(Match, Match.id == MatchPlayerLoadout.match_id).where(counted(Match.id))
        .group_by(MatchPlayerLoadout.weapon, MatchPlayerLoadout.ordnance, MatchPlayerLoadout.tacmod)
    ).all()
    out = {}
    # the most used full set (weapon + ordnance + tac mod together), from the same rows
    full = [r for r in rows if r[0] and r[1] and r[2]]
    if full:
        top = max(full, key=lambda r: r[3] or 0)
        out["top_loadout"] = {"weapon": gear(top[0], WEAPONS), "ordnance": gear(top[1], ORDNANCES), "tacmod": gear(top[2], TACMODS),
                              "hours": round((top[3] or 0) / 3600, 1), "share": ratio(top[3] or 0, sum(r[3] or 0 for r in full))}
    else:
        out["top_loadout"] = None
    for i, (key, table) in enumerate((("top_weapons", WEAPONS), ("top_ordnances", ORDNANCES), ("top_tacmods", TACMODS))):
        seconds: dict[str, float] = {}
        for row in rows:
            if row[i] != "":
                seconds[row[i]] = seconds.get(row[i], 0) + (row[3] or 0)
        total = sum(seconds.values())
        ranked = sorted(seconds.items(), key=lambda kv: -kv[1])[:limit]
        out[key] = [gear(code, table) | {"hours": round(s / 3600, 1), "share": ratio(s, total)} for code, s in ranked]
    return out


TEAM_WIN_KEYS = ("payload_attack_win_rate", "payload_decided", "capture_wins")


def _player_totals(db):
    """Everything the home page adds up over every player of every match, in one pass over match_players (until
    2026-11-16 four separate passes: play time, players per match, deaths, and the fun facts; 126 ms -> 50 ms)."""
    s = func.sum
    return db.execute(
        select(func.count().label("slots"), s(MatchPlayer.play_time_s).label("play_time"), s(MatchPlayer.deaths_est).label("deaths"),
               s(MatchPlayer.emote_count).label("emotes"), s(MatchPlayer.frames_upside_down).label("upside"),
               s(MatchPlayer.frames_present).label("present"), s(MatchPlayer.frames_left_arm).label("left_arm"),
               s(MatchPlayer.frames_right_arm).label("right_arm"), s(case((MatchPlayer.left_early, 1), else_=0)).label("left_early"))
        .where(counted(MatchPlayer.match_id))
    ).one()


FASTEST_TOP = 5
FASTEST_SCAN = 200  # fastest single-match rows read before keeping each player's best one


def _fastest_players(db, strict: bool) -> list[dict]:
    """The fastest players with the match they did it in: each player's best one only, and counted games only while
    that rule is on (stats/quality.py), so the list agrees with the leaderboard and its records."""
    where = [counted(MatchPlayer.match_id), MatchPlayer.top_speed > 0]
    if strict:
        where.append(Match.counted_for_stats == 1)
    rows = db.execute(
        select(Player.user_id, Player.name, MatchPlayer.top_speed, MatchPlayer.match_id, Match.map, Match.started_at)
        .select_from(MatchPlayer).join(Match, Match.id == MatchPlayer.match_id).join(Player, Player.id == MatchPlayer.player_id)
        .where(*where).order_by(MatchPlayer.top_speed.desc(), Match.started_at).limit(FASTEST_SCAN)
    ).all()
    best: dict[str, dict] = {}
    for r in rows:
        best.setdefault(r.user_id, {"user_id": r.user_id, "name": r.name, "top_speed": round(r.top_speed, 2),
                                    "match_id": r.match_id, "map": r.map, "started_at": r.started_at})
    return list(best.values())[:FASTEST_TOP]


def _global_stats(db, totals=None, strict: bool = False) -> dict:
    """Archive-wide facts for the home page. `totals`: _player_totals(db) when the caller has it already. `strict`:
    fastest players from counted games only (settings.counted_stats)."""
    if totals is None:
        totals = _player_totals(db)
    avg_len, longest_id, longest_s = None, None, None
    m, mp = counted(Match.id), counted(MatchPlayer.match_id)  # duplicate recordings left out (D13)
    n, total_s = db.execute(select(func.count(), func.sum(Match.duration_s)).where(m)).one()
    if n:
        avg_len = total_s / n
        longest_id, longest_s = db.execute(
            select(Match.id, Match.duration_s).where(m).order_by(Match.duration_s.desc()).limit(1)).one()
    slots, deaths = totals.slots, totals.deaths
    most_active = db.execute(
        select(Player.user_id, Player.name, func.count()).select_from(MatchPlayer).join(Player)
        .where(mp).group_by(Player.id).order_by(func.count().desc()).limit(1)
    ).first()
    busiest = db.execute(
        select(func.substr(Match.started_at, 1, 10).label("day"), func.count()).where(m).group_by("day")
        .order_by(func.count().desc()).limit(1)
    ).first()
    payload = db.execute(
        select(func.count(), func.sum(case((Match.winner == Match.attacking_team, 1), else_=0)))
        .where(Match.mode == "payload", Match.winner.is_not(None), Match.attacking_team.is_not(None), m)
    ).one()
    capture = dict(db.execute(
        select(Match.winner, func.count()).where(Match.mode == "capture_point", Match.winner.is_not(None), m)
        .group_by(Match.winner)
    ).all())
    by_mode = dict(db.execute(select(Match.mode, func.avg(Match.duration_s)).where(m).group_by(Match.mode)).all())
    by_map = dict(db.execute(select(Match.map, func.avg(Match.duration_s)).where(m).group_by(Match.map)).all())
    emotes, upside, present = totals.emotes, totals.upside, totals.present
    left_arm, right_arm, left_early = totals.left_arm, totals.right_arm, totals.left_early
    return {
        "avg_match_s_by_mode": {k: round(v, 1) for k, v in by_mode.items() if v},
        "avg_match_s_by_map": {k: round(v, 1) for k, v in by_map.items() if v},
        "fun": {
            "emotes": emotes or 0,
            "upside_down_share": ratio(upside, present, 3),
            "left_arm_share": ratio(left_arm, (left_arm or 0) + (right_arm or 0), 3),
            "left_early_share": ratio(left_early, slots, 3),
        },
        "recorded_hours": round((total_s or 0) / 3600, 1),
        "avg_match_s": round(avg_len, 1) if avg_len else None,
        "longest_match": {"id": longest_id, "duration_s": longest_s} if longest_id else None,
        "avg_players_per_match": round(slots / n, 1) if n else None,
        "deaths_est": deaths or 0,
        **_top_gear(db),
        "fastest_players": _fastest_players(db, strict),
        "most_active": {"user_id": most_active[0], "name": most_active[1], "games": most_active[2]} if most_active else None,
        "busiest_day": {"day": busiest[0], "matches": busiest[1]} if busiest else None,
        "payload_attack_win_rate": ratio(payload[1], payload[0]),
        "payload_decided": payload[0],
        "capture_wins": {"blue": capture.get("blue", 0), "orange": capture.get("orange", 0)},
    }


RANGES = {"24h": (timedelta(hours=24), "hour"), "7d": (timedelta(days=7), "day"), "30d": (timedelta(days=30), "day")}


@router.get("/api/overview/players-seen")
def players_seen(request: Request, range: str = Query("7d", pattern="^(24h|7d|30d)$"),
                 anchor: str = Query("now", pattern="^(now|latest)$")):
    """Distinct players seen in Combat per hour (24 h) or per day (7 / 30 days), plus the distinct total.
    `anchor=latest` ends the range at the newest recorded match instead of now (the archive may stop earlier)."""
    stamp = datetime.now().strftime("%Y-%m-%dT%H") if range == "24h" else ""  # a 24 h window moves every hour
    return cached_response(request, "players-seen", (range, anchor, stamp), lambda: _players_seen(request, range, anchor))


def _players_seen(request: Request, range: str, anchor: str) -> dict:
    span, unit = RANGES[range]
    with request.app.state.sessionmaker() as db:
        end = datetime.now()
        if anchor == "latest":
            newest = db.scalar(select(func.max(Match.started_at)))
            if newest:
                end = datetime.fromisoformat(newest)
        start = end - span
        key = func.substr(Match.started_at, 1, 13 if unit == "hour" else 10)
        rows = dict(db.execute(
            select(key.label("bucket"), func.count(func.distinct(MatchPlayer.player_id)))
            .select_from(MatchPlayer).join(Match, Match.id == MatchPlayer.match_id)
            .where(Match.started_at >= start.isoformat(), Match.started_at <= end.isoformat())
            .group_by("bucket")
        ).all())
        unique = db.scalar(
            select(func.count(func.distinct(MatchPlayer.player_id))).select_from(MatchPlayer)
            .join(Match, Match.id == MatchPlayer.match_id)
            .where(Match.started_at >= start.isoformat(), Match.started_at <= end.isoformat())
        )
        in_range = (Match.started_at >= start.isoformat(), Match.started_at <= end.isoformat())
        matches = db.scalar(select(func.count()).select_from(Match).where(*in_range, counted(Match.id)))
        # more detail for the panel (user, 2026-11-30: "too thin and lacks detail"): matches per bucket and per map, the
        # same span before for a change, players new in the range and players with 3+ matches in it
        match_rows = dict(db.execute(select(key.label("bucket"), func.count()).select_from(Match)
                                     .where(*in_range, counted(Match.id)).group_by("bucket")).all())
        maps = dict(db.execute(select(Match.map, func.count()).where(*in_range, counted(Match.id)).group_by(Match.map)).all())
        previous = db.scalar(
            select(func.count(func.distinct(MatchPlayer.player_id))).select_from(MatchPlayer)
            .join(Match, Match.id == MatchPlayer.match_id)
            .where(Match.started_at >= (start - span).isoformat(), Match.started_at < start.isoformat())
        )
        main = Player.user_id.not_in(select(PlayerAlias.alias_user_id))  # merged ids left out, as in _newcomers
        new = db.scalar(select(func.count()).select_from(Player)
                        .where(main, Player.first_seen_at >= start.isoformat(), Player.first_seen_at <= end.isoformat()))
        regulars = db.scalar(select(func.count()).select_from(
            select(MatchPlayer.player_id).join(Match, Match.id == MatchPlayer.match_id).where(*in_range)
            .group_by(MatchPlayer.player_id).having(func.count(func.distinct(MatchPlayer.match_id)) >= 3).subquery()))
    # every bucket in the range, zeros included
    step = timedelta(hours=1) if unit == "hour" else timedelta(days=1)
    cursor = start.replace(minute=0, second=0, microsecond=0)
    if unit == "day":
        cursor = cursor.replace(hour=0)
    items = []
    while cursor <= end:
        label = cursor.strftime("%Y-%m-%dT%H") if unit == "hour" else cursor.strftime("%Y-%m-%d")
        items.append({"bucket": label, "players": rows.get(label, 0), "matches": match_rows.get(label, 0)})
        cursor += step
    return {"range": range, "unit": unit, "anchor": anchor, "start": start.isoformat(timespec="minutes"),
            "end": end.isoformat(timespec="minutes"), "unique_players": unique, "matches": matches, "items": items,
            "previous_unique": previous or 0, "new_players": new or 0, "regulars": regulars or 0,
            "maps": {m: n for m, n in sorted(maps.items(), key=lambda kv: -kv[1])}}


def warm(app) -> None:
    """Fill the home page caches at startup (in the background) so the first visit does not wait for the archive-wide
    queries. A new replay still invalidates them like any other result (cache.py)."""
    from types import SimpleNamespace

    request = SimpleNamespace(app=app, headers={}, cookies={})
    for call in (lambda: overview(request), lambda: activity(request, "day"), lambda: players_seen(request, "7d", "now"),
                 lambda: map_heat_cards(request, map_heat.TEAM_LAYER, map_heat.VIEWS[0]), lambda: _warm_pages(request)):
        try:
            call()
        except Exception:  # noqa: BLE001 - warming is best effort; the real request recomputes and reports errors
            pass


def _warm_pages(request) -> None:
    """The first screens of the Matches and Leaderboard pages and the thumbnails of the newest matches, exactly as the
    pages ask for them (2026-11-16): after a restart (every update of the site) the first visitor of each waited for
    the archive-wide build (leaderboard 2.5 s, match list + summary ~1 s on the NAS). Each on its own: one failing
    does not stop the others."""
    import json

    from . import leaderboard, matches

    def first_page():
        page = matches.list_matches(request, None, None, None, None, None, None, None, None, None, True, 24, 0)
        ids = [m["id"] for m in json.loads(page.body)["items"]]
        if ids:
            matches.get_thumbnails(request, ",".join(map(str, ids)))

    def latest():
        with request.app.state.sessionmaker() as db:
            ids = [m.id for m, _ in _latest_matches(db)]
        if ids:
            matches.get_thumbnails(request, ",".join(map(str, ids)))

    for call in (first_page, latest, lambda: matches.matches_summary(request, None, None, None, None, None, None, None, None, None),
                 lambda: leaderboard.overview(request, "all", None, None, 10)):
        try:
            call()
        except Exception:  # noqa: BLE001
            log.debug("Warming a page answer failed", exc_info=True)
