"""MatchStats -> database rows. Callers commit, so a match is stored completely or not at all."""

import json
from collections import Counter
from dataclasses import replace
from datetime import datetime

from sqlalchemy import delete, insert, select
from sqlalchemy.orm import Session

from parser import ReplayMeta

from . import duplicates, gear_fill
from .aliases import alias_map
from .models import Event, Match, MatchPlayer, MatchPlayerLoadout, Player
from .stats import MatchStats, PlayerStats, quality


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="milliseconds")


def _delete_rows(db: Session, replay_id: int) -> list[str]:
    """Returns the session of the match that was there: its other copies are to be looked at again by the caller."""
    sessions = db.scalars(select(Match.session_id).where(Match.replay_id == replay_id)).all()
    db.execute(delete(Match).where(Match.replay_id == replay_id))
    return list(sessions)


def delete_match(db: Session, replay_id: int) -> None:
    """Remove a replay's derived rows (cascades to match_players, loadouts, events). Players are kept."""
    duplicates.refresh(db, _delete_rows(db, replay_id))  # another copy of the match may count now


def _upsert_players(db: Session, players: list[PlayerStats], seen_at: str) -> dict[str, int]:
    """EchoVR user id -> player row id, for everybody in the match with one query."""
    rows = {r.user_id: r for r in db.scalars(select(Player).where(Player.user_id.in_([p.user_id for p in players])))}
    for p in players:
        player = rows.get(p.user_id)
        if player is None:
            player = rows[p.user_id] = Player(user_id=p.user_id, name=p.name, first_seen_at=seen_at, last_seen_at=seen_at)
            db.add(player)
        else:
            player.first_seen_at = min(player.first_seen_at, seen_at)
            if seen_at >= player.last_seen_at:
                player.last_seen_at, player.name = seen_at, p.name
    db.flush()
    return {user_id: r.id for user_id, r in rows.items()}


def _insert(db: Session, model, rows: list[dict]) -> None:
    """Plain rows, all in one statement. As one object per row they were most of the time a match takes to save, with the
    database locked for every other writer (2026-12-19, a replay read again: 20 ms, now 8, on the dev PC)."""
    if rows:
        db.execute(insert(model.__table__), rows)


def save_match(db: Session, replay_id: int, meta: ReplayMeta, stats: MatchStats, has_tracks: bool = False) -> Match:
    """Replaces the match this replay had."""
    gear_fill.at_save(stats, meta.session_id, replay_id)  # here, not in stats.finish: a remote PC's results (api/remote_worker.py) come this way too
    sessions = _delete_rows(db, replay_id)
    started_at = _iso(stats.started_at)
    match = Match(
        replay_id=replay_id,
        session_id=meta.session_id,
        map_code=meta.map_code,
        map=stats.map,
        mode=stats.mode,
        private_match=meta.private_match,
        tournament_match=meta.tournament_match,
        recorded_by=meta.client_name,
        started_at=started_at,
        ended_at=_iso(stats.ended_at),
        duration_s=stats.duration_s,
        frame_count=stats.frame_count,
        frame_rate_hz=stats.frame_rate_hz,
        blue_rounds=stats.blue_rounds,
        orange_rounds=stats.orange_rounds,
        final_blue_points=stats.final_blue_points,
        final_orange_points=stats.final_orange_points,
        final_payload_checkpoint=stats.final_payload_checkpoint,
        final_payload_distance=stats.final_payload_distance,
        contested_s=stats.contested_s,
        winner=stats.winner,
        has_tracks=has_tracks,
        attacking_team=stats.attacking_team,
        final_game_timer=stats.final_game_timer,
        blue_capture_s=stats.blue_capture_s,
        orange_capture_s=stats.orange_capture_s,
        counted_for_stats=int(quality.counted_for_stats(stats.duration_s, stats.players)),
    )
    db.add(match)
    db.flush()

    aliases = alias_map(db)
    ids_per_main = Counter(aliases.get(q.user_id, q.user_id) for q in stats.players)
    players = []
    for p in stats.players:
        main_id = aliases.get(p.user_id, p.user_id)
        # merged (D34); two ids of the same person in one match (main + alias, or two aliases) stay separate
        players.append(replace(p, user_id=main_id) if main_id != p.user_id and ids_per_main[main_id] == 1 else p)
    player_ids = _upsert_players(db, players, started_at)
    _insert(db, MatchPlayer, [
        {"match_id": match.id, "player_id": player_ids[p.user_id]}
        | {k: v for k, v in vars(p).items() if k not in ("user_id", "loadouts")} for p in players])
    _insert(db, MatchPlayerLoadout, [
        {"match_id": match.id, "player_id": player_ids[p.user_id], "weapon": weapon, "tacmod": tacmod,
         "ordnance": ordnance, "frames": frames}
        for p in players for (weapon, tacmod, ordnance), frames in p.loadouts.items()])
    _insert(db, Event, [
        {"match_id": match.id, "frame": e.frame, "t_s": e.t_s, "type": e.type,
         "player_id": (player_ids.get(e.user_id) or player_ids.get(aliases.get(e.user_id, e.user_id)))
         if e.user_id else None, "team": e.team, "data": json.dumps(e.data) if e.data is not None else None}
        for e in stats.events])
    duplicates.refresh(db, [*sessions, match.session_id])
    return match
