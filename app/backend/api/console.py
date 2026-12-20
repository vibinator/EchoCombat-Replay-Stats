"""Console page (D45): admin.bat on the website, for Discord members with a role from ECHOVR_DISCORD_PREVIEW_ROLES.
Runs the admin console's own commands (app/admin_console.py) on the server's database and returns what they print,
so the page and admin.bat always do the same thing. The page asks for confirmation; commands run with --yes.
Who gets the preview / admin / console is managed on the Permissions page (api/permissions.py)."""

import contextlib
import io
import json
import logging
import re
import threading

from fastapi import APIRouter, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy import func, not_, select

import admin_console as console

from .. import admin_actions as actions
from .. import auth, discord_links, discord_names, icons
from .. import merge_suggestions as suggestions
from ..admin_actions import hidden_failure, unrepairable
from ..models import MatchPlayer, Player, PlayerAlias, Replay
from .. import mega_prizes
from ..achievement_sheet import csv_bytes, name_and_rule
from ..errors import ApiError

router = APIRouter(prefix="/api/admin/console", tags=["console"])
log = logging.getLogger("uvicorn.error")
_lock = threading.Lock()  # one command at a time: print() is captured for the whole process


class Args(BaseModel):
    term: str = ""
    main: str = ""
    others: list[str] = []
    alias: str = ""
    start: str | None = None  # None = keep, "" = no limit
    end: str | None = None
    clear: bool = False
    hide: bool = False
    unhide: str | None = None
    unhide_all: bool = False
    replay: str = ""
    user_id: str = ""
    discord_id: str = ""
    hide_win_loss: bool = False
    show_win_loss: bool = False
    player: str = ""
    visible: str = ""  # challenge: "everyone", "preview" or "hidden"; empty = keep
    mode: str = ""  # remote: "server", "remote" or "both"; empty = only show the setting
    name: str = ""  # api-key-add: who or what uses the key
    key_id: str = ""  # api-key-revoke


def _required(value: str, what: str) -> str:
    if not value.strip():
        raise console.ConsoleError(f"Enter {what}")
    return value.strip()


COMMANDS = {  # name as in admin.bat -> (sessions, settings, args) -> None
    "find": lambda s, st, a: console.cmd_find(s, _required(a.term, "a name or id")),
    "merge": lambda s, st, a: console.cmd_merge(s, _required(a.main, "the player to keep"),
                                                [o.strip() for o in a.others if o.strip()], yes=True, interactive=False),
    "merges": lambda s, st, a: console.cmd_merges(s),
    "link-profile": lambda s, st, a: console.cmd_link_profile(s, _required(a.player, "the player"), _required(a.discord_id, "a Discord user id"), yes=True, settings=st),
    "unlink-profile": lambda s, st, a: console.cmd_unlink_profile(s, _required(a.player or a.discord_id, "a player or Discord id"),
                                                                  a.discord_id if a.player else "", yes=True),
    "profile-links": lambda s, st, a: console.cmd_profile_links(s),
    "unmerge": lambda s, st, a: console.cmd_unmerge(s, _required(a.alias, "the merged id"), yes=True),
    "challenge": lambda s, st, a: console.cmd_challenge(s, a.start, a.end, a.clear, a.visible or None),
    "mega-period": lambda s, st, a: console.cmd_mega_period(s, a.start, a.end, a.clear, a.visible or None),
    "status": lambda s, st, a: console.cmd_status(s),
    "repair-failed": lambda s, st, a: console.cmd_repair_failed(s, yes=True),
    "cannot-repair": lambda s, st, a: console.cmd_cannot_repair(s, a.hide, yes=True),
    "forget-missing": lambda s, st, a: console.cmd_forget_missing(s, st, yes=True),
    "hidden": lambda s, st, a: console.cmd_hidden(s, a.unhide or None, a.unhide_all, yes=True),
    "reprocess": lambda s, st, a: console.cmd_reprocess(s, _required(a.replay, "a replay id or path")),
    "repair": lambda s, st, a: console.cmd_repair(s, _required(a.replay, "a replay id or path")),
    "repair-aggressive": lambda s, st, a: console.cmd_repair_aggressive(s, _required(a.replay, "a replay id or path")),
    "repair-aggressive-failed": lambda s, st, a: console.cmd_repair_aggressive_failed(s, yes=True),
    "scan": lambda s, st, a: console.cmd_scan(s, st),
    "process-missing": lambda s, st, a: console.cmd_process_missing(s, st),
    "reprocess-all": lambda s, st, a: console.cmd_reprocess_all(s, st, yes=True),
    "hide-stats": lambda s, st, a: console.cmd_hide_stats(s, "win_loss" if a.hide_win_loss else None,
                                                          "win_loss" if a.show_win_loss else None, a.player),
    "remote": lambda s, st, a: console.cmd_remote_mode(s, a.mode or None),
    "remote-on": lambda s, st, a: console.cmd_remote_processing(s, True),
    "remote-off": lambda s, st, a: console.cmd_remote_processing(s, False),
    "remote-status": lambda s, st, a: console.cmd_remote_processing(s, None),
    "discord-check": lambda s, st, a: console.cmd_discord_check(s, st, _required(a.user_id, "a Discord user id")),
    # public API keys (user, 2026-11-27): admins only (see run); the key is shown once and blacked out in the audit log
    "api-key-add": lambda s, st, a, by="Console": console.cmd_api_key_add(s, st, _required(a.name, "a name for the key"), by),
    "api-keys": lambda s, st, a: console.cmd_api_keys(s),
    "api-key-revoke": lambda s, st, a: console.cmd_api_key_revoke(s, _required(a.key_id, "the key's id")),
}
ADMIN_ONLY = ("api-key-add", "api-keys", "api-key-revoke")


# The console names its own commands; on the page they are buttons (labels in ConsolePage.tsx). Each phrase must
# still appear in admin_console.py (checked by a test), so a changed console message cannot slip through unrenamed.
WEB_WORDING = (
    ("Use the merged id from 'merges'.", "Use the merged id from “List merges”."),
    ("'cannot-repair' lists them", "“Replays that cannot be repaired” lists them"),
    ("show up under 'cannot-repair'", "show up under “Replays that cannot be repaired”"),
    ("'repair-aggressive-failed' tries harder", "“Aggressive repair of broken replays” tries harder"),
    ("can be tried with 'repair-aggressive-failed'", "can be tried with “Aggressive repair of broken replays”"),
    ("run 'repair-failed' first", "run “Repair all failed replays” first"),
    ("'hidden' lists them", "“Hidden replays” lists them"),
    ("Progress: 'admin.bat status'.", "Progress: “Status and import progress”."),
)
SERVER_LINE = re.compile(r"^Server: running \(http://[^)]*\)$", re.M)
OPTION = re.compile(r"(?<!admin\.bat )option (1[4-7])")  # access settings: changed in admin.bat only


def for_the_page(text: str) -> str:
    for old, new in WEB_WORDING:
        text = text.replace(old, new)
    text = SERVER_LINE.sub("Server: running", text)
    return OPTION.sub(r"admin.bat option \1", text).replace(" -> ", " → ")


def require_console(request: Request, what: str, fresh: bool = True) -> dict:
    """The logged-in visitor, if they may use the console; roles are asked from Discord every time (fresh), except
    for the views the page refreshes by itself (dashboard, lists): those use the roles remembered for 5 minutes."""
    user = auth.viewer(request)
    if not auth.has_console(request, fresh=fresh):
        if user:
            log.warning("Console %s refused for %s (%s): no console access", what, user["name"], user["id"])
        raise ApiError(403, "console_only", "You do not have access to the console")
    return user


@router.get("/achievements")
def achievements(request: Request):
    """Every achievement and challenge: name, the rule to win it (same text as on the website) and its icon."""
    require_console(request, "achievements")
    with request.app.state.sessionmaker() as db:
        chosen = icons.overrides(db)
    return [r | {"default_icon": icons.default(r["id"]), "icon": chosen.get(r["id"], icons.default(r["id"]))}
            for r in name_and_rule()]


@router.get("/merge-suggestions")
def merge_suggestions(request: Request):
    """Player records that used the same name: candidates for "Merge player records" (only suggestions)."""
    require_console(request, "merge-suggestions")
    with request.app.state.sessionmaker() as db:
        return suggestions.suggestions(db)


def _log_row(r) -> dict:
    return {"id": r.id, "at": r.at, "source": r.source, "who": r.who_name, "who_id": r.who_id, "command": r.command,
            "args": json.loads(r.args) if r.args else {}, "ok": r.ok, "output": r.output or ""}


@router.get("/overview")
def overview(request: Request):
    """Dashboard facts the Status page does not have: players, merges, failures, hidden stats, the challenge period
    and the latest console commands. Processing progress comes from /api/admin/status."""
    require_console(request, "overview", fresh=False)
    tracker = getattr(request.app.state, "arena", None)  # only started with auto_scan
    with request.app.state.sessionmaker() as db:
        start, end = actions.challenge_window(db)
        mega_start, mega_end = actions.mega_window_own(db)
        hidden = actions.hidden_stats(db)
        hidden_players = {g: [{"user_id": u, "name": console.name_of(db, u)} for u in actions.hidden_players(db, g)]
                          for g in actions.STAT_GROUPS}
        return {
            "players": db.scalar(select(func.count()).select_from(Player)),
            "merges": db.scalar(select(func.count()).select_from(PlayerAlias)),
            "cannot_repair": db.scalar(select(func.count()).select_from(Replay).where(unrepairable(), not_(hidden_failure()))),
            "repairable": len(actions.repairable_failures(db)),
            "aggressive_repairable": len(actions.aggressive_failures(db)),
            "hidden_replays": db.scalar(select(func.count()).select_from(Replay).where(hidden_failure())),
            "challenge": {"start": start, "end": end, "launched": actions.achievements_launched(db),
                          "visibility": actions.achievements_visibility(db)},
            "mega_period": {"start": mega_start, "end": mega_end, "visibility": actions.mega_visibility(db)},  # none set = the prizes follow the challenge period
            "stat_groups": [{"key": g, "label": label, "hidden": g in hidden, "players": hidden_players[g]}
                            for g, label in actions.STAT_GROUPS.items()],
            "recent": [_log_row(r) for r in actions.command_log(db, 8)],
            "arena_status": tracker.status() if tracker else {"state": "off"},  # from memory: no request, no wait
        }


def _by_name(settings, db, p: Player) -> tuple[str, str] | None:
    """The same-name picture of a player without a Discord account, from a member list a profile page already caused to be read."""
    hit = discord_names.by_name(settings, [p.name]).get(discord_names.normalise(p.name))
    return (hit[0], "name") if hit and discord_links.name_match_ok(db, p.user_id, p.name, hit[0]) else None


@router.get("/players")
def players(request: Request, q: str = Query("", max_length=100)):
    """Player tools: players matching a name or id (a Discord id finds the player linked to it), with their merges, their
    Discord link and whether their win-loss is hidden."""
    require_console(request, "players", fresh=False)
    q = q.strip()
    if not q:
        return []
    with request.app.state.sessionmaker() as db:
        hidden = set(actions.hidden_players(db, "win_loss"))
        found = console.find_players(db, q, 20)
        if auth.is_discord_id(q):
            linked = discord_links.player_of(db, q)
            found += [p for p in db.scalars(select(Player).where(Player.user_id == linked)) if p not in found]
        if not found:
            return []
        # for the whole list at once: player by player these were 270 queries (50 ms on the dev PC, now 9) at every pause in typing
        ids = [p.user_id for p in found]
        pairs = select(PlayerAlias.alias_user_id, PlayerAlias.main_user_id)
        merged_into = dict(db.execute(pairs.where(PlayerAlias.alias_user_id.in_(ids))).all())
        merged: dict[str, list[str]] = {}
        for alias, main in db.execute(pairs.where(PlayerAlias.main_user_id.in_(ids))):
            merged.setdefault(main, []).append(alias)
        names = dict(db.execute(select(Player.user_id, Player.name).where(
            Player.user_id.in_([*merged_into.values(), *(a for aliases in merged.values() for a in aliases)]))).all())
        games = dict(db.execute(select(MatchPlayer.player_id, func.count()).where(MatchPlayer.player_id.in_([p.id for p in found]))
                                .group_by(MatchPlayer.player_id)).all())
        # the Discord account each shows now and how it was found (discord_links.py; Discord is never asked); a merged
        # record's link is on its main player
        mains = [u for u in ids if u not in merged_into]
        links, blocks = discord_links.discords_of(db, mains), discord_links.blocks_of_each(db, mains)
        links |= {p.user_id: _by_name(request.app.state.settings, db, p) for p in found if links.get(p.user_id, "") is None}
        accounts = discord_links.account_names(db, {link[0] for link in links.values() if link} | {d for b in blocks.values() for d in b})

        def player(user_id: str) -> dict:
            return {"user_id": user_id, "name": names.get(user_id) or user_id}

        return [{
            "user_id": p.user_id, "name": p.name, "games": games.get(p.id, 0),
            "first_seen_at": p.first_seen_at, "last_seen_at": p.last_seen_at,
            "merged_into": player(merged_into[p.user_id]) if p.user_id in merged_into else None,
            "merged_ids": [player(u) for u in merged.get(p.user_id, ())],
            "win_loss_hidden": merged_into.get(p.user_id, p.user_id) in hidden,
            "discord": {"id": link[0], "how": link[1], "name": accounts[link[0]]} if (link := links.get(p.user_id)) else None,
            "discord_unlinked": [{"id": d, "name": accounts[d]} for d in blocks.get(p.user_id, ())],
        } for p in found]


@router.get("/log")
def command_log(request: Request, q: str = Query("", max_length=100), limit: int = Query(100, ge=1, le=500),
                before: int | None = Query(None, ge=1)):
    """Audit log: console commands, newest first (`before`: the id to continue from)."""
    require_console(request, "log", fresh=False)
    with request.app.state.sessionmaker() as db:
        return [_log_row(r) for r in actions.command_log(db, limit, q.strip(), before)]


@router.get("/achievements.csv")
def achievements_csv(request: Request):
    require_console(request, "achievements.csv")
    return Response(csv_bytes(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="EchoVR-Challenges.csv"'})


@router.get("/mega-prizes")
def mega_prize_winners(request: Request):
    """Who has reached each Mega Prize target inside the Mega Prize period (the prizes are given out by hand)."""
    require_console(request, "mega-prizes")
    with request.app.state.sessionmaker() as db:
        return mega_prizes.report(db)


@router.get("/mega-prizes.csv")
def mega_prize_winners_csv(request: Request):
    require_console(request, "mega-prizes.csv")
    with request.app.state.sessionmaker() as db:
        data = mega_prizes.report(db)
    return Response(mega_prizes.csv_bytes(data), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="EchoVR-Mega-Prize-Winners.csv"'})


@router.post("/{command}")
def run(request: Request, command: str, args: Args):
    user = require_console(request, command)
    if command not in COMMANDS:
        raise ApiError(404, "unknown_command", f"No console command '{command}'")
    if command in ADMIN_ONLY and not auth.is_admin(request):
        raise ApiError(403, "admin_only", "Only admins can manage API keys")
    log.info("Console %s by %s (%s): %s", command, user["name"], user["id"], args.model_dump(exclude_defaults=True))
    out, ok = io.StringIO(), True
    running = console.server_running
    with _lock, contextlib.redirect_stdout(out):
        console.server_running = lambda: True  # this is the server: queued replays are picked up at once
        try:
            if command == "api-key-add":  # who made the key, from the login (never from the page)
                COMMANDS[command](request.app.state.sessionmaker, request.app.state.settings, args, by=user["name"])
            else:
                COMMANDS[command](request.app.state.sessionmaker, request.app.state.settings, args)
        except console.ConsoleError as e:
            print(e)
            ok = False
        finally:
            console.server_running = running
    output = for_the_page(out.getvalue()).strip()
    try:  # the audit log must never make a command fail
        with request.app.state.sessionmaker() as db:
            actions.log_command(db, "website", user["name"], command, args.model_dump(exclude_defaults=True), ok, output,
                                who_id=user["id"])
    except Exception:
        log.exception("Could not write the console audit log")
    return {"ok": ok, "output": output}
