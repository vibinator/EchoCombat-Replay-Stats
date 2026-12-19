"""The sums kept per player and month (backend/totals.py) always say what the matches say."""

import random

import pytest
from sqlalchemy import and_, func, select, text

import replay_factory as rf
from app_helpers import add, app_client, make_settings
from backend import aliases, persist, totals
from backend.api import leaderboard
from backend.db import open_db
from backend.worker import Worker
from backend.models import Match, MatchPlayer

PERIODS = [(None, None), (None, "2026-03-01"), ("2026-02-01", None), ("2026-01-15", "2026-03-10T12:00:00"), ("2026-02-03", "2026-02-20"),
           ("2025-12-31", "2026-02-01"), ("2027-01-01", None)]


@pytest.fixture
def archive(tmp_path):
    """Matches spread over four months, two maps, private and public ones, with two players new every now and then."""
    with app_client(make_settings(tmp_path, counted_stats=True)) as client:
        # the worker adds the changed months up by itself within seconds: here the tests say when
        client.app.state.worker._refresh_totals = lambda: None
        rng = random.Random(7)
        files = {}
        for i in range(24):
            people = rng.sample(range(50, 58), 4)
            teams = [{"players": [rf.player(p, f"P{p}", n) for n, p in enumerate(people[:2])]},
                     {"players": [rf.player(p, f"P{p}", n + 2) for n, p in enumerate(people[2:])]}]
            start = rf.START.replace(year=2026, month=rng.randrange(1, 5), day=rng.randrange(1, 29), hour=rng.randrange(24))
            files[f"{i}.echoreplay"] = rf.plain(rf.lines(12, start=start, teams=teams, payload=rng.random() < 0.5,
                                                         private_match=rng.random() < 0.3))
        add(client, files)
        with client.app.state.sessionmaker() as db:  # seconds-long matches never count: decide some do, with differing numbers
            for row in db.scalars(select(Match)):
                row.counted_for_stats = rng.randrange(2)
                row.winner = rng.choice(("blue", "orange", None))
            for row in db.scalars(select(MatchPlayer)):
                row.top_speed, row.payload_push_s, row.ping_capped_sum = rng.uniform(5, 30), rng.uniform(0, 9), rng.choice((None, 80.0))
            db.commit()
        yield client


def check(client) -> int:
    """Every period and filter: the sums and the matches themselves give the same rows, whichever way the months that wait
    are read. Returns how many wait."""
    many = totals.MANY_WAITING
    try:
        totals.MANY_WAITING = 0  # any month waiting: everything from the matches
        compare(client)
        totals.MANY_WAITING = 1000  # only the waiting months from the matches
        return compare(client)
    finally:
        totals.MANY_WAITING = many


def compare(client) -> int:
    with client.app.state.sessionmaker() as db:
        for since, until in PERIODS:
            for map_, mode, private in ((None, None, None), ("dyson", None, None), (None, "payload", True), (None, None, False)):
                where = [Match.id.not_in(text("(SELECT match_id FROM duplicate_matches)"))]
                where += [Match.started_at >= since] if since else []
                where += [Match.started_at < until] if until else []
                where += [Match.map == map_] if map_ else []
                where += [Match.mode == mode] if mode else []
                where += [Match.private_match == private] if private is not None else []
                expected = db.execute(leaderboard._aggregate(and_(*where))).mappings().all()
                got = db.execute(leaderboard._aggregate_totals(since, until, map_, private, mode)).mappings().all()
                assert [dict(r) for r in got] == [pytest.approx(dict(r)) for r in expected], (since, until, map_, mode, private)
        gear = totals.gear_rows(db).c
        stored = db.execute(select(gear.weapon, gear.ordnance, gear.tacmod, func.sum(gear.seconds))
                            .group_by(gear.weapon, gear.ordnance, gear.tacmod)).all()
        live = db.execute(text("SELECT weapon, ordnance, tacmod, sum(l.frames / m.frame_rate_hz) FROM match_player_loadouts l "
                               "JOIN matches m ON m.id = l.match_id WHERE m.id NOT IN (SELECT match_id FROM duplicate_matches) "
                               "GROUP BY 1, 2, 3 ORDER BY 1, 2, 3")).all()
        assert [tuple(r[:3]) for r in stored] == [tuple(r[:3]) for r in live]
        assert [r[3] for r in stored] == pytest.approx([r[3] for r in live])
        return db.scalar(text("SELECT count(*) FROM totals_dirty"))


def test_the_sums_agree_before_and_after_they_are_made(archive):
    sessions = archive.app.state.sessionmaker
    assert check(archive) == 4  # every month was touched: all counted live
    assert totals.refresh(sessions) == 4
    assert check(archive) == 0 and totals.refresh(sessions) == 0
    with sessions() as db:
        assert 0 < db.scalar(text("SELECT count(*) FROM player_totals"))


def test_every_change_is_noticed(archive):
    """A change is in the answers at once, and only the months it touched are worked out again."""
    sessions = archive.app.state.sessionmaker

    def change(what) -> int:
        totals.refresh(sessions)
        with sessions() as db:
            what(db)
            db.commit()
        archive.app.state.worker.wait_idle()  # a merge has its replays read again
        waiting = check(archive)
        totals.refresh(sessions)
        assert check(archive) == 0
        return waiting

    def first(db):
        return db.scalars(select(Match).order_by(Match.started_at)).first()

    assert change(lambda db: persist.delete_match(db, first(db).replay_id)) == 1
    assert change(lambda db: setattr(first(db), "counted_for_stats", 1 - first(db).counted_for_stats)) == 1
    assert change(lambda db: setattr(first(db), "started_at", "2026-04-02T10:00:00.000")) == 2  # out of one month, into another
    assert change(lambda db: db.execute(text("UPDATE match_players SET deaths_est = 5 WHERE match_id = :m"), {"m": first(db).id})) == 1
    assert change(lambda db: db.execute(text("DELETE FROM match_player_loadouts WHERE match_id = :m"), {"m": first(db).id})) == 1

    def copy(db):
        a, b = db.scalars(select(Match.id).order_by(Match.started_at).limit(2)).all()
        db.execute(text("INSERT INTO duplicate_matches VALUES (:a, :b)"), {"a": a, "b": b})
    assert change(copy) == 1
    assert change(lambda db: db.execute(text("DELETE FROM duplicate_matches"))) == 1
    assert change(lambda db: aliases.merge(db, "50", ["51"])) >= 1
    assert change(lambda db: None) == 0


def test_a_new_replay_shows_at_once(archive):
    totals.refresh(archive.app.state.sessionmaker)
    before = archive.get("/api/overview").json()["global"]["avg_players_per_match"]
    add(archive, {"new.echoreplay": rf.plain(rf.lines(12, teams=[{"players": [rf.player(99, "New")]}]))})
    board = archive.get("/api/leaderboard", params={"stat": "games", "min_games": 1}).json()
    assert [r["games"] for r in board["items"] if r["user_id"] == "99"] == [1]
    assert archive.get("/api/overview").json()["global"]["avg_players_per_match"] < before
    check(archive)


def test_the_sums_start_again_when_something_may_have_been_missed(archive, tmp_path):
    sessions = archive.app.state.sessionmaker
    engine = sessions().get_bind()

    def waiting() -> int:
        with sessions() as db:
            return db.scalar(text("SELECT count(*) FROM totals_dirty"))

    totals.refresh(sessions)
    totals.setup(engine)
    assert waiting() == 0  # nothing to do on an ordinary start
    for broken in ("DROP TRIGGER totals_matches_update", "UPDATE totals_made_by SET signature = 'older'", "DROP TABLE player_totals"):
        with engine.begin() as conn:
            conn.execute(text(broken))
        totals.setup(engine)
        assert waiting() == 4, broken
        check(archive)
        totals.refresh(sessions)
        check(archive)


def test_the_sums_are_no_reason_to_read_replays_again(tmp_path):
    """They are not in models.py: db.py compares those tables with the database and rebuilds everything on a difference."""
    path = tmp_path / "one.db"
    engine, _ = open_db(path)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO replays (source_path, size_bytes, source_mtime, discovered_at, status, stats_version) "
                          "VALUES ('a', 1, 1, 'x', 'done', '1')"))
        conn.execute(text("DROP TABLE player_totals"))
        conn.execute(text("CREATE TABLE player_totals (other TEXT)"))
    engine.dispose()
    engine, sessions = open_db(path)
    with sessions() as db:
        assert db.scalar(text("SELECT stats_version FROM replays")) == "1"


def test_the_worker_brings_the_sums_up_to_date(archive):
    worker = archive.app.state.worker
    Worker._refresh_totals(worker)
    with archive.app.state.sessionmaker() as db:
        assert db.scalar(text("SELECT count(*) FROM totals_dirty")) == 0
        assert db.scalar(text("SELECT count(*) FROM player_totals")) > 0


def test_periods_are_split_into_whole_months():
    assert totals.split(None, None) == ("0", "~", [])
    assert totals.split("2026-02-01", None) == ("2026-02", "~", [])
    assert totals.split("2026-12-05", None) == ("2027-01", "~", [("2026-12-05", "2027-01")])
    assert totals.split(None, "2026-03-04") == ("0", "2026-03", [("2026-03", "2026-03-04")])
    assert totals.split("2026-01-05", "2026-03-04") == ("2026-02", "2026-03", [("2026-01-05", "2026-02"), ("2026-03", "2026-03-04")])
    assert totals.split("2026-02-03", "2026-02-20")[2] == [("2026-02-03", "2026-02-20")]
    assert totals.split("2026-01-20", "2026-02-10")[2] == [("2026-01-20", "2026-02-10")]
