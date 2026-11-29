import json
import math
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest
import replay_factory as rf
from app_helpers import act, add, app_client, make_settings, replay_by_path, sync, write

from backend import admin_actions as actions
from sqlalchemy import func, select

from backend.db import open_db
from backend.models import Event, Match, MatchPlayer, MatchPlayerLoadout, Player, Replay
from backend.stats import compute
from parser import open_replay

SAMPLES = Path(__file__).resolve().parents[1] / "sample-replays"


def stats_for(tmp_path, text_lines):
    path = tmp_path / "r.echoreplay"
    path.write_bytes(rf.plain(text_lines))
    replay = open_replay(path)
    return compute(replay.meta, replay.frames())


def test_match_fields_capture_point(tmp_path):
    lines = rf.lines(20) + rf.lines(1, blue_round_score=2, orange_round_score=1, contested=True)
    s = stats_for(tmp_path, lines)
    assert (s.map, s.mode, s.frame_count) == ("dyson", "capture_point", 21)
    assert s.duration_s == pytest.approx(0.0)  # rf.lines restarts timestamps per call
    assert (s.blue_rounds, s.orange_rounds, s.winner) == (2, 1, "blue")
    assert s.final_orange_points == 10.0 and s.final_payload_distance is None


def test_payload_mode_has_no_winner(tmp_path):
    s = stats_for(tmp_path, rf.lines(40, payload=True))
    assert (s.map, s.mode, s.winner) == ("surge", "payload", None)
    assert s.final_payload_checkpoint == 1 and s.final_payload_distance == 12.5
    assert s.duration_s == pytest.approx(39 / 20)
    assert s.frame_rate_hz == pytest.approx(40 / (39 / 20), rel=1e-3)


def test_presence_and_left_early(tmp_path):
    # Player 42 (orange) is only in the first 2 s of a 60 s match.
    lines = rf.lines(1200)
    without_orange = json.dumps(rf.frame(teams=[{"players": [rf.player()]}, {}, {}]))
    lines = lines[:40] + [line.split("\t")[0] + "\t" + without_orange for line in lines[40:]]
    s = stats_for(tmp_path, lines)
    by_id = {p.user_id: p for p in s.players}
    blue, orange = by_id[str(rf.BIG_USER_ID)], by_id["42"]
    assert (blue.team, orange.team) == ("blue", "orange")
    assert blue.frames_present == 1200 and orange.frames_present == 40
    assert blue.play_time_s == pytest.approx(1199 / 20)
    assert orange.last_frame == 39
    assert not blue.left_early and orange.left_early


def test_presence_events(tmp_path):
    lines = rf.lines(1200)
    without_orange = json.dumps(rf.frame(teams=[{"players": [rf.player()]}, {}, {}]))
    lines = [line.split("\t")[0] + "\t" + without_orange for line in lines[:10]] + lines[10:40] + \
            [line.split("\t")[0] + "\t" + without_orange for line in lines[40:]]
    events = [(e.type, e.frame, e.user_id) for e in stats_for(tmp_path, lines).events
              if e.type in ("player_join", "player_leave")]
    assert events == [("player_join", 10, "42"), ("player_leave", 39, "42")]


def _pose(position, up=(0.0, 1.0, 0.0)):
    return {"position": list(position), "forward": [0, 0, 1], "left": [1, 0, 0], "up": list(up)}


def scripted_match() -> list[dict]:
    """100 frames (5 s) on dyson. Blue: in bounds 0-39 at 5 m/s, out of bounds 40-59 (death),
    back 60-99 stopped with a blaster, upside down 60-79. Orange stays 1.1 m away."""
    frames = []
    for i in range(100):
        blue = rf.player()
        out = 40 <= i < 60
        x, z = 0.5 + 0.15 * min(i, 39), 0.2 * min(i, 39)  # 5 m/s; not exactly 0: the load-in spot
        blue["head"] = _pose((200.0, 0.0, 0.0) if out else (x, 0.0, z))
        blue["body"] = _pose((0.0, 0.0, 0.0), up=(0.0, -1.0, 0.0) if 60 <= i < 80 else (0.0, 1.0, 0.0))
        blue["velocity"] = [3.0, 0.0, 4.0] if i < 40 else [0.0, 0.0, 0.0]
        if i >= 60:
            blue["Weapon"] = "blaster"
        orange = rf.player(42, "Other", 1)
        orange["head"] = _pose((x + 0.5, 0.0, z + 1.0))
        orange["velocity"] = blue["velocity"]
        frames.append(rf.frame(
            teams=[{"players": [blue]}, {"players": [orange]}, {}],
            contested=10 <= i < 20,
            blue_round_score=1 if i >= 50 else 0,
        ))
    return frames


def test_movement_and_bounds_stats(tmp_path):
    s = stats_for(tmp_path, rf.lines_from(scripted_match()))
    by_id = {p.user_id: p for p in s.players}
    blue, orange = by_id[str(rf.BIG_USER_ID)], by_id["42"]

    assert (blue.frames_present, blue.frames_in_bounds, blue.deaths_est) == (100, 80, 1)
    assert (blue.ping_sum, blue.ping_frames) == (6000, 100)  # ping counts out of bounds too
    assert blue.speed_sum == pytest.approx(40 * 5.0)
    assert blue.top_speed == pytest.approx(5.0)
    assert (blue.frames_stopped, blue.frames_upside_down) == (40, 20)
    assert (blue.frames_near_mate, blue.frames_near_enemy) == (0, 80)
    assert (blue.frames_right_arm, blue.frames_left_arm) == (80, 0)
    assert blue.loadouts == {("assault", "heal", "det"): 40, ("blaster", "heal", "det"): 40}

    assert (orange.frames_in_bounds, orange.deaths_est, orange.frames_near_enemy) == (100, 0, 80)
    assert orange.top_speed == pytest.approx(5.0)


def test_near_mate_counts_both_distances(tmp_path):
    """Teammate 3 m away (frames 0-9), 4 m (10-19), exactly 10 m (20-29), 12 m (30-39): "close" is within 3.5 m (stats
    version 23), Lone Echo's is wider (10 m since stats version 22; user, 2026-11-28)."""
    frames = []
    for i in range(40):
        a, b = rf.player(), rf.player(42, "Mate", 1)
        a["head"] = _pose((0.5, 0.0, 0.0))
        b["head"] = _pose((0.5 + (3.0, 4.0, 10.0, 12.0)[i // 10], 0.0, 0.0))
        frames.append(rf.frame(teams=[{"players": [a, b]}, {}, {}]))
    blue = next(p for p in stats_for(tmp_path, rf.lines_from(frames)).players if p.user_id == "42")
    assert (blue.frames_in_bounds, blue.frames_near_mate, blue.frames_lone_wolf_near) == (40, 10, 20)


def test_timeline_events(tmp_path):
    events = stats_for(tmp_path, rf.lines_from(scripted_match())).events
    blue_id = str(rf.BIG_USER_ID)
    summary = [(e.type, e.frame) for e in events if e.user_id in (blue_id, None)]
    assert summary == [
        ("loadout_change", 0),
        ("contest_start", 10),
        ("contest_end", 20),
        ("death_est", 40),
        ("round_won", 50),
        ("respawn", 60),
        ("loadout_change", 60),
    ]
    death = next(e for e in events if e.type == "death_est")
    assert death.data == {"x": 6.35, "z": 7.8} and death.team == "blue"
    assert death.t_s == pytest.approx(2.0)
    won = next(e for e in events if e.type == "round_won")
    assert won.team == "blue" and won.data == {"blue": 1, "orange": 0}


def test_top_speed_is_no_peak(tmp_path):
    # One 30 m/s spike frame must not become the top speed. Here the head really hops 1.5 m in that frame, from 2 m/s:
    # an instant launch (stats v20), so no second holding it counts.
    frames = []
    for i in range(60):
        p = rf.player()
        p["velocity"] = [30.0, 0.0, 0.0] if i == 30 else [2.0, 0.0, 0.0]
        frames.append(rf.frame(teams=[{"players": [p]}, {}, {}]))
    s = stats_for(tmp_path, rf.lines_from(rf.carried(frames)))
    assert s.players[0].top_speed == pytest.approx(2.0)


def test_hidden_top_speed_is_dropped(tmp_path, monkeypatch):
    import backend.stats as stats
    heads = [(1.0 + 0.5 * i, 2.0, 3.0) for i in range(60)]
    frames = []
    for head in heads:
        p = rf.player()
        p["head"], p["velocity"] = _pose(head), [10.0, 0.0, 0.0]
        frames.append(rf.frame(teams=[{"players": [p]}, {}, {}]))
    lines = rf.lines_from(frames)
    session = json.loads(lines[0].split("\t")[1])["sessionid"]
    monkeypatch.setattr(stats, "HIDDEN_TOP_SPEEDS", {(session.upper(), str(rf.BIG_USER_ID))})
    p = stats_for(tmp_path, lines).players[0]
    assert p.top_speed == 0.0 and p.speed_sum == pytest.approx(600.0)  # only the top speed goes


def _one_player(tmp_path, heads, velocities, stamps=None):
    frames = []
    for head, velocity in zip(heads, velocities):
        p = rf.player()
        p["head"], p["velocity"] = _pose(head), list(velocity)
        frames.append(rf.frame(teams=[{"players": [p]}, {}, {}]))
    lines = rf.lines_from(frames)
    if stamps:
        lines = [f"{(rf.START + timedelta(seconds=t)).strftime('%Y-%m-%d %H:%M:%S.%f')}	{line.split(chr(9))[1]}"
                 for t, line in zip(stamps, lines)]
    return stats_for(tmp_path, lines).players[0]


def test_frozen_player_has_no_speed(tmp_path):
    # Match 235262: 10.7 s at the same spot with a stale 51.8 m/s, then on at 4 m/s.
    heads = [(1.0, 2.0, 3.0)] * 100 + [(1.0 + 0.2 * i, 2.0, 3.0) for i in range(1, 61)]
    p = _one_player(tmp_path, heads, [(50.0, 0.0, 0.0)] * 100 + [(4.0, 0.0, 0.0)] * 60)
    assert p.top_speed == pytest.approx(4.0)
    assert p.speed_sum == pytest.approx(60 * 4.0)  # no distance while frozen
    assert p.frames_in_bounds == 160


def test_short_freeze_keeps_its_distance(tmp_path):
    # Positions that arrive late (0.3 s) and catch up are the same movement.
    heads = [(1.0 + 0.5 * (i - i % 6), 2.0, 3.0) for i in range(60)]
    p = _one_player(tmp_path, heads, [(10.0, 0.0, 0.0)] * 60)
    assert p.top_speed == pytest.approx(10.0) and p.speed_sum == pytest.approx(600.0)


def test_speed_without_the_movement_is_no_top_speed(tmp_path):
    stuck = [(1.0 + 0.01 * i, 2.0, 3.0) for i in range(60)]  # pressed against something: 0.2 m/s
    assert _one_player(tmp_path, stuck, [(45.0, 0.0, 0.0)] * 60).top_speed == 0.0
    sideways = [(1.0, 2.0, 3.0 + 0.5 * i) for i in range(60)]  # carried at the same speed, but somewhere else
    assert _one_player(tmp_path, sideways, [(10.0, 0.0, 0.0)] * 60).top_speed == 0.0


def test_top_speed_of_a_circling_player_counts(tmp_path):
    # Back where they started: the velocities say so too. One turn in 4 s at 10 m/s.
    turns = [2 * math.pi * i / 80 for i in range(120)]
    r = 40 / (2 * math.pi)
    heads = [(5 + r * math.sin(a), 2.0, 5 - r * math.cos(a)) for a in turns]
    p = _one_player(tmp_path, heads, [(10 * math.cos(a), 0.0, 10 * math.sin(a)) for a in turns])
    assert p.top_speed == pytest.approx(10.0, abs=0.1)


def test_top_speed_is_the_average_over_a_second(tmp_path):
    # Speeding up evenly from 10 to 30 m/s in 2 s (10 m/s a second): the best second runs from 20 to 30.
    ts = [i / 20 for i in range(41)]
    p = _one_player(tmp_path, [(10 * t + 5 * t * t, 2.0, 3.0) for t in ts], [(10 + 10 * t, 0.0, 0.0) for t in ts])
    assert p.top_speed == pytest.approx(25.0, abs=0.05)


def test_shaking_on_the_spot_is_no_top_speed(tmp_path):
    # Match 231329: readings around 40 m/s, every step of them real, never 2 m away from the same spot.
    side = [1 if i % 4 < 2 else -1 for i in range(80)]
    x, heads = 5.0, []
    for i in range(80):
        heads.append((x, 2.0, 3.0))
        x += side[i] * 2.0
    p = _one_player(tmp_path, heads, [((side[i - 1] if i else 0) * 40.0, 0.0, 0.0) for i in range(80)])
    assert p.top_speed < 13.0  # of 40: under the first medal



def test_top_speed_in_slow_motion_recording(tmp_path):
    # A recorder below ~15 frames a second runs the game slower than the clock: the player covers 72 % of the velocity,
    # and that is what counts.
    stamps = [i / 11 for i in range(60)]
    p = _one_player(tmp_path, [(1.0 + 0.72 * 10 * t, 2.0, 3.0) for t in stamps], [(10.0, 0.0, 0.0)] * 60, stamps)
    assert p.top_speed == pytest.approx(7.2)


def test_no_top_speed_from_an_impossible_reading(tmp_path):
    # Match of 2026-11-20 01:33 (Hezza_): flying at 15 m/s, thrown out of the map's geometry at 110 m/s for 0.2 s,
    # the head really carried along. A second holding it would read 34 m/s; only the seconds without it count.
    speeds = [15.0] * 30 + [110.0] * 4 + [15.0] * 26
    x, heads = -60.0, []
    for s in speeds:
        heads.append((x, 2.0, 3.0))
        x += s / 20
    p = _one_player(tmp_path, heads, [(s, 0.0, 0.0) for s in speeds])
    assert p.top_speed == pytest.approx(15.0)


def _launch_run():
    """Still for 1 s, 30 m/s from one frame to the next for 1.5 s, 5 m/s for 0.5 s, then flying at 15 m/s (20 fps)."""
    speeds = [0.0] * 20 + [30.0] * 30 + [5.0] * 10 + [15.0] * 25
    x, heads = -60.0, []
    for s in speeds:
        x += s / 20
        heads.append((x, 2.0, 3.0))
    return heads, [(s, 0.0, 0.0) for s in speeds]


def test_no_top_speed_from_an_instant_launch(tmp_path):
    # Bree_Plays, Combustion 2022-05-11: from standing on the floor to 60 m/s in one frame, alone. Neither the launch
    # nor the coast after it counts; once slowed down (LAUNCH_SPENT) flying counts again.
    heads, velocities = _launch_run()
    p = _one_player(tmp_path, heads, velocities)
    assert p.top_speed == pytest.approx(15.0)


def _launch_with_mate(tmp_path, mate_moves: bool):
    heads, velocities = _launch_run()
    frames = []
    for i, (head, velocity) in enumerate(zip(heads, velocities)):
        p, mate = rf.player(), rf.player(user_id=rf.BIG_USER_ID + 2, name="Mate", slot=1)
        p["head"], p["velocity"] = _pose(head), list(velocity)
        mate_head = (head[0], head[1], head[2] + 1.0) if mate_moves else (heads[min(i, 20)][0], 2.0, 4.0)
        mate["head"], mate["velocity"] = _pose(mate_head), list(velocity) if mate_moves else [1.0, 0.0, 0.0]
        frames.append(rf.frame(teams=[{"players": [p, mate]}, {}, {}]))
    return next(s for s in stats_for(tmp_path, rf.lines_from(frames)).players if s.user_id == str(rf.BIG_USER_ID))


def test_a_launch_by_a_grabbing_player_counts(tmp_path):
    # A regrab: the partner's head is within LAUNCH_NEAR_M when the speed comes and they move too (DinkatorBoi /
    # JavaBava, 2026-11-02).
    assert _launch_with_mate(tmp_path, mate_moves=True).top_speed == pytest.approx(30.0)


def test_a_launch_past_a_still_player_is_no_grab(tmp_path):
    # Scoob, Dyson 2026-11-24: shot off from 3 to 79 m/s 0.8 m from he_is_the_cat, who floated on at 1-2 m/s.
    assert _launch_with_mate(tmp_path, mate_moves=False).top_speed == pytest.approx(15.0)


def test_top_speed_not_over_a_recording_gap(tmp_path):
    # Two fast moments 2 s apart, nothing recorded in between, 20 m/s on both sides for half a second.
    stamps = [i / 20 for i in range(10)] + [2.5 + i / 20 for i in range(10)]
    p = _one_player(tmp_path, [(20.0 * t - 25, 2.0, 3.0) for t in stamps], [(20.0, 0.0, 0.0)] * 20, stamps)
    assert p.top_speed == 0.0


def test_top_speed_not_over_a_clock_step_back(tmp_path):
    # Combustion 2022-01-09 (Nektwo, david.yarker): the recorder's clock goes 4.8 s back mid-match while the player
    # drifts at 1.6 m/s; then flying at 10 m/s. The second after the step must not hold the 4.8 s of flying since
    # (was 50 m/s).
    stamps = [i / 20 for i in range(120)] + [1.23 + i / 20 for i in range(120)]
    speeds = [1.6] * 130 + [10.0] * 110
    x, heads = -60.0, []
    for s in speeds:
        x += s / 20
        heads.append((x, 2.0, 3.0))
    p = _one_player(tmp_path, heads, [(s, 0.0, 0.0) for s in speeds], stamps)
    assert p.top_speed == pytest.approx(10.0)


def test_top_speed_through_zero_readings_follows_the_head(tmp_path):
    # DinkatorBoi / JavaBava, Dyson 2026-11-26: in a regrab flight the velocity reads exactly 0 for runs of frames while
    # the head goes on at 40-68 m/s. Those frames count at the head's speed: 40 m/s with every other reading 0 is 40.
    x, heads = -60.0, []
    for _ in range(60):
        x += 40.0 / 20
        heads.append((x, 2.0, 3.0))
    p = _one_player(tmp_path, heads, [(40.0 if i % 3 == 0 else 0.0, 0.0, 0.0) for i in range(60)])
    assert p.top_speed == pytest.approx(40.0, abs=0.1)
    assert p.speed_sum == pytest.approx(20 * 40.0)  # average speed keeps the readings as they are


def test_unknown_map_counts_all_frames_in_bounds(tmp_path):
    frames = scripted_match()
    for f in frames:
        f["map_name"] = "mpl_combat_new"
    s = stats_for(tmp_path, rf.lines_from(frames))
    blue = next(p for p in s.players if p.team == "blue")
    assert s.map == "unknown"
    assert (blue.frames_in_bounds, blue.deaths_est) == (100, 0)


def test_saved_rows_include_loadouts_and_events(tmp_path):
    with app_client(make_settings(tmp_path)) as client:
        add(client, {"dyson/a.echoreplay": rf.plain(rf.lines_from(scripted_match()))})
        assert replay_by_path(client, "dyson/a.echoreplay")["status"] == "done"
        with client.app.state.sessionmaker() as db:
            assert db.scalar(select(func.count()).select_from(MatchPlayerLoadout)) == 3
            death = db.scalar(select(Event).where(Event.type == "death_est"))
            assert death.player_id is not None and json.loads(death.data) == {"x": 6.35, "z": 7.8}


MAP_CODES = {"dyson": "mpl_combat_dyson", "surge": "mpl_combat_gauss", "fission": "mpl_combat_fission",
             "combustion": "mpl_combat_combustion"}


def load_in_match(join_at: int = 0, n: int = 120, map_code: str = "mpl_combat_dyson") -> list[dict]:
    """The real load-in sequence (measured 2026-11-01): blue appears at exactly (0, 0, 0) for 20 frames, is
    teleported to the war room (out of bounds) for 20, enters the arena, then really dies at frame 100.
    `join_at` > 0: blue joins mid-game (capture already above 0 %)."""
    frames = []
    for i in range(n):
        orange = rf.player(42, "Other", 1)
        orange["head"] = _pose((0.4, 0.0, 0.3))  # parked next to the load-in spot: would be "near" it
        players = {"orange": [orange], "blue": []}
        k = i - join_at
        if k >= 0:
            blue = rf.player()
            pos = ((0.0, 0.0, 0.0) if k < 20 else (-158.49, -7.97, 202.76) if k < 40
                   else (200.0, 0.0, 0.0) if i >= 100 else (5.0, 1.0, 5.0))
            blue["head"] = _pose(pos)
            players["blue"].append(blue)
        frame = rf.frame(teams=[{"players": players["blue"]}, {"players": players["orange"]}, {}],
                         blue_points=30.0 if join_at else 0.0)
        frame["map_name"] = map_code
        frames.append(frame)
    return frames


@pytest.mark.parametrize("map_", list(MAP_CODES))
@pytest.mark.parametrize("join_at", [0, 30])
def test_load_in_teleport_is_not_a_death(tmp_path, map_, join_at):
    """On every map, at game start and on a mid-game join alike: only the real death counts; the load-in frames are
    not in-bounds time (no stopped / near-enemy frames at the spot) and are absent in the position tracks."""
    from backend.stats.maps import load_in_spot
    from backend.tracks import TrackRecorder

    path = tmp_path / "r.echoreplay"
    path.write_bytes(rf.plain(rf.lines_from(load_in_match(join_at, map_code=MAP_CODES[map_]))))
    replay = open_replay(path)
    recorder = TrackRecorder(replay.meta.started_at, load_in_spot(replay.meta.map_code))
    s = compute(replay.meta, replay.frames(), recorder)
    blue = next(p for p in s.players if p.team == "blue")
    assert blue.deaths_est == 1
    assert [(e.type, e.frame - join_at) for e in s.events if e.user_id == blue.user_id and e.type in
            ("death_est", "respawn")] == [("respawn", 40), ("death_est", 100 - join_at)]
    assert blue.frames_in_bounds == 100 - join_at - 40  # frames on the map only
    assert blue.frames_near_enemy == 0  # never counted while parked beside orange at the load-in spot
    assert s.map == map_
    track = next(t for t in recorder.result().players if t.user_id == blue.user_id)
    assert all(not (x == 0.0 and z == 0.0) for x, z in zip(track.x, track.z) if x is not None)


def test_unknown_map_has_no_load_in_rule(tmp_path):
    """A map not in LOAD_IN_SPOTS keeps the old behaviour until its spot is measured (unknown maps have no bounds
    either, so every frame counts as in bounds)."""
    from backend.stats.maps import LOAD_IN_SPOTS, load_in_spot

    assert set(LOAD_IN_SPOTS) == set(MAP_CODES) and load_in_spot("mpl_combat_new") is None
    path = tmp_path / "r.echoreplay"
    path.write_bytes(rf.plain(rf.lines_from(load_in_match(map_code="mpl_combat_new"))))
    replay = open_replay(path)
    blue = next(p for p in compute(replay.meta, replay.frames()).players if p.team == "blue")
    assert blue.frames_in_bounds == 120  # the load-in frames included


def test_reprocess_replaces_match(tmp_path):
    with app_client(make_settings(tmp_path)) as client:
        add(client, {"dyson/a.echoreplay": rf.zipped(rf.lines(30))})
        rid = replay_by_path(client, "dyson/a.echoreplay")["id"]
        act(client, actions.reprocess, rid)
        client.app.state.worker.wait_idle()
        replay = client.get(f"/api/replays/{rid}").json()
        with client.app.state.sessionmaker() as db:
            assert db.scalar(select(func.count()).select_from(Match)) == 1
            assert db.scalar(select(func.count()).select_from(Player)) == 2
            names = sorted(db.scalars(select(MatchPlayer.name)))
    assert replay["status"] == "done" and replay["match_id"]
    assert names == ["Other", "Player"]


def test_failed_reprocess_removes_old_match(tmp_path):
    settings = make_settings(tmp_path)
    with app_client(settings) as client:
        add(client, {"dyson/a.echoreplay": rf.plain(rf.lines(5))})
        write(settings, {"dyson/a.echoreplay": rf.plain(rf.lines(1))})  # file changes: now incomplete
        sync(client)
        replay = replay_by_path(client, "dyson/a.echoreplay")
        assert client.get("/api/matches").json()["total"] == 0
    assert replay["status"] == "failed" and replay["error_code"] == "incomplete"
    assert replay["match_id"] is None and replay["stats_version"] is None


@pytest.mark.parametrize("name", sorted(p.name for p in SAMPLES.glob("*.echoreplay")))
def test_real_samples(name):
    replay = open_replay(SAMPLES / name)
    s = compute(replay.meta, replay.frames())
    assert s.mode == ("payload" if "fission" in name else "capture_point")
    assert 18 < s.frame_rate_hz < 21
    assert s.players and all(0 < p.play_time_s <= s.duration_s + 1 for p in s.players)


def payload_match(final_checkpoint: int, final_timer: float) -> list[dict]:
    """Orange (42) pushes for 2 s, blue blocks (contested) for 1 s, then the last frame sets the end state."""
    frames = []
    for i in range(61):
        blue, orange = rf.player(), rf.player(42, "Other", 1)
        orange["head"] = _pose((1.0, 0.0, 0.0))  # 1 m from payload
        contested = 40 <= i < 60
        blue["head"] = _pose((0.0, 0.0, 2.0) if contested else (50.0, 0.0, 0.0))
        f = rf.frame(payload=True, teams=[{"players": [blue]}, {"players": [orange]}, {}], contested=contested)
        f["payload"].update(attackers=1, defenders=1 if contested else 0, checkpoint=1)
        f["timers"]["game_timer"] = 100.0
        if i == 60:
            f["payload"]["checkpoint"], f["timers"]["game_timer"] = final_checkpoint, final_timer
        frames.append(f)
    return frames


@pytest.mark.parametrize(("checkpoint", "timer", "winner"), [(3, 50.0, "orange"), (2, 0.0, "blue"), (2, 30.0, None)])
def test_payload_winner(tmp_path, checkpoint, timer, winner):
    s = stats_for(tmp_path, rf.lines_from(payload_match(checkpoint, timer)))
    assert (s.mode, s.attacking_team, s.winner, s.final_game_timer) == ("payload", "orange", winner, timer)


def test_payload_push_and_block_time(tmp_path):
    s = stats_for(tmp_path, rf.lines_from(payload_match(3, 50.0)))
    by_id = {p.user_id: p for p in s.players}
    orange, blue = by_id["42"], by_id[str(rf.BIG_USER_ID)]
    assert orange.payload_push_s == pytest.approx(60 / 20)  # every frame after the first
    assert (orange.payload_block_s, blue.payload_push_s) == (0.0, 0.0)
    assert blue.payload_block_s == pytest.approx(20 / 20)
    checkpoint = next(e for e in s.events if e.type == "payload_checkpoint")
    assert checkpoint.data == {"checkpoint": 3, "time_left_s": 100.0}


def test_capture_point_has_no_payload_fields(tmp_path):
    s = stats_for(tmp_path, rf.lines_from(scripted_match()))
    assert (s.attacking_team, s.final_game_timer) == (None, None)
    assert all(p.payload_push_s == p.payload_block_s == 0 for p in s.players)


def _db_with_one_done_replay(settings):
    engine, sessions = open_db(settings.db_path)
    with sessions() as db:
        db.add(Replay(source_path="dyson/a.echoreplay", size_bytes=1, source_mtime=1.0, discovered_at="x",
                      status="done", parser_version="2", stats_version="2"))
        db.commit()
    engine.dispose()


def test_stale_derived_tables_are_rebuilt(tmp_path):
    settings = make_settings(tmp_path)
    _db_with_one_done_replay(settings)
    con = sqlite3.connect(settings.db_path)
    con.execute("ALTER TABLE matches DROP COLUMN attacking_team")  # simulate an older schema
    con.commit()
    con.close()

    engine, sessions = open_db(settings.db_path)
    with sessions() as db:
        assert db.get(Replay, 1).stats_version is None  # kept, stats will be rebuilt
    cols = [r[1] for r in sqlite3.connect(settings.db_path).execute("PRAGMA table_info(matches)")]
    assert "attacking_team" in cols
    engine.dispose()


def test_stale_replays_table_rebuilds_everything(tmp_path):
    settings = make_settings(tmp_path)
    _db_with_one_done_replay(settings)
    con = sqlite3.connect(settings.db_path)
    con.execute("ALTER TABLE replays ADD COLUMN sha256 TEXT")  # e.g. the old upload-era schema
    con.commit()
    con.close()

    engine, sessions = open_db(settings.db_path)
    with sessions() as db:
        assert db.query(Replay).count() == 0  # the scanner rediscovers every file
    engine.dispose()


def test_ping_placeholder_is_excluded(tmp_path):
    frames = []
    for i in range(10):
        p = rf.player()
        p["ping"] = 999 if i < 3 else 50
        frames.append(rf.frame(teams=[{"players": [p]}, {}, {}]))
    player = stats_for(tmp_path, rf.lines_from(frames)).players[0]
    assert (player.ping_sum, player.ping_frames, player.frames_present) == (350, 7, 10)


def test_mode_comes_from_map_for_old_replays(tmp_path):
    # Before ~2022 Q4 payload maps had no `payload` block.
    s = stats_for(tmp_path, rf.lines(5, map_name="mpl_combat_fission"))
    assert (s.map, s.mode, s.winner, s.attacking_team) == ("fission", "payload", None, None)


def test_missing_loadout_fields_are_not_counted(tmp_path):
    frames = []
    for _ in range(5):
        p = rf.player()
        for key in ("Weapon", "TacMod", "Ordnance", "Arm"):
            del p[key]  # 2021-era replays
        frames.append(rf.frame(teams=[{"players": [p]}, {}, {}]))
    s = stats_for(tmp_path, rf.lines_from(frames))
    player = s.players[0]
    assert player.loadouts == {} and player.frames_in_bounds == 5
    assert (player.frames_left_arm, player.frames_right_arm) == (0, 0)
    assert not [e for e in s.events if e.type == "loadout_change"]

def test_payload_routes_have_no_jumps():
    # one point per metre of payload distance: neighbours ~1 m apart (a stray point drew a spike in playback)
    from backend.stats.map_objects import PAYLOAD_ROUTES
    for name, route in PAYLOAD_ROUTES.items():
        for i, ((x0, z0), (x1, z1)) in enumerate(zip(route, route[1:])):
            assert ((x1 - x0) ** 2 + (z1 - z0) ** 2) ** 0.5 < 2.5, f"{name} metre {i}->{i + 1}"


def test_bounds_hold_each_map_and_not_the_rooms_between_lives():
    """2026-11-10: Combustion, Fission and Surge had x and z swapped; part of each map counted as out of bounds."""
    from backend.stats.maps import BOUNDS, HEATMAP_LAYOUTS

    for name, layout in HEATMAP_LAYOUTS.items():
        b = BOUNDS[name]
        edge = 2.0  # metres of empty picture around a map (Dyson's picture starts 1.1 m outside its bounds)
        assert b.x_min <= layout.x_min + edge and layout.x_max - edge <= b.x_max, name  # the whole map is in bounds
        assert b.z_min <= layout.z_min + edge and layout.z_max - edge <= b.z_max, name
        for x, z in ((200, -200), (-160, 200), (180, 30)):  # where players wait between lives, on every map
            assert not (b.x_min <= x <= b.x_max and b.z_min <= z <= b.z_max), (name, x, z)


def _leaves_from(spot, map_code):
    """Blue stands at `spot` (x, z) for 40 frames, is far outside the play area for 20, and back for 40."""
    frames = []
    for i in range(100):
        blue, orange = rf.player(), rf.player(42, "Other", 1)
        x, z = (500.0, 500.0) if 40 <= i < 60 else spot
        blue["head"] = {"position": [x, 0.0, z], "forward": [0, 0, 1], "left": [1, 0, 0], "up": [0, 1, 0]}
        blue["velocity"] = [0.0, 0.0, 0.0]
        orange["head"] = {"position": [1.0, 0.0, 1.0], "forward": [0, 0, 1], "left": [1, 0, 0], "up": [0, 1, 0]}
        frames.append(rf.frame(map_name=map_code, teams=[{"players": [blue]}, {"players": [orange]}, {}]))
    return frames


@pytest.mark.parametrize("map_", list(MAP_CODES))
def test_leaving_from_a_spawn_point_is_not_a_death(tmp_path, map_):
    """Back to the war room through a spawn point (user, 2026-11-10): no death, the time in bounds as usual, and
    coming back out is still a respawn. One step outside the circle it is a death as before."""
    from backend.stats.maps import SPAWN_CIRCLES, at_spawn

    assert set(SPAWN_CIRCLES) == set(MAP_CODES)
    x, z, r = SPAWN_CIRCLES[map_][0]

    def blue_of(spot):
        path = tmp_path / "r.echoreplay"
        path.write_bytes(rf.plain(rf.lines_from(_leaves_from(spot, MAP_CODES[map_]))))
        replay = open_replay(path)
        s = compute(replay.meta, replay.frames())
        blue = next(p for p in s.players if p.team == "blue")
        return blue, [e.type for e in s.events if e.user_id == blue.user_id and e.type in ("death_est", "respawn")]

    blue, events = blue_of((x + r * 0.6, z - r * 0.6))  # inside the circle
    assert (blue.deaths_est, blue.frames_in_bounds, events) == (0, 80, ["respawn"])
    blue, events = blue_of((x + r + 0.5, z))  # just outside it
    assert (blue.deaths_est, blue.frames_in_bounds, events) == (1, 80, ["death_est", "respawn"])
    assert at_spawn((x, 99.0, z), SPAWN_CIRCLES[map_]) and not at_spawn((x, 0.0, z), None)


def test_spawn_circles_are_the_ones_drawn_in_the_bounds_editor():
    """stats/maps.py and the editor's saved file (what "Open…" loads to carry on drawing) hold the same circles, and
    every circle is inside its map's bounds (a spawn point outside them could never be left from)."""
    import json
    from pathlib import Path

    from backend.stats.maps import BOUNDS, SPAWN_CIRCLES

    saved = json.loads((Path(__file__).parents[2] / "app/tools/bounds_editor/echo_bounds.json").read_text(encoding="utf-8"))
    assert {name: [list(c) for c in circles] for name, circles in SPAWN_CIRCLES.items()} == saved["spawns"]
    for name, circles in SPAWN_CIRCLES.items():
        b = BOUNDS[name]
        assert all(b.x_min <= x <= b.x_max and b.z_min <= z <= b.z_max and r > 0 for x, z, r in circles), name


def test_nobody_is_killed_once_a_round_is_won(tmp_path):
    """Once a round is won nobody can be killed (user, 2026-11-11; the API's last_kill agrees). A death is seen when the
    player leaves the map, 6.6 s after the kill: up to KILL_SHOWS_S after the round it is a kill from just before it;
    after that, leaving the map is no death, until the next round (ROUND_BACK_S) or, after the round that decides the
    match, to the end. 20 frames a second; the round is won 15 s in."""
    from backend.stats import KILL_SHOWS_S, ROUND_BACK_S

    def match(blue_leaves_s, orange_leaves_s=None, deciding=False, away_s=10.0):
        """Each player is off the map for `away_s` from so many seconds after the round is won (None: stays on it)."""
        frames = []
        for i in range(1700):  # 85 s
            blue, orange = rf.player(), rf.player(42, "Other", 1)
            for p, x, leaves in ((blue, 2.0, blue_leaves_s), (orange, -2.0, orange_leaves_s)):
                out = leaves is not None and 300 + leaves * 20 <= i < 300 + (leaves + away_s) * 20
                p["head"] = {"position": [500.0, 0.0, 500.0] if out else [x, 0.0, 3.0],
                             "forward": [0, 0, 1], "left": [1, 0, 0], "up": [0, 1, 0]}
            won = (2 if deciding else 1) if i >= 300 else (1 if deciding else 0)
            frames.append(rf.frame(teams=[{"players": [blue]}, {"players": [orange]}, {}], blue_round_score=won))
        path = tmp_path / "r.echoreplay"
        path.write_bytes(rf.plain(rf.lines_from(frames)))
        replay = open_replay(path)
        s = compute(replay.meta, replay.frames())
        deaths = {p.name: p.deaths_est for p in s.players}
        return (deaths["Player"], deaths["Other"]), [e.type for e in s.events if e.type in ("death_est", "respawn")]

    # everybody moved to the war room 18.65 s after the round, and back for the next one: no deaths
    assert match(18.65, 18.65) == ((0, 0), ["respawn", "respawn"])
    # one player leaving on their own while the other stays: no death either, whenever it is in the break
    for at in (KILL_SHOWS_S + 0.5, 18.65, ROUND_BACK_S - 0.5):
        assert match(at) == ((0, 0), ["respawn"]), at
    # killed just before the round was won: seen leaving the map a few seconds after it, and counted
    assert match(6.6) == ((1, 0), ["death_est", "respawn"])
    assert match(KILL_SHOWS_S - 0.5, 18.65) == ((1, 0), ["death_est", "respawn", "respawn"])
    # the next round is on: a death again
    assert match(ROUND_BACK_S + 2, ROUND_BACK_S + 2) == ((1, 1), ["death_est", "death_est", "respawn", "respawn"])
    # after the round that decides the match: the kill from just before it counts, nothing after that, to the end
    assert match(6.6, deciding=True) == ((1, 0), ["death_est"])
    for at in (KILL_SHOWS_S + 0.5, 18.65, 45.0):
        assert match(at, at, deciding=True) == ((0, 0), []), at


def test_a_payload_run_goes_on_through_overtime(tmp_path):
    """The game timer reaching zero is not the end of a payload run: overtime follows while the attackers hold on, and
    a checkpoint reached in it sets the timer again. Deaths there count (until 2026-11-11 everything after the first
    zero was dropped). The run is over when both timers have stopped, or at the last checkpoint: after that, and the
    few seconds a kill takes to show, leaving the map is no death. 20 frames a second."""
    from backend.stats import KILL_SHOWS_S

    def run(leaves_at_s):
        frames = []
        for i in range(1600):  # 80 s
            t = i / 20
            blue, orange = rf.player(), rf.player(42, "Other", 1)
            out = leaves_at_s <= t < leaves_at_s + 4
            blue["head"] = {"position": [500.0, 0.0, 500.0] if out else [2.0, 0.0, 3.0],
                            "forward": [0, 0, 1], "left": [1, 0, 0], "up": [0, 1, 0]}
            orange["head"] = {"position": [-2.0, 0.0, 3.0], "forward": [0, 0, 1], "left": [1, 0, 0], "up": [0, 1, 0]}
            frame = rf.frame(payload=True, teams=[{"players": [blue]}, {"players": [orange]}, {}])
            if t < 10:  # the game timer runs out ...
                timers, checkpoint = {"game_timer": 10 - t, "overtime_timer": 0.0}, 0
            elif t < 20:  # ... overtime: the attackers hold on ...
                timers, checkpoint = {"game_timer": 0.0, "overtime_timer": 4.0}, 0
            elif t < 50:  # ... reach the checkpoint, the timer is set again ...
                timers, checkpoint = {"game_timer": 50 - t, "overtime_timer": 0.0}, 1
            else:  # ... and fail: both timers stand still to the end of the recording
                timers, checkpoint = {"game_timer": 0.0, "overtime_timer": 0.0}, 1
            frame["timers"] = timers
            frame["payload"]["checkpoint"] = checkpoint
            frames.append(frame)
        path = tmp_path / "r.echoreplay"
        path.write_bytes(rf.plain(rf.lines_from(frames)))
        replay = open_replay(path)
        s = compute(replay.meta, replay.frames())
        return next(p.deaths_est for p in s.players if p.name == "Player")

    assert [run(at) for at in (5, 14, 30, 48)] == [1, 1, 1, 1]  # timer running, overtime, after the checkpoint
    assert run(50 + KILL_SHOWS_S - 1) == 1  # killed just before the end, seen leaving a few seconds after it
    assert run(50 + KILL_SHOWS_S + 1) == 0 and run(70) == 0  # the run is over: moved on, not killed


def test_deaths_are_the_games_kills_when_the_recording_has_them(tmp_path):
    """Recordings from 2026-11-04 on carry last_kill. With it a death is a kill: at the moment and the place of the
    kill, with the killer and the weapon. Leaving the map is then no death by itself; a recording without the field
    keeps the estimate. 20 frames a second; orange is 'Other', slot 1."""
    def match(kills, blue_out=(), with_field=True):
        """`kills`: {second: (killed, killer, weapon)}, standing until the next; blue is off the map in `blue_out`
        (start, end) seconds."""
        frames, standing = [], ("", "", "")
        for i in range(1200):  # 60 s
            t = i / 20
            blue, orange = rf.player(), rf.player(42, "Other", 1)
            out = any(a <= t < b for a, b in blue_out)
            blue["head"] = {"position": [500.0, 0.0, 500.0] if out else [2.0 + t / 10, 0.0, 3.0],
                            "forward": [0, 0, 1], "left": [1, 0, 0], "up": [0, 1, 0]}
            orange["head"] = {"position": [-2.0, 0.0, 3.0], "forward": [0, 0, 1], "left": [1, 0, 0], "up": [0, 1, 0]}
            standing = kills.get(t, standing)
            frame = rf.frame(teams=[{"players": [blue]}, {"players": [orange]}, {}])
            if with_field:
                frame["last_kill"] = dict(zip(("killed", "killer", "killed_with"), standing))
            frames.append(frame)
        path = tmp_path / "r.echoreplay"
        path.write_bytes(rf.plain(rf.lines_from(frames)))
        replay = open_replay(path)
        s = compute(replay.meta, replay.frames())
        deaths = {p.name: p.deaths_est for p in s.players}
        return (deaths["Player"], deaths["Other"]), [e for e in s.events if e.type == "death_est"]

    blue_id = str(rf.BIG_USER_ID)
    # blue is killed at 10 s and leaves the map 6.7 s later: one death, at the kill
    counts, events = match({10.0: ("Player", "Other", "assault")}, blue_out=[(16.7, 22)])
    assert counts == (1, 0) and len(events) == 1
    death = events[0]
    assert death.t_s == pytest.approx(10.0) and death.user_id == blue_id and death.team == "blue"
    assert death.data == {"x": 3.0, "z": 3.0, "with": "assault", "by": "42"}  # where blue was when killed
    # named by number (the slot in the low bits), and a kill whose victim never leaves the map before the end
    counts, events = match({10.0: ("Player", "Other", "assault"), 30.0: ("playerid:65537", "Player", "0xabc")}, blue_out=[(16.7, 22)])
    assert counts == (1, 1) and [e.user_id for e in events] == [blue_id, "42"]
    # leaving the map without having been killed is no death; without the field it is the estimate, as ever
    assert match({}, blue_out=[(20, 25)])[0] == (0, 0)
    assert match({30.0: ("Other", "Player", "scout")}, blue_out=[(20, 25)])[0] == (0, 1)
    assert match({}, blue_out=[(20, 25)], with_field=False)[0] == (1, 0)
    # killed twice by the same player with the same weapon: the record does not change the second time, the exit
    # 6.7 s after nothing tells it
    counts, events = match({10.0: ("Player", "Other", "assault")}, blue_out=[(16.7, 22), (40, 45)])
    assert counts == (2, 0) and [(round(e.t_s), bool(e.data.get("repeat"))) for e in events] == [(10, False), (40, True)]
    # ... but not when somebody else was killed in between: the record no longer names blue
    counts, _ = match({10.0: ("Player", "Other", "assault"), 30.0: ("Other", "Player", "scout")}, blue_out=[(16.7, 22), (40, 45)])
    assert counts == (1, 1)


def test_own_time_on_the_capture_point(tmp_path):
    """point_s (stats version 24; user, 2026-11-29: "the amount of time in the point (personal, not team)"): the player's own
    time inside the point's zone while a round is played. The owner's progress rises with nobody there, so a teammate
    far away gets nothing; contested time counts, and is kept apart too; nothing counts once a round is decided."""
    def at(spot, user=rf.BIG_USER_ID, name="Player", slot=0):
        p = rf.player(user, name, slot)
        p["head"] = _pose(spot)
        return p

    frames = []
    for i in range(100):  # 5 s at 20 Hz
        on, away, enemy = at((1.0, 0.0, 1.0)), at((60.0, 0.0, 0.0), 7, "Away", 2), at((0.0, 2.0, 0.0) if 40 <= i < 60 else (-60.0, 0.0, 0.0), 42, "Other", 1)
        points = 100.0 if i >= 80 else float(i)  # rising, then the round is won
        frames.append(rf.frame(teams=[{"players": [on, away]}, {"players": [enemy]}, {}], blue_points=points, orange_points=0.0,
                               contested=40 <= i < 60))
    stats = {p.name: p for p in stats_for(tmp_path, rf.lines_from(frames)).players}
    assert stats["Player"].point_s == pytest.approx(79 / 20, abs=0.06)  # frames 1-79: until the round is won
    assert stats["Player"].point_contested_s == pytest.approx(1.0, abs=0.06)
    assert stats["Other"].point_s == pytest.approx(1.0, abs=0.06) and stats["Other"].point_contested_s == pytest.approx(1.0, abs=0.06)
    assert stats["Away"].point_s == 0 and stats["Away"].point_contested_s == 0  # the team's progress rose, they were not there

    still = [rf.frame(teams=[{"players": [at((1.0, 0.0, 1.0))]}, {"players": [at((-60.0, 0.0, 0.0), 42, "Other", 1)]}, {}],
                      blue_points=0.0, orange_points=0.0) for _ in range(40)]
    assert stats_for(tmp_path, rf.lines_from(still)).players[0].point_s == 0  # no round being played: waiting on the point is not play
    payload = [rf.frame(payload=True, teams=[{"players": [at((1.0, 0.0, 1.0))]}, {"players": [at((9.0, 0.0, 0.0), 42, "Other", 1)]}, {}])
               for _ in range(20)]
    assert all(p.point_s == 0 for p in stats_for(tmp_path, rf.lines_from(payload)).players)  # payload maps have no point
