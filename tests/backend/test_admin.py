"""Player merges, challenge period, reprocess: run from the admin console (backend.admin_actions); the website
only reads."""

from datetime import timedelta

import pytest
import replay_factory as rf
from app_helpers import act, add, app_client, make_settings, replay_by_path, sync

from sqlalchemy import select

from backend import admin_actions as actions
from backend.achievements import RULES
from backend.combat_achievements import COMBAT_RULES
from backend.profile_achievements import COUNTED_RULES, PROFILE_RULES
from backend.api.achievements import REVEALED_IDS
from backend.models import PlayerAlias


def match(players_blue, players_orange, **kw):
    return rf.plain(rf.lines(30, teams=[{"players": players_blue}, {"players": players_orange}, {}], **kw))


@pytest.fixture
def client(tmp_path):
    with app_client(make_settings(tmp_path)) as c:
        add(c, {
            # "Alt" (200) and "Main" (100) never play together; "Mate" (300) plays with both
            "dyson/1.echoreplay": match([rf.player(100, "Main")], [rf.player(300, "Mate", 1)], blue_round_score=1),
            "dyson/2.echoreplay": match([rf.player(100, "Main")], [rf.player(300, "Mate", 1)]),
            "surge/3.echoreplay": match([rf.player(200, "Alt")], [rf.player(300, "Mate", 1)], payload=True),
        })
        yield c


def snapshot(client):
    """Everything the site shows per player, keyed by user id."""
    out = {}
    for p in client.get("/api/players", params={"limit": 200}).json()["items"]:
        profile = client.get(f"/api/players/{p['user_id']}").json()
        out[p["user_id"]] = {
            "name": profile["name"], "stats": profile["stats"], "loadouts": profile["loadouts"],
            "matches": sorted(m["replay_id"] for m in profile["recent_matches"]),
        }
    return out


def wait(client):
    client.app.state.worker.wait_idle()


def test_website_is_read_only(client):
    for method, url in (("post", "/api/admin/players/merge"), ("put", "/api/admin/challenges"),
                        ("delete", "/api/admin/aliases/200"), ("post", "/api/replays/1/reprocess"),
                        ("post", "/api/replays/repair-failed"), ("post", "/api/import/scan")):
        r = getattr(client, method)(url)
        assert r.status_code == 405 and r.json()["error_code"] == "read_only", url


def test_import_lists_are_not_on_the_website(tmp_path):
    with app_client(make_settings(tmp_path, import_api=False)) as c:
        for url in ("/api/import", "/api/replays", "/api/replays/1"):
            assert c.get(url).status_code == 404, url
        assert c.get("/api/health").status_code == 200


def test_merge_then_undo_restores_everything(client):
    before = snapshot(client)
    assert set(before) == {"100", "200", "300"}

    result = act(client, actions.merge_players, "100", ["200"])
    assert (len(result.moved), result.requeued) == (1, [])  # the alt never played with the main: no re-read
    wait(client)
    merged = snapshot(client)
    assert set(merged) == {"100", "300"}  # the alt no longer shows as its own player
    assert merged["100"]["stats"]["games"] == 3
    assert merged["100"]["stats"]["games_by_map"] == {"dyson": 2, "surge": 1}
    assert client.get("/api/players/100").json()["merged_ids"] == ["200"]
    assert merged["300"] == before["300"]  # other players untouched

    # undo
    assert len(act(client, actions.unmerge_player, "200")) == 3
    wait(client)
    assert snapshot(client) == before  # identical: nothing lost


def test_merged_id_leaves_search_and_opens_the_main_profile(client):
    act(client, actions.merge_players, "100", ["200"])
    wait(client)
    assert {p["user_id"] for p in client.get("/api/search", params={"q": "a"}).json()["players"]} == {"100", "300"}
    old_link = client.get("/api/players/200").json()  # old links to the alt
    assert (old_link["user_id"], old_link["stats"]["games"]) == ("100", 3)

    act(client, actions.unmerge_player, "200")
    wait(client)
    assert {p["user_id"] for p in client.get("/api/search", params={"q": "a"}).json()["players"]} == {"100", "200", "300"}
    assert client.get("/api/players/200").json()["user_id"] == "200"


def test_merge_survives_rebuild(client):
    act(client, actions.merge_players, "100", ["200"])
    wait(client)
    for r in client.get("/api/replays").json()["items"]:  # reprocess everything from the files
        act(client, actions.reprocess, r["id"])
    wait(client)
    assert client.get("/api/players/100").json()["stats"]["games"] == 3


def reprocess_everything(client):
    for r in client.get("/api/replays").json()["items"]:
        act(client, actions.reprocess, r["id"])
    wait(client)


def test_in_place_merge_matches_a_full_reprocess(client):
    """The fast path must store exactly what re-reading the files would (later start times, so the main player's
    shown name, the one from their latest match, does not depend on processing order)."""
    later = rf.START + timedelta(days=1)
    add(client, {"surge/4.echoreplay": match([rf.player(400, "Alt2")], [rf.player(300, "Mate", 1)], payload=True,
                                             start=later + timedelta(hours=1)),
                 "dyson/5.echoreplay": match([rf.player(200, "Alt")], [rf.player(400, "Alt2", 1)], start=later),
                 # 100 seen last, so it is the record kept below (a merge keeps the one seen most recently)
                 "dyson/6.echoreplay": match([rf.player(100, "Main")], [rf.player(300, "Mate", 1)], start=later + timedelta(hours=2))})
    act(client, actions.merge_players, "200", ["400"])  # 400 played with 200: re-read; 400 seen later: 200 goes into it
    wait(client)
    result = act(client, actions.merge_players, "100", ["200"])  # 400 follows 200 into 100
    assert len(result.moved) == 2 and len(result.requeued) == 1  # dyson/5 has two of the ids: re-read
    wait(client)
    in_place = snapshot(client)
    assert set(in_place) == {"100", "300"}
    reprocess_everything(client)
    assert snapshot(client) == in_place


def test_alias_and_main_in_same_match_stay_separate(client):
    add(client, {"dyson/4.echoreplay": match([rf.player(100, "Main")], [rf.player(200, "Alt", 1)])})
    result = act(client, actions.merge_players, "100", ["200"])
    assert len(result.requeued) == 1  # both ids in one match: re-read from the file
    wait(client)
    m = client.get("/api/matches", params={"player": "100"}).json()["total"]
    assert m == 4  # 3 own + the alt's match
    rid = replay_by_path(client, "dyson/4.echoreplay")["id"]
    both = next(x for x in client.get("/api/matches").json()["items"] if x["replay_id"] == rid)
    players = client.get(f"/api/matches/{both['id']}").json()["teams"]
    assert {p["name"] for t in players.values() for p in t} == {"Main", "Alt"}  # nobody dropped


def test_merge_keeps_the_earliest_first_seen(client):
    """Merging an older account into a newer main one keeps the older first-seen date: from the moved matches, and
    from the account's own record when the match that set it is no longer stored (a removed replay keeps players)."""
    from backend import persist

    later = rf.START + timedelta(days=30)
    add(client, {"dyson/4.echoreplay": match([rf.player(500, "New")], [rf.player(300, "Mate", 1)], start=later),
                 "dyson/5.echoreplay": match([rf.player(600, "Old")], [rf.player(300, "Mate", 1)],
                                             start=later - timedelta(days=10)),
                 "dyson/6.echoreplay": match([rf.player(600, "Old")], [rf.player(300, "Mate", 1)],
                                             start=later - timedelta(days=20))})
    oldest = client.get("/api/players/600").json()["first_seen_at"]  # set by dyson/6
    assert oldest < client.get("/api/players/500").json()["first_seen_at"]
    with client.app.state.sessionmaker() as db:
        persist.delete_match(db, replay_by_path(client, "dyson/6.echoreplay")["id"])
        db.commit()

    act(client, actions.merge_players, "500", ["600"])  # newer main, older alt
    wait(client)
    merged = client.get("/api/players/500").json()
    assert merged["first_seen_at"] == oldest
    assert merged["stats"]["games"] == 2  # dyson/4 + dyson/5 (dyson/6 is no longer stored)


def test_merge_suggestions(client):
    """Same name ignoring case / punctuation (also an earlier name), never an already merged id; ids that played
    together are flagged and listed last; the player with the most games is suggested as the one to keep."""
    from backend.merge_suggestions import suggestions

    add(client, {
        "dyson/4.echoreplay": match([rf.player(400, "main")], [rf.player(300, "Mate", 1)]),  # "Main", other case
        "dyson/5.echoreplay": match([rf.player(500, "Mate-")], [rf.player(300, "Mate", 1)]),  # played with 300
        "dyson/6.echoreplay": match([rf.player(600, "Al")], [rf.player(300, "Mate", 1)]),  # too short to suggest
    })
    with client.app.state.sessionmaker() as db:
        groups = {frozenset(p["user_id"] for p in g["players"]): g for g in suggestions(db)}
    assert set(groups) == {frozenset({"100", "400"}), frozenset({"300", "500"})}
    main = groups[frozenset({"100", "400"})]
    assert (main["keep"], main["exact"], main["played_together"]) == ("100", False, 0)  # 100 has 2 games
    mate = groups[frozenset({"300", "500"})]
    assert mate["played_together"] == 1 and mate["keep"] == "300"
    with client.app.state.sessionmaker() as db:
        assert [g["played_together"] for g in suggestions(db)] == [0, 1]  # flagged last

    act(client, actions.merge_players, "100", ["400"])
    wait(client)
    with client.app.state.sessionmaker() as db:
        assert [sorted(p["user_id"] for p in g["players"]) for g in suggestions(db)] == [["300", "500"]]


def test_merge_validation(client):
    with pytest.raises(actions.AdminError, match="at least one"):
        act(client, actions.merge_players, "100", ["100"])
    with pytest.raises(actions.AdminError, match="not found"):
        act(client, actions.merge_players, "999", ["200"])
    with pytest.raises(actions.AdminError, match="not found"):
        act(client, actions.merge_players, "100", ["999"])
    with pytest.raises(actions.AdminError, match="No merge"):
        act(client, actions.unmerge_player, "555")


def test_unreadable_reprocess_keeps_previous_results(client):
    settings = client.app.state.settings
    rid = replay_by_path(client, "dyson/1.echoreplay")["id"]
    (settings.source_dir / "dyson" / "1.echoreplay").unlink()  # share offline / file gone
    act(client, actions.reprocess, rid)
    wait(client)
    replay = client.get(f"/api/replays/{rid}").json()
    assert replay["status"] == "done" and replay["match_id"]
    assert "previous results kept" in replay["warnings"][0]


def test_challenge_period(client):
    info = client.get("/api/challenges").json()
    peek = info.pop("peek")
    # the Challenges page headline (2026-11-30): counted challenges per period, and the tiers to reach in all
    summary = info.pop("summary")
    assert sum(summary["periods"].values()) == len(COUNTED_RULES) and summary["tiers"] >= len(COUNTED_RULES)
    # "previews": the preview role sees achievements before the launch (the same for everyone; whether this visitor has
    # the role is in /api/auth/me)
    assert info == {"start": None, "end": None, "updated_at": None, "launched": False, "active": False, "previews": True,
                    "visibility": "everyone", "total": len(COUNTED_RULES), "mega_public": False}  # + George League (user, 2026-11-27)
    # the sneak peek gives counts and pictures; only the revealed few have names and descriptions
    assert sum(peek["periods"].values()) == len(RULES) + len(COMBAT_RULES) and peek["icons"]
    assert [a["id"] for a in peek["revealed"]] == list(REVEALED_IDS)
    hidden = str(peek["periods"]) + str(peek["icons"])
    assert not any(r.name in hidden or r.description in hidden for r in RULES)
    rest = [r for r in RULES if r.id not in REVEALED_IDS]
    assert not any(r.name in str(peek) or r.description in str(peek) for r in rest)
    assert client.get("/api/players/100/achievements").status_code == 403  # coming soon
    # the fixture's matches are 1v1, which count for no challenge (2v2 and up, user 2026-11-28): two 2v2 ones of their own
    add(client, {f"dyson/2v2-{i}.echoreplay": rf.plain(rf.lines(30, teams=rf.two_v_two())) for i in range(2)})
    player = f"/api/players/{rf.BIG_USER_ID}/achievements"
    act(client, actions.set_challenge_window, "2026-01-01", None)
    before = client.get(player).json()
    assert before["games"] == 2

    with pytest.raises(actions.AdminError, match="on or before"):
        act(client, actions.set_challenge_window, "2026-11-02", "2026-11-01")
    assert act(client, actions.set_challenge_window, "2026-01-01", "2026-01-31") == ("2026-01-01", "2026-01-31")
    after = client.get(player).json()
    assert after["games"] == 0 and after["overall"] == 0  # sample matches are on 2026-10-28
    assert after["window"] == {"start": "2026-01-01", "end": "2026-01-31"}

    act(client, actions.set_challenge_window, "2026-01-01", None)
    assert client.get(player).json()["games"] == 2


def test_settings_and_merges_survive_database_rebuild(tmp_path):
    import sqlite3

    settings = make_settings(tmp_path)
    with app_client(settings) as c:
        add(c, {"dyson/1.echoreplay": match([rf.player(100, "Main")], [rf.player(200, "Alt", 1)])})
        act(c, actions.set_challenge_window, "2026-01-01", None)
        add(c, {"dyson/2.echoreplay": match([rf.player(300, "Other")], [rf.player(200, "Alt", 1)])})
        act(c, actions.merge_players, "100", ["300"])
    con = sqlite3.connect(settings.db_path)
    con.execute("ALTER TABLE replays ADD COLUMN junk TEXT")  # forces a full rebuild
    con.commit()
    con.close()
    with app_client(settings) as c:
        assert c.get("/api/challenges").json()["start"] == "2026-01-01"
        with c.app.state.sessionmaker() as db:
            assert [a.alias_user_id for a in db.scalars(select(PlayerAlias))] == ["300"]
        sync(c)  # re-import from the share
        assert c.get("/api/matches").json()["total"] == 2


def test_rarity_and_recent(client):
    act(client, actions.set_challenge_window, "2026-01-01", None)
    rules = client.get("/api/achievements").json()
    assert len(rules) == len(RULES) + len(COMBAT_RULES) + len(PROFILE_RULES) and "unlocked_share" in rules[0]
    recent = client.get("/api/achievements/recent").json()
    assert isinstance(recent, list)
    assert all({"date", "name", "achievement"} <= set(e) for e in recent)


def test_merge_keeps_the_record_seen_most_recently(client):
    """User, 2026-11-27: "the master record should always be the most recent seen account", whichever is named as main.
    Pinned challenges (D68) follow the merged record to the kept one."""
    from backend.models import ChallengePin

    later = rf.START + timedelta(days=30)
    add(client, {"dyson/4.echoreplay": match([rf.player(700, "Newest")], [rf.player(300, "Mate", 1)], start=later)})
    with client.app.state.sessionmaker() as db:
        db.add(ChallengePin(user_id="100", achievement_id=RULES[0].id, pinned_at="2026-11-27T10:00:00"))
        db.commit()
    result = act(client, actions.merge_players, "100", ["700"])  # 100 named as main, 700 seen last
    wait(client)
    assert result.main == "700"
    with client.app.state.sessionmaker() as db:
        assert db.get(PlayerAlias, "100").main_user_id == "700" and db.get(PlayerAlias, "700") is None
        assert [(p.user_id, p.achievement_id) for p in db.query(ChallengePin)] == [("700", RULES[0].id)]
    assert client.get("/api/players/700").json()["stats"]["games"] == 3  # dyson/1, 2 and 4


def test_hidden_stats_survive_a_merge_and_its_undo(client):
    """Review 2026-11-27: a player with their win-loss hidden stays hidden whichever record is kept, and after an undo."""
    later = rf.START + timedelta(days=30)
    add(client, {"dyson/4.echoreplay": match([rf.player(700, "Newest")], [rf.player(300, "Mate", 1)], start=later)})
    with client.app.state.sessionmaker() as db:
        actions.set_player_stats_hidden(db, "win_loss", "100", True)
    act(client, actions.merge_players, "100", ["700"])  # 700 kept (seen last)
    wait(client)
    with client.app.state.sessionmaker() as db:
        assert set(actions.hidden_players(db, "win_loss")) == {"100", "700"}
        actions.unmerge_player(db, "100")
        assert "100" in actions.hidden_players(db, "win_loss")  # the person who asked stays hidden


def test_queued_first_or_hidden_before_is_no_error(client):
    """prioritise and hide_unrepairable save all rows in one statement: what is there already stays one row."""
    from sqlalchemy import update

    from backend.models import HiddenReplay, PriorityReplay, Replay
    with client.app.state.sessionmaker() as db:
        for ids in ([], [2, 1, 2], [3, 1]):
            actions.prioritise(db, ids)
        assert sorted(db.scalars(select(PriorityReplay.replay_id))) == [1, 2, 3]
        db.rollback()  # the worker must not see them
        db.execute(update(Replay).values(status="failed", error_code="empty"))
        db.commit()
        assert len(actions.hide_unrepairable(db)) == 3
        assert actions.hide_unrepairable(db) == []  # none left to hide
        db.execute(update(HiddenReplay).values(hidden_at="2026-01-01"))
        assert db.scalars(select(HiddenReplay.source_path).order_by(HiddenReplay.source_path)).all() == [
            "dyson/1.echoreplay", "dyson/2.echoreplay", "surge/3.echoreplay"]
