"""The compiled replay reader (app/native) gives what the Python reader gives, and leaves every odd file to it."""

import json
import math
import random
from datetime import timedelta
from pathlib import Path

import pytest

import replay_factory as rf
from backend import native, tracks3d
from backend.worker import analyse

SAMPLES = Path(__file__).parent.parent / "sample-replays"
MAPS = ("mpl_combat_dyson", "mpl_combat_combustion", "mpl_combat_fission", "mpl_combat_gauss", "mpl_arena_a")
built = pytest.mark.skipif(not native.available(), reason="app/native is not built (run.bat builds it when Rust is installed)")


def both(path: Path, monkeypatch) -> tuple[tuple, tuple, bool]:
    """(Python's answer, the compiled reader's, whether that one read the file itself), each with both track files."""
    answers, used = [], []
    real = native._run
    with monkeypatch.context() as m:
        m.setattr(native, "_run", lambda *a, **k: used.append(out := real(*a, **k)) or out)
        for on in ("0", "1"):
            m.setenv("ECHOVR_NATIVE_READER", on)
            out = path.with_name(f"out{on}")
            result = analyse(str(path), str(out / "tracks.bin"))
            files = [f.read_bytes() if (f := out / name).exists() else None for name in ("tracks.bin", "tracks3d.bin")]
            for f in out.glob("*"):
                f.unlink()
            answers.append((repr(result), files))
    return *answers, bool(used) and used[-1] is not None  # none: refused before its frames are read


def match(rng: random.Random, count: int = 160) -> list[str]:
    """A made-up match with everything the rules look at: flights, launches, gaps, stale data, the load-in spot, exits,
    both modes, contested points, rounds, checkpoints, timers and kill records."""
    map_name = rng.choice(MAPS)
    payload = map_name in MAPS[2:4]
    kills = rng.random() < 0.6
    players = []
    for i in range(rng.choice((2, 4, 8))):
        p = rf.player(1000 + i, rng.choice(("Ann", "Bob-", "Zoë", "x\\y\"z")) + str(i), i)
        p["pos"], p["vel"] = [rng.uniform(-40, 40), rng.uniform(-3, 5), rng.uniform(-30, 30)], [0.0, 0.0, 0.0]
        players.append(p)
    at, lines, session = rf.START, [], rf.new_session_id()
    rounds, points, checkpoint, distance, timer, contested, kill = [0, 0], [0.0, 0.0], 0, 0, 30.0, False, ["", "", ""]
    for _ in range(count):
        at += timedelta(seconds=rng.choice((0.016, 0.033, 0.05, 0.05, 0.05, 0.1, 0.4) if rng.random() < 0.97 else (0.7, 3.0)))
        teams = ([], [])
        for i, p in enumerate(players):
            roll = rng.random()
            if roll < 0.04:  # a launch, a throw or a stop
                p["vel"] = [rng.uniform(-1, 1) * rng.choice((0, 8, 40, 130)) for _ in range(3)]
            elif roll < 0.05:  # moved somewhere else: the war room, the load-in spot
                p["pos"] = list(rng.choice(([0.0, 0.0, 0.0], [300.0, 0.0, 300.0], [54.0, 1.0, 27.4], [0.5, -2.0, 1.0])))
            elif roll > 0.1:
                p["pos"] = [a + v * 0.05 for a, v in zip(p["pos"], p["vel"])]
            if rng.random() < 0.03:
                p["Weapon"] = rng.choice(("assault", "scout", "0xe32dc7c9da8051a4", "0xDEADBEEF", "", None))
            if rng.random() < 0.02:
                continue  # not in this frame
            stale = rng.random() < 0.1
            forward = [rng.uniform(-1, 1) for _ in range(3)]
            shown = {k: v for k, v in p.items() if k not in ("pos", "vel")}
            shown |= {"ping": rng.choice((30, 60, 450, 999)), "is_emote_playing": rng.random() < 0.1, "packetlossratio": rng.random() / 9,
                      "velocity": [0.0, 0.0, 0.0] if stale else p["vel"], "Arm": rng.choice(("Left", "Right")),
                      "head": {"position": p["pos"], "forward": forward, "up": [rng.uniform(-1, 1) for _ in range(3)]},
                      "body": {"up": [0.0, rng.uniform(-0.3, 1), 0.0]}, "lhand": {"pos": [a + rng.uniform(-3, 3) for a in p["pos"]]}}
            teams[i % 2].append(shown)
        contested = contested != (rng.random() < 0.05)
        if rng.random() < 0.01:
            rounds[rng.randrange(2)] += 1
        points = [round(min(100.0, v + rng.choice((0, 0, 0.7))), 2) for v in points]
        if rng.random() < 0.02:
            checkpoint += 1
        distance = rng.choice((distance, distance + 0.333, round(distance)))
        timer = max(0.0, timer - 0.25)
        f = rf.frame(map_name=map_name, sessionid=session, contested=contested, blue_round_score=rounds[0], orange_round_score=rounds[1],
                     teams=[{"players": teams[0]}, {"players": teams[1]} if teams[1] else {}, {"team": "SPECTATORS", "players": [{"odd": None}]}])
        if payload:
            f["payload"] = {"pos": rng.choice(players)["pos"], "checkpoint": checkpoint, "distance": distance,
                            "attackers": rng.randrange(3), "defenders": rng.randrange(2)}
            f["timers"] = {"game_timer": timer, "overtime_timer": rng.choice((None, 0, 2.5))}
        else:
            f["blue_points"], f["orange_points"] = points
        if kills:
            if rng.random() < 0.05:
                a, b = rng.choice(players), rng.choice(players)
                kill = [rng.choice((a["name"], f"playerid:{a['playerid'] + 65536 * 3}", "gone")), b["name"], rng.choice(("scout", "0xAB"))]
            f["last_kill"] = dict(zip(("killed", "killer", "killed_with"), kill))
        lines.append(f"{at.strftime('%Y-%m-%d %H:%M:%S.%f')}\t{json.dumps(f)}")
    return lines


@built
def test_the_compiled_reader_gives_the_same_answer(tmp_path, monkeypatch):
    path = tmp_path / "made-up.echoreplay"
    for seed in range(60):
        lines = match(random.Random(seed))
        path.write_bytes(rf.zipped(lines) if seed % 2 else rf.plain(lines))
        python, compiled, used = both(path, monkeypatch)
        assert used and python == compiled, f"match {seed}"
        assert python[0].startswith("('ok'") and all(python[1])


@built
@pytest.mark.skipif(not SAMPLES.is_dir(), reason="no sample replays on this PC")
def test_the_compiled_reader_agrees_on_real_replays(tmp_path, monkeypatch):
    for sample in SAMPLES.glob("*.echoreplay"):
        path = tmp_path / sample.name
        path.write_bytes(sample.read_bytes())
        python, compiled, used = both(path, monkeypatch)
        assert used and python == compiled, sample.name


def _change(lines: list[str], index: int, **fields) -> list[str]:
    stamp, body = lines[index].split("\t")
    return [*lines[:index], f"{stamp}\t{json.dumps(json.loads(body) | fields)}", *lines[index + 1:]]


ODD = {  # files only the Python reader may judge
    "cut off in the last line": lambda lines: [*lines[:-1], lines[-1][:200]],
    "an unreadable line": lambda lines: [*lines[:5], "nonsense", *lines[5:]],
    "a wiped line": lambda lines: [*lines[:5], "\0" * 40, *lines[5:]],
    "no player list": lambda lines: _change(lines, 3, teams=[{"players": None}]),
    "no teams": lambda lines: _change(lines, 3, teams=None),
    "a date without leading zeros": lambda lines: ["2026-10-28 20:45:4.5" + lines[0][26:], *lines[1:]],
    "one frame": lambda lines: lines[:1],
    "clocks put back": lambda lines: [
        line.replace("2026-10-28 20:", "2026-10-25 01:" if i < 8 else "2026-10-25 00:") for i, line in enumerate(lines)],
    "a clock before the start": lambda lines: [*lines[:5], "2026-10-28 20:40:00.0" + lines[5][26:], *lines[6:]],
    "a list for an object": lambda lines: _change(lines, 3, last_kill=[], timers=[], teams=[[], {}]),
    "spectators that are no list": lambda lines: _change(lines, 3, teams=[{}, {}, {"players": 1.5}]),
    "not a number": lambda lines: [*lines[:5], lines[5].replace('"ping": 60', '"ping": NaN'), *lines[6:]],
}


@built
@pytest.mark.parametrize("what", ODD)
def test_odd_files_go_to_the_python_reader(what, tmp_path, monkeypatch):
    path = tmp_path / "odd.echoreplay"
    path.write_bytes(rf.plain(ODD[what](rf.lines(20))))
    python, compiled, used = both(path, monkeypatch)
    assert python == compiled and not used


@built
def test_a_damaged_zip_goes_to_the_python_reader(tmp_path, monkeypatch):
    path = tmp_path / "damaged.echoreplay"
    data = bytearray(rf.zipped(match(random.Random(1))))
    data[3000:3400] = bytes(400)
    path.write_bytes(data)
    python, compiled, used = both(path, monkeypatch)
    assert python == compiled and not used and python[0].startswith("('failed'")


@built
def test_3d_tracks_alone(tmp_path, monkeypatch):
    path = tmp_path / "one.echoreplay"
    path.write_bytes(rf.zipped(match(random.Random(3))))
    built_by = {}
    for on in ("0", "1"):
        monkeypatch.setenv("ECHOVR_NATIVE_READER", on)
        assert tracks3d.build(str(path), str(tmp_path / f"{on}.bin"))
        built_by[on] = (tmp_path / f"{on}.bin").read_bytes()
    assert built_by["0"] == built_by["1"]


@built
def test_lengths_are_pythons_to_the_last_bit():
    rng = random.Random(5)
    for _ in range(20_000):
        v = [rng.uniform(-1, 1) * 10 ** rng.randrange(-6, 4) for _ in range(3)]
        assert native._module.norm(*v) == math.hypot(*v)


def test_a_module_for_other_rules_is_not_used(tmp_path, monkeypatch):
    class Older:
        STATS_VERSION, PARSER_VERSION = "1", "1"

        def run(*_):
            raise AssertionError("must not be called")

    path = tmp_path / "one.echoreplay"
    path.write_bytes(rf.plain(rf.lines(20)))
    monkeypatch.setattr(native, "_module", Older)
    assert analyse(str(path))[0] == "ok" and "other rules" in native.status()
    monkeypatch.setattr(native, "_module", None)
    assert analyse(str(path))[0] == "ok" and "not built" in native.status()


@built
def test_an_error_in_the_module_is_no_error_for_the_replay(tmp_path, monkeypatch):
    class Broken:
        STATS_VERSION, PARSER_VERSION = native._module.STATS_VERSION, native._module.PARSER_VERSION

        def run(*_):
            raise RuntimeError("broken")

    path = tmp_path / "one.echoreplay"
    path.write_bytes(rf.plain(rf.lines(20)))
    monkeypatch.setattr(native, "_module", Broken)
    assert analyse(str(path))[0] == "ok"


def test_the_compiled_reader_knows_todays_rules():
    """A rule changed in stats/player.py or stats/__init__.py belongs in app/native/src too, with the new version number in
    lib.rs: until then every replay is read by the (slower) Python reader."""
    source = (Path(native.__file__).parent.parent / "native" / "src" / "lib.rs").read_text(encoding="utf-8")
    assert f'const STATS_VERSION: &str = "{native.STATS_VERSION}";' in source
    assert f'const PARSER_VERSION: &str = "{native.PARSER_VERSION}";' in source


@built
def test_the_compiled_heatmap_counts_the_same_cells(monkeypatch):
    """heat.rs and numpy (heatmaps._densify, cells_of): the same cells for paths with jumps, standing still, steps of exactly
    half a cell, points outside the map and empty paths."""
    import random

    import numpy as np

    from backend import heatmaps
    from backend.stats.maps import HEATMAP_LAYOUTS

    rng = random.Random(3)
    cases = []
    for name, layout in HEATMAP_LAYOUTS.items():
        for cell in heatmaps.CELL_SIZES:
            paths = []
            for length in (0, 1, 2, 400, 3000, 0):
                x, z = rng.uniform(layout.x_min, layout.x_max), rng.uniform(layout.z_min, layout.z_max)
                path = []
                for _ in range(length):
                    path.append((round(x, 1), round(z, 1)))  # whole decimetres, as tracks.bin keeps them
                    reach = rng.choice((0, 0.1, 0.5, 3, 8.5, 40))
                    x, z = x + rng.uniform(-reach, reach), z + rng.uniform(-reach, reach)
                    if not (layout.x_min - 5 < x < layout.x_max + 5 and layout.z_min - 5 < z < layout.z_max + 5):
                        x, z = rng.uniform(layout.x_min, layout.x_max), rng.uniform(layout.z_min, layout.z_max)
                paths.append(path)
            cases.append((name, layout, paths, cell))
    used = []
    real = native.heat_cells
    monkeypatch.setattr(native, "heat_cells", lambda *a: used.append(real(*a)) or used[-1])
    compiled = [heatmaps.rasterise_many(layout, paths, cell) for _, layout, paths, cell in cases]
    assert len(used) == len(cases) and all(isinstance(u, np.ndarray) for u in used)
    monkeypatch.setattr(native, "heat_cells", lambda *a: None)
    for (name, layout, paths, cell), got in zip(cases, compiled):
        assert got == heatmaps.rasterise_many(layout, paths, cell) and sum(got.values()) > 1000, (name, cell)
    assert real(np.zeros(1), np.zeros(1), np.ones(1), 0.1, 12.0, (), heatmaps.HEAT_RULES + 1) is None  # made for other rules
