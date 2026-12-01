"""Echo Combat games the live match list missed (user, 2026-12-01: every valid game, "matches could be missed from the API
(ie, server restarts)"). The list stays the main source (arena.py); this adds what it did not count, from both the match
reports and the replay files. It only ever adds.

A game is valid as the Mega Prize card says: public, 4+ minutes present, 2+ players per team for half of the match. Each
source is judged on its own, so a game one of them lacks (or saw too little of) can still come from the other. A report
does not say whether a match was public: it counts only when a replay of the same session says so.

A player of a report / replay is matched to their Nakama accounts through the replay link and merged player ids; without a
link, by the one account of the same name, and only if that account was counted in one of this player's games. Nothing is
added when any of the player's accounts already has the match."""

from collections import Counter
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from .achievements import FULL_GAME_S
from .duplicates import counted
from .models import (CombatMatch, CombatPlayer, Match, MatchPlayer, NakamaAccount, NakamaCombatCounted,
                     NakamaCombatPlayer, Player, PlayerAlias)

TEAMS = ("blue", "orange")


def _big_enough(players, duration_s: float) -> bool:
    """players: (team, seconds present)."""
    from .arena import COMBAT_MIN_TEAM  # here: arena imports this module
    teams = Counter(team for team, present in players if (present or 0) >= 0.5 * duration_s)
    return all(teams[t] >= COMBAT_MIN_TEAM for t in TEAMS)


def _valid_games(db: Session, since: str, before: str | None) -> tuple[dict, list]:
    """({session: [when it ended, {player id: seconds present}]}, [(player id, name, session)] of everyone in them)."""
    games: dict[str, list] = {}
    seen: list[tuple[str, str, str]] = []

    def add(session, ended, duration_s, players):
        """players: (player id, name, team, seconds present)."""
        seen.extend((uid, name, session) for uid, name, _, _ in players)
        if not _big_enough([(team, present) for _, _, team, present in players], duration_s):
            return
        game = games.setdefault(session, [ended, {}])
        game[0] = max(game[0], ended)
        for uid, _, team, present in players:
            if team in TEAMS and (present or 0) >= FULL_GAME_S:
                game[1][uid] = max(present, game[1].get(uid, 0.0))

    def inside(column):
        return [column >= since] + ([column < before] if before else [])

    public = {s.upper() for s in db.scalars(select(Match.session_id).where(*inside(Match.started_at), Match.private_match.is_(False)))}
    reports: dict[int, list] = {}
    for match_id, uid, name, team, present in db.execute(
            select(CombatPlayer.match_id, CombatPlayer.user_id, CombatPlayer.name, CombatPlayer.team, CombatPlayer.present_s)
            .join(CombatMatch, CombatMatch.id == CombatPlayer.match_id).where(*inside(CombatMatch.started_at))):
        reports.setdefault(match_id, []).append((uid, name, team, present))
    for m in db.scalars(select(CombatMatch).where(*inside(CombatMatch.started_at))):
        if (m.session_id or "").upper() in public:
            add(m.session_id.upper(), datetime.fromisoformat(m.ended_at or m.started_at), m.duration_s, reports.get(m.id, []))

    where = [*inside(Match.started_at), Match.private_match.is_(False), Match.map_code.like("mpl_combat_%"), counted(MatchPlayer.match_id)]
    replays: dict[int, list] = {}
    info: dict[int, tuple] = {}
    for match_id, session, started, ended, duration_s, uid, name, team, present in db.execute(
            select(Match.id, Match.session_id, Match.started_at, Match.ended_at, Match.duration_s, Player.user_id,
                   MatchPlayer.name, MatchPlayer.team, MatchPlayer.play_time_s)
            .join(MatchPlayer, MatchPlayer.match_id == Match.id).join(Player, Player.id == MatchPlayer.player_id).where(*where)):
        info[match_id] = (session.upper(), datetime.fromisoformat(ended or started), duration_s)
        replays.setdefault(match_id, []).append((uid, name, team, present))
    for match_id, players in replays.items():
        add(*info[match_id], players)
    return games, seen


def add_missing(db: Session, since: str, end: str | None = None, ended_before: datetime | None = None) -> list[tuple]:
    """Count every valid game from `since` (to the end of the day `end`) that is not counted yet. `ended_before` leaves
    later games for next time (the live list may still be counting them). Returns (counted row, player row) per match
    added; the caller commits."""
    before = (date.fromisoformat(end[:10]) + timedelta(days=1)).isoformat() if end else None
    games, seen = _valid_games(db, since, before)
    main = dict(db.execute(select(PlayerAlias.alias_user_id, PlayerAlias.main_user_id)).all())  # merged player ids
    accounts: dict[str, list] = {}  # main player id -> their Nakama accounts, the latest seen last
    names: dict[str, list] = {}
    for acc in db.scalars(select(NakamaAccount).order_by(NakamaAccount.last_seen_at)):
        for key in {main.get(k, k) for k in (acc.replay_user_id, acc.discord_id) if k}:
            accounts.setdefault(key, []).append(acc)
        for name in {n.lower() for n in (acc.username, acc.display_name) if n}:
            names.setdefault(name, []).append(acc)
    # the list's match ids are "<session>.<node>", the ones added here the session alone
    have = {(m.split(".")[0].upper(), u) for m, u in db.execute(select(NakamaCombatCounted.match_id, NakamaCombatCounted.user_id))}
    for player_id, name, session in seen:
        key = main.get(player_id, player_id)
        same = names.get((name or "").lower(), [])
        if key not in accounts and len(same) == 1 and (session, same[0].user_id) in have:
            accounts[key] = same
    added = []
    for session, (ended, players) in sorted(games.items(), key=lambda g: g[1][0]):
        if ended_before and ended >= ended_before:
            continue
        for player_id, present in players.items():
            own = accounts.get(main.get(player_id, player_id))
            if not own or any((session, a.user_id) in have for a in own):
                continue
            acc = own[-1]
            total = db.get(NakamaCombatPlayer, acc.user_id)
            if total is None:
                total = NakamaCombatPlayer(user_id=acc.user_id, username=acc.username, display_name=acc.display_name,
                                           discord_id=acc.discord_id, matches=0, last_match_at=ended.isoformat(timespec="seconds"))
                db.add(total)
            row = NakamaCombatCounted(match_id=session.lower(), user_id=acc.user_id, counted_at=ended.timestamp(), present_s=present)
            db.add(row)
            total.matches += 1
            have.add((session, acc.user_id))
            db.flush()
            added.append((row, total))
    return added
