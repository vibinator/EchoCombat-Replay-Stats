"""Gear a recording left empty, named by the recorder's equipment messages, in the stored match and in its position file
(gear_from_equipment.py, gear_fill.py, tracks.fill_gear; user, 2026-12-27)."""

import json
import math
import sqlite3
from datetime import timedelta

import replay_factory as rf
from app_helpers import add, app_client, make_settings
from sqlalchemy import text

from backend import map_heat, tracks
from backend.gear_from_equipment import SOURCE, plan, read_messages, shares
from backend.tracks import PlayerTrack, Tracks

USER = str(rf.BIG_USER_ID)
RIFLE = "0xe32dc7c8d08948b5"  # Starburst, as the kill record writes it
SEEN = ("", "sensor", "")  # as in the match of the report (451323): the weapon and the ordnance are not named
HELD = ("rifle", "sensor", "loc")


def change(seen):
    return dict(zip(("weapon", "tacmod", "ordnance"), seen))


# --- the rule ---------------------------------------------------------------------------------------------------------

def test_a_pick_before_the_respawn_names_what_is_empty():
    found = plan([(10.0, change(SEEN))], [], [200.0], [(-4.5, HELD)], 300.0)
    assert found.updates == {0: change(HELD) | {"weapon_from": SOURCE, "ordnance_from": SOURCE}} and found.inserts == []
    assert found.rows == {SEEN: {HELD: 190.0}}  # in play until they died
    assert found.spans == [(10.0, math.inf, HELD)]  # the position file: also while they wait for the next respawn


def test_a_pick_must_agree_with_what_the_recording_names_and_name_experimental_gear():
    for picked in (("rifle", "heal", "loc"),  # another tac mod than the recording shows
                   ("assault", "sensor", "loc"),  # a standard weapon is never left empty
                   ("rifle", "sensor", "det")):
        assert plan([(10.0, change(SEEN))], [], [], [(0.0, picked)], 300.0) is None
    assert plan([(10.0, change(("assault", "heal", "det")))], [], [], [(0.0, HELD)], 300.0) is None  # nothing is empty
    assert plan([(10.0, change(SEEN))], [], [], [], 300.0) is None and plan([], [], [], [(0.0, HELD)], 300.0) is None


def test_a_pick_counts_from_the_next_respawn():
    """Picked at 50 s while in play: held from the respawn at 100 s. The recording shows one loadout all along, so the
    change at the respawn is added, and the loadout's time is shared out by the time in play."""
    other = ("smg", "sensor", "loc")
    found = plan([(10.0, change(SEEN))], [100.0], [90.0, 250.0], [(-4.5, HELD), (50.0, other)], 300.0)
    assert found.updates == {0: change(HELD) | {"weapon_from": SOURCE, "ordnance_from": SOURCE}}
    assert found.inserts == [(100.0, change(other) | {"weapon_from": SOURCE, "ordnance_from": SOURCE})]
    assert found.rows == {SEEN: {HELD: 80.0, other: 150.0}}
    assert found.spans == [(10.0, 100.0, HELD), (100.0, math.inf, other)]
    assert shares(2301, found.rows[SEEN]) == {HELD: 800, other: 1501}  # whole frames that add up again


def test_a_pick_just_after_the_respawn_still_counts():
    assert plan([(10.0, change(SEEN))], [], [], [(10.9, HELD)], 300.0).spans == [(10.0, math.inf, HELD)]
    assert plan([(10.0, change(SEEN))], [], [], [(11.5, HELD)], 300.0) is None


def test_a_life_without_a_fitting_pick_stays_empty():
    """Second life: the pick contradicts the recording, nothing is named and the timeline says so again. Third life: all
    three experimental. The recording named nothing there, so none of the loadout's time is from that life."""
    wrong, all_three = ("rifle", "heal", "loc"), ("smg", "buff", "drone")
    found = plan([(0.0, change(SEEN))], [100.0, 200.0], [50.0, 150.0, 250.0], [(-1.0, HELD), (60.0, wrong), (160.0, all_three)], 300.0)
    assert found.inserts == [(100.0, change(SEEN))]
    assert found.rows == {SEEN: {HELD: 50.0, SEEN: 50.0}} and found.spans == [(0.0, 100.0, HELD)]


def test_a_named_slot_is_left_alone_whatever_named_it():
    seen = change(("rifle", "sensor", "")) | {"weapon_from": "kills"}
    found = plan([(0.0, seen)], [], [], [(-1.0, HELD)], 100.0)
    assert found.updates == {0: seen | {"ordnance": "loc", "ordnance_from": SOURCE}}
    assert plan([(0.0, seen)], [], [], [(-1.0, ("smg", "sensor", "loc"))], 100.0) is None  # another weapon than the kills gave


# --- the recorder's file ----------------------------------------------------------------------------------------------

def events_file(folder, session, picks, **more):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{session}.json"
    path.write_text(json.dumps({"format": "ecranked.events", "clock_quality": "exact", "loadouts": [
        {"time": (rf.START + timedelta(seconds=at)).isoformat(timespec="microseconds"), "userid": user, "weapon": w, "tacmod": t, "ordnance": o}
        for at, user, (w, t, o) in picks]} | more), encoding="utf-8")
    return path


def test_reading_the_picks(tmp_path):
    path = events_file(tmp_path, "s", [(5.0, USER, HELD), (-4.5, USER, ("smg", "buff", "")), (1.0, "42", HELD)])
    assert read_messages(path, rf.START, 60.0) == {USER: [(-4.5, ("smg", "buff", "")), (5.0, HELD)], "42": [(1.0, HELD)]}
    assert read_messages(tmp_path / "none.json", rf.START, 60.0) == {}
    assert read_messages(events_file(tmp_path, "approximate", [(5.0, USER, HELD)], clock_quality="approximate"), rf.START, 60.0) == {}
    assert read_messages(events_file(tmp_path, "other", [(5.0, USER, HELD)], format="ecranked.match"), rf.START, 60.0) == {}
    # an hour out (the clocks disagree after all): nothing is used
    assert read_messages(events_file(tmp_path, "hour", [(-3600.0, USER, HELD), (-3500.0, USER, HELD)]), rf.START, 60.0) == {}
    (tmp_path / "junk.json").write_bytes(b"\xff{")
    assert read_messages(tmp_path / "junk.json", rf.START, 60.0) == {}


# --- the position file ------------------------------------------------------------------------------------------------

def test_gear_is_named_in_a_position_file(tmp_path):
    n = 10
    one = PlayerTrack("1", [1.0] * n, [2.0] * n, ["blue"] * 8 + [None] * 2, [""] * 6 + ["assault"] * 4, ["sensor"] * n, [""] * n, [0] * n)
    two = PlayerTrack("2", [3.0] * n, [4.0] * n, ["orange"] * n, [""] * n, ["heal"] * n, ["det"] * n, [1] * n)
    path = tmp_path / "1" / "tracks.bin"
    tracks.write(path, Tracks(2, n, [one, two], {"blue_points": [0.5] * n}))
    before = tracks.decode(path.read_bytes())
    assert tracks.fill_gear(path, [("1", 1.0, 4.0, HELD), ("nobody", 0.0, math.inf, HELD), ("2", 0.0, math.inf, HELD)]) == 8  # four samples, a weapon and an ordnance each
    header, players = tracks.decode(path.read_bytes())
    weapon = [header["weapons"][i] if i != tracks.NO_WEAPON else "" for i in players["1"]["weapon"]]
    ordnance = [header["ordnances"][i] if i != tracks.NO_WEAPON else "" for i in players["1"]["ordnance"]]
    # samples 2 to 7 are in the span (1 s to 4 s at 2 Hz); 6 and 7 name another weapon, so nothing of them is touched
    assert weapon == ["", "", "rifle", "rifle", "rifle", "rifle", "assault", "assault", "assault", "assault"]
    assert ordnance == ["", "", "loc", "loc", "loc", "loc", "", "", "", ""]
    assert players["2"] == before[1]["2"] and header["series"] == before[0]["series"]  # another tac mod: not theirs
    assert players["1"]["x"] == before[1]["1"]["x"] and players["1"]["team"] == before[1]["1"]["team"]
    assert tracks.fill_gear(path, [("1", 1.0, 4.0, HELD)]) == 0  # nothing left to name
    assert tracks.fill_gear(tmp_path / "2" / "tracks.bin", [("1", 0.0, 9.0, HELD)]) == 0  # no such file


# --- from the recording to the website --------------------------------------------------------------------------------

def recording(number: int, gear, kill_with=None) -> tuple[str, bytes]:
    """(session id, replay) of one player holding `gear` (as the recording writes it), 20 frames."""
    session = f"5E570000-0000-4000-8000-{number:012d}"
    frames = []
    for i in range(20):
        player = rf.player() | dict(zip(("Weapon", "TacMod", "Ordnance"), gear))
        frame = rf.frame(sessionid=session, teams=[{"players": [player]}, {"players": [rf.player(42, "Other", 1)]}, {}])
        if kill_with:
            frame["last_kill"] = {"killed": "Other" if i >= 5 else "", "killer": "Player" if i >= 5 else "", "killed_with": kill_with if i >= 5 else ""}
        frames.append(frame)
    return session, rf.plain([f"{(rf.START + timedelta(seconds=i / 20)).strftime('%Y-%m-%d %H:%M:%S.%f')}\t{json.dumps(f)}" for i, f in enumerate(frames)])


def shown(client, match_id=1) -> dict:
    """What the website says the player held: on the match page, in the gear changes and in the replay viewer."""
    detail = client.get(f"/api/matches/{match_id}").json()
    player = next(p for p in detail["teams"]["blue"] if p["name"] == "Player")
    changes = [e["data"] for e in client.get(f"/api/matches/{match_id}/events").json() if e["type"] == "loadout_change" and e["name"] == "Player"]
    playback = client.get(f"/api/matches/{match_id}/playback").json()
    viewer = next(p for p in playback["players"] if p["name"] == "Player")
    names = {slot: [g["name"] for g in playback["gear"][slot]] for slot in ("weapon", "ordnance", "tacmod")}
    return {"page": sorted((x["weapon"]["name"], x["tacmod"]["name"], x["ordnance"]["name"], x["frames"]) for x in player["loadouts"]),
            "changes": changes,
            "viewer": [tuple(names[slot][i] if i >= 0 else "" for slot, i in zip(("weapon", "ordnance", "tacmod"), run[1:])) for run in viewer["loadout"]]}


NAMED = {"page": [("Starburst", "Threat Scanner", "Translocator", 20)],
         "changes": [{"weapon": "Starburst", "tacmod": "Threat Scanner", "ordnance": "Translocator"}],
         "viewer": [("Starburst", "Translocator", "Threat Scanner")]}
EMPTY = {"page": [("Unknown (experimental)", "Threat Scanner", "Unknown (experimental)", 20)],
         "changes": [{"weapon": "Unknown (experimental)", "tacmod": "Threat Scanner", "ordnance": "Unknown (experimental)"}],
         "viewer": [("", "", "Threat Scanner")]}


def test_a_match_is_named_from_the_equipment_messages_when_it_is_saved(tmp_path):
    settings = make_settings(tmp_path, combat_source_dir=tmp_path / "recorder")
    one, replay_one = recording(11, SEEN)
    two, replay_two = recording(12, SEEN, kill_with=RIFLE)  # no events file: the kills name the weapon, nothing the ordnance
    three, replay_three = recording(13, SEEN, kill_with=RIFLE)  # the messages come first: the kills have nothing left to name
    events_file(settings.combat_dir / "events", one, [(-4.5, USER, HELD), (-4.5, "42", ("smg", "buff", "drone"))])
    events_file(settings.combat_dir / "events", three.lower(), [(-4.5, USER, ("smg", "sensor", "dot"))])  # the file's name in lower case
    with app_client(settings) as client:
        add(client, {"dyson/1.echoreplay": replay_one})
        add(client, {"dyson/2.echoreplay": replay_two})
        add(client, {"dyson/3.echoreplay": replay_three})
        assert shown(client, 1) == NAMED
        assert shown(client, 2) == {"page": [("Starburst", "Threat Scanner", "Unknown (experimental)", 20)],
                                    "changes": [{"weapon": "Starburst", "tacmod": "Threat Scanner", "ordnance": "Unknown (experimental)"}],
                                    "viewer": [("Starburst", "", "Threat Scanner")]}
        assert shown(client, 3)["page"] == [("Quark", "Threat Scanner", "Dot Field", 20)]
        # the other player's recording names all three: nothing of theirs changes
        other = next(p for p in client.get("/api/matches/1").json()["teams"]["orange"] if p["name"] == "Other")
        assert [(x["weapon"]["name"], x["frames"]) for x in other["loadouts"]] == [("Pulsar", 20)]
        # the heatmap by weapon has the layer
        layers = client.get("/api/matches/1/heatmap", params={"mode": "weapons"}).json()["layers"]
        assert "rifle" in {layer["key"] for layer in layers}


def test_matches_saved_before_are_named_after_a_start(tmp_path):
    session, replay = recording(21, SEEN)
    off = make_settings(tmp_path, combat_source_dir=tmp_path / "recorder", combat_scan_s=0)  # the recorder's data is not read
    events_file(off.combat_dir / "events", session, [(-4.5, USER, HELD)])
    with app_client(off) as client:
        add(client, {"dyson/1.echoreplay": replay})
        assert shown(client) == EMPTY
        assert client.app.state.gear_fill.wait() == {"equipment": 0, "kills": 0, "files": 0}
    settings = make_settings(tmp_path, combat_source_dir=tmp_path / "recorder")
    try:
        with app_client(settings) as client:
            assert client.app.state.gear_fill.wait() == {"equipment": 1, "kills": 0, "files": 1}
            assert shown(client) == NAMED
            assert map_heat.counted_under().endswith("+1")  # the map heat counts again: it had this file without the names
        with app_client(settings) as client:  # the next start: looked at already
            assert client.app.state.gear_fill.wait() == {"equipment": 0, "kills": 0, "files": 0}
            assert shown(client) == NAMED and map_heat.counted_under().endswith("+1")
        con = sqlite3.connect(settings.db_path)
        assert con.execute("SELECT value FROM app_settings WHERE key = 'gear_fill_equipment_through'").fetchone() == ("1",)
        data = [json.loads(d) for d, in con.execute("SELECT data FROM events WHERE type = 'loadout_change' AND data LIKE '%rifle%'")]
        con.close()
        assert data == [change(HELD) | {"weapon_from": SOURCE, "ordnance_from": SOURCE}]
    finally:
        map_heat.set_refills(0)


def test_a_weapon_the_kills_name_later_is_named_in_the_position_file_too(tmp_path, monkeypatch):
    """A match saved before the fill existed (here: saved with the fill turned off), with a kill record: after the next
    start the weapon is on the match page and in the replay viewer."""
    from backend import gear_fill
    settings = make_settings(tmp_path)
    with monkeypatch.context() as m:
        m.setattr(gear_fill, "at_save", lambda *a: None)
        with app_client(settings) as client:
            add(client, {"dyson/1.echoreplay": recording(31, SEEN, kill_with=RIFLE)[1]})
            assert shown(client) == EMPTY
    try:
        with app_client(settings) as client:
            assert client.app.state.gear_fill.wait() == {"equipment": 0, "kills": 1, "files": 1}
            assert shown(client) == {"page": [("Starburst", "Threat Scanner", "Unknown (experimental)", 20)],
                                     "changes": [{"weapon": "Starburst", "tacmod": "Threat Scanner", "ordnance": "Unknown (experimental)"}],
                                     "viewer": [("Starburst", "", "Threat Scanner")]}
    finally:
        map_heat.set_refills(0)


def test_weapons_an_earlier_version_named_only_in_the_database_get_into_the_position_file(tmp_path, monkeypatch):
    """2026.12.27.1 named weapons from kills at its start, in the database only: the viewer still had them empty. Once,
    after the next start, they are in the position file too."""
    from backend import gear_fill, gear_from_kills
    from backend.db import open_db
    settings = make_settings(tmp_path)
    with monkeypatch.context() as m:
        m.setattr(gear_fill, "at_save", lambda *a: None)
        with app_client(settings) as client:
            add(client, {"dyson/1.echoreplay": recording(31, SEEN, kill_with=RIFLE)[1]})
    engine = open_db(settings.db_path, 0)[0]
    assert len(gear_from_kills.backfill(engine)) == 1  # what 2026.12.27.1 did when it started
    with engine.begin() as conn:  # and it kept no notes
        conn.execute(text("DELETE FROM app_settings WHERE key LIKE 'gear_fill%'"))
    engine.dispose()
    try:
        for files in (1, 0):
            with app_client(settings) as client:
                assert client.app.state.gear_fill.wait() == {"equipment": 0, "kills": 0, "files": files}
                assert shown(client)["viewer"] == [("Starburst", "", "Threat Scanner")]
    finally:
        map_heat.set_refills(0)
