"""Echo Combat George League, Rookie and Varsity League (league.py, user 2026-11-27 / 2026-11-28): the Discord ids on
its team rosters and leaderboards, its League Subs, and the matches played / won. Join, Team and Sub need a match played."""

from backend import league
from backend.db import open_db
from backend.models import LeagueMember

A, B, C, D, E, F, G, H = (str(n) * 18 for n in range(1, 9))


def fake_site(players, leagues, archives=None):
    """players: (id, role); leagues: league -> dict(leaderboard=[(id, matches, wins)], teams={id: (roster, former)});
    archives: (id, league) -> [(matches, wins)]."""
    asked = []

    def get(path, which):
        asked.append((path, which))
        site = leagues.get(which, {"leaderboard": [], "teams": {}})
        if path == "/api/players":
            return [{"id": p, "role": role} for p, role in players] + [{"id": "not-a-snowflake"}]
        if path == "/api/leaderboard/players":
            return [{"id": p, "matches": m, "wins": w} for p, m, w in site["leaderboard"]]
        if path == "/api/teams":
            return [{"id": i, "league": which, "status": "Active"} for i in site["teams"]]
        if path.startswith("/api/player/"):
            seasons = (archives or {}).get((path.rsplit("/", 1)[1], which), [])
            return {"archived_stats": [{"season": "1", "archive_matches": m, "archive_wins": w} for m, w in seasons]}
        roster, former = site["teams"][int(path.rsplit("/", 1)[1])]
        return {"roster": [{"id": m} for m in roster], "former_roster": [{"id": m, "season": "1"} for m in former]}

    get.asked = asked
    return get


SITE = dict(
    players=[(A, "Player"), (C, "League Sub"), (E, "League Sub"), (G, "League Sub")],
    leagues={
        "rookie": dict(leaderboard=[(A, 2, 1), (B, 1, 0), (D, 0, 0)], teams={1: ([A], [B]), 2: ([], [])}),
        "main": dict(leaderboard=[(E, 3, 0), (F, 0, 0), (H, 1, 1)], teams={9: ([F], [])}),  # Varsity
    },
)


def test_reads_both_leagues():
    pauses = []
    r = league.read_rosters(fake_site(**SITE), pauses.append)
    assert r.on_team == {A, B, F}  # a former team member counts as having been on a team, in either league
    assert (r.played, r.won) == ({A, B, E, H}, {A, H})
    assert r.subs == {C, E, G}  # the role, shared by both leagues (the card also needs a match, store)
    assert r.ranked == {"rookie": {A, B, D}, "main": {E, F, H}}
    assert len(pauses) == 7  # one second between the requests


def test_every_request_names_its_league(monkeypatch):
    sent = []

    class Reply:
        content = b"[]"

        def raise_for_status(self):
            pass

        def json(self):
            return []

    monkeypatch.setattr(league.outbound, "get", lambda name, url, **kw: sent.append((url, kw["headers"]["X-ECGL-League"])) or Reply())
    league.read_rosters(pause=lambda s: None)
    assert {w for u, w in sent if u.endswith("/api/leaderboard/players")} == {"rookie", "main"}
    assert {w for u, w in sent if u.endswith("/api/teams")} == {"rookie", "main"}


def _rows(sm):
    with sm() as db:
        return {m.discord_id: m for m in db.query(LeagueMember)}


def test_join_team_and_sub_need_a_match_played(tmp_path):
    """user, 2026-11-28: "only real players, that actually played and was on a team"; a sub "must have subbed/played"."""
    _, sm = open_db(tmp_path / "l.db", 0)
    league.store(sm, league.read_rosters(fake_site(**SITE), lambda s: None), now="2026-11-28T10:00:00")
    rows = _rows(sm)
    cards = {d: (m.joined_at, m.team_at, m.played_at, m.won_at, m.sub_at) for d, m in rows.items()}
    t = "2026-11-28T10:00:00"
    assert cards[A] == (t, t, t, t, None)  # Rookie: on a team, played, won
    assert cards[B] == (t, t, t, None, None)  # a former member who played
    assert cards[D] == (None,) * 5  # signed up on the leaderboard, never played: nothing
    assert cards[F] == (None,) * 5  # on a Varsity team, never played: nothing yet
    assert cards[E] == (None, None, t, None, t)  # a Varsity sub who played: Sub, but not on a team
    assert cards[H] == (None, None, t, t, None)  # Varsity: played and won without a team
    assert cards[C] == cards[G] == (None,) * 5  # the Sub role alone

    # F plays a match later: Join and Team date from then; nothing is taken away when they leave
    league.store(sm, league.Rosters(played={F}), now="2026-11-29T10:00:00")
    league.store(sm, league.Rosters(), now="2026-11-30T10:00:00")
    f = _rows(sm)[F]
    assert (f.joined_at, f.team_at, f.played_at) == ("2026-11-29T10:00:00",) * 3


def test_cards_from_the_old_rules_are_checked_again(tmp_path):
    """Rows from before 2026-11-28 (Rookie only; joined by the leaderboard, Sub by the role alone): a card without a match
    played is taken back, a real one keeps its date."""
    _, sm = open_db(tmp_path / "o.db", 0)
    old = "2026-11-27T10:00:00"
    with sm() as db:
        db.add_all([LeagueMember(discord_id=A, joined_at=old, team_at=old, played_at=old, sub_at=old, last_seen_at=old),
                    LeagueMember(discord_id=D, joined_at=old, last_seen_at=old),  # leaderboard only
                    LeagueMember(discord_id=C, sub_at=old, last_seen_at=old)])  # the role only
        db.commit()
    league.store(sm, league.Rosters(), now="2026-11-28T10:00:00")
    rows = _rows(sm)
    assert (rows[A].joined_at, rows[A].team_at, rows[A].sub_at) == (old, old, old)
    assert (rows[A].roster_at, rows[A].sub_role_at) == (old, old)
    assert rows[D].joined_at is None and rows[C].sub_at is None and rows[C].sub_role_at == old
    league.store(sm, league.Rosters(played={C}), now="2026-11-29T10:00:00")
    assert _rows(sm)[C].sub_at == "2026-11-29T10:00:00"  # still a sub, and now played


def test_earlier_seasons_are_read_once_per_player_and_league(tmp_path):
    _, sm = open_db(tmp_path / "a.db", 0)
    get = fake_site(**SITE, archives={(D, "rookie"): [(3, 2)], (F, "main"): [(1, 0)]})
    r = league.read_rosters(get, lambda s: None)
    league.store(sm, r, now="2026-11-28T10:00:00")
    assert league.store_archives(sm, get, r.ranked, lambda s: None, now="2026-11-28T11:00:00") == 6
    assert league.store_archives(sm, get, r.ranked, lambda s: None) == 0  # never asked twice
    rows = _rows(sm)
    t = "2026-11-28T11:00:00"
    assert (rows[D].played_at, rows[D].won_at, rows[D].joined_at) == (t, t, None)  # played before, never on a team
    assert (rows[F].played_at, rows[F].joined_at, rows[F].team_at) == (t, t, t)  # on a Varsity team, played last season
    assert sorted(p for p in get.asked if p[0].startswith("/api/player/")) == sorted(
        [(f"/api/player/{d}", "rookie") for d in (A, B, D)] + [(f"/api/player/{d}", "main") for d in (E, F, H)])


def test_the_league_table_survives_rebuilds():
    from backend.db import PRESERVED_TABLES
    assert "league_members" in PRESERVED_TABLES
