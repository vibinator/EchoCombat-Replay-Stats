"""Weapons a recording left empty, named by the player's own kills (gear_from_kills.py; user, 2026-12-27)."""

import json
import sqlite3
from datetime import timedelta
from types import SimpleNamespace

import replay_factory as rf
from app_helpers import add, app_client, make_settings

from backend import gear_fill
from backend.db import open_db
from backend.gear import ORDNANCES, TACMODS, WEAPONS
from backend.gear_from_kills import fill, weapons_for
from backend.stats import EventRecord
from parser.frames import HEX_CODES, gear_code

RIFLE, SMG = "0xe32dc7c8d08948b5", "0xc8e8d0b1a883efed"  # as the kill record writes them


def held(weapon, ordnance="det", tacmod="heal"):
    return {"weapon": weapon, "tacmod": tacmod, "ordnance": ordnance}


def csymbol64(name: str) -> int:
    """The game engine's name hash (CSymbol64), as described at github.com/Dualgame/echo-symbols."""
    mask = (1 << 64) - 1

    def clmul(a, b):
        r = 0
        while b:
            if b & 1:
                r ^= a
            a, b = a << 1, b >> 1
        return r & mask

    table = [clmul(0x95AC9329AC4BC9B5, 2 * i) for i in range(256)]
    h = mask
    for c in name.lower().encode("ascii"):
        h = ((h << 8) & mask) ^ table[h >> 56] ^ c
    return h


def test_every_item_has_its_symbol():
    """Each symbol is the game's own hash of the item's code, so a new item in gear.py cannot go without one or get a
    mistyped one (user, 2026-12-27: "ensure the symbol is up to date")."""
    assert sorted(HEX_CODES.values()) == sorted([*WEAPONS, *ORDNANCES, *TACMODS])
    assert HEX_CODES == {f"0x{csymbol64(code):016X}": code for code in [*WEAPONS, *ORDNANCES, *TACMODS]}
    assert gear_code(RIFLE) == "rifle" and gear_code(SMG) == "smg" and gear_code("0xe32dc7decb804ab5") == "drone"


def _recording(number: int, gear, older=False, kill_with=None) -> list[str]:
    """One player going through `gear` ((weapon, tac mod, ordnance) as the recording writes them), five frames each. The
    session id is given here: replay_factory's counter is left alone, the bytes of other tests' recordings depend on it."""
    frames = []
    for i in range(5 * len(gear)):
        player = rf.player()
        player["Weapon"], tacmod, ordnance = gear[i // 5]
        if older:  # the older API's names for the two fields (parser.frames._player)
            del player["TacMod"], player["Ordnance"]
            player["Ability"], player["Grenade"] = tacmod, ordnance
        else:
            player["TacMod"], player["Ordnance"] = tacmod, ordnance
        frame = rf.frame(sessionid=f"5E570000-0000-4000-8000-{number:012d}", teams=[{"players": [player]}, {"players": [rf.player(42, "Other", 1)]}, {}])
        if kill_with:
            frame["last_kill"] = {"killed": "Other" if i >= 5 else "", "killer": "Player" if i >= 5 else "", "killed_with": kill_with if i >= 5 else ""}
        frames.append(frame)
    return [f"{(rf.START + timedelta(seconds=i / 20)).strftime('%Y-%m-%d %H:%M:%S.%f')}\t{json.dumps(f)}" for i, f in enumerate(frames)]


def _shown(client) -> dict[str, list[tuple]]:
    """Replay name -> the loadouts the match page shows for "Player": (weapon, tac mod, ordnance, frames), by in-game name."""
    shown = {}
    for m in client.get("/api/matches").json()["items"]:
        detail = client.get(f"/api/matches/{m['id']}").json()
        player = next(p for p in detail["teams"]["blue"] if p["name"] == "Player")
        shown[detail["replay_name"]] = sorted((x["weapon"]["name"], x["tacmod"]["name"], x["ordnance"]["name"], x["frames"]) for x in player["loadouts"])
    return shown


def test_every_symbol_reaches_the_website_by_name(tmp_path):
    """From the recording to the match page (user, 2026-12-27: "full end to end testing on those symbols"): gear written as
    symbols, in lower or upper case, under the newer or the older field names, gives the page that plain names give, and all
    22 items are there by their in-game name."""
    tables = (WEAPONS, TACMODS, ORDNANCES)
    symbol = {code: s for s, code in HEX_CODES.items()}
    gear = [tuple(list(t)[i % len(t)] for t in tables) for i in range(8)]  # 8 loadouts: every item at least once
    lower = [tuple(symbol[c].lower() for c in row) for row in gear]
    upper = [tuple(symbol[c] for c in row) for row in gear]
    with app_client(make_settings(tmp_path)) as client:
        add(client, {"dyson/names.echoreplay": rf.plain(_recording(1, gear)), "dyson/lower.echoreplay": rf.plain(_recording(2, lower)),
                     "dyson/upper.echoreplay": rf.zipped(_recording(3, upper, older=True))})
        shown = _shown(client)
    assert len(shown) == 3 and shown["names"] == shown["lower"] == shown["upper"]
    assert [row[3] for row in shown["names"]] == [5] * 8
    assert {name for row in shown["names"] for name in row[:3]} == {g.display_name for t in tables for g in t.values()}


def test_a_weapon_named_by_the_kill_record_reaches_the_website(tmp_path):
    """The same for the kill record: an empty weapon with a kill by the Starburst symbol is Starburst on the match page; with
    a symbol that is no weapon (Dot Field's) it stays unknown, and so does the empty ordnance."""
    with app_client(make_settings(tmp_path)) as client:
        add(client, {"dyson/rifle.echoreplay": rf.plain(_recording(4, [("", "heal", "")] * 4, kill_with=RIFLE)),
                     "dyson/dot.echoreplay": rf.plain(_recording(5, [("", "heal", "")] * 4, kill_with="0xc8e8d0b1a894edfe"))})
        shown = _shown(client)
        events = client.get("/api/matches/1/events").text + client.get("/api/matches/2/events").text
    assert shown["rifle"] == [("Starburst", "Repair Matrix", "Unknown (experimental)", 20)]
    assert shown["dot"] == [("Unknown (experimental)", "Repair Matrix", "Unknown (experimental)", 20)]
    assert "weapon_from" not in events and '"weapon": "Starburst"' in events.replace('":"', '": "')


def test_only_a_weapon_the_kills_agree_on():
    changes = [(0, held("")), (100, held("scout")), (200, held("", "burst"))]
    assert weapons_for(changes, [(50, RIFLE)]) == {("heal", "det"): "rifle"}  # nothing is known of the other combination
    assert weapons_for(changes, [(50, RIFLE), (250, RIFLE)]) == {("heal", "det"): "rifle", ("heal", "burst"): "rifle"}
    assert weapons_for(changes, [(50, RIFLE), (250, SMG)]) == {}  # two weapons: which one was held when is not known
    assert weapons_for(changes, [(150, RIFLE)]) == {}  # the replay names a weapon at that moment
    assert weapons_for(changes, [(50, "det"), (50, "assault"), (50, "0xffffffffffffffff"), (50, None)]) == {}
    assert weapons_for([(10, held(""))], [(5, RIFLE)]) == {} and weapons_for([], [(5, RIFLE)]) == {}


def test_a_match_is_filled_when_it_is_saved():
    events = [EventRecord(0, 0.0, "loadout_change", "1", "blue", held("")), EventRecord(0, 0.0, "loadout_change", "2", "orange", held("")),
              EventRecord(50, 2.5, "death_est", "2", "orange", {"x": 1, "z": 1, "with": RIFLE, "by": "1"}),
              EventRecord(60, 3.0, "death_est", "2", "orange", {"x": 1, "z": 1})]  # an estimated death names nobody
    players = [SimpleNamespace(user_id="1", loadouts={("", "heal", "det"): 70, ("rifle", "heal", "det"): 5, ("", "heal", "stun"): 9}),
               SimpleNamespace(user_id="2", loadouts={("", "heal", "det"): 80})]
    stats = SimpleNamespace(events=events, players=players)
    for _ in range(2):  # the second time there is nothing left to fill
        fill(stats)
        assert players[0].loadouts == {("rifle", "heal", "det"): 75, ("", "heal", "stun"): 9}
        assert players[1].loadouts == {("", "heal", "det"): 80}  # the player killed: their weapon is still not known
        assert events[0].data == held("rifle") | {"weapon_from": "kills"} and events[1].data == held("")


def test_stored_matches_are_filled_after_a_start(tmp_path):
    path = tmp_path / "t.db"
    open_db(path, 0)[0].dispose()
    con = sqlite3.connect(path)
    con.execute("PRAGMA foreign_keys=OFF")

    def insert(table, **given):
        columns = [r[1] for r in con.execute(f"PRAGMA table_info({table})")]
        values = {c: 0 for c in columns if c != "id"} | given
        con.execute(f"INSERT INTO {table} ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})", list(values.values()))

    # 1 = main account, 2 = their other account (merged), 3 = somebody else
    for pid in (1, 2, 3):
        insert("players", id=pid, user_id=f"u{pid}", name=f"p{pid}")
    insert("player_aliases", alias_user_id="u2", main_user_id="u1", created_at="x")
    for match in (1, 2, 3):
        insert("replays", id=match, source_path=f"{match}.echoreplay", status="done", processed_at="2026-12-01T00:00:00+00:00")
        insert("matches", id=match, replay_id=match, session_id=f"s{match}", started_at=f"2026-1{match - 1}-05T00:00:00")
    # match 1: played on the other account, stored under the main one. Match 2: both accounts. Match 3: no kill
    for match, player, by in ((1, 1, "u2"), (2, 1, None), (2, 2, "u2"), (3, 3, None)):
        insert("match_players", match_id=match, player_id=player)
        insert("match_player_loadouts", match_id=match, player_id=player, weapon="", tacmod="heal", ordnance="det", frames=100)
        insert("events", match_id=match, player_id=player, frame=0, type="loadout_change", data=json.dumps(held("")))
        if by:
            insert("events", match_id=match, player_id=3, frame=50, type="death_est", data=json.dumps({"with": SMG, "by": by}))
    insert("match_player_loadouts", match_id=1, player_id=1, weapon="smg", tacmod="heal", ordnance="det", frames=11)  # added to
    con.execute("INSERT OR IGNORE INTO totals_dirty VALUES ('2026-10')")  # a month already noted must not stop it
    con.commit()

    for changed in (2, 0):  # the second time there is nothing left to fill
        engine = open_db(path, 0)[0]
        assert gear_fill.backfill(engine, None, None) == {"equipment": 0, "kills": changed, "files": 0}
        engine.dispose()
        rows = con.execute("SELECT match_id, player_id, weapon, frames FROM match_player_loadouts ORDER BY 1, 2").fetchall()
        assert rows == [(1, 1, "smg", 111), (2, 1, "", 100), (2, 2, "smg", 100), (3, 3, "", 100)]
        weapons = [json.loads(d)["weapon"] for d, in con.execute("SELECT data FROM events WHERE type = 'loadout_change' ORDER BY match_id, player_id")]
        assert weapons == ["smg", "", "smg", ""]
        # kept answers are built again for the changed matches only
        assert [m for m, at in con.execute("SELECT id, processed_at FROM replays ORDER BY id") if not at.startswith("2026-12-01T00:00:00")] == [1, 2]
    con.close()
