"""Stored counts -> display stats (DataModel.MD "Derived"). Shared by match and player endpoints."""

from datetime import date, datetime, timedelta

from ..cache import Window
from ..gear import ORDNANCES, TACMODS, WEAPONS, lookup
from ..models import Match


def ratio(numerator: float | None, denominator: float | None, digits: int = 4) -> float | None:
    return round(numerator / denominator, digits) if numerator is not None and denominator else None


def dominant_arm(left: int, right: int) -> str | None:
    if not left and not right:
        return None
    return "Right" if right >= left else "Left"


def gear(code: str, table) -> dict:
    g = lookup(table, code)
    return {"code": code, "name": g.display_name, "cut": g.cut}


def loadout(weapon: str, tacmod: str, ordnance: str, frames: int, total: int) -> dict:
    return {
        "weapon": gear(weapon, WEAPONS),
        "tacmod": gear(tacmod, TACMODS),
        "ordnance": gear(ordnance, ORDNANCES),
        "frames": frames,
        "share": ratio(frames, total),
    }


def match_summary(m: Match, player_count: int | None = None) -> dict:
    return {
        "id": m.id,
        "replay_id": m.replay_id,
        "session_id": m.session_id,
        "map": m.map,
        "mode": m.mode,
        "started_at": m.started_at,
        "duration_s": m.duration_s,
        "blue_rounds": m.blue_rounds,
        "orange_rounds": m.orange_rounds,
        "final_payload_checkpoint": m.final_payload_checkpoint,
        "attacking_team": m.attacking_team,
        "winner": m.winner,
        "player_count": player_count,
    }


PERIODS = ("day", "week", "month", "all")
# Filters only take values that exist: every distinct value is its own cached answer and a full scan to build, so free
# text would let anyone keep the server busy and push useful answers out of the cache (security review 2026-11-01).
MAP_PATTERN = "^(combustion|dyson|fission|surge)$"
MODE_PATTERN = "^(payload|capture_point)$"
ID_MAX = 32  # user ids (digits, < 21) and similar keys
TEXT_MAX = 64  # name searches


ROLLING = {"day": timedelta(hours=24), "7d": timedelta(days=7)}  # periods counted back from now, not from a calendar date


def period_start(period: str, today: date | None = None) -> str | None:
    """Period start in recorder-local time (D17), as an ISO prefix comparable to started_at. "day" and "7d" are not
    calendar periods: the last 24 hours (user 2026-11-30: "anything that is today should be last 24 hours"; was from
    midnight) and the last 7 x 24 hours (the home page "This week", user 2026-11-30), to the second. Week and month
    are calendar periods: from Monday, from the 1st."""
    if period in ROLLING:
        return (datetime.now() - ROLLING[period]).isoformat(timespec="seconds")
    today = today or datetime.now().date()
    if period == "week":
        start = today - timedelta(days=today.weekday())
    elif period == "month":
        start = today.replace(day=1)
    else:
        return None
    return start.isoformat()


def window_key(period: str) -> str:
    """Goes into the cache key of answers counted over a rolling period: the window moves every hour even when no new
    match comes in (cached answers are otherwise only rebuilt for new data, or at midnight). "" for the others."""
    return Window(datetime.now().strftime("%Y-%m-%dT%H")) if period in ROLLING else ""  # a Window: the hour before's answer is sent while this hour's is built (cache._key)
