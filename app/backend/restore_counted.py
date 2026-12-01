"""Put back counted matches that were wiped (user, 2026-11-30): until then anyone seen as a spectator or moderator lost
every match counted for them (a Combat Mega Prize went from 24 to 3). The lost rows were taken from the NAS snapshots
into `restore-counted.json`, laid beside the database. It is read once at start, then renamed to `.done`. Only rows that
are missing are added, so reading it twice changes nothing.

The snapshots are a day apart, so the file can also ask for every valid Echo Combat game since a time from the match
reports (user, 2026-11-30: "all valid games from the Mega Prize Start time/date"): public (by its replay), 4+ minutes
present, 2+ per team for half of the match, not already counted for any of the player's accounts. A report's player is
matched to their accounts through merged player ids too; without a link, by the one account of the same name, and only if
that account was counted in one of this player's report games.

{"<counted table>": {"rows": [{match_id, user_id, counted_at, ...}], "players": [{user_id, username, ...}]},
 "combat_reports_since": "2026-11-27T21:20"}"""

import json
import logging
from collections import Counter
from datetime import datetime
from pathlib import Path

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from .achievements import FULL_GAME_S
from .arena import COMBAT_MIN_TEAM
from .counted_journal import put_back
from .models import (ArenaCounted, ArenaPlayer, CombatMatch, CombatPlayer, Match, NakamaAccount, NakamaCombatCounted,
                     NakamaCombatPlayer, PlayerAlias)

FILE = "restore-counted.json"
TABLES = ((ArenaCounted, ArenaPlayer), (NakamaCombatCounted, NakamaCombatPlayer))
log = logging.getLogger("uvicorn.error")


def _from_reports(db: Session, since: str) -> int:
    main = dict(db.execute(select(PlayerAlias.alias_user_id, PlayerAlias.main_user_id)).tuples())  # merged player ids
    accounts: dict[str, list] = {}  # main player id -> their Nakama accounts, the latest seen last
    names: dict[str, list] = {}
    for acc in db.scalars(select(NakamaAccount).order_by(NakamaAccount.last_seen_at)):
        for key in {main.get(k, k) for k in (acc.replay_user_id, acc.discord_id) if k}:
            accounts.setdefault(key, []).append(acc)
        for name in {n.lower() for n in (acc.username, acc.display_name) if n}:
            names.setdefault(name, []).append(acc)
    have = {(m.split(".")[0].upper(), u) for m, u in db.execute(select(NakamaCombatCounted.match_id, NakamaCombatCounted.user_id))}
    public = {s.upper() for s in db.scalars(select(Match.session_id).where(Match.started_at >= since, Match.private_match.is_(False)))}
    matches = db.scalars(select(CombatMatch).where(CombatMatch.started_at >= since).order_by(CombatMatch.started_at)).all()
    for player_id, name, session in db.execute(select(CombatPlayer.user_id, CombatPlayer.name, CombatMatch.session_id)
                                               .join(CombatMatch, CombatMatch.id == CombatPlayer.match_id)
                                               .where(CombatMatch.started_at >= since)).all():
        key = main.get(player_id, player_id)
        same = names.get((name or "").lower(), [])
        if key not in accounts and len(same) == 1 and ((session or "").upper(), same[0].user_id) in have:
            accounts[key] = same
    added = 0
    for match in matches:
        session = (match.session_id or "").upper()
        if session not in public:
            continue
        players = db.scalars(select(CombatPlayer).where(CombatPlayer.match_id == match.id)).all()
        teams = Counter(p.team for p in players if (p.present_s or 0) >= 0.5 * match.duration_s)
        if teams["blue"] < COMBAT_MIN_TEAM or teams["orange"] < COMBAT_MIN_TEAM:
            continue
        ended = datetime.fromisoformat(match.ended_at or match.started_at)
        for p in players:
            own = accounts.get(main.get(p.user_id, p.user_id))
            if not own or (p.present_s or 0) < FULL_GAME_S or any((session, a.user_id) in have for a in own):
                continue
            acc = own[-1]
            total = db.get(NakamaCombatPlayer, acc.user_id)
            if total is None:
                total = NakamaCombatPlayer(user_id=acc.user_id, username=acc.username, display_name=acc.display_name,
                                           discord_id=acc.discord_id, matches=0, last_match_at=ended.isoformat(timespec="seconds"))
                db.add(total)
            db.add(NakamaCombatCounted(match_id=session.lower(), user_id=acc.user_id, counted_at=ended.timestamp(), present_s=p.present_s))
            total.matches += 1
            have.add((session, acc.user_id))
            db.flush()
            added += 1
    return added


def restore(engine: Engine, folder: Path) -> int:
    """Returns how many counted matches were put back."""
    path = folder / FILE
    if not path.is_file():
        return 0
    data = json.loads(path.read_text(encoding="utf-8"))
    added = 0
    with Session(engine) as db:
        for counted, player in TABLES:
            part = data.get(counted.__tablename__) or {}
            known = {p["user_id"]: p for p in part.get("players", [])}
            for row in part.get("rows", []):
                added += put_back(db, counted, player, row, known.get(row["user_id"]))
        if data.get("combat_reports_since"):
            added += _from_reports(db, data["combat_reports_since"])
        db.commit()
    path.replace(path.with_name(FILE + ".done"))
    log.warning("restored %d wiped Mega Prize matches from %s", added, FILE)
    return added
