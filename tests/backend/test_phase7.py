import csv
import io
import json
import os
from collections import Counter
from datetime import timedelta

import pytest
import replay_factory as rf
from app_helpers import add, app_client, make_settings, replay_by_path

from backend import heatmaps, tracks
from backend.stats.maps import HEATMAP_LAYOUTS

BLUE = str(rf.BIG_USER_ID)


def _pose(x, z):
    return {"position": [x, 0.0, z], "forward": [0, 0, 1], "left": [1, 0, 0], "up": [0, 1, 0]}


def walking_match(blue_points_end=50.0, emote_frames=()):
    """Dyson, 10 s. Blue walks +x at 2 m/s; orange stands still. Blue dies at 5 s (out of bounds)."""
    frames = []
    for i in range(200):
        blue, orange = rf.player(), rf.player(42, "Other", 1)
        x = -10 + i * 0.1
        blue["head"] = _pose(200.0, 0.0) if 100 <= i < 110 else _pose(x, 0.0)
        blue["is_emote_playing"] = i in emote_frames
        blue["packetlossratio"] = 0.01
        orange["head"] = _pose(5.0, 5.0)
        frames.append(rf.frame(teams=[{"players": [blue]}, {"players": [orange]}, {}],
                               blue_points=blue_points_end * i / 199, orange_points=0.0))
    return frames


@pytest.fixture
def client(tmp_path):
    with app_client(make_settings(tmp_path)) as c:
        add(c, {"dyson/walk.echoreplay": rf.plain(rf.lines_from(walking_match(emote_frames=(10, 11, 50))))})
        yield c


def match_id(client):
    return replay_by_path(client, "dyson/walk.echoreplay")["match_id"]


# --- tracks file -------------------------------------------------------------------------

def test_tracks_round_trip(client):
    path = tracks.tracks_path(client.app.state.settings.processed_dir, replay_by_path(client, "dyson/walk.echoreplay")["id"])
    header, players = tracks.read(path)
    assert header["hz"] == 2 and header["samples"] == 20  # 10 s at 2 Hz
    assert set(players) == {BLUE, "42"}
    blue = players[BLUE]
    assert blue["x"][0] == -100 and blue["z"][0] == 0  # decimetres
    assert set(blue["team"]) == {tracks.BLUE}
    assert header["weapons"] == ["assault"] and set(blue["weapon"]) == {0}
    assert header["series"]["blue_points"][0] == 0.0 and header["series"]["blue_points"][-1] > 45


def test_tracks_ram_cache(client, tmp_path):
    """D49: a hit returns the decoded copy; a rewritten file is read again; over the limit nothing is kept."""
    src = tracks.tracks_path(client.app.state.settings.processed_dir, replay_by_path(client, "dyson/walk.echoreplay")["id"])
    path = tmp_path / "copy" / "tracks.bin"
    path.parent.mkdir()
    path.write_bytes(src.read_bytes())
    tracks.set_cache_limit(1)
    try:
        first = tracks.read(path)
        assert tracks.read(path) is first
        os.utime(path, ns=(1, 1))  # reprocessed replay: new mtime, read again
        assert tracks.read(path) is not first
        path.unlink()
        assert tracks.read(path) is None
        tracks.set_cache_limit(0)
        path.write_bytes(src.read_bytes())
        assert tracks.read(path) is not tracks.read(path)
    finally:
        tracks.set_cache_limit(0)


def test_players_are_cut_out_of_the_block_as_they_were_written():
    """tracks.Players: one block of bytes per match; every file version, and what the RAM limit counts."""
    import json, struct, zlib
    from array import array

    n, ids = 3, ["1", "2"]
    for version, fields in ((1, ("weapon", "team")), (2, ("weapon", "team", "tacmod", "ordnance")),
                            (3, ("weapon", "team", "tacmod", "ordnance", "flags"))):
        body, expected = b"", {}
        for k, uid in enumerate(ids):
            x, z = array("h", [k - 100, 0, 300]), array("h", [7, k, -5])
            rest = {f: bytes([10 * k + i, 1, i]) for i, f in enumerate(fields)}
            body += x.tobytes() + z.tobytes() + b"".join(rest.values())
            expected[uid] = {"x": x, "z": z, "tacmod": b"\xff" * n, "ordnance": b"\xff" * n, "flags": b""} | rest
        head = json.dumps({"version": version, "hz": 2, "samples": n, "players": ids, "weapons": [], "series": {"s": [0.0, None, 1.5], "whole": [1, None, 3]}}).encode()
        header, players = tracks._open(zlib.compress(struct.pack("<I", len(head)) + head + body))
        assert dict(players) == expected and list(players) == ids and len(players) == 2 and header["tacmods"] == []
        assert "3" not in players and players.get("3") is None
        assert dict(header["series"]) == {"s": [0.0, None, 1.5], "whole": [1, None, 3]}  # as in the file, packed or not
        assert json.dumps(dict(header["series"])["whole"]) == "[1, null, 3]" and header["series"].get("other") is None
        assert tracks._cost(header, players) == 4096 + len(body) + 3 * 8 + 3 * 40


def test_recorder_pads_gaps_and_absence():
    from parser import Frame

    rec = tracks.TrackRecorder(rf.START)
    def frame(seconds, players):
        return Frame(0, rf.START + timedelta(seconds=seconds), players, [], 0, 0, False, None, None, None, None)
    p = type("P", (), {"user_id": "1", "head_position": (1.0, 0.0, 2.0), "weapon": "", "tacmod": "", "ordnance": "", "team": "blue",
                       "body_up": (0.0, -1.0, 0.0)})
    rec.add(frame(0.0, []))
    rec.add(frame(1.6, [p]))  # slot 3; slots 1-2 padded
    t = rec.result()
    assert t.samples == 4
    assert t.players[0].x == [None, None, None, 1.0]
    header, players = tracks.decode(tracks.encode(t))
    assert list(players["1"]["team"]) == [0, 0, 0, tracks.BLUE]
    assert list(players["1"]["flags"]) == [0, 0, 0, tracks.UPSIDE_DOWN]  # version 3: who is upside down


# --- heatmap geometry --------------------------------------------------------------------

def test_cells_follow_verified_orientation():
    d = HEATMAP_LAYOUTS["dyson"]  # x right, z up
    cols, rows = heatmaps.grid_size(d)
    assert heatmaps.to_cell(d, d.x_min, d.z_max) == (0, 0)
    assert heatmaps.to_cell(d, d.x_max, d.z_min) == (cols - 1, rows - 1)
    s = HEATMAP_LAYOUTS["surge"]  # x right, z down
    assert heatmaps.to_cell(s, s.x_min, s.z_min) == (0, 0)
    c = HEATMAP_LAYOUTS["combustion"]  # rotated: z right, x down
    cols, rows = heatmaps.grid_size(c)
    assert cols > rows  # landscape image
    assert heatmaps.to_cell(c, c.x_min, c.z_min) == (0, 0)
    assert heatmaps.to_cell(c, c.x_max, c.z_max) == (cols - 1, rows - 1)
    assert heatmaps.to_cell(d, 500.0, 0.0) is None


def test_rasterise_draws_lines_but_not_jumps():
    d = HEATMAP_LAYOUTS["dyson"]
    counts = Counter()
    heatmaps.rasterise(d, [(0.0, 0.0), (5.0, 0.0)], counts, cell_m=0.5)
    assert len(counts) == 11  # 5 m line in 0.5 m cells
    fine = Counter()
    heatmaps.rasterise(d, [(0.0, 0.0), (5.0, 0.0)], fine)
    assert len(fine) == 21  # default 0.25 m cells
    counts = Counter()
    heatmaps.rasterise(d, [(0.0, 0.0), (40.0, 0.0)], counts)  # 80 m/s: teleport
    assert len(counts) == 2



def test_rasterise_matches_to_cell_on_every_map():
    """rasterise writes the to_cell mapping out in its loop (speed): both must give the same cells."""
    import math
    import random

    def reference(layout, path, cell_m):
        counts, prev = Counter(), None
        for point in path:
            if point is None:
                prev = None
                continue
            x, z = point
            if prev is not None:
                px, pz = prev
                dist = math.hypot(x - px, z - pz)
                if dist <= heatmaps.MAX_STEP_M:
                    steps = max(1, int(dist / (cell_m / 2)))
                    for i in range(1, steps):
                        t = i / steps
                        cell = heatmaps.to_cell(layout, px + (x - px) * t, pz + (z - pz) * t, cell_m)
                        if cell:
                            counts[cell] += 1
            cell = heatmaps.to_cell(layout, x, z, cell_m)
            if cell:
                counts[cell] += 1
            prev = point
        return counts

    rng = random.Random(7)
    for layout in HEATMAP_LAYOUTS.values():
        for cell_m in heatmaps.CELL_SIZES:
            path = [None if rng.random() < 0.05 else
                    (rng.uniform(layout.x_min - 5, layout.x_max + 5), rng.uniform(layout.z_min - 5, layout.z_max + 5))
                    for _ in range(300)]
            path += [(layout.x_min, layout.z_min), (layout.x_max, layout.z_max), (layout.x_max, layout.z_min)]
            got = Counter()
            heatmaps.rasterise(layout, path, got, cell_m)
            want = reference(layout, path, cell_m)
            assert got == want


def _reference_paths(players, mode, hz=2):
    """The per-sample loop heatmaps.layer_paths replaced (numpy): yields (key, path of (x, z) metres)."""
    import math

    def key_of(t, i):
        if mode == "team":
            return t["team"][i]
        if mode in heatmaps.GEAR_FIELDS:
            value = t[heatmaps.GEAR_FIELDS[mode]][i]
            return None if value == 255 else value
        if mode == "loadout":
            key = (t["weapon"][i], t["ordnance"][i], t["tacmod"][i])
            return None if 255 in key else key
        if mode == "pose":
            return t["flags"][i] & 1
        j = i + 1  # speed
        if j >= len(t["team"]) or not t["team"][j]:
            return None
        metres = math.hypot(t["x"][j] - t["x"][i], t["z"][j] - t["z"][i]) / 10
        if metres > heatmaps.MAX_STEP_M:
            return None
        return next(k for limit, k, _ in heatmaps.SPEED_BANDS if metres * hz < limit)

    for t in players.values():
        path, current = [], None
        for i, team in enumerate(t["team"]):
            key = None if team == 0 else key_of(t, i)
            if key != current:
                if path and current is not None:
                    if key is not None:
                        path.append((t["x"][i] / 10, t["z"][i] / 10))
                    yield current, path
                path, current = [], key
            if key is not None:
                path.append((t["x"][i] / 10, t["z"][i] / 10))
        if path and current is not None:
            yield current, path


def test_build_layers_matches_per_sample_reference():
    """Every mode on random tracks with absences, respawn jumps and missing gear: same cells as the old loop."""
    import random
    from array import array

    rng = random.Random(11)
    layout = HEATMAP_LAYOUTS["dyson"]
    header = {"hz": 2, "weapons": ["assault", "blaster"], "ordnances": ["det", "stun"], "tacmods": ["heal", "wraith"]}
    players = {}
    for p in range(4):
        x, z, cols = 0, 0, {"x": array("h"), "z": array("h"), "team": bytearray(), "weapon": bytearray(),
                            "ordnance": bytearray(), "tacmod": bytearray(), "flags": bytearray()}
        for _ in range(400):
            jump = rng.random() < 0.03
            x = rng.randint(-500, 500) if jump else max(-600, min(600, x + rng.randint(-25, 25)))
            z = rng.randint(-400, 300) if jump else max(-450, min(350, z + rng.randint(-25, 25)))
            cols["x"].append(x)
            cols["z"].append(z)
            cols["team"].append(0 if rng.random() < 0.05 else 1 + p % 2)
            for f in ("weapon", "ordnance", "tacmod"):
                cols[f].append(255 if rng.random() < 0.05 else rng.randint(0, 1))
            cols["flags"].append(cols["flags"][-1] ^ (rng.random() < 0.1) if cols["flags"] else 0)  # upside down in spells
        players[str(p)] = {k: bytes(v) if isinstance(v, bytearray) else v for k, v in cols.items()}
    for mode in heatmaps.TRACK_MODES:
        for cell_m in heatmaps.CELL_SIZES:
            got, _ = heatmaps.build_layers(layout, [(header, players)], None, mode, cell_m)
            want: dict[str, Counter] = {}
            for key, path in _reference_paths(players, mode):
                layer, _ = heatmaps.layer_label(mode, header, key)
                heatmaps.rasterise(layout, path, want.setdefault(layer, Counter()), cell_m)
            if mode == "loadout":
                want, _ = heatmaps.fold_layers(want, {k: k for k in want})
            assert {k: v for k, v in got.items() if v} == {k: v for k, v in want.items() if v}, (mode, cell_m)
    older = {uid: t | {"flags": b""} for uid, t in players.items()}  # tracks from before the flags: no pose layers
    assert heatmaps.build_layers(layout, [(header, older)], None, "pose", 0.5) == ({}, {})
    assert list(heatmaps.build_layers(layout, [(header, players)], None, "pose", 0.5)[0]) == ["upside", "upright"]

# --- endpoints ---------------------------------------------------------------------------

def cells(h: dict, layer: dict) -> list:
    return heatmaps.unpack_cells(layer["packed"], h["cols"])



def test_match_heatmap(client):
    mid = match_id(client)
    h = client.get(f"/api/matches/{mid}/heatmap").json()
    assert (h["map"], h["image"], h["matches"]) == ("dyson", "/minimaps/dyson.webp", 1)
    layers = {layer["key"]: layer for layer in h["layers"]}
    assert set(layers) == {"blue", "orange"}
    assert len(cells(h, layers["blue"])) > len(cells(h, layers["orange"]))  # blue walks, orange stands
    only_orange = client.get(f"/api/matches/{mid}/heatmap", params={"player": "42"}).json()
    assert [layer["key"] for layer in only_orange["layers"]] == ["orange"]


def test_match_heatmap_per_player(client):
    mid = match_id(client)
    h = client.get(f"/api/matches/{mid}/heatmap", params={"mode": "player"}).json()
    assert h["mode"] == "player"
    layers = {layer["key"]: layer for layer in h["layers"]}
    assert set(layers) == {BLUE, "42"}
    assert (layers[BLUE]["team"], layers["42"]["team"]) == ("blue", "orange")
    assert all(layer["label"] != layer["key"] for layer in h["layers"])  # names, not ids
    assert len(cells(h, layers[BLUE])) > len(cells(h, layers["42"]))
    one = client.get(f"/api/matches/{mid}/heatmap", params={"mode": "player", "player": "42"}).json()
    assert [layer["key"] for layer in one["layers"]] == ["42"]


def test_timeline(client):
    t = client.get(f"/api/matches/{match_id(client)}/timeline").json()
    assert t["hz"] == 2 and len(t["series"]["blue_points"]) == 20
    assert "payload_distance" not in t["series"]
    assert {e["type"] for e in t["events"]} >= {"death_est", "respawn", "loadout_change"}


def test_capture_time_packet_loss_and_emotes(client):
    m = client.get(f"/api/matches/{match_id(client)}").json()
    assert m["blue_capture_s"] == pytest.approx(199 / 20, rel=0.01) and m["orange_capture_s"] == 0
    blue = m["teams"]["blue"][0]
    assert blue["avg_packet_loss"] == pytest.approx(0.01)
    assert blue["emote_count"] == 2  # frames 10-11 = one emote, frame 50 = another
    profile = client.get(f"/api/players/{BLUE}").json()["stats"]
    assert profile["emote_count"] == 2 and profile["avg_packet_loss"] == pytest.approx(0.01)


@pytest.mark.parametrize("mode", ["team", "weapons", "deaths"])
def test_player_heatmap(client, mode):
    h = client.get(f"/api/players/{BLUE}/heatmap", params={"map": "dyson", "mode": mode}).json()
    assert h["matches"] == 1
    keys = [layer["key"] for layer in h["layers"]]
    assert keys == {"team": ["blue"], "weapons": ["assault"], "deaths": ["deaths"]}[mode]
    if mode == "weapons":
        assert h["layers"][0]["label"] == "Pulsar"
    if mode == "deaths":
        assert sum(n for _, _, n in cells(h, h["layers"][0])) == 1


def test_player_heatmap_validation(client):
    assert client.get(f"/api/players/{BLUE}/heatmap", params={"map": "moon"}).status_code == 422
    assert client.get("/api/players/nobody/heatmap", params={"map": "dyson"}).status_code == 404


def test_player_heatmap_cache_refreshes_after_import(client):
    first = client.get(f"/api/players/{BLUE}/heatmap", params={"map": "dyson"}).json()
    add(client, {"dyson/second.echoreplay": rf.plain(rf.lines_from(walking_match()))})
    second = client.get(f"/api/players/{BLUE}/heatmap", params={"map": "dyson"}).json()
    assert (first["matches"], second["matches"]) == (1, 2)


def test_leaderboard(tmp_path):
    with app_client(make_settings(tmp_path)) as c:
        files = {f"dyson/{i}.echoreplay": rf.plain(rf.lines(20, blue_round_score=1)) for i in range(3)}
        add(c, files)
        board = c.get("/api/leaderboard", params={"stat": "wins", "min_games": 3}).json()
        assert [(r["rank"], r["name"], r["value"]) for r in board["items"]] == [(1, "Player", 3), (2, "Other", 0)]
        assert c.get("/api/leaderboard", params={"stat": "wins", "min_games": 4}).json()["total"] == 0
        ping = c.get("/api/leaderboard", params={"stat": "avg_ping", "min_games": 1}).json()
        assert ping["higher_is_better"] is False
        lo = c.get("/api/leaderboard", params={"stat": "loadout", "weapon": "assault", "min_games": 1}).json()
        assert lo["items"][0]["value"] > 0 and lo["loadout"]["weapon"]["name"] == "Pulsar"
        assert c.get("/api/leaderboard", params={"stat": "nope"}).json()["error_code"] == "unknown_stat"
        stats = c.get("/api/leaderboard/stats").json()
        assert len(stats) > 10 and all(s["group"] for s in stats)
        groups = [s["group"] for s in stats]
        assert groups == sorted(groups, key=groups.index)  # chips: each group's stats together
        # leaderboard bundle (2026-11-16): mode filter, distance, per-game stats, stat cards, records
        dist = c.get("/api/leaderboard", params={"stat": "distance_km", "min_games": 1}).json()
        assert dist["items"] and all(r["value"] >= 0 for r in dist["items"])
        assert c.get("/api/leaderboard", params={"stat": "games", "mode": "payload", "min_games": 1}).json()["total"] == 0
        assert c.get("/api/leaderboard", params={"stat": "games", "mode": "capture_point", "min_games": 1}).json()["total"] == 2
        assert c.get("/api/leaderboard", params={"mode": "moon"}).status_code == 422
        assert c.get("/api/leaderboard", params={"stat": "emotes_per_game", "min_games": 1}).status_code == 200
        assert c.get("/api/leaderboard", params={"stat": "payload_push_per_game", "min_games": 1}).json()["total"] == 0
        cards = c.get("/api/leaderboard/overview", params={"min_games": 3}).json()["boards"]
        games = next(b for b in cards if b["stat"] == "games")
        assert [r["name"] for r in games["items"]] == ["Player", "Other"] and games["total"] == 2
        assert all(len(b["items"]) <= 5 for b in cards)
        rec = c.get("/api/leaderboard/records").json()["records"]
        assert {r["key"] for r in rec} >= {"top_speed", "distance", "emote_count"}
        for r in rec:  # each player once per record, best first, with the match to open
            assert len({i["user_id"] for i in r["items"]}) == len(r["items"])
            assert [i["value"] for i in r["items"]] == sorted((i["value"] for i in r["items"]), reverse=True)
            assert all(i["match_id"] for i in r["items"])


def test_match_export(client):
    mid = match_id(client)
    r = client.get(f"/api/matches/{mid}/export", params={"format": "csv"})
    assert r.headers["content-type"].startswith("text/csv")
    assert "attachment" in r.headers["content-disposition"]
    rows = list(csv.DictReader(io.StringIO(r.content.decode("utf-8-sig"))))
    assert {row["name"] for row in rows} == {"Player", "Other"}
    assert next(row for row in rows if row["name"] == "Player")["main_weapon"] == "Pulsar"
    data = json.loads(client.get(f"/api/matches/{mid}/export", params={"format": "json"}).content)
    assert data["id"] == mid and data["teams"]["blue"][0]["user_id"] == BLUE
