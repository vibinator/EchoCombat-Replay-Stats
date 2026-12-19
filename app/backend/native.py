"""The compiled replay reader (app/native, Rust; docs/Decisions.MD D70): the same single pass over the frames as parser +
stats.read_frames + the two track recorders make, several times faster. Optional: without the module (not built), with one
made for other rules, or for a file that is not perfectly ordinary, the Python code reads the replay, with the same result. It also
counts the cells of 2D heatmaps (heat_cells).

The rules' numbers all come from the Python modules (_rules), so a number changed there holds for both. A rule that works
differently has to be changed in app/native too; STATS_VERSION / PARSER_VERSION in its lib.rs say which rules it knows."""

import logging
import os
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from types import SimpleNamespace

import numpy as np

from parser import PARSER_VERSION, Frame, ParsedReplay, PayloadState
from parser.frames import HEX_CODES

from . import tracks, tracks3d
from .stats import CAPTURE_ROUNDS_TO_WIN, MAX_FRAME_GAP_S, STATS_VERSION, FramePass, player
from .stats.map_objects import CAPTURE_ZONES, POINT_LIVE_S, POINT_ROUND_WON
from .stats.maps import BOUNDS, LOAD_IN_SPOTS, SPAWN_CIRCLES, map_name
from .stats.payload import FINAL_CHECKPOINT, ON_PAYLOAD_RADIUS_M
from .stats.results import EventRecord

try:
    import echostats_native as _module
except ImportError:
    _module = None

log = logging.getLogger(__name__)

EPOCH = datetime(1970, 1, 1)  # no time zone, as the replays' own timestamps
MICROSECOND = timedelta(microseconds=1)
TEAMS = ("blue", "orange")
# counters with the same name in app/native (player.rs) and in stats.player.PlayerAccumulator
SAME = ("first_frame", "last_frame", "frames", "play_time_s", "team", "ping_sum", "ping_capped_sum", "ping_frames",
        "packet_loss_sum", "emote_count", "frames_in_bounds", "speed_sum", "top_speed", "frames_stopped", "frames_upside_down",
        "frames_near_mate", "frames_lone_wolf_near", "frames_near_enemy", "frames_left_arm", "frames_right_arm", "deaths")


@dataclass
class NativeRead:
    seen: FramePass
    tracks: bytes  # tracks.bin
    tracks3d: bytes  # tracks3d.bin


def status() -> str:
    """Which reader is in use, for the start-up line in the log."""
    if _module is None:
        return "Python (the compiled reader is not built)"
    if (_module.STATS_VERSION, _module.PARSER_VERSION) != (STATS_VERSION, PARSER_VERSION):
        return "Python (the compiled reader was built for other rules)"
    if os.environ.get("ECHOVR_NATIVE_READER", "1").strip() == "0":
        return "Python (ECHOVR_NATIVE_READER=0)"
    return "compiled"


def available() -> bool:
    return status() == "compiled"


def heat_cells(x, z, lengths, cell_m: float, max_step_m: float, geometry: tuple, rules: int):
    """heatmaps._rasterise_arrays' counts per cell (numpy int64), about five times faster than numpy. None = do it there."""
    if getattr(_module, "HEAT_RULES", None) != rules or os.environ.get("ECHOVR_NATIVE_READER", "1").strip() == "0":
        return None
    return np.frombuffer(_module.heat_cells(x.astype("<f8").tobytes(), z.astype("<f8").tobytes(), lengths.astype("<i8").tobytes(),
                                            cell_m, max_step_m, geometry[:4], geometry[4], geometry[5:9], geometry[9:11], geometry[11:]), dtype="<i8")


def _rules(parsed: ParsedReplay) -> dict:
    name = map_name(parsed.meta.map_code)
    bounds = BOUNDS.get(name)
    return {
        "started_at": (parsed.meta.started_at - EPOCH) // MICROSECOND,
        "max_bytes": parsed.max_bytes,
        "bounds": tuple(bounds) if bounds else None,
        "load_in": LOAD_IN_SPOTS.get(name),
        "spawns": list(SPAWN_CIRCLES.get(name) or ()),
        "zone": CAPTURE_ZONES.get(name),
        "hex_codes": HEX_CODES,
        "max_frame_gap_s": MAX_FRAME_GAP_S,
        "point_live_s": POINT_LIVE_S,
        "point_round_won": POINT_ROUND_WON,
        "capture_rounds_to_win": CAPTURE_ROUNDS_TO_WIN,
        "final_checkpoint": FINAL_CHECKPOINT,
        "on_payload_radius_m": ON_PAYLOAD_RADIUS_M,
        "ping_placeholder": player.PING_PLACEHOLDER,
        "ping_cap": player.PING_CAP,
        "near_distance_sq": player.NEAR_DISTANCE_SQ,
        "lone_wolf_distance_sq": player.LONE_WOLF_DISTANCE_SQ,
        "stopped_speed": player.STOPPED_SPEED,
        "top_speed_window_s": player.TOP_SPEED_WINDOW_S,
        "top_speed_legs": player.TOP_SPEED_LEGS,
        "top_speed_mismatch": player.TOP_SPEED_MISMATCH,
        "top_speed_mismatch_m": player.TOP_SPEED_MISMATCH_M,
        "top_speed_max_gap_s": player.TOP_SPEED_MAX_GAP_S,
        "top_speed_impossible": player.TOP_SPEED_IMPOSSIBLE,
        "launch_step_s": player.LAUNCH_STEP_S,
        "launch_from": player.LAUNCH_FROM,
        "launch_gain": player.LAUNCH_GAIN,
        "launch_near_m": player.LAUNCH_NEAR_M,
        "launch_partner_speed": player.LAUNCH_PARTNER_SPEED,
        "launch_spent": player.LAUNCH_SPENT,
        "frozen_s": player.FROZEN_S,
        "tracks_hz": tracks.HZ,
        "tracks3d_hz": tracks3d.HZ,
        "hand_step_m": tracks3d.HAND_STEP_M,
    }


def _run(parsed: ParsedReplay, stats: bool) -> dict | None:
    if parsed.repair or not available():
        return None
    try:
        out, why = _module.run(str(parsed.path), _rules(parsed), stats)
    except Exception as e:  # noqa: BLE001 - never a reason to fail a replay: the Python reader takes over
        out, why = None, f"{type(e).__name__}: {e}"
    if out is None:
        log.debug("%s is read by the Python reader: %s", parsed.path, why)
    return out


def read_tracks3d(parsed: ParsedReplay) -> bytes | None:
    """Only tracks3d.bin. None: for the Python reader."""
    out = _run(parsed, stats=False)
    return _tracks3d(out["tracks3d"]) if out else None


def read(parsed: ParsedReplay) -> NativeRead | None:
    """The whole pass over the replay. None: for the Python reader."""
    out = _run(parsed, stats=True)
    if out is None:
        return None
    return NativeRead(_seen(parsed, out), _tracks(out["tracks"]), _tracks3d(out["tracks3d"]))


def _tracks(t: tuple) -> bytes:
    samples, (weapons, tacmods, ordnances), players, series, body = t
    series = {k: v for k, v in series.items() if any(x is not None for x in v)}
    return tracks.pack(samples, weapons, tacmods, ordnances, players, series, body)


def _tracks3d(t: tuple) -> bytes:
    samples, players, payload, body = t
    return tracks3d.pack(samples, players, [None if p is None else [round(v, 1) for v in p] for p in payload], body)


def _event_data(kind: str, data: tuple | list | None) -> dict | None:
    if data is None:
        return None
    if kind == "death_est":
        return {"x": round(data[0], 2), "z": round(data[1], 2)}
    if kind == "loadout_change":
        return dict(zip(("weapon", "tacmod", "ordnance"), data))
    if kind == "round_won":
        return dict(zip(TEAMS, data))
    return {"checkpoint": data[0], "time_left_s": data[1]}  # payload_checkpoint


def _seen(parsed: ParsedReplay, out: dict) -> FramePass:
    index, micros, rounds, points, payload, game_timer = out["last"]
    at = None if payload is None else PayloadState((0.0, 0.0, 0.0), payload[0], payload[1], 0.0, 0, 0)
    seen = FramePass(
        last=Frame(index, EPOCH + micros * MICROSECOND, [], [], rounds[0], rounds[1], False, points[0], points[1], at, game_timer),
        count=out["count"],
        events=[EventRecord(frame, round(t_s, 3), kind, user_id, team, _event_data(kind, data))
                for frame, t_s, kind, user_id, team, data in out["events"]],
        contested_s=out["contested_s"],
        capture_s=dict(zip(TEAMS, out["capture_s"])),
        has_payload=out["has_payload"],
        capture_end=out["capture_end"],
        payload_end=out["payload_end"],
        end_s=out["end_s"],
        kills=[(frame, round(t_s, 3), *rest) for frame, t_s, *rest in out["kills"]],
        has_kills=out["has_kills"],
    )
    if out["live"] is not None:
        seen.live_frame, seen.live_s = out["live"]
    seen.payload.attacker_presence = Counter(dict(out["attacker_presence"]))
    for p in out["players"]:
        user_id = p["user_id"]
        acc = seen.players[user_id] = player.PlayerAccumulator(user_id, None, parsed.meta.started_at, seen.events)
        for name in SAME:
            setattr(acc, name, p[name])
        acc.last_seen = EPOCH + p["last_seen"] * MICROSECOND
        acc.team_frames = Counter(dict(p["team_frames"]))
        acc.loadouts = Counter({tuple(loadout): n for loadout, n in p["loadouts"]})
        acc.latest = SimpleNamespace(name=p["name"], slot=p["slot"], number=p["number"], level=p["level"])
        seen.point_s[user_id], seen.point_contested_s[user_id] = p["point_s"], p["point_contested_s"]
        for team, push, block in zip(TEAMS, p["near_while_attackers"], p["near_while_defenders"]):
            seen.payload.near_while_attackers[user_id, team] = push
            seen.payload.near_while_defenders[user_id, team] = block
    return seen
