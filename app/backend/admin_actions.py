"""Everything that changes data. The website is read-only (user, 2026-10-30): these run from the admin console
(app/admin_console.py), on the database directly. Each function validates, writes and commits; AdminError carries
a message for the person. Replays they queue go to the front of the worker's queue (priority_replays) and are
picked up by a running server within seconds, otherwise on its next start."""

from datetime import date, datetime

from sqlalchemy import and_, delete, insert, or_, select, update
from sqlalchemy.orm import Session, sessionmaker

from . import aliases
from .cache import bump_generation
from .config import Settings
from .db import utcnow
from .models import AggressiveRepair, AppSetting, ChallengePin, ConsoleLog, HiddenReplay, Match, Player, PlayerAlias, PriorityReplay, RepairRequest, Replay

REPAIRABLE = ("corrupt", "incomplete", "internal", "crashed")  # not: unsupported (not Combat), unreadable (I/O)
# Aggressive repair (D36b) only for broken replay data, after repair mode failed: not "internal" (a bug in the app)
AGGRESSIVE_REPAIRABLE = ("corrupt", "incomplete", "crashed")
WINDOW_KEYS = ("challenge_start", "challenge_end")
MEGA_WINDOW_KEYS = ("mega_start", "mega_end")  # the Mega Prizes' own period (user, 2026-11-05)
# Discord ids, comma-separated, per permission (D41, D42, D45; Permissions page, user 2026-10-30): "<permission>" =
# role ids, "<permission>_user" = people's user ids. preview = achievements before the launch, admin = the Admin
# tab, console = the Console and Permissions pages, cloud_view / cloud_edit = Open Cloud (cloud.py: download / also
# change files). ECHOVR_DISCORD_PREVIEW_ROLES (YAML) adds fixed console ids.
SITE_PERMISSIONS = ("admin", "console", "preview")  # set by console users (Console > Permissions)
CLOUD_PERMISSIONS = ("cloud_view", "cloud_edit", "cloud_admin")  # set by Cloud admins on the Cloud page: the Cloud is
# separate from the Console (user, 2026-11-16)
PERMISSIONS = SITE_PERMISSIONS + CLOUD_PERMISSIONS
ROLE_KEYS = {"preview": "discord_preview_roles", "admin": "discord_admin_roles", "admin_user": "discord_admin_users",
             "preview_user": "discord_preview_users", "console": "discord_console_roles",
             "console_user": "discord_console_users", "cloud_view": "discord_cloud_view_roles",
             "cloud_view_user": "discord_cloud_view_users", "cloud_edit": "discord_cloud_edit_roles",
             "cloud_edit_user": "discord_cloud_edit_users", "cloud_admin": "discord_cloud_admin_roles",
             "cloud_admin_user": "discord_cloud_admin_users"}
ROLE_LABELS = {"preview": "a preview role", "admin": "an admin role", "admin_user": "an admin user",
               "preview_user": "a preview user", "console": "a console role", "console_user": "a console user",
               "cloud_view": "a cloud view role", "cloud_view_user": "a cloud view user",
               "cloud_edit": "a cloud edit role", "cloud_edit_user": "a cloud edit user",
               "cloud_admin": "a cloud admin role", "cloud_admin_user": "a cloud admin user"}


class AdminError(Exception):
    pass


# --- queries shared with the read-only API --------------------------------------------------------

def hidden_failure():
    """Failed replays hidden by an admin (a hidden file that later imports fine shows again)."""
    return and_(Replay.status == "failed", Replay.source_path.in_(select(HiddenReplay.source_path)))


def unrepairable():
    """Failed, and repair cannot help: not a repairable error, or every repair mode left for it was tried (repair, then
    aggressive repair for broken data)."""
    repaired = Replay.source_path.in_(select(RepairRequest.source_path))
    return and_(Replay.status == "failed", or_(
        Replay.error_code.is_(None), Replay.error_code.not_in(REPAIRABLE),
        and_(repaired, Replay.error_code.not_in(AGGRESSIVE_REPAIRABLE)),
        and_(repaired, Replay.source_path.in_(select(AggressiveRepair.source_path))),
    ))


# --- queue ---------------------------------------------------------------------------------------

def prioritise(db: Session, replay_ids) -> None:
    """Process these before the backlog (the worker reads priority_replays first). Caller commits."""
    # one statement: undoing the merge of a regular queues 12,000, and one by one the database stayed locked for 4.5 s
    if rows := [{"replay_id": rid} for rid in sorted(set(replay_ids))]:
        db.execute(insert(PriorityReplay.__table__).prefix_with("OR IGNORE"), rows)


def _replay(db: Session, replay_id: int) -> Replay:
    replay = db.get(Replay, replay_id)
    if replay is None:
        raise AdminError(f"Replay {replay_id} not found")
    if replay.status in ("queued", "processing"):
        raise AdminError(f"{replay.source_path} is already queued or processing")
    return replay


def reprocess(db: Session, replay_id: int) -> Replay:
    """Read the file again (e.g. after a fix in the app)."""
    replay = _replay(db, replay_id)
    replay.status = "queued"
    prioritise(db, [replay.id])
    db.commit()
    return replay


def _request_repair(db: Session, replay: Replay) -> None:
    db.merge(RepairRequest(source_path=replay.source_path, requested_at=utcnow()))
    replay.status = "queued"


def repair(db: Session, replay_id: int) -> Replay:
    """Re-process a failed replay in repair (salvage) mode (D36): recover every readable frame. Reads the
    original only; the share is never written to. The match is marked as repaired."""
    replay = _replay(db, replay_id)
    if replay.error_code not in REPAIRABLE:
        raise AdminError("Only damaged or incomplete replays can be repaired" if replay.error_code
                         else "This replay was processed successfully")
    _request_repair(db, replay)
    prioritise(db, [replay.id])
    db.commit()
    return replay


def repairable_failures(db: Session) -> list[Replay]:
    """Damaged / incomplete replays not tried in repair mode yet (and not hidden)."""
    return db.scalars(select(Replay).where(
        Replay.status == "failed", Replay.error_code.in_(REPAIRABLE), ~hidden_failure(),
        Replay.source_path.not_in(select(RepairRequest.source_path)),
    )).all()


def repair_all_failed(db: Session) -> list[int]:
    failed = repairable_failures(db)
    for replay in failed:
        _request_repair(db, replay)
    prioritise(db, [r.id for r in failed])
    db.commit()
    return [r.id for r in failed]


def repair_aggressive(db: Session, replay_id: int) -> Replay:
    """Re-process a failed replay in aggressive repair mode (D36b): for broken replay data that repair mode could
    not fix. Rebuilds wiped zip headers, takes damaged parts from the zip's second copy of the frames and keeps
    every frame that reads correctly; nothing is guessed. Reads the original only; the share is never written to."""
    replay = _replay(db, replay_id)
    if replay.status != "failed" or replay.error_code not in AGGRESSIVE_REPAIRABLE:
        raise AdminError("Only failed replays with damaged or incomplete data can be repaired aggressively"
                         if replay.status == "failed" else "This replay was processed successfully")
    _request_aggressive(db, replay)
    prioritise(db, [replay.id])
    db.commit()
    return replay


def _request_aggressive(db: Session, replay: Replay) -> None:
    now = utcnow()
    db.merge(RepairRequest(source_path=replay.source_path, requested_at=now))
    db.merge(AggressiveRepair(source_path=replay.source_path, requested_at=now))
    replay.status = "queued"


def aggressive_failures(db: Session) -> list[Replay]:
    """Broken replays that repair mode did not fix, not tried in aggressive mode yet (and not hidden)."""
    return db.scalars(select(Replay).where(
        Replay.status == "failed", Replay.error_code.in_(AGGRESSIVE_REPAIRABLE), ~hidden_failure(),
        Replay.source_path.in_(select(RepairRequest.source_path)),
        Replay.source_path.not_in(select(AggressiveRepair.source_path)),
    )).all()


def repair_aggressive_all_failed(db: Session) -> list[int]:
    failed = aggressive_failures(db)
    for replay in failed:
        _request_aggressive(db, replay)
    prioritise(db, [r.id for r in failed])
    db.commit()
    return [r.id for r in failed]


def reprocess_all(db: Session) -> int:
    """Queue every finished replay (done and failed) to be read again. Results already on the website stay until
    each replay is replaced; nothing is deleted first. Not prioritised: it is the whole archive."""
    n = db.execute(update(Replay).where(Replay.status.in_(("done", "failed"))).values(status="queued")).rowcount
    db.commit()
    return n


def queue_missing(db: Session) -> dict[str, int]:
    """Queue replays that never produced a match: finished without one, or failed only because the file could not be
    read (network / locked). Already queued or processing replays are left alone and every replay is queued once
    (source_path is unique), so running this twice never doubles the work. Prioritised: it is only the gap."""
    no_match = Replay.id.not_in(select(Match.replay_id))
    rows = db.scalars(select(Replay).where(or_(
        and_(Replay.status == "done", no_match),
        and_(Replay.status == "failed", Replay.error_code == "unreadable", ~hidden_failure()),
    ))).all()
    counts = {"done": 0, "failed": 0}
    for r in rows:
        counts[r.status] += 1
        r.status = "queued"
    prioritise(db, [r.id for r in rows])
    db.commit()
    return {"no_match": counts["done"], "unreadable": counts["failed"]}


def scan(sessions: sessionmaker, settings: Settings):
    """Look for new / changed files in the share now (the server also does this every few minutes)."""
    from .scanner import ScanState, scan_once

    state = ScanState()
    scan_once(sessions, settings, state)
    return state


# --- hidden replays ------------------------------------------------------------------------------

def missing_replays(db: Session, settings: Settings) -> list[Replay]:
    """Replay rows whose file is no longer under the replay folder: moved, deleted, or left behind when
    ECHOVR_REPLAY_SOURCE changed (paths are relative to it, so every file was discovered again under the new root,
    Review BUG-2). Raises AdminError when the folder itself is not reachable: an offline share must never look like
    every file is gone."""
    root = settings.source_dir
    if not root.is_dir():
        raise AdminError(f"The replay folder {root} is not reachable: nothing is forgotten while it is offline")
    return [r for r in db.scalars(select(Replay).order_by(Replay.source_mtime.desc())) if not (root / r.source_path).is_file()]


def forget_missing(db: Session, settings: Settings) -> int:
    """Deletes the rows of missing files, with their matches (cascade; players stay). The same match recorded under
    its new path keeps showing. Returns how many were forgotten."""
    rows = missing_replays(db, settings)
    ids = [r.id for r in rows]
    for chunk in (ids[i:i + 500] for i in range(0, len(ids), 500)):
        db.execute(delete(PriorityReplay).where(PriorityReplay.replay_id.in_(chunk)))
        db.execute(delete(Match).where(Match.replay_id.in_(chunk)))
        db.execute(delete(Replay).where(Replay.id.in_(chunk)))
    db.commit()
    if ids:
        from . import duplicates  # the counted copy of a session may have been one of them
        duplicates.refresh_all(sessionmaker(db.get_bind()))
        bump_generation()
    return len(ids)


def hide_unrepairable(db: Session) -> list[str]:
    paths = db.scalars(select(Replay.source_path).where(unrepairable(), ~hidden_failure())).all()
    if paths:
        now = utcnow()
        db.execute(insert(HiddenReplay.__table__).prefix_with("OR REPLACE"),
                   [{"source_path": path, "hidden_at": now} for path in paths])
    db.commit()
    return list(paths)


def unhide(db: Session, paths: list[str] | None) -> int:
    """Show these hidden replays again; None = all."""
    query = delete(HiddenReplay)
    if paths is not None:
        missing = set(paths) - set(db.scalars(select(HiddenReplay.source_path).where(HiddenReplay.source_path.in_(paths))))
        if missing:
            raise AdminError(f"Not hidden: {', '.join(sorted(missing))} (use the path exactly as listed)")
        query = query.where(HiddenReplay.source_path.in_(paths))
    n = db.execute(query).rowcount
    db.commit()
    return n


# --- players -------------------------------------------------------------------------------------

def newest_seen(db: Session, user_ids: list[str]) -> str:
    """The record seen most recently (Player.last_seen_at); a tie keeps the first one given. The record kept by a merge
    (user, 2026-11-27: "the master record should always be the most recent seen account")."""
    seen = dict(db.execute(select(Player.user_id, Player.last_seen_at).where(Player.user_id.in_(user_ids))).all())
    return max(user_ids, key=lambda u: (seen.get(u) or "", -user_ids.index(u)))


def group_main(db: Session, user_id: str) -> str:
    """The main record of the merge this record is in (itself when it is not merged into another)."""
    row = db.get(PlayerAlias, user_id)
    return row.main_user_id if row is not None else user_id


def merge_players(db: Session, main: str, others: list[str]) -> aliases.MergeResult:
    """Merge these records (D34: same person, several player ids). The one seen most recently is kept as the main
    record, whichever was named as main (user, 2026-11-27); `result.main` says which. Most matches are updated at once;
    the result also lists the replays re-queued (ones where several of the player's ids played together)."""
    others = [u for u in dict.fromkeys(others) if u and u != main]
    if not others:
        raise AdminError("Choose at least one other player")
    if db.scalar(select(Player).where(Player.user_id == main)) is None:
        raise AdminError(f"Player {main} not found")
    unknown = set(others) - set(db.scalars(select(Player.user_id).where(Player.user_id.in_(others))))
    if unknown:
        raise AdminError(f"Player(s) not found: {', '.join(sorted(unknown))}")
    if (row := db.get(PlayerAlias, main)) is not None:
        raise AdminError(f"{main} is itself merged into {row.main_user_id}. Pick that player as the main one, "
                         "or undo that merge first.")
    # a record already merged into another stands for that player's whole group: its main record takes part
    group = list(dict.fromkeys([main, *(group_main(db, u) for u in others)]))
    if len(group) < 2:
        raise AdminError("These records are already merged together")
    main = newest_seen(db, group)
    others = [u for u in group if u != main]
    result = aliases.merge(db, main, others)
    result.main = main
    _move_pins(db, main, others)
    _move_hidden(db, main, others)
    prioritise(db, result.requeued)
    db.commit()
    bump_generation()  # a server running this (Console page) recomputes cached pages at once
    return result


def _move_pins(db: Session, main: str, others: list[str]) -> None:
    """Pinned challenges (D68) are kept by main player id: those of a merged record go to the kept one, up to its 3."""
    have = list(db.scalars(select(ChallengePin.achievement_id).where(ChallengePin.user_id == main)))
    for pin in db.scalars(select(ChallengePin).where(ChallengePin.user_id.in_(others)).order_by(ChallengePin.pinned_at)).all():
        if pin.achievement_id not in have and len(have) < 3:
            db.add(ChallengePin(user_id=main, achievement_id=pin.achievement_id, pinned_at=pin.pinned_at))
            have.append(pin.achievement_id)
        db.delete(pin)


def _move_hidden(db: Session, main: str, others: list[str]) -> None:
    """Per-player hidden stats are kept by main id: when any id of the merged player is hidden (also one merged before
    this existed), the kept record is hidden too, so a player who had their win-loss hidden stays hidden whichever record
    the merge keeps (the most recently seen, 2026-11-27). The merged ids stay on the list: an undo leaves them hidden.
    Called after aliases.merge, so ids_of(main) is the whole merged player."""
    ids = aliases.ids_of(db, main)
    for group in STAT_GROUPS:
        players = hidden_players(db, group)
        if main in players or not any(u in players for u in ids):
            continue
        db.merge(AppSetting(key=_players_key(group), value=",".join([*players, main]), updated_at=utcnow()))


def unmerge_player(db: Session, alias_user_id: str) -> list[int]:
    """Undo a merge: the main player's replays are re-processed to split the records again."""
    if db.get(PlayerAlias, alias_user_id) is None:
        raise AdminError(f"No merge for {alias_user_id}")
    replay_ids = aliases.unmerge(db, alias_user_id)
    prioritise(db, replay_ids)
    db.commit()
    return replay_ids


# --- challenge period ----------------------------------------------------------------------------

def challenge_window(db: Session) -> tuple[str | None, str | None]:
    values = dict(db.execute(select(AppSetting.key, AppSetting.value).where(AppSetting.key.in_(WINDOW_KEYS))).all())
    return values.get("challenge_start"), values.get("challenge_end")


def mega_window_own(db: Session) -> tuple[str | None, str | None]:
    """The Mega Prize dates as saved; (None, None) = none set, the prizes follow the achievement period."""
    values = dict(db.execute(select(AppSetting.key, AppSetting.value).where(AppSetting.key.in_(MEGA_WINDOW_KEYS))).all())
    return values.get("mega_start"), values.get("mega_end")


def parse_start(value: str) -> str:
    """A period start as saved: "YYYY-MM-DD" (from 00:00) or "YYYY-MM-DDTHH:MM" for a start time (user, 2026-11-27). UK time,
    the same clock as the match times (D59), so a plain text comparison with a match's started_at puts it in or out."""
    text = value.strip().replace(" ", "T", 1)
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        raise AdminError(f"'{value}' is not a date (YYYY-MM-DD) or date and time (YYYY-MM-DD HH:MM)") from None
    if moment.tzinfo is not None:
        raise AdminError(f"'{value}': leave the timezone out, the time is UK time")
    return moment.date().isoformat() if "T" not in text else moment.isoformat(timespec="minutes")


def parse_end(value: str) -> str:
    try:
        return date.fromisoformat(value.strip()).isoformat()
    except ValueError:
        raise AdminError(f"'{value}' is not a date (YYYY-MM-DD); the end date counts to the end of that day") from None


def has_started(start: str | None, now: datetime | None = None) -> bool:
    """The start date (and time, when set) has come. A date alone sorts before every time on that day."""
    return bool(start) and start <= (now or datetime.now()).isoformat(timespec="seconds")


def window_active(window: tuple[str | None, str | None], now: datetime | None = None) -> bool:
    """Started and not past the end day."""
    now = now or datetime.now()
    return has_started(window[0], now) and (not window[1] or now.date().isoformat() <= window[1])


def mega_window(db: Session) -> tuple[str | None, str | None]:
    """The period that counts for the Mega Prizes (user, 2026-11-05): their own start / end, set apart from the achievements'.
    With no start date of their own they follow the achievement period, so nothing changes until the dates are set."""
    own = mega_window_own(db)
    return own if own[0] else challenge_window(db)


def discord_roles(db: Session, kind: str) -> list[str]:
    """Discord role ids set in the admin console for `kind` ("preview" / "admin")."""
    value = db.scalar(select(AppSetting.value).where(AppSetting.key == ROLE_KEYS[kind]))
    return [r for r in (value or "").split(",") if r]


def _role_id(value: str) -> str:
    value = value.strip()
    if not (value.isascii() and value.isdigit() and 17 <= len(value) <= 20):  # isdigit alone also takes "²", "٣"
        raise AdminError(f"'{value}' is not a Discord id (17-20 digits: right-click > Copy Role ID / Copy User ID)")
    return value


def add_discord_role(db: Session, kind: str, role_id: str) -> list[str]:
    roles = discord_roles(db, kind)
    role_id = _role_id(role_id)
    if role_id not in roles:
        roles.append(role_id)
    return _save_discord_roles(db, kind, roles)


def remove_discord_role(db: Session, kind: str, role_id: str) -> list[str]:
    roles = discord_roles(db, kind)
    if role_id.strip() not in roles:
        raise AdminError(f"{role_id} is not {ROLE_LABELS[kind]}")
    return _save_discord_roles(db, kind, [r for r in roles if r != role_id.strip()])


def _save_discord_roles(db: Session, kind: str, roles: list[str]) -> list[str]:
    db.merge(AppSetting(key=ROLE_KEYS[kind], value=",".join(roles) or None, updated_at=utcnow()))
    db.commit()
    return roles


VISIBILITY_KEY = "achievements_visibility"
VISIBILITY = {  # who can see achievements and challenges (Console: "Launch date and challenge period", user, 2026-11-03)
    "everyone": "everyone, from the start date on",
    "preview": "people with the Preview role only",
    "hidden": "nobody (Preview included)",
}


def achievements_visibility(db: Session) -> str:
    value = db.scalar(select(AppSetting.value).where(AppSetting.key == VISIBILITY_KEY))
    return value if value in VISIBILITY else "everyone"


def set_achievements_visibility(db: Session, mode: str) -> str:
    if mode not in VISIBILITY:
        raise AdminError(f"Choose one of: {', '.join(VISIBILITY)}")
    db.merge(AppSetting(key=VISIBILITY_KEY, value=None if mode == "everyone" else mode, updated_at=utcnow()))
    db.commit()
    return mode


MEGA_VISIBILITY_KEY = "mega_visibility"


def mega_visibility(db: Session) -> str:
    """Who sees the Mega Prizes (user, 2026-11-06): "preview" (the people with the Preview role, how they started out, so it is the
    default), "everyone" (from the Mega Prize start date on) or "hidden" (nobody, Preview included)."""
    value = db.scalar(select(AppSetting.value).where(AppSetting.key == MEGA_VISIBILITY_KEY))
    return value if value in VISIBILITY else "preview"


def set_mega_visibility(db: Session, mode: str) -> str:
    if mode not in VISIBILITY:
        raise AdminError(f"Choose one of: {', '.join(VISIBILITY)}")
    db.merge(AppSetting(key=MEGA_VISIBILITY_KEY, value=mode, updated_at=utcnow()))
    db.commit()
    return mode


def mega_visible(db: Session, previewer: bool) -> bool:
    """May this visitor see the Mega Prizes? Public once the Mega Prize start date has come (a people with the Preview role see them
    before that); Preview-only for the people with the role; hidden for everybody."""
    mode = mega_visibility(db)
    if mode == "hidden":
        return False
    if mode == "preview":
        return previewer
    return previewer or has_started(mega_window(db)[0])


def achievements_started(db: Session) -> bool:
    """The start date (and time) is set and has come."""
    return has_started(challenge_window(db)[0])


def achievements_started_for(window: tuple[str | None, str | None]) -> bool:
    """A window (start, end) whose start date (and time) has come."""
    return has_started(window[0])


def achievements_launched(db: Session) -> bool:
    """Achievements and challenges are public from the challenge start date on (user, 2026-10-30), unless they are set to
    "Preview role only" or "hidden" (user, 2026-11-03). No start date, or one still to come: the website shows "Coming
    soon" and the API returns none of their data."""
    return achievements_visibility(db) == "everyone" and achievements_started(db)


def previews_can_see(db: Session) -> bool:
    """People with the Preview role see achievements (before the launch, or while they are Preview-only)."""
    return achievements_visibility(db) != "hidden"


def achievements_counting(db: Session) -> bool:
    """The challenge period applies to what is shown: public, or Preview-only with a start date that has come."""
    return previews_can_see(db) and achievements_started(db)


def set_challenge_window(db: Session, start: str | None, end: str | None) -> tuple[str | None, str | None]:
    """The Flamingo Challenge period (D33): only matches inside it count. start = launch date (achievements are
    "Coming soon" on the website until then, see achievements_launched); end None = open-ended."""
    start, end = parse_start(start) if start else None, parse_end(end) if end else None
    if start and end and start[:10] > end:
        raise AdminError("Start date must be on or before the end date")
    for key, value in zip(WINDOW_KEYS, (start or None, end or None)):
        db.merge(AppSetting(key=key, value=value, updated_at=utcnow()))
    db.commit()
    return start or None, end or None


def set_mega_window(db: Session, start: str | None, end: str | None) -> tuple[str | None, str | None]:
    """The Mega Prize period: only matches inside it count towards the prizes. No start date = follow the achievement period."""
    start, end = parse_start(start) if start else None, parse_end(end) if end else None
    if start and end and start[:10] > end:
        raise AdminError("Start date must be on or before the end date")
    if end and not start:
        raise AdminError("Set a start date for the Mega Prizes too, or clear the end date")
    for key, value in zip(MEGA_WINDOW_KEYS, (start or None, end or None)):
        db.merge(AppSetting(key=key, value=value, updated_at=utcnow()))
    db.commit()
    return start or None, end or None


# --- stats hidden from players -------------------------------------------------------------------

HIDDEN_STATS_KEY = "hidden_stats"
# group -> what it covers on the website. Hidden groups are left out of every API answer for visitors who are not
# logged-in admins (backend/visibility.py), against pub stomping (user, 2026-11-02).
STAT_GROUPS = {
    "win_loss": "Win-loss stats: wins, losses and win rates (profiles, trends, compare, teammates / opponents, "
                "leaderboard, home page, payload / capture point team win rates) and the W / L of each match on a profile",
}


def hidden_stats(db: Session) -> list[str]:
    value = db.scalar(select(AppSetting.value).where(AppSetting.key == HIDDEN_STATS_KEY))
    return [g for g in (value or "").split(",") if g in STAT_GROUPS]


def set_stats_hidden(db: Session, group: str, hidden: bool) -> list[str]:
    if group not in STAT_GROUPS:
        raise AdminError(f"'{group}' is not a stat group ({', '.join(STAT_GROUPS)})")
    groups = [g for g in hidden_stats(db) if g != group] + ([group] if hidden else [])
    db.merge(AppSetting(key=HIDDEN_STATS_KEY, value=",".join(sorted(groups)) or None, updated_at=utcnow()))
    db.commit()
    return sorted(groups)


def _players_key(group: str) -> str:
    return f"{HIDDEN_STATS_KEY}_players:{group}"


def hidden_players(db: Session, group: str) -> list[str]:
    """Players (main user ids) whose `group` stats are hidden, whatever the site-wide setting (user, 2026-11-02)."""
    value = db.scalar(select(AppSetting.value).where(AppSetting.key == _players_key(group)))
    return [u for u in (value or "").split(",") if u]


def set_player_stats_hidden(db: Session, group: str, user_id: str, hidden: bool) -> list[str]:
    """Hide / show one player's `group` stats. A merged id is stored as its main player (who owns the stats)."""
    if group not in STAT_GROUPS:
        raise AdminError(f"'{group}' is not a stat group ({', '.join(STAT_GROUPS)})")
    if (alias := db.get(PlayerAlias, user_id)) is not None:
        user_id = alias.main_user_id
    players = hidden_players(db, group)
    if hidden and user_id not in players:
        players.append(user_id)
    elif not hidden:
        if user_id not in players:
            raise AdminError(f"{user_id}'s {group} stats are not hidden")
        players.remove(user_id)
    db.merge(AppSetting(key=_players_key(group), value=",".join(players) or None, updated_at=utcnow()))
    db.commit()
    return players


# --- audit log -----------------------------------------------------------------------------------

LOG_OUTPUT_MAX = 4000


def log_command(db: Session, source: str, who_name: str, command: str, args: dict | None, ok: bool, output: str,
                who_id: str | None = None) -> None:
    """One line in the audit log (Console page: Audit log). API keys in the output are blacked out (api_keys.py)."""
    import json

    from .api_keys import redact
    output = redact(output)
    db.add(ConsoleLog(at=utcnow(), source=source, who_id=who_id, who_name=who_name, command=command,
                      args=json.dumps(args, ensure_ascii=False) if args else None, ok=ok,
                      output=(output or "")[:LOG_OUTPUT_MAX] or None))
    db.commit()


def command_log(db: Session, limit: int = 100, term: str = "", before_id: int | None = None) -> list[ConsoleLog]:
    """Newest first; `term` matches the command, who ran it or the arguments."""
    query = select(ConsoleLog).order_by(ConsoleLog.id.desc()).limit(limit)
    if term:
        like = f"%{term}%"
        query = query.where(or_(ConsoleLog.command.ilike(like), ConsoleLog.who_name.ilike(like), ConsoleLog.args.ilike(like)))
    if before_id is not None:
        query = query.where(ConsoleLog.id < before_id)
    return list(db.scalars(query))
