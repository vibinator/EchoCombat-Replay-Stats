"""Small Discord pictures for the name lists (user, 2026-11-06): Players, Leaderboard, Achievements.

GET /api/avatars?ids=<player id>,<player id>... (at most MAX_IDS) -> {player id: picture URL}, only for players who have one.
- It is its own request, never part of the cached list answers, so a player who switches their picture off in their profile
  disappears at once (Cache-Control: private, short).
- No Discord request at all (user, 2026-11-10: pictures are fetched only when a player's profile page is opened): the
  pictures come from what the site already has, the member list a profile page read (discord_names.py) or the saved
  one-by-one lookups (auth.avatar_url, however old). A player whose profile nobody opened yet has no picture here. A player's Discord account is found the same ways as on their page: the bot link, an Echo account
  seen on the match list, a player id that IS the Discord id, or the one member with the player's exact name (as on a
  profile page, done for the whole list at once). Their own show_avatar choice always wins.
- The picture is Discord's CDN URL, loaded by the visitor's browser: no image traffic on this server.
"""

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import func, select

from .. import auth, discord_names
from ..models import DiscordLinkBlock, DiscordProfile, NakamaAccount, Player, PlayerAlias, PlayerProfile

router = APIRouter(prefix="/api/avatars", tags=["avatars"])
MAX_IDS = 100


def pictures(settings, db, user_ids: list[str]) -> dict[str, str]:
    """player id -> picture URL for the players that have a visible one (see the module text)."""
    ids = list(dict.fromkeys(u for u in user_ids if u))[:MAX_IDS]
    if not ids:
        return {}
    main = {a.alias_user_id: a.main_user_id for a in db.scalars(select(PlayerAlias).where(PlayerAlias.alias_user_id.in_(ids)))}
    wanted = {u: main.get(u, u) for u in ids}  # a merged id shows its main player's picture
    mains = set(wanted.values())
    # the rules of discord_links.py, for the whole list at once: a merged id's link counts for its main player, an account
    # linked to someone else or taken off this player by an admin is never theirs
    owner = {u: u for u in mains}  # every raw id -> its main player
    owner |= {a.alias_user_id: a.main_user_id for a in db.scalars(select(PlayerAlias).where(PlayerAlias.main_user_id.in_(mains)))}
    linked: dict[str, PlayerProfile] = {}
    for p in sorted(db.scalars(select(PlayerProfile).where(PlayerProfile.user_id.in_(owner))),
                    key=lambda p: (p.user_id == owner[p.user_id], p.linked_at)):
        linked[owner[p.user_id]] = p  # the player's own link, else the newest of a merged id
    blocked = {(owner[b.user_id], b.discord_id) for b in db.scalars(select(DiscordLinkBlock).where(DiscordLinkBlock.user_id.in_(owner)))}
    accounts = db.scalars(select(NakamaAccount).where(NakamaAccount.replay_user_id.in_(owner), NakamaAccount.discord_id.is_not(None))
                          .order_by(NakamaAccount.last_seen_at)).all()
    candidates = {a.discord_id for a in accounts} | {u for u in mains if auth.is_discord_id(u)}
    elsewhere = set(db.scalars(select(PlayerProfile.discord_id).where(PlayerProfile.discord_id.in_(candidates))))
    seen: dict[str, str] = {}  # replay player id -> discord id, from the match list (newest first wins)
    for acc in accounts:
        u = owner[acc.replay_user_id]
        if acc.discord_id not in elsewhere and (u, acc.discord_id) not in blocked:
            seen[u] = acc.discord_id
    discord_of: dict[str, str] = {}
    for u in mains:
        if u in linked:
            discord_of[u] = linked[u].discord_id
        elif u in seen:
            discord_of[u] = seen[u]
        elif auth.is_discord_id(u) and u not in elsewhere and (u, u) not in blocked:
            discord_of[u] = u
    # players with no Discord account known: the one member with their exact name, when no other player has that name
    # (the same rule as the player page, api/profiles.py, done for the whole list at once)
    rest = [u for u in mains if u not in discord_of]
    name_hit: dict[str, tuple[str, str]] = {}
    if rest:
        names = {u: n for u, n in db.execute(select(Player.user_id, Player.name).where(Player.user_id.in_(rest))) if n}
        found = discord_names.by_name(settings, list(names.values()))
        if found:
            taken = set(db.scalars(select(PlayerProfile.discord_id).where(PlayerProfile.discord_id.in_([v[0] for v in found.values()]))))
            lowered = {n.lower() for n, v in zip(names.values(), map(discord_names.normalise, names.values())) if v in found}
            owners: dict[str, set[str]] = {}
            for uid, name in db.execute(select(Player.user_id, Player.name).where(func.lower(Player.name).in_(lowered))):
                owners.setdefault(name.lower(), set()).add(db.get(PlayerAlias, uid).main_user_id if db.get(PlayerAlias, uid) else uid)
            for u, n in names.items():
                hit = found.get(discord_names.normalise(n))
                if hit and hit[0] not in taken and (u, hit[0]) not in blocked and owners.get(n.lower(), {u}) <= {u}:
                    name_hit[u] = hit
                    discord_of[u] = hit[0]
    only_discord = {d for u, d in discord_of.items() if u not in linked}
    choice = {r.discord_id: r.show_avatar for r in db.scalars(select(DiscordProfile).where(DiscordProfile.discord_id.in_(only_discord)))}
    out: dict[str, str] = {}
    for original, u in wanted.items():
        d = discord_of.get(u)
        if d is None:
            continue
        show = linked[u].show_avatar if u in linked else choice.get(d, True)
        url = discord_names.avatar_for_id(settings, d) if show else None
        if show and not url:  # not in the member list: the saved lookup, never a Discord request; no default pictures
            saved = auth.avatar_url(settings, d, ask=False, size=auth.AVATAR_LIST_PX)
            url = saved if saved and "/embed/avatars/" not in saved else None
        if url:
            out[original] = url
    return out


@router.get("")
def get_avatars(request: Request, ids: str = Query("", max_length=4000)):
    wanted = [i.strip() for i in ids.split(",") if i.strip()][:MAX_IDS]
    with request.app.state.sessionmaker() as db:
        data = pictures(request.app.state.settings, db, wanted)
    ttl = 300  # nothing fills in by itself: pictures only change when someone opens a profile page
    return JSONResponse(data, headers={"Cache-Control": f"private, max-age={ttl}"})
