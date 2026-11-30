"""The Combat achievements (combat_achievements.py): only the recorder's reports, apart from the replay rules, on the same page."""

import ast
from pathlib import Path

import replay_factory as rf
from app_helpers import act, add, app_client, make_settings

from backend import achievement_sheet, admin_actions as actions, combat_achievements as ca, icons
from backend.achievements import RULES, evaluate, medal_times, rule_notes
from backend.models import CombatFile, CombatMatch, CombatPlayer, PlayerAlias
from backend.profile_achievements import COUNTED_RULES, PROFILE_RULES

RULES_HERE = ca.COMBAT_RULES
STARTED = "2026-11-05T20:00:00"


def game(kills=0, assists=0, deaths=5, damage=0.0, objective=0, time_s=0.0, top=False, started=STARTED, awards=(), map_="dyson"):
    return ca.CombatGame(started, kills, assists, deaths, damage, objective, time_s, top, awards=tuple(awards), map=map_)


def results(games):
    return {r["id"]: r for r in evaluate(games, RULES_HERE)}


def test_kept_apart_from_the_replay_rules():
    ids = {r.id for r in RULES_HERE}
    retired = {164, 165, 166, 167, 168, 169, 198, 199, 200, 202, 203}  # one-game repeats, retired 2026-11-26 (D64)
    assert ids == (set(range(164, 179)) | set(range(198, 201)) | (set(range(202, 222)) - {211, 212, 216, 218}) | (set(range(233, 244)) - {241, 243}) | set(range(249, 265)) | {293, 294, 295, 302, 303}) - retired and not ids & {r.id for r in RULES}
    assert all(r.group == "Combat" and r.new and r.counted for r in RULES_HERE)  # full challenges since 2026-11-27 (user: "Make Combat count")
    # the module cannot read a replay table: it imports only the combat ones
    tree = ast.parse(Path(ca.__file__).read_text(encoding="utf-8"))
    models = {a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module == "models" for a in n.names}
    assert models == {"CombatFile", "CombatMatch", "CombatPlayer"}


def test_one_game_ladders():
    assert results([game(kills=12, deaths=0)])[170]["progress"] == 1 and results([game(kills=9, deaths=0)])[170]["progress"] == 0.75
    assert results([game(kills=19, deaths=1)])[170]["progress"] == 0 and results([game(kills=3, deaths=0)])[170]["progress"] < 0.25  # medals since 2026-11-28
    assert rule_notes(next(x for x in RULES_HERE if x.id == 170)) == ["Best game", "4+ min games", "2+ players per team"]  # Combat: 2v2 and up (user, 2026-11-27)


def test_days_and_all_time():
    games = [game(kills=6, assists=8, damage=100.0, objective=5, top=True, started="2026-11-04T20:00:00"),
             game(kills=7, assists=5, damage=200.0, objective=5), game(kills=3, assists=8, damage=300.0)]
    r = results(games)
    assert r[171]["count"] == 10 and r[172]["count"] == 13  # the best day: 7 + 3 kills, 5 + 8 assists
    assert r[173]["count"] == 16 and r[174]["count"] == 21 and r[175]["count"] == 600
    assert r[176]["count"] == 1 and r[177]["count"] == 2 and r[178]["count"] == 1


def test_assists_are_above_kills_at_every_medal():
    levels = {r.id: r.levels for r in RULES_HERE}
    for kills, assists in ((171, 172), (209, 210), (173, 174)):
        assert all(a > k for k, a in zip(levels[kills], levels[assists]))


def test_second_set_one_game_and_one_day():
    r = results([game(kills=9, assists=7, deaths=3, objective=8, top=True), game(kills=12, deaths=4, damage=5000.0, time_s=300.0, top=True)])
    assert r[204]["count"] == 5000 and r[206]["count"] == 5 and r[208]["count"] == 2  # one day: 300 s = 5 min, two top-fragger games


def test_time_on_the_objective_counts_on_capture_point_maps_only():
    """Hold the Hill, Anomaly Watch and The Anomaly Doesn't Move: Dyson and Combustion only (user, 2026-11-28)."""
    r = results([game(time_s=600.0), game(time_s=240.0, map_="combustion"), game(time_s=120.0, map_="fission"),
                 game(time_s=60.0, map_="surge"), game(time_s=900.0, map_="")])
    assert r[206]["count"] == r[217]["count"] == 14  # 600 + 240 s
    assert r[294]["count"] == 14  # the same 14 min on one day: under the silver target (15), so no 3 days needed (gold+ only)
    assert r[206]["name"] == "Hold the Hill" and not {285, 286, 287} & set(r)


def test_ids_are_unique_across_every_rule_set():
    """Replay, Combat, profile and league challenges share one id space (285-287 once collided with the league's 280-282)."""
    from backend.profile_achievements import EXTRA_RULES
    names = {}  # the same rule may sit in two of the lists (EXTRA_RULES holds the Combat ones): one name per id
    for r in RULES + RULES_HERE + PROFILE_RULES + EXTRA_RULES:
        assert names.setdefault(r.id, r.name) == r.name, f"id {r.id}: {names[r.id]} / {r.name}"
    assert rule_notes(next(x for x in RULES_HERE if x.id == 209))[0] == "Best 7 days"


def test_any_7_days_is_a_rolling_window():
    games = [game(kills=70, deaths=1, started="2026-11-05T20:00:00"), game(kills=70, deaths=90, started="2026-11-11T19:00:00"),
             game(kills=70, deaths=1, started="2026-11-13T21:00:00")]
    r = results(games)
    assert r[209]["count"] == 140 and r[214]["count"] == 1  # 5 + 11 Nov and 11 + 13 Nov fit in 7 days, all three do not;
    # 140 kills on 2 days: under the silver target (150), gold and up need 3 different days (2026-11-30; silver+ 2026-11-28)
    assert results(games + [game(kills=200, started="2026-11-13T22:00:00")])[209]["count"] == 150  # 340 on 2 days: held at silver
    assert results(games + [game(kills=70, started="2026-11-12T20:00:00")])[209]["count"] == 210  # 11, 12 and 13 Nov
    assert r[173]["count"] == 210 and r[221]["count"] == 2  # all time keeps everything
    times = medal_times(games, RULES_HERE)
    assert times[209]["bronze"] == "2026-11-05T20:00:00"  # at the game that reached it (2026-11-29; was the window's last game)


def test_award_cards():
    games = [game(awards=["mvp", "guard"], started="2026-11-05T20:00:00"), game(awards=["mvp"], started="2026-11-05T21:00:00"),
             game(awards=["medic"], started="2026-11-12T20:00:00"), game()]
    r = results(games)
    assert r[233]["count"] == 2 and r[234]["count"] == 2 and r[235]["count"] == 2  # MVP: day, 7 days, all time
    assert r[236]["count"] == 1 and r[237]["count"] == 1 and r[238]["count"] == 1 and r[239]["count"] == 1
    assert r[240]["count"] == 0 and r[242]["count"] == 0
    # the 7-day cards follow the 3-day rule too (user, 2026-11-28; gold and up since 2026-11-30): 5 Guard cards on 2 days stop
    # at silver (3), on 3 days gold (5)
    two_days = [game(awards=["guard"], started=s) for s in ("2026-11-05T20:00:00", "2026-11-05T21:00:00", "2026-11-05T22:00:00",
                                                            "2026-11-06T20:00:00", "2026-11-06T21:00:00")]
    assert results(two_days)[236]["count"] == 3 and results(two_days)[236]["tier"] == "silver"
    three_days = two_days + [game(awards=["guard"], started="2026-11-07T21:00:00")]
    assert results(three_days)[236]["count"] == 6 and results(three_days)[236]["tier"] == "gold"
    one = results([game(awards=["mvp"]), game(awards=["medic"])])
    assert one[249]["progress"] == 1 and one[252]["progress"] == 1 and one[254]["progress"] == 0 and one[263]["progress"] == 0  # one medal each
    assert results([game(awards=["hot_shot", "x"])])[242]["count"] == 1  # an unknown card is just not counted for a rule


def test_medal_dates():
    times = medal_times([game(kills=150, started="2026-11-04T20:00:00"), game(kills=800)], RULES_HERE)  # Ring Debris: 120 / 850 / 1,700 / 2,900 kills
    assert times[173]["bronze"].startswith("2026-11-04") and times[173]["silver"].startswith("2026-11-05")


def _report(db, session, started=STARTED, duration=400.0, players=()):
    """players: (user id, team, present seconds, kills, assists)"""
    f = CombatFile(source_path=f"matches/{session}.json", size_bytes=1, source_mtime=1.0, status="done", processed_at=started)
    db.add(f)
    db.flush()
    m = CombatMatch(file_id=f.id, session_id=session, map="dyson", started_at=started, ended_at=started, duration_s=duration,
                    has_events=False, events_complete=None, teams="{}")
    db.add(m)
    db.flush()
    db.add_all(CombatPlayer(match_id=m.id, user_id=u, name=f"name{u}", team=t, present_s=s, kills=k, assists=a, deaths=1, eliminations=k + a, damage=0.0,
                            objective_eliminations=0, objective_damage=0.0, objective_time=0.0, hill_captures=0, hill_defends=0)
               for u, t, s, k, a in players)


FULL = [("1", "blue", 400.0, 9, 2), ("2", "blue", 400.0, 3, 11), ("3", "blue", 400.0, 0, 0),
        ("4", "orange", 400.0, 12, 0), ("5", "orange", 400.0, 0, 0), ("6", "orange", 400.0, 0, 0)]


def test_combat_challenges_count_from_2v2(tmp_path):
    """Combat challenges count games of 2v2 and up (user, 2026-11-27: was 3v3); a 2v1 does not count."""
    from backend.db import open_db

    engine, sessions = open_db(tmp_path / "s.db", 0)
    with sessions() as db:
        _report(db, "A0000000-0000-0000-0000-000000000011", players=FULL[:2] + FULL[3:5])  # 2v2
        _report(db, "A0000000-0000-0000-0000-000000000012", started="2026-11-05T21:00:00", players=FULL[:2] + FULL[3:4])  # 2v1
        db.commit()
        games = ca.load_games(db, {})[0]
    assert len(games["1"]) == 1 and len(games["5"]) == 1 and "3" not in games
    assert ca.MIN_PER_TEAM == 2
    engine.dispose()

def test_objective_damage_heals_and_stuns(tmp_path):
    """Siege Breaker reads every report; Field Medic and Shock Trooper only a complete event log, whose counts can be trusted."""
    from backend.db import open_db

    engine, sessions = open_db(tmp_path / "t.db", 0)
    def report(session, has_events, complete):
        with sessions() as db:
            _report(db, session, players=FULL)
            db.flush()
            m = db.query(CombatMatch).filter_by(session_id=session).one()
            m.has_events, m.events_complete = has_events, complete
            p = db.query(CombatPlayer).filter_by(match_id=m.id, user_id="1").one()
            p.objective_damage, p.heal_bubbles, p.stuns_given = 950.0, 6, 3
            db.commit()
    report("complete", True, True)
    with sessions() as db:
        g = ca.load_games(db, {})[0]["1"][0]
    assert (g.objective_damage, g.heal_bubbles, g.stuns_given) == (950.0, 6, 3)
    report("cut short", True, False)
    report("no log", False, None)
    with sessions() as db:
        later = ca.load_games(db, {})[0]["1"][1:]
    assert [(x.objective_damage, x.heal_bubbles, x.stuns_given) for x in later] == [(950.0, 0, 0), (950.0, 0, 0)]
    engine.dispose()


def _body(client, url):
    response = client.get(url)
    assert response.status_code == 200, response.text
    return response.json()


def test_reports_alone_count_on_the_same_page(tmp_path):
    with app_client(make_settings(tmp_path)) as client:
        add(client, {"dyson/a.echoreplay": rf.plain(rf.lines(20))})  # a replay, unrelated to the reports
        act(client, actions.set_challenge_window, "2026-01-01", None)
        sessions = client.app.state.sessionmaker
        blue = str(rf.BIG_USER_ID)
        before = _body(client, f"/api/players/{blue}/achievements")
        assert {r["progress"] for r in before["items"] if r["group"] == "Combat"} == {0}
        with sessions() as db:
            _report(db, "A0000000-0000-0000-0000-000000000001", players=FULL)  # no replay has this session id
            _report(db, "A0000000-0000-0000-0000-000000000002", players=FULL[:2] + FULL[3:4])  # 2v1: too small (2v2 and up count, user 2026-11-27)
            # player 1 is there for 100 s only: not counted for them, but their 30 kills still top the match
            _report(db, "A0000000-0000-0000-0000-000000000003", players=[("1", "blue", 100.0, 30, 0), ("8", "blue", 400.0, 0, 0)] + FULL[1:])
            db.add(PlayerAlias(alias_user_id="77", main_user_id="2", created_at="x"))
            _report(db, "A0000000-0000-0000-0000-000000000004", started="2026-11-05T21:00:00", players=FULL + [("77", "blue", 400.0, 5, 1)])
            db.commit()

        def page(uid):
            answer = _body(client, f"/api/players/{uid}/achievements")
            return answer, {r["id"]: r for r in answer["items"]}

        answer, one = page("1")  # a player the replays never saw has a page
        assert answer["name"] == "name1" and answer["games"] == 0 and answer["total"] == len(COUNTED_RULES) and len(answer["items"]) == len(RULES) + len(RULES_HERE) + len(PROFILE_RULES)  # + Edit your Bio and the George League ones (profile_achievements)
        assert one[173]["count"] == 18  # 2 counted matches: the 2v1 and the 100 s one do not count
        _, two = page("2")
        assert two[173]["count"] == 14  # 3 + 3 + (3 + 5 from the merged id)
        assert two[174]["count"] == 34  # 11 + 11 + (11 + 1 from the merged id)
        assert page("77")[1][173]["count"] == two[173]["count"]  # the merged id shows its main player's cards
        assert page("4")[1][176]["count"] == 2 and page("1")[1][176]["count"] == 0  # Top Fragger: not in the match player 1 topped

        # the replay page's totals do not move
        after = _body(client, f"/api/players/{blue}/achievements")
        assert after["overall"] == before["overall"] and after["completed"] == before["completed"] and after["total"] == before["total"]

        catalogue = {r["id"]: r for r in _body(client, "/api/achievements")}
        assert catalogue[173]["counted"] is True and catalogue[7]["counted"] is True and catalogue[173]["unlocked_share"] is None  # nobody has 10+ games yet
        assert any(e["id"] in {x.id for x in RULES_HERE} and e["user_id"] == "4" for e in _body(client, "/api/achievements/recent"))
        assert client.get("/api/players/nobody/achievements").status_code == 404


def test_challenge_period_applies(tmp_path):
    with app_client(make_settings(tmp_path)) as client:
        act(client, actions.set_challenge_window, "2026-11-05", None)
        with client.app.state.sessionmaker() as db:
            _report(db, "B0000000-0000-0000-0000-000000000001", started="2026-11-04T20:00:00", players=FULL)
            _report(db, "B0000000-0000-0000-0000-000000000002", players=FULL)
            db.commit()
        items = {r["id"]: r for r in _body(client, "/api/players/1/achievements")["items"]}
        assert items[173]["count"] == 9


def test_icons_and_sheet_know_them():
    assert ca.COMBAT_RULES[0].id in icons.RULE_IDS and icons.default(170) == "deaths.png"
    assert any(row["id"] == 170 for row in achievement_sheet.name_and_rule())


def test_one_match_award_cards_and_flawless_are_won_or_not():
    """User, 2026-11-26: "there is no point having different medals, it is just won / not won": one tier, the crown."""
    binary = {r.id for r in RULES_HERE if r.binary}
    assert binary == set(range(249, 265))  # Flawless Chassis has medals since 2026-11-28
    won = results([game(awards=["mvp"])])[249]
    assert (won["binary"], won["tier"], won["progress"]) == (True, "crown", 1)
    assert results([game(awards=[])])[249]["tier"] is None
    assert results([game(awards=["mvp"])])[235]["binary"] is False  # the "total cards won" ladders keep their tiers
