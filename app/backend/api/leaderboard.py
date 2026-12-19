"""Leaderboard (D15): the profile aggregates grouped by player, ranked by one stat."""

import heapq
from datetime import date, datetime, timedelta

from fastapi import APIRouter, Query, Request
from sqlalchemy import and_, case, func, select

from .. import totals, visibility
from ..cache import cached, cached_response
from ..stats import quality
from ..duplicates import counted
from ..errors import ApiError
from ..gear import ORDNANCES, TACMODS, WEAPONS
from ..models import Match, MatchPlayer, MatchPlayerLoadout, Player
from ..achievements import achiever_facts
from ..profile_achievements import COUNTED_RULES
from ..admin_actions import achievements_launched, previews_can_see
from .achievements import achievement_progress, achievement_ranking, require_launched
from .derived import MAP_PATTERN, MODE_PATTERN, PERIODS, gear, period_start, ratio, window_key

router = APIRouter(prefix="/api/leaderboard", tags=["leaderboard"])

WIN_LOSS_STATS = ("wins", "win_rate")  # left out while win-loss stats are hidden (visibility.py)
# stat -> (label, higher_is_better, value from the aggregate row)
STATS = {
    "games": ("Games", True, lambda r: r.games),
    "wins": ("Wins", True, lambda r: r.wins),
    "win_rate": ("Win rate", True, lambda r: ratio(r.wins, (r.wins or 0) + (r.losses or 0))),
    "hours_played": ("Hours played", True, lambda r: round((r.play_time or 0) / 3600, 2)),
    "deaths_per_game_est": ("Deaths per game (est.)", False, lambda r: ratio(r.deaths, r.counted, 2)),
    "avg_speed": ("Average speed", True, lambda r: ratio(r.speed_sum, r.in_bounds, 2)),
    "top_speed": ("Top speed", True, lambda r: round(r.top_speed or 0, 2)),
    "pct_stopped": ("Time idle", False, lambda r: ratio(r.stopped, r.in_bounds)),
    "pct_upside_down": ("Inverted", True, lambda r: ratio(r.upside, r.in_bounds)),
    "pct_near_mate": ("Near a teammate", True, lambda r: ratio(r.mate, r.in_bounds)),
    "pct_near_enemy": ("Near an enemy", True, lambda r: ratio(r.enemy, r.in_bounds)),
    "avg_ping": ("Average ping", False, lambda r: ratio(r.ping_sum, r.ping_frames, 1)),
    "payload_push_s": ("Payload push time (est.)", True, lambda r: round(r.push or 0, 1)),
    "payload_block_s": ("Payload block time (est.)", True, lambda r: round(r.block or 0, 1)),
    "emote_count": ("Emotes", True, lambda r: r.emotes or 0),
    # leaderboard bundle (user, 2026-11-16): distance from the speed already summed per frame, per-game objective / emotes
    "distance_km": ("Distance travelled", True, lambda r: round((r.distance or 0) / 1000, 2)),
    "distance_per_game": ("Distance per game", True, lambda r: ratio(r.distance_c, (r.counted or 0) * 1000, 2)),
    "payload_push_per_game": ("Push time per payload game", True, lambda r: ratio(r.push_c, r.payload_counted, 1)),
    "payload_block_per_game": ("Block time per payload game", True, lambda r: ratio(r.block_c, r.payload_counted, 1)),
    "emotes_per_game": ("Emotes per game", True, lambda r: ratio(r.emotes_c, r.counted, 2)),
}
# stat -> the games the minimum and the Games column count (default: every game in the selection)
GAMES_OF = {"payload_push_per_game": lambda r: r.payload_games or 0, "payload_block_per_game": lambda r: r.payload_games or 0}

# Stat chips on the page (C2): stat -> group, in the order the groups are shown
GROUPS = {
    "games": "Activity", "hours_played": "Activity", "wins": "Activity", "win_rate": "Activity", "distance_km": "Activity",
    "avg_speed": "Movement", "top_speed": "Movement", "distance_per_game": "Movement", "pct_stopped": "Movement",
    "pct_upside_down": "Movement",
    "pct_near_mate": "Teamwork", "pct_near_enemy": "Teamwork", "deaths_per_game_est": "Teamwork",
    "payload_push_s": "Objective", "payload_block_s": "Objective", "payload_push_per_game": "Objective",
    "payload_block_per_game": "Objective",
    "emote_count": "Social", "emotes_per_game": "Social",
    "avg_ping": "Connection",
    "loadout": "Gear", "achievements": "Challenges",  # key kept for the API; shown as Challenges (user, 2026-11-20)
}
HINTS = {
    "distance_km": "Ground covered inside the play area, from the speed in every frame; counts every game.",
    "distance_per_game": "Average distance covered inside the play area per counted game.",
    "payload_push_per_game": "Average push time per counted Payload game; the minimum counts Payload games only.",
    "payload_block_per_game": "Average block time per counted Payload game; the minimum counts Payload games only.",
    "emotes_per_game": "Average emotes per counted game.",
    "payload_push_s": "Total push time; the per-game version ranks players who play less fairly.",
    "payload_block_s": "Total block time; the per-game version ranks players who play less fairly.",
}


def _aggregate(where, strict: bool = True):
    """One row per player. `games`, `play_time` and `emotes` count every match; everything averaged or rated counts
    only matches that pass stats/quality.py (`strict`, Settings.counted_stats): `counted` is their number."""
    s = func.sum
    won = case((Match.winner == MatchPlayer.team, 1), else_=0)
    lost = case((and_(Match.winner.is_not(None), Match.winner != MatchPlayer.team), 1), else_=0)

    def c(expr):
        return quality.only_counted(Match, expr, strict)

    ping = func.coalesce(MatchPlayer.ping_capped_sum, MatchPlayer.ping_sum)  # spikes capped once the replay was read again (DATA-5)
    top = func.max(case((Match.counted_for_stats == 1, MatchPlayer.top_speed), else_=None)) if strict else func.max(MatchPlayer.top_speed)
    metres = MatchPlayer.speed_sum / func.nullif(Match.frame_rate_hz, 0)  # speed summed per frame / frames per second
    payload = case((Match.mode == "payload", 1), else_=0)
    return (
        select(
            MatchPlayer.player_id, func.count().label("games"), s(c(1)).label("counted"), s(c(won)).label("wins"), s(c(lost)).label("losses"),
            s(c(MatchPlayer.deaths_est)).label("deaths"), s(MatchPlayer.play_time_s).label("play_time"),
            s(c(MatchPlayer.speed_sum)).label("speed_sum"), s(c(MatchPlayer.frames_in_bounds)).label("in_bounds"),
            top.label("top_speed"),
            s(c(ping)).label("ping_sum"), s(c(MatchPlayer.ping_frames)).label("ping_frames"),
            s(c(MatchPlayer.frames_stopped)).label("stopped"), s(c(MatchPlayer.frames_upside_down)).label("upside"),
            s(c(MatchPlayer.frames_near_mate)).label("mate"), s(c(MatchPlayer.frames_near_enemy)).label("enemy"),
            s(MatchPlayer.payload_push_s).label("push"), s(MatchPlayer.payload_block_s).label("block"),
            s(MatchPlayer.emote_count).label("emotes"),
            s(metres).label("distance"), s(c(metres)).label("distance_c"),
            s(c(MatchPlayer.payload_push_s)).label("push_c"), s(c(MatchPlayer.payload_block_s)).label("block_c"),
            s(c(MatchPlayer.emote_count)).label("emotes_c"),
            s(payload).label("payload_games"), s(c(payload)).label("payload_counted"),
        )
        .select_from(MatchPlayer).join(Match, Match.id == MatchPlayer.match_id)
        .where(where).group_by(MatchPlayer.player_id)
    )


def _aggregate_totals(since, until, map, private, mode):
    """_aggregate (strict) from the sums kept per player and month (totals.py): the same columns and answers."""
    t = totals.player_rows(since, until)
    s = func.sum
    payload = t.c.mode == "payload"
    conditions = [column == value for column, value in ((t.c.map, map), (t.c.mode, mode)) if value]
    if private is not None:
        conditions.append(t.c.private_match == int(private))
    return (
        select(
            t.c.player_id, s(t.c.games).label("games"), s(t.c.games_c).label("counted"), s(t.c.wins_c).label("wins"),
            s(t.c.losses_c).label("losses"), s(t.c.deaths_c).label("deaths"), s(t.c.play_time).label("play_time"),
            s(t.c.speed_sum_c).label("speed_sum"), s(t.c.in_bounds_c).label("in_bounds"), func.max(t.c.top_speed_c).label("top_speed"),
            s(t.c.ping_sum_c).label("ping_sum"), s(t.c.ping_frames_c).label("ping_frames"),
            s(t.c.stopped_c).label("stopped"), s(t.c.upside_c).label("upside"),
            s(t.c.mate_c).label("mate"), s(t.c.enemy_c).label("enemy"),
            s(t.c.push).label("push"), s(t.c.block).label("block"), s(t.c.emotes).label("emotes"),
            s(t.c.distance).label("distance"), s(t.c.distance_c).label("distance_c"),
            s(t.c.push_c).label("push_c"), s(t.c.block_c).label("block_c"), s(t.c.emotes_c).label("emotes_c"),
            s(case((payload, t.c.games), else_=0)).label("payload_games"),
            s(case((payload, t.c.games_c), else_=0)).label("payload_counted"),
        )
        .where(*conditions).group_by(t.c.player_id).order_by(t.c.player_id)  # players with equal values keep the order of _aggregate
    )


def _window(period, shift_days: int = 0) -> tuple[str | None, str | None]:
    """(since, until) of started_at; None: no limit. shift_days moves the window back (for rank changes): period windows
    move back one period, all-time stops `shift_days` ago."""
    start = period_start(period)
    if not shift_days:
        return start, None
    if period == "all":
        return None, (datetime.now().date() - timedelta(days=shift_days)).isoformat()
    prev_end = datetime.fromisoformat(start) if period == "day" else date.fromisoformat(start)  # day: rolling 24 h
    prev_start = {"day": prev_end - timedelta(days=1), "week": prev_end - timedelta(days=7),
                  "month": (prev_end - timedelta(days=1)).replace(day=1)}[period]
    return prev_start.isoformat(), prev_end.isoformat()


def _where(period, map, private, shift_days: int = 0, mode: str | None = None):
    """Match filter; shift_days as in _window."""
    conditions = [counted(Match.id)]  # duplicate recordings left out (D13)
    since, until = _window(period, shift_days)
    if since:
        conditions.append(Match.started_at >= since)
    if until:
        conditions.append(Match.started_at < until)
    if map:
        conditions.append(Match.map == map)
    if mode:
        conditions.append(Match.mode == mode)
    if private is not None:
        conditions.append(Match.private_match == private)
    return and_(True, *conditions)


def _aggregate_rows(db, request, period, map, private, shift_days: int = 0, mode: str | None = None):
    # one scan computes every stat: keep the rows per filter set so switching the stat (or asking for the rank
    # change arrows, or the per-player summary columns) does not scan the archive again
    if request.app.state.settings.counted_stats:
        query = _aggregate_totals(*_window(period, shift_days), map, private, mode)
    else:  # the sums are kept for the counted games only
        query = _aggregate(_where(period, map, private, shift_days, mode), strict=False)
    return cached(request, "leaderboard-aggregate", (period, map, private, shift_days, mode), lambda: db.execute(query).all())


def _summary(r, wl: bool = True, player_shown: bool = True) -> dict:
    """Context columns shown beside every leaderboard row, whatever the ranked stat. wl: win-loss shown site-wide;
    player_shown: not hidden for this player (their columns are empty then)."""
    if not wl:
        return {"hours_played": STATS["hours_played"][2](r)}
    if not player_shown:
        return {"wins": None, "losses": None, "win_rate": None, "hours_played": STATS["hours_played"][2](r)}
    return {"wins": r.wins or 0, "losses": r.losses or 0,
            "win_rate": STATS["win_rate"][2](r), "hours_played": STATS["hours_played"][2](r)}


def _values(db, request, stat, period, map, private, weapon, tacmod, ordnance, shift_days: int = 0, mode: str | None = None):
    """(label, higher_is_better, [(player_id, games, value)]); shift_days as in _where."""
    where = _where(period, map, private, shift_days, mode)
    if stat == "achievements":
        return "Challenges (overall %)", True, achievement_ranking(request)  # career-wide, not shifted
    if stat == "loadout":
        lo_where = [where]
        for column, value in ((MatchPlayerLoadout.weapon, weapon), (MatchPlayerLoadout.tacmod, tacmod),
                              (MatchPlayerLoadout.ordnance, ordnance)):
            if value is not None:
                lo_where.append(column == value)
        rows = db.execute(
            select(MatchPlayerLoadout.player_id,
                   func.count(func.distinct(MatchPlayerLoadout.match_id)).label("games"),
                   func.sum(MatchPlayerLoadout.frames / Match.frame_rate_hz).label("seconds"))
            .join(Match, Match.id == MatchPlayerLoadout.match_id)
            .where(and_(*lo_where)).group_by(MatchPlayerLoadout.player_id)
        ).all()
        return "Loadout time (hours)", True, [(r.player_id, r.games, round((r.seconds or 0) / 3600, 3)) for r in rows]
    label, higher, value_of = STATS[stat]
    rows = _aggregate_rows(db, request, period, map, private, shift_days, mode)
    games_of = GAMES_OF.get(stat, lambda r: r.games)
    return label, higher, [(r.player_id, games_of(r), value_of(r)) for r in rows]


def _rank(values, higher: bool, min_games: int) -> list[tuple[int, int, float]]:
    eligible = [v for v in values if v[1] >= min_games and v[2] is not None]
    eligible.sort(key=_order(higher))
    return eligible


def _order(higher: bool):
    """Best value first, then most games."""
    return lambda v: (-v[2] if higher else v[2], -v[1])


SORTS = ("games", "wins", "losses", "win_rate", "hours_played")  # summary columns the # column can be re-ranked by


def _resort(ranking, rows, sort: str | None, wl: bool, hidden) -> list[tuple[int, int, float]]:
    """Re-order the ranked players by a summary column (highest first, empty values last); ties keep the stat order.
    The set of players is unchanged: still the ones eligible for the ranked stat."""
    if not sort:
        return ranking
    if sort == "games":
        def key(v):
            return v[1]  # the games shown in the row (the loadout board counts only games with that gear)
    else:
        column = {r.player_id: _summary(r, wl, r.player_id not in hidden).get(sort) for r in rows}

        def key(v):
            return column.get(v[0])
    return sorted(ranking, key=lambda v: (key(v) is None, -(key(v) or 0)))


@router.get("/stats")
def list_stats(request: Request):
    """The stats the board can rank by. The same for every visitor unless an admin asks with ?view=admin
    (visibility.py), so Cloudflare may keep it: before the launch the achievements stat is listed with "preview": true
    when the preview role may see it, and the page shows it only to a visitor who has that role (api.ts)."""
    with request.app.state.sessionmaker() as db:
        launched, previews = achievements_launched(db), previews_can_see(db)
    wl = visibility.win_loss(request)
    achievements = {"key": "achievements", "label": "Challenges (overall %)", "higher_is_better": True}
    every = [{"key": k, "label": label, "higher_is_better": hib} for k, (label, hib, _) in STATS.items()
             if wl or k not in WIN_LOSS_STATS] + [
        {"key": "loadout", "label": "Loadout time (hours)", "higher_is_better": True},
    ] + ([achievements] if launched else [achievements | {"preview": True}] if previews else [])
    order = list(dict.fromkeys(GROUPS.values()))  # chips: grouped, groups in GROUPS order, stats in STATS order
    return sorted(({**s, "group": GROUPS[s["key"]], "hint": HINTS.get(s["key"], "")} for s in every),
                  key=lambda s: order.index(s["group"]))


@router.get("")
def leaderboard(
    request: Request,
    stat: str = "games",
    period: str = Query("all", pattern="^(" + "|".join(PERIODS) + ")$"),
    map: str | None = Query(None, pattern=MAP_PATTERN),
    mode: str | None = Query(None, pattern=MODE_PATTERN),
    private: bool | None = Query(None, description="true / false; omit for all matches (old app had no filter)"),
    min_games: int = Query(10, ge=1, le=100_000),
    weapon: str | None = None,
    tacmod: str | None = None,
    ordnance: str | None = None,
    compare: bool = Query(False, description="add previous_rank: same board one period earlier"),
    sort: str | None = Query(None, description="rank by this summary column instead of the stat: " + ", ".join(SORTS)),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    if stat not in STATS and stat not in ("loadout", "achievements"):
        raise ApiError(400, "unknown_stat", f"Unknown stat '{stat}'")
    if sort is not None and sort not in SORTS:
        raise ApiError(400, "unknown_sort", f"Unknown sort column '{sort[:32]}'")
    if sort == stat:
        sort = None  # the stat's own order
    v = visibility.view(request)
    wl = not v.everything
    if (stat in WIN_LOSS_STATS or sort in WIN_LOSS_STATS + ("losses",)) and not wl:
        raise ApiError(404, "stat_hidden", "This stat is hidden")
    for value, table, what in ((weapon, WEAPONS, "weapon"), (tacmod, TACMODS, "tac mod"), (ordnance, ORDNANCES, "ordnance")):
        if value is not None and value not in table:
            raise ApiError(400, "unknown_gear", f"Unknown {what} '{value[:32]}'")
    params = (stat, period, map, private, min_games, weapon, tacmod, ordnance, compare, limit, offset, v, sort, mode)
    if stat == "achievements":  # has its own background-refreshed cache
        require_launched(request)
        return _leaderboard(request, *params)
    return cached_response(request, "leaderboard", params + (window_key(period),), lambda: _leaderboard(request, *params))


def _leaderboard(request, stat, period, map, private, min_games, weapon, tacmod, ordnance, compare, limit, offset,
                 v: visibility.View = visibility.ALL_SHOWN, sort: str | None = None, mode: str | None = None):
    wl = not v.everything
    with request.app.state.sessionmaker() as db:
        hidden = visibility.hidden_player_ids(db, v)  # hidden one by one
        label, higher, values = _values(db, request, stat, period, map, private, weapon, tacmod, ordnance, mode=mode)
        if stat in WIN_LOSS_STATS and hidden:
            values = [x for x in values if x[0] not in hidden]
        previous = {}
        if compare and stat != "achievements":
            _, _, before = _values(db, request, stat, period, map, private, weapon, tacmod, ordnance, shift_days=7, mode=mode)
            if stat in WIN_LOSS_STATS and hidden:
                before = [x for x in before if x[0] not in hidden]
            before_rows = _aggregate_rows(db, request, period, map, private, 7, mode) if sort else []
            previous = {pid: i + 1 for i, (pid, _, _) in
                        enumerate(_resort(_rank(before, higher, min_games), before_rows, sort, wl, hidden))}
        ranking = _rank(values, higher, min_games)
        if sort:
            ranking = _resort(ranking, _aggregate_rows(db, request, period, map, private, mode=mode), sort, wl, hidden)
        page = ranking[offset : offset + limit]
        people = {pid: (name, user_id) for pid, name, user_id in
                  db.execute(select(Player.id, Player.name, Player.user_id).where(Player.id.in_([pid for pid, _, _ in page])))}
        on_page = {pid for pid, _, _ in page}
        summary = {r.player_id: _summary(r, wl, r.player_id not in hidden) for r in _aggregate_rows(db, request, period, map, private, mode=mode) if r.player_id in on_page}

    empty = {"wins": None, "losses": None, "win_rate": None, "hours_played": None} if wl else {"hours_played": None}
    ranked = [
        {"rank": offset + i + 1, "user_id": people[pid][1], "name": people[pid][0], "games": games, "value": value,
         "previous_rank": previous.get(pid) if compare else None,
         # same period / map, all modes and gear: the loadout board's `games` counts only games with that gear
         **summary.get(pid, empty)}
        for i, (pid, games, value) in enumerate(page)
    ]
    result = {
        "stat": stat, "label": label, "higher_is_better": higher, "sort": sort, "period": period, "map": map, "mode": mode,
        "min_games": min_games, "total": len(ranking), "items": ranked,
        # biggest value on the whole board (not just this page): the bars in the value column are scaled to it
        "max_value": max((v for _, _, v in ranking), default=None),
    }
    if stat == "loadout":
        result["loadout"] = {
            "weapon": weapon and gear(weapon, WEAPONS), "tacmod": tacmod and gear(tacmod, TACMODS),
            "ordnance": ordnance and gear(ordnance, ORDNANCES),
        }
    return result


_complete_memo: dict[tuple[int, int], tuple[object, list]] = {}  # (id of the ranking, players) -> (that ranking, sorted)


def _by_complete(ranking: list[tuple[int, int, float]], progress: dict[int, list[float]]) -> list[tuple[int, int, float]]:
    """The eligible players, most challenges fully complete first, then by average progress. Counted once per ranking (it
    changes every few minutes), not on every request."""
    key = (id(progress), len(ranking))
    memo = _complete_memo.get(key)
    if memo is not None and memo[0] is progress:
        return memo[1]
    done = {pid: sum(1 for p in progress.get(pid, ()) if p >= 1) for pid, _, _ in ranking}
    out = sorted(ranking, key=lambda v: (-done[v[0]], -v[2], -v[1]))  # stable: equal players keep the ranking's order
    _complete_memo.clear()
    _complete_memo[key] = (progress, out)
    return out


@router.get("/achievers")
def achievers(request: Request, limit: int = Query(10, ge=1, le=50), min_games: int = Query(1, ge=1, le=100_000)):
    """The top of the achievements ranking with facts about each player: challenges completed, medals, gold or better,
    strongest section (the Achievements page "Top players"). No minimum of games (user, 2026-11-27: "shouldn't have a
    min, just the top players with the most amount of challenges won"); was 10, which left it empty early in a period."""
    require_launched(request)
    progress = achievement_progress(request)
    # ranked by challenges fully complete (every tier, up to the crown), average progress breaking ties (user, 2026-11-26:
    # "Top Players should be fully completed"); the stats leaderboard keeps average progress
    ranking = _by_complete(_rank(achievement_ranking(request), True, min_games), progress)[:limit]
    with request.app.state.sessionmaker() as db:
        people = {pid: (name, user_id) for pid, name, user_id in
                  db.execute(select(Player.id, Player.name, Player.user_id).where(Player.id.in_([pid for pid, _, _ in ranking])))}
    return [{"rank": i + 1, "user_id": people[pid][1], "name": people[pid][0], "games": games, "overall": overall,
             **achiever_facts(progress[pid], COUNTED_RULES)} for i, (pid, games, overall) in enumerate(ranking)]


@router.get("/gear")
def list_gear():
    """Loadout codes + names, for the loadout leaderboard picker (released first, then cut)."""
    def table(t):
        return [{"code": code, "name": g.display_name, "cut": g.cut} for code, g in sorted(t.items(), key=lambda kv: kv[1].cut)]
    return {"weapons": table(WEAPONS), "tacmods": table(TACMODS), "ordnances": table(ORDNANCES)}


OVERVIEW_TOP = 5


@router.get("/overview")
def overview(
    request: Request,
    period: str = Query("all", pattern="^(" + "|".join(PERIODS) + ")$"),
    map: str | None = Query(None, pattern=MAP_PATTERN),
    mode: str | None = Query(None, pattern=MODE_PATTERN),
    min_games: int = Query(10, ge=1, le=100_000),
):
    """Stat cards (B4): the top OVERVIEW_TOP of every replay stat for one filter set, from the one aggregate scan the
    boards share. Loadout (needs gear picks) and achievements (career-wide, ignores the filters) keep their own boards."""
    v = visibility.view(request)
    params = (period, map, mode, min_games, v)
    return cached_response(request, "leaderboard-overview", params, lambda: _overview(request, *params))


def _overview(request, period, map, mode, min_games, v: visibility.View):
    wl = not v.everything
    with request.app.state.sessionmaker() as db:
        hidden = visibility.hidden_player_ids(db, v)
        rows = _aggregate_rows(db, request, period, map, None, mode=mode)
        boards = []
        order = list(dict.fromkeys(GROUPS.values()))
        for key, (label, higher, value_of) in sorted(STATS.items(), key=lambda kv: order.index(GROUPS[kv[0]])):
            if key in WIN_LOSS_STATS and not wl:
                continue
            games_of = GAMES_OF.get(key, lambda r: r.games)
            enough = ((r.player_id, games, value_of(r)) for r in rows if (games := games_of(r)) >= min_games
                      and not (key in WIN_LOSS_STATS and r.player_id in hidden))
            values = [v for v in enough if v[2] is not None]
            boards.append((key, label, higher, heapq.nsmallest(OVERVIEW_TOP, values, key=_order(higher)), len(values)))
        ids = {pid for _, _, _, top, _ in boards for pid, _, _ in top}
        people = {pid: (name, user_id) for pid, name, user_id in
                  db.execute(select(Player.id, Player.name, Player.user_id).where(Player.id.in_(ids)))} if ids else {}
    return {"period": period, "map": map, "mode": mode, "min_games": min_games, "boards": [
        {"stat": key, "label": label, "group": GROUPS[key], "hint": HINTS.get(key, ""), "higher_is_better": higher,
         "total": total,
         "items": [{"rank": i + 1, "user_id": people[pid][1], "name": people[pid][0], "games": games, "value": value}
                   for i, (pid, games, value) in enumerate(top)]}
        for key, label, higher, top, total in boards]}


RECORDS_TOP = 10
RECORD_SCAN = 400  # best single-match rows read per record before keeping each player's best one
_METRES = MatchPlayer.speed_sum / func.nullif(Match.frame_rate_hz, 0)
_IN_BOUNDS_S = MatchPlayer.frames_in_bounds / func.nullif(Match.frame_rate_hz, 0)
# record -> (label, unit for the page, value expression, needs a minute in the play area: rates over a few seconds mislead)
RECORDS = {
    "top_speed": ("Top speed", "speed", MatchPlayer.top_speed, False),
    "distance": ("Distance in one match", "metres", _METRES, False),
    "avg_speed": ("Average speed in one match", "speed",
                  MatchPlayer.speed_sum / func.nullif(MatchPlayer.frames_in_bounds, 0), True),
    "payload_push_s": ("Push time in one match", "seconds", MatchPlayer.payload_push_s, False),
    "payload_block_s": ("Block time in one match", "seconds", MatchPlayer.payload_block_s, False),
    "pct_upside_down": ("Time inverted in one match", "share",
                        MatchPlayer.frames_upside_down * 1.0 / func.nullif(MatchPlayer.frames_in_bounds, 0), True),
    "emote_count": ("Emotes in one match", "count", MatchPlayer.emote_count, False),
}
_DIGITS = {"share": 4, "speed": 2, "metres": 0, "seconds": 1, "count": 0}


@router.get("/records")
def records(
    request: Request,
    period: str = Query("all", pattern="^(" + "|".join(PERIODS) + ")$"),
    map: str | None = Query(None, pattern=MAP_PATTERN),
    mode: str | None = Query(None, pattern=MODE_PATTERN),
):
    """Records (B2): the best single matches, each player's best one only, with the match to open. Counted games only
    (stats/quality.py) while that rule is on: short or lopsided games are where glitches and empty-server farming live."""
    params = (period, map, mode)
    return cached_response(request, "leaderboard-records", params, lambda: _records(request, *params))


def _records(request, period, map, mode):
    where = [_where(period, map, None, mode=mode)]
    if request.app.state.settings.counted_stats:
        where.append(Match.counted_for_stats == 1)
    found = []
    with request.app.state.sessionmaker() as db:
        for key, (label, unit, expr, needs_minute) in RECORDS.items():
            conditions = [*where, expr.is_not(None), expr > 0]
            if needs_minute:
                conditions.append(_IN_BOUNDS_S >= 60)
            rows = db.execute(
                select(MatchPlayer.player_id, MatchPlayer.match_id, expr.label("value"), Match.map, Match.started_at)
                .join(Match, Match.id == MatchPlayer.match_id).where(and_(*conditions))
                .order_by(expr.desc(), Match.started_at).limit(RECORD_SCAN)
            ).all()
            best, seen = [], set()
            for r in rows:  # each player's best match only, so one player cannot fill a card
                if r.player_id not in seen:
                    seen.add(r.player_id)
                    best.append(r)
                    if len(best) == RECORDS_TOP:
                        break
            found.append((key, label, unit, best))
        ids = {r.player_id for _, _, _, best in found for r in best}
        people = {pid: (name, user_id) for pid, name, user_id in
                  db.execute(select(Player.id, Player.name, Player.user_id).where(Player.id.in_(ids)))} if ids else {}

    def value(unit, v):
        return round(float(v), _DIGITS[unit]) if _DIGITS[unit] else int(round(float(v)))

    return {"period": period, "map": map, "mode": mode, "records": [
        {"key": key, "label": label, "unit": unit, "items": [
            {"rank": i + 1, "user_id": people[r.player_id][1], "name": people[r.player_id][0], "value": value(unit, r.value),
             "match_id": r.match_id, "map": r.map, "started_at": r.started_at}
            for i, r in enumerate(best)]}
        for key, label, unit, best in found]}
