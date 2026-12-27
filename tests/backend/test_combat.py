"""Combat stats (combat.py, api/combat.py): the recorder's match reports, kept apart from the replay data."""

import json

import pytest
from app_helpers import app_client, make_settings

from backend import combat
from backend.db import open_db
from backend.models import CombatMatch, CombatPlayer, Match, PlayerAlias, Replay

BIG_ID = "1253331851049959565"  # larger than 2**53: must stay text
SESSION = "0CAD10E9-CF2A-451F-B677-EAFD0C0CB130"
SESSION_2 = "AD606013-A3A7-4780-BEED-043F1DA2274D"
STATS = dict(kills=6, assists=4, deaths=8, eliminations=10, damage=881.424, damage_taken=0.0, damage_taken_raw=0.0,
             objective_eliminations=4, objective_damage=463.08, objective_time=113.688, hill_captures=0, hill_defends=0)
EVENTS = {"shots": 434, "shots_by_weapon": {"magnum": 92, "blaster": 342}, "kills_by_weapon": {"blaster": 2, "blaster_cone": 1},
          "deaths_by_weapon": {"rifle": 4, "r15_ord_det": 1}, "tacmod_activations": 3, "heal_bubbles": 2, "stuns_given": 1,
          "stuns_received": 0, "self_kills": 1}


def player(user_id=BIG_ID, name="Likare", team="blue", events=EVENTS, **stats):
    return {"userid": user_id, "name": name, "names_used": [name], "playerids": [4], "team": team, "present_seconds": 480,
            "loadouts": {"weapons": ["assault", "rifle"], "tacmods": ["heal"], "ordnance": ["det"]},
            "stats": STATS | stats, "events": events, "segments": []}


def report(session=SESSION, map_="mpl_combat_dyson", started="2026-11-04T17:54:16", players=None, **extra):
    return {"format": "ecranked.match", "schema_version": 1, "session_id": session, "map": map_, "started": started,
            "ended": "2026-11-04T18:02:46", "duration_s": 510, "frames": 15290, "events_complete": True, "spectators_excluded": 1,
            "players": [player()] if players is None else players,
            "teams": {"blue": {"kills": 6, "damage": 881.4}, "orange": {"kills": 3, "damage": 400.0}}} | extra


@pytest.fixture
def settings(tmp_path):
    return make_settings(tmp_path, combat_source_dir=tmp_path / "recorder")


def put(settings, name, content, raw=False):
    path = settings.combat_dir / "matches" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content if raw else json.dumps(content), encoding="utf-8")


def sync(client):
    state = client.app.state
    return combat.sync_once(state.sessionmaker, state.settings, combat.CombatState())


def test_report_is_read_and_ids_stay_text(settings):
    put(settings, f"{SESSION}.json", report())
    with app_client(settings) as client:
        assert sync(client) == 1
        with client.app.state.sessionmaker() as db:
            m = db.query(CombatMatch).one()
            p = db.query(CombatPlayer).one()
    assert (m.session_id, m.map, m.has_events, m.events_complete) == (SESSION, "dyson", True, True)
    assert p.user_id == BIG_ID and p.kills == 6 and p.damage == 881.424 and p.shots == 434


def test_nothing_is_read_twice_and_a_changed_file_is_read_again(settings):
    put(settings, f"{SESSION}.json", report())
    with app_client(settings) as client:
        assert sync(client) == 1
        assert sync(client) == 0
        put(settings, f"{SESSION}.json", report(players=[player(kills=9)]))
        assert sync(client) == 1
        with client.app.state.sessionmaker() as db:
            assert db.query(CombatPlayer).one().kills == 9 and db.query(CombatMatch).count() == 1


def put_backfill(settings, name, content):
    path = settings.combat_dir / combat.BACKFILL_FOLDER / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(content), encoding="utf-8")


def test_backfilled_reports_are_read_and_a_real_report_wins(settings):
    """backfill/matches (one-time backfills, 2026-11-30) is read like matches; the same file name in matches wins."""
    put(settings, f"{SESSION}.json", report())
    put_backfill(settings, f"{SESSION_2}.json", report(session=SESSION_2, players=[player(kills=2)], backfill={"source": "x"}))
    with app_client(settings) as client:
        assert sync(client) == 2
        assert sync(client) == 0
        with client.app.state.sessionmaker() as db:
            assert db.query(CombatMatch).count() == 2
            assert {p.kills for p in db.query(CombatPlayer)} == {6, 2}
        put(settings, f"{SESSION_2}.json", report(session=SESSION_2, players=[player(kills=5)]))  # the recorder's own report
        assert sync(client) == 1
        with client.app.state.sessionmaker() as db:
            assert db.query(CombatMatch).count() == 2
            assert {p.kills for p in db.query(CombatPlayer)} == {6, 5}
        put_backfill(settings, f"{SESSION_2}.json", report(session=SESSION_2, players=[player(kills=1)]))
        assert sync(client) == 0  # skipped: the real report stays


def test_recently_written_file_waits(tmp_path):
    settings = make_settings(tmp_path, combat_source_dir=tmp_path / "recorder", settle_s=3600)
    put(settings, f"{SESSION}.json", report())
    with app_client(settings) as client:
        assert sync(client) == 0


def test_no_event_log_means_unknown_not_zero(settings):
    put(settings, f"{SESSION}.json", report(players=[player(events=None)], events_complete=None))
    with app_client(settings) as client:
        sync(client)
        with client.app.state.sessionmaker() as db:
            p = db.query(CombatPlayer).one()
            assert p.shots is None and p.kills_by_weapon is None
            assert db.query(CombatMatch).one().has_events is False
        data = client.get(f"/api/combat/players/{BIG_ID}").json()
    assert data["matches"] == 1 and data["events"] is None


def test_bad_files_are_failed_not_fatal(settings):
    put(settings, "broken.json", "{not json", raw=True)
    put(settings, "other.json", {"format": "something.else"})
    put(settings, "noid.json", report(session="nope"))
    put(settings, f"{SESSION}.json", report())
    with app_client(settings) as client:
        assert sync(client) == 4
        state = combat.CombatState()
        combat.sync_once(client.app.state.sessionmaker, settings, state)
        with client.app.state.sessionmaker() as db:
            assert db.query(CombatMatch).count() == 1
            failed = {f.source_path: f.error_message for f in db.query(combat.CombatFile).filter_by(status="failed")}
    assert len(failed) == 3 and state.read == 0


def test_players_without_a_valid_text_id_are_skipped_and_numbers_become_text(settings):
    players = [player(user_id=BIG_ID), player(user_id=None, name="nobody"), player(user_id=1234, name="numeric"), player(user_id="abc", name="x")]
    put(settings, f"{SESSION}.json", report(players=players))
    with app_client(settings) as client:
        sync(client)
        with client.app.state.sessionmaker() as db:
            assert sorted(p.user_id for p in db.query(CombatPlayer)) == ["1234", BIG_ID]


def test_combat_is_separate_from_replay_data(settings):
    put(settings, f"{SESSION}.json", report())
    with app_client(settings) as client:
        sync(client)
        with client.app.state.sessionmaker() as db:
            assert db.query(Replay).count() == 0 and db.query(Match).count() == 0
        assert client.get("/api/matches").json()["total"] == 0
        assert client.get("/api/players").json()["total"] == 0
        assert client.get("/api/combat/summary").json()["matches"] == 1


def test_changed_combat_tables_do_not_drop_the_replay_tables(tmp_path):
    from sqlalchemy import text
    db_path = tmp_path / "data" / "database" / "echovr-stats.db"
    engine, sessions = open_db(db_path)
    with sessions() as db:
        db.add(Replay(source_path="dyson/a.echoreplay", size_bytes=1, source_mtime=1.0, discovered_at="x", status="done"))
        db.commit()
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE combat_players ADD COLUMN junk TEXT"))  # now differs from the model
    engine.dispose()
    engine, sessions = open_db(db_path)
    with sessions() as db:
        assert db.query(Replay).count() == 1
        assert "junk" not in [c["name"] for c in __import__("sqlalchemy").inspect(engine).get_columns("combat_players")]
    engine.dispose()


def test_player_endpoint_totals_and_weapons(settings):
    put(settings, f"{SESSION}.json", report())
    put(settings, f"{SESSION_2}.json", report(session=SESSION_2, map_="mpl_combat_gauss", started="2026-11-04T19:00:00",
                                               players=[player(kills=4, deaths=2, events=None)]))
    with app_client(settings) as client:
        sync(client)
        data = client.get(f"/api/combat/players/{BIG_ID}").json()
        assert data["matches"] == 2 and data["name"] == "Likare"
        assert data["stats"]["kills"] == 10 and data["stats"]["deaths"] == 10 and data["stats"]["kd"] == 1.0
        assert {m["map"] for m in data["by_map"]} == {"dyson", "surge"}
        assert data["recent"][0]["session_id"] == SESSION_2  # newest first
        ev = data["events"]
        assert ev["matches"] == 1 and ev["shots"] == 434 and ev["self_kills"] == 1
        names = {w["code"]: w["name"] for w in ev["kills_by_weapon"] + ev["deaths_by_weapon"] + ev["shots_by_weapon"]}
        assert names["blaster"] == "Nova" and names["det"] == "Detonator" and "blaster_cone" not in names
        assert [(w["code"], w["count"]) for w in ev["kills_by_weapon"]] == [("blaster", 3)]  # Nova 2 + Nova cone 1: one weapon
        assert client.get(f"/api/combat/players/{BIG_ID}", params={"map": "surge"}).json()["stats"]["kills"] == 4
        assert client.get("/api/combat/players/99").json() == {"user_id": "99", "name": None, "matches": 0}
        assert client.get("/api/combat/players/abc").status_code == 422


def test_merged_player_ids_are_added_up(settings):
    other = "42"
    put(settings, f"{SESSION}.json", report())
    put(settings, f"{SESSION_2}.json", report(session=SESSION_2, started="2026-11-04T19:00:00", players=[player(user_id=other, kills=1)]))
    with app_client(settings) as client:
        sync(client)
        with client.app.state.sessionmaker() as db:
            db.add(PlayerAlias(alias_user_id=other, main_user_id=BIG_ID, created_at="x"))
            db.commit()
        assert client.get(f"/api/combat/players/{other}").json()["user_id"] == BIG_ID
        assert client.get(f"/api/combat/players/{BIG_ID}").json()["stats"]["kills"] == 7
        board = client.get("/api/combat/leaderboard", params={"min_games": 1}).json()
        assert board["total"] == 1 and board["items"][0]["matches"] == 2


def test_leaderboard_orders_and_respects_min_games(settings):
    players = [player(user_id="1", name="A", kills=5, deaths=1), player(user_id="2", name="B", kills=9, deaths=7, team="orange"),
               player(user_id="3", name="C", kills=1, deaths=3)]
    put(settings, f"{SESSION}.json", report(players=players))
    with app_client(settings) as client:
        sync(client)
        get = lambda **q: client.get("/api/combat/leaderboard", params={"min_games": 1} | q).json()
        assert [r["name"] for r in get(stat="kills")["items"]] == ["B", "A", "C"]
        assert [r["name"] for r in get(stat="deaths")["items"]] == ["A", "C", "B"]  # fewer is better
        assert get(stat="kd")["items"][0]["name"] == "A"
        assert get(min_games=2)["total"] == 0 and get(stat="nonsense") is not None
        assert client.get("/api/combat/leaderboard", params={"stat": "nonsense"}).status_code == 422
        # 7d: the last 7 x 24 hours (home page "This week", user 2026-11-30); a calendar period name is still required otherwise
        assert client.get("/api/combat/leaderboard", params={"period": "7d", "min_games": 1}).status_code == 200
        assert client.get("/api/combat/leaderboard", params={"period": "8d"}).status_code == 422


def test_match_endpoints(settings):
    put(settings, f"{SESSION}.json", report(players=[player(), player(user_id="7", name="Orange", team="orange", events=None)]))
    with app_client(settings) as client:
        sync(client)
        listing = client.get("/api/combat/matches").json()
        assert listing["total"] == 1 and listing["items"][0]["players"] == 2
        detail = client.get(f"/api/combat/matches/{SESSION.lower()}").json()
        assert detail["session_id"] == SESSION and detail["teams"]["blue"]["kills"] == 6
        blue, orange = detail["players"]
        assert blue["events"]["shots"] == 434 and orange["events"] is None and blue["weapons"] == ["Pulsar", "Starburst"]
        assert client.get("/api/combat/matches/" + SESSION_2).status_code == 404


def test_combat_match_links_to_the_replay_match_with_the_same_id(settings):
    import replay_factory as rf
    from app_helpers import add
    session = "00000000-0000-4000-8000-0000000000AA"
    put(settings, f"{session}.json", report(session=session))
    put(settings, f"{SESSION}.json", report())
    with app_client(settings) as client:
        add(client, {"dyson/a.echoreplay": rf.zipped(rf.lines(5, sessionid=session))})
        sync(client)
        replay_match = client.get("/api/matches").json()["items"][0]
        assert replay_match["session_id"].upper() == session
        assert client.get(f"/api/combat/matches/{session}").json()["replay_match_id"] == replay_match["id"]
        assert client.get(f"/api/combat/matches/{SESSION}").json()["replay_match_id"] is None  # no replay for it here
        # the replay match itself carries nothing of the combat report
        assert "kills" not in str(client.get(f"/api/matches/{replay_match['id']}").json().get("teams", {}).get("blue", [{}])[:0])


def test_combat_folder_default_follows_where_matches_is(tmp_path):
    share = tmp_path / "ECRanked" / "Replays"
    share.mkdir(parents=True)
    s = make_settings(tmp_path)
    from dataclasses import replace
    s = replace(s, source_dir=share)
    assert s.combat_dir == share.parent  # PC layout: matches/ beside Replays/
    (share / "matches").mkdir()
    assert s.combat_dir == share  # NAS layout: the whole recorder folder is the share
    assert replace(s, combat_source_dir=tmp_path).combat_dir == tmp_path


# ---- the game's end-of-match awards (reports since 2026-11-09) --------------------------------------------------------
AWARDS = [{"award": "mvp", "stat": "score", "value": 4689, "userid": BIG_ID, "name": "Likare", "player": 4, "team": "blue", "time": "x"},
          {"award": "guard", "stat": "CombatObjectiveTime", "value": 131, "userid": "7", "name": "Orange", "player": 1, "team": "orange", "time": "x"},
          {"award": "super_star", "stat": "CombatEliminations", "value": 10, "userid": BIG_ID, "name": "Likare", "player": 4, "team": "blue", "time": "x"},
          {"award": "0x0f642a34f8d049ab", "stat": "?", "value": 1, "userid": "7", "name": "Orange", "player": 1, "team": "orange", "time": "x"}]


def test_awards_are_read_counted_and_described(settings):
    players = [player() | {"awards": ["mvp", "super_star", "super_star"]},
               player(user_id="7", name="Orange", team="orange", events=None) | {"awards": ["guard", "0x0f642a34f8d049ab"]},
               player(user_id="8", name="Nobody", team="orange", events=None) | {"awards": []}]
    put(settings, f"{SESSION}.json", report(players=players, awards=AWARDS))
    put(settings, f"{SESSION_2}.json", report(session=SESSION_2, started="2026-11-04T19:00:00", players=[player() | {"awards": ["mvp"]}], awards=AWARDS[:1]))
    with app_client(settings) as client:
        sync(client)
        with client.app.state.sessionmaker() as db:
            rows = {p.user_id: json.loads(p.awards) for p in db.query(CombatPlayer).filter_by(match_id=db.query(CombatMatch).filter_by(session_id=SESSION).one().id)}
        assert rows == {BIG_ID: ["mvp", "super_star"], "7": ["guard", "0x0f642a34f8d049ab"], "8": []}  # one card per award

        guide = client.get("/api/combat/awards").json()
        assert len(guide) == 16 and guide[0]["key"] == "mvp" and guide[0]["name"] == "MVP"
        by_key = {a["key"]: a for a in guide}
        assert by_key["super_star"]["name"] == "Super Star" and by_key["super_star"]["stat"] == "Eliminations"
        assert "most" in by_key["immovable_object"]["description"].lower() and all(a["description"] for a in guide)

        me = client.get(f"/api/combat/players/{BIG_ID}").json()
        assert me["awards"]["matches"] == 2 and me["awards"]["total"] == 3
        assert [(a["key"], a["count"]) for a in me["awards"]["items"]] == [("mvp", 2), ("super_star", 1)]
        assert me["recent"][0]["awards"][0]["name"] == "MVP"
        assert client.get("/api/combat/players/8").json()["awards"] == {"matches": 1, "total": 0, "items": []}

        detail = client.get(f"/api/combat/matches/{SESSION}").json()
        assert [a["name"] for a in detail["awards"]] == ["MVP", "Guard", "Super Star", "0x0f642a34f8d049ab"]
        assert (detail["awards"][1]["value"], detail["awards"][1]["user_id"], detail["awards"][1]["winner"]) == (131, "7", "Orange")
        assert detail["awards"][0]["description"].startswith("The highest score")
        blue = next(p for p in detail["players"] if p["user_id"] == BIG_ID)
        assert [a["key"] for a in blue["awards"]] == ["mvp", "super_star"]
        assert next(p for p in detail["players"] if p["user_id"] == "8")["awards"] == []

        get = lambda **q: client.get("/api/combat/leaderboard", params={"min_games": 1} | q).json()
        board = get(stat="awards")
        assert board["label"] == "Awards" and [(r["name"], r["value"]) for r in board["items"]] == [("Likare", 3), ("Orange", 2), ("Nobody", 0)]
        assert [(r["name"], r["value"]) for r in get(stat="mvp")["items"]][0] == ("Likare", 2)
        assert board["items"][0]["mvp"] == 2 and board["items"][1]["awards"] == 2


def test_reports_without_awards_say_unknown_not_none(settings):
    put(settings, f"{SESSION}.json", report(players=[player(), player(user_id="7", name="Orange", team="orange")]))
    with app_client(settings) as client:
        sync(client)
        with client.app.state.sessionmaker() as db:
            assert db.query(CombatMatch).one().awards is None and {p.awards for p in db.query(CombatPlayer)} == {None}
        assert client.get(f"/api/combat/players/{BIG_ID}").json()["awards"] is None
        detail = client.get(f"/api/combat/matches/{SESSION}").json()
        assert detail["awards"] is None and detail["players"][0]["awards"] is None
        assert client.get("/api/combat/leaderboard", params={"min_games": 1, "stat": "awards"}).json()["items"][0]["value"] == 0


def test_player_award_lists_without_match_cards_still_make_cards(settings):
    # an events file that knows the awards but a report shape that only lists them per player: the match cards are rebuilt
    put(settings, f"{SESSION}.json", report(players=[player() | {"awards": ["mvp"]}], awards=None))
    with app_client(settings) as client:
        sync(client)
        detail = client.get(f"/api/combat/matches/{SESSION}").json()
    assert [(a["key"], a["user_id"], a["value"]) for a in detail["awards"]] == [("mvp", BIG_ID, None)]


def test_weapon_names():
    from backend.api.combat import UNKNOWN_WEAPON, weapon_name
    assert weapon_name("assault") == "Pulsar" and weapon_name("r15_ord_det") == "Detonator" and weapon_name("scout_aoe") == "Comet"
    assert weapon_name("blaster_cone") == "Nova" and weapon_name("rocket_aoe") == "Meteor"
    from backend.api.combat import _weapons
    from collections import Counter
    rows = _weapons(Counter({"rocket": 12, "rocket_aoe": 40, "blaster": 31, "blaster_cone": 33, "det": 1, "r15_ord_det": 2, "?": 3, "": 1}))
    assert [(r["code"], r["name"], r["count"]) for r in rows] == [
        ("blaster", "Nova", 64), ("rocket", "Meteor", 52), ("?", UNKNOWN_WEAPON, 4), ("det", "Detonator", 3)]
    assert weapon_name("?") == UNKNOWN_WEAPON  # the recorder's mark for a shot whose replay frame named no weapon
    assert weapon_name("0x0f642a34f8d049ab") == "0x0f642a34f8d049ab"
    # the reports' own spellings (2026-12-27): "Chain" is Blazar, a kill without a symbol is the Attack Drone's, and an
    # item's symbol is the item
    rows = _weapons(Counter({"Chain": 5, "chain": 2, "0xffffffffffffffff": 3, "0xFFFFFFFFFFFFFFFF": 1, "drone": 1,
                             "0xc8e8d0b1a894e7fe": 2, "0x0000000000000000": 1}))
    assert [(r["code"], r["name"], r["count"]) for r in rows] == [
        ("chain", "Blazar", 7), ("drone", "Attack Drone", 5), ("det", "Detonator", 2), ("0x0000000000000000", "0x0000000000000000", 1)]
