"""Put back counted matches that were wiped (user, 2026-11-30): until then anyone seen as a spectator or moderator lost
every match counted for them (a Combat Mega Prize went from 24 to 3). The lost rows were taken from the NAS snapshots
into `restore-counted.json`, laid beside the database. It is read once at start, then renamed to `.done`. Only rows that
are missing are added, so reading it twice changes nothing.

The snapshots are a day apart, so the file can also ask for every valid Echo Combat game since a time (user, 2026-11-30:
"all valid games from the Mega Prize Start time/date"), from the match reports and replays: combat_check.py.

{"<counted table>": {"rows": [{match_id, user_id, counted_at, ...}], "players": [{user_id, username, ...}]},
 "combat_reports_since": "2026-11-27T21:20"}"""

import json
import logging
from pathlib import Path

from sqlalchemy import Engine
from sqlalchemy.orm import Session

from .combat_check import add_missing
from .counted_journal import put_back
from .models import ArenaCounted, ArenaPlayer, NakamaCombatCounted, NakamaCombatPlayer

FILE = "restore-counted.json"
TABLES = ((ArenaCounted, ArenaPlayer), (NakamaCombatCounted, NakamaCombatPlayer))
log = logging.getLogger("uvicorn.error")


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
            added += len(add_missing(db, data["combat_reports_since"]))
        db.commit()
    path.replace(path.with_name(FILE + ".done"))
    log.warning("restored %d wiped Mega Prize matches from %s", added, FILE)
    return added
