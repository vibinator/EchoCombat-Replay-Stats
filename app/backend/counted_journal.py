"""A second copy of every counted Mega Prize match, outside the database (user, 2026-11-30: "ensure Arena data is always
recovered, never wipe anything"). Arena has no match reports, so a lost row could not be worked out again.

`counted-journal.jsonl` beside the database, one line per counted (match, player), only ever added to. Each start puts
back into the database whatever the journal has and the database lacks (rows deleted, or the whole database file gone),
then adds to the journal whatever it lacks (counted before it existed, or restored)."""

import json
import logging
import os
import re
from pathlib import Path

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from .models import ArenaCounted, ArenaPlayer, NakamaCombatCounted, NakamaCombatPlayer

FILE = "counted-journal.jsonl"
TABLES = ((ArenaCounted, ArenaPlayer), (NakamaCombatCounted, NakamaCombatPlayer))
log = logging.getLogger("uvicorn.error")
# a line as append() writes it: its key can be taken without parsing it (every start reads the whole journal)
KEY = re.compile(r'\{"table": "(\w+)", "row": \{"match_id": "([^"\\]+)", "user_id": "([^"\\]+)", ')
KEY_PART = re.compile(rb'\{"table": "(\w+", "row": \{"match_id": "[^"\\]+", "user_id": "[^"\\]+)", ')  # the same in one piece: _same()


def _data(row) -> dict:
    return {c.name: getattr(row, c.name) for c in row.__table__.columns}


def append(folder: Path, pairs) -> None:
    """pairs: (counted row, player row). On disk before returning. A journal that cannot be written never stops the
    counting: the row is in the database and the next start adds it."""
    lines = [json.dumps({"table": counted.__tablename__, "row": _data(counted), "player": _data(player)}) for counted, player in pairs]
    if not lines:
        return
    try:
        with open(folder / FILE, "ab+") as f:
            if f.seek(0, os.SEEK_END):  # a line cut off by a power cut must not swallow the next one
                f.seek(-1, os.SEEK_END)
                if f.read(1) != b"\n":
                    f.write(b"\n")
            f.write(("\n".join(lines) + "\n").encode("utf-8"))
            f.flush()
            os.fsync(f.fileno())
    except OSError as e:
        log.warning("counted-match journal not written (%s)", e)


def read(folder: Path) -> dict:
    """{table: {(match id, user id): line}}; lines that are not whole are skipped."""
    out: dict[str, dict] = {counted.__tablename__: {} for counted, _ in TABLES}
    try:
        with open(folder / FILE, encoding="utf-8", errors="replace") as f:
            for line in f:
                key = KEY.match(line)
                if key and key[1] in out and line.rstrip().endswith("}}"):
                    out[key[1]][(key[2], key[3])] = line
    except FileNotFoundError:
        pass
    return out


def put_back(db: Session, counted, player, row: dict, who: dict | None) -> bool:
    """Add one counted match and raise the player's total, unless it is already there."""
    if db.get(counted, (row["match_id"], row["user_id"])) is not None:
        return False
    total = db.get(player, row["user_id"])
    if total is None:  # the player's row is gone too
        total = player(**{c.name: who[c.name] for c in player.__table__.columns if c.name in who and c.name != "matches"}, matches=0)
        db.add(total)
    db.add(counted(**{c.name: row[c.name] for c in counted.__table__.columns if c.name in row}))
    total.matches += 1
    db.flush()
    return True


def _same(db: Session, folder: Path) -> bool:
    """Do the journal and the database hold the same counted matches? At nearly every start they do, and there is nothing to
    put back or to add. Compares only the keys, as they are written in the journal (SQLite puts its own together the same
    way): 0.3 s for 162,000 on the dev PC; sync() without it took 0.7 s of every start, before the site could answer."""
    whole, cut = set(), set()  # cut: a line that is not whole; what it was about must be there too
    try:
        with open(folder / FILE, "rb", buffering=1 << 20) as f:
            for line in f:
                if key := KEY_PART.match(line):
                    (whole if line.endswith(b"}}\n") else cut).add(key[1])
    except FileNotFoundError:
        return False
    keys = " UNION ALL ".join(
        f"""SELECT CAST('{table}", "row": {{"match_id": "' || match_id || '", "user_id": "' || user_id AS BLOB) FROM {table}"""
        for table in (counted.__tablename__ for counted, _ in TABLES))
    have = {key for key, in db.connection().connection.cursor().execute(keys)}
    return whole == have and cut <= have


def sync(engine: Engine, folder: Path) -> int:
    """Returns how many counted matches the database got back from the journal."""
    with Session(engine) as db:
        if _same(db, folder):
            return 0
    journal = read(folder)
    back = 0
    missing = []
    with Session(engine) as db:
        for counted, player in TABLES:
            entries = journal[counted.__tablename__]
            have = {(m, u) for m, u in db.execute(select(counted.match_id, counted.user_id))}
            for key, line in entries.items():
                if key not in have:  # rare: only then is the line parsed
                    try:
                        entry = json.loads(line)
                        back += put_back(db, counted, player, entry["row"], entry["player"])
                    except (ValueError, KeyError, TypeError):
                        log.warning("%s: unreadable line for %s skipped", FILE, key)
            new = have - entries.keys()
            if new:
                players = {p.user_id: p for p in db.scalars(select(player))}
                missing += [(row, players[row.user_id]) for row in db.scalars(select(counted))
                            if (row.match_id, row.user_id) in new and row.user_id in players]
        append(folder, missing)
        db.commit()
    if back:
        log.warning("%d counted Mega Prize matches were missing from the database and came back from %s", back, FILE)
    return back
