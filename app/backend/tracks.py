"""Per-replay position tracks (D11, D18): `data/processed/<replay_id>/tracks.bin`.

Sampled at 2 Hz. Per player: x, z (int16 decimetres), weapon, tacmod and ordnance index (uint8, 255 = none)
and team (uint8: 0 absent, 1 blue, 2 orange) per sample (version 2; version 1 had no tacmod / ordnance), and since
version 3 (2026-11-10) a flags byte: bit 0 = upside down (the body's up points down, the test of the "Inverted"
statistic), for the all-time upside-down heat. Plus objective series (capture points or payload
distance) for the timeline. ~30 KB per match after zlib; rebuildable from the replay.

File = zlib( uint32 header length | header JSON | player arrays, in header order ); arrays little-endian.
"""

import json
import math
import os
import struct
import threading
import zlib
from array import array
from collections import OrderedDict
from collections.abc import Iterable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .stats.maps import is_load_in

FORMAT_VERSION = 3
UPSIDE_DOWN = 1  # flags bit
HZ = 2
ABSENT, BLUE, ORANGE = 0, 1, 2
TEAM_CODES = {"blue": BLUE, "orange": ORANGE}
NO_WEAPON = 255


@dataclass
class PlayerTrack:
    user_id: str
    x: list[float | None]  # metres, None when absent
    z: list[float | None]
    team: list[str | None]
    weapon: list[str]  # "" when unknown / absent
    tacmod: list[str]
    ordnance: list[str]
    flags: list[int] | None = None  # per sample (UPSIDE_DOWN ...); None = not recorded


@dataclass
class Tracks:
    hz: int
    samples: int
    players: list[PlayerTrack]
    series: dict[str, list[float | None]]  # e.g. blue_points, orange_points, payload_distance


class TrackRecorder:
    """Fed every frame by stats.compute(); keeps the first frame of each 0.5 s slot."""

    def __init__(self, started_at: datetime, load_in=None):
        self.started_at = started_at
        self.load_in = load_in  # the map's load-in spot (stats.maps.load_in_spot): those samples stay absent
        self.samples = 0
        self.players: dict[str, dict[str, list]] = {}
        self.series: dict[str, list] = {"blue_points": [], "orange_points": [], "payload_distance": []}

    def add(self, frame) -> None:
        slot = int((frame.timestamp - self.started_at).total_seconds() * HZ)
        if slot < self.samples:
            return
        while self.samples <= slot:  # gaps: pad as absent / None
            self.samples += 1
            for track in self.players.values():
                for key in ("x", "z", "team"):
                    track[key].append(None)
                for key in ("weapon", "tacmod", "ordnance"):
                    track[key].append("")
                track["flags"].append(0)
            for values in self.series.values():
                values.append(None)
        index = self.samples - 1
        self.series["blue_points"][index] = frame.blue_points
        self.series["orange_points"][index] = frame.orange_points
        self.series["payload_distance"][index] = frame.payload.distance if frame.payload else None
        for team, players in (("blue", frame.blue), ("orange", frame.orange)):
            for p in players:
                if is_load_in(p.head_position, self.load_in):
                    continue  # parked at the load-in spot: absent (stats/maps.py), not a hot spot at the map centre
                track = self.players.get(p.user_id)
                if track is None:
                    track = self.players[p.user_id] = {
                        "x": [None] * self.samples, "z": [None] * self.samples, "team": [None] * self.samples,
                        "weapon": [""] * self.samples, "tacmod": [""] * self.samples, "ordnance": [""] * self.samples,
                        "flags": [0] * self.samples,
                    }
                x, _, z = p.head_position
                track["x"][index], track["z"][index] = x, z
                track["team"][index], track["weapon"][index] = team, p.weapon
                track["tacmod"][index], track["ordnance"][index] = p.tacmod, p.ordnance
                track["flags"][index] = UPSIDE_DOWN if p.body_up[1] < 0 else 0  # as stats.player counts it

    def result(self) -> Tracks:
        series = {k: v for k, v in self.series.items() if any(x is not None for x in v)}
        players = [PlayerTrack(uid, t["x"], t["z"], t["team"], t["weapon"], t["tacmod"], t["ordnance"], t["flags"])
                   for uid, t in self.players.items()]
        return Tracks(HZ, self.samples, players, series)


def _dm(value: float | None) -> int:
    if value is None:
        return 0
    return max(-32767, min(32767, round(value * 10)))


def _codes(tracks: Tracks, attr: str) -> list[str]:
    return sorted({c for p in tracks.players for c in getattr(p, attr) if c})


def _indexes(values: list[str], codes: list[str]) -> bytes:
    index = {c: i for i, c in enumerate(codes)}
    return bytes(index.get(v, NO_WEAPON) if v else NO_WEAPON for v in values)


def encode(tracks: Tracks) -> bytes:
    weapons, tacmods, ordnances = _codes(tracks, "weapon"), _codes(tracks, "tacmod"), _codes(tracks, "ordnance")
    body = bytearray()
    for p in tracks.players:
        body += array("h", (_dm(v) for v in p.x)).tobytes()
        body += array("h", (_dm(v) for v in p.z)).tobytes()
        body += _indexes(p.weapon, weapons)
        body += bytes(TEAM_CODES.get(t, ABSENT) if t else ABSENT for t in p.team)
        body += _indexes(p.tacmod, tacmods)
        body += _indexes(p.ordnance, ordnances)
        body += bytes(p.flags) if p.flags is not None else bytes(len(p.x))
    return pack(tracks.samples, weapons, tacmods, ordnances, [p.user_id for p in tracks.players], tracks.series, body, tracks.hz)


def pack(samples: int, weapons: list[str], tacmods: list[str], ordnances: list[str], players: list[str], series: dict,
         body: bytes | bytearray, hz: int = HZ) -> bytes:
    """The file's bytes: the header and the players' arrays, compressed (backend/native.py has the arrays ready-made)."""
    header = {
        "version": FORMAT_VERSION, "hz": hz, "samples": samples,
        "weapons": weapons, "tacmods": tacmods, "ordnances": ordnances,
        "players": players,
        "series": {k: [None if v is None else round(v, 2) for v in vals] for k, vals in series.items()},
    }
    head = json.dumps(header, separators=(",", ":")).encode()
    return zlib.compress(struct.pack("<I", len(head)) + head + bytes(body), 6)


class Players(Mapping):
    """user_id -> {"x", "z": array('h'), "weapon", "team", "tacmod", "ordnance", "flags": bytes} of one match, kept as the
    one block of bytes it is in the file. A player is cut out of it when asked for (a few microseconds): every player of
    every match as objects of their own only costs memory."""

    __slots__ = ("ids", "samples", "version", "block")

    def __init__(self, ids: list[str], samples: int, version: int, block: bytes):
        self.ids, self.samples, self.version, self.block = ids, samples, version, block

    def __len__(self) -> int:
        return len(self.ids)

    def __iter__(self) -> Iterator[str]:
        return iter(self.ids)

    def __contains__(self, user_id) -> bool:
        return user_id in self.ids

    def __getitem__(self, user_id: str) -> dict[str, array | bytes]:
        try:
            place = self.ids.index(user_id)
        except ValueError:
            raise KeyError(user_id) from None
        n, block = self.samples, self.block
        columns = 2 if self.version < 2 else 4 if self.version < 3 else 5  # one byte a sample each, after x and z
        at = place * n * (4 + columns)
        x, z = array("h"), array("h")
        x.frombytes(block[at : at + 2 * n])
        z.frombytes(block[at + 2 * n : at + 4 * n])
        at += 4 * n
        weapon, team, *rest = (block[at + i * n : at + (i + 1) * n] for i in range(columns))
        tacmod, ordnance = rest[:2] or [bytes([NO_WEAPON]) * n] * 2
        return {"x": x, "z": z, "weapon": weapon, "team": team, "tacmod": tacmod, "ordnance": ordnance,
                "flags": rest[2] if len(rest) > 2 else b""}


class Series(Mapping):
    """name -> the numbers (None: not known at that moment), as the header has them. Kept packed, 8 bytes a number: a list
    of Python numbers takes 40, and these lists were more than half of the memory for position data (2026-12-20)."""

    __slots__ = ("packed",)

    def __init__(self, series: dict[str, list]):
        # whole numbers stay a list: packed, 12 would come back as 12.0
        self.packed = {name: array("d", [math.nan if v is None else v for v in values])
                       if all(v is None or type(v) is float for v in values) else values for name, values in series.items()}

    def __len__(self) -> int:
        return len(self.packed)

    def __iter__(self) -> Iterator[str]:
        return iter(self.packed)

    def __getitem__(self, name: str) -> list[float | None]:
        return [None if v != v else v for v in self.packed[name]]  # only "not a number" differs from itself


def _open(data: bytes) -> tuple[dict, Players]:
    """decode() in the compact form that is kept in RAM: the players and the series are made when asked for."""
    raw = zlib.decompress(data)
    (length,) = struct.unpack_from("<I", raw)
    header = json.loads(raw[4 : 4 + length])
    header.setdefault("tacmods", [])
    header.setdefault("ordnances", [])
    if "series" in header:
        header["series"] = Series(header["series"])
    return header, Players(header["players"], header["samples"], header.get("version", 1), raw[4 + length :])


def decode(data: bytes) -> tuple[dict, dict[str, dict[str, array | bytes]]]:
    """Returns (header, {user_id: {"x", "z": array('h'), "weapon", "team", "tacmod", "ordnance", "flags": bytes}}).
    Version-1 files have no tacmod / ordnance: those come back as 'none' (255). Files before version 3 have no
    flags: b"" (not known, which is not the same as none set)."""
    header, players = _open(data)
    if "series" in header:
        header["series"] = dict(header["series"])
    return header, dict(players)


def tracks_path(processed_dir: Path, replay_id: int) -> Path:
    return processed_dir / str(replay_id) / "tracks.bin"


def write(path: Path, tracks: Tracks | bytes) -> None:
    """`tracks`: what the recorder collected, or the file's bytes when they are there already (backend/native.py)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(tracks if isinstance(tracks, bytes) else encode(tracks))
    os.replace(tmp, path)


GEAR_COLUMNS = (("weapons", 0), ("tacmods", 2), ("ordnances", 3))  # header list, byte column after x and z; in loadout order


def fill_gear(path: Path, spans: Iterable[tuple[str, float, float, tuple[str, str, str]]]) -> int:
    """Names gear the recording left empty, in a file already written (backend/gear_fill.py: the replay viewer's player
    list and the heatmaps by gear read these files, not the database). `spans`: (user id, from, to in seconds since
    the match started, (weapon, tacmod, ordnance) held). A sample takes the names it has none for, when the player is
    there and what it does name is the same as in the span: so a span that is a little early or late, or one meant for
    another loadout, changes nothing. Returns how many names were put in; 0 also when there is no such file or it is of
    version 1 (no tac mod, no ordnance)."""
    try:
        raw = zlib.decompress(path.read_bytes())
        (length,) = struct.unpack_from("<I", raw)
        header = json.loads(raw[4 : 4 + length])
    except (OSError, zlib.error, struct.error, ValueError):
        return 0
    version, n, ids = header.get("version", 1), header["samples"], header["players"]
    if version < 2:
        return 0
    hz = header.get("hz", HZ)
    width = n * (4 + (4 if version < 3 else 5))  # bytes of one player
    block = bytearray(raw[4 + length :])
    codes = [header.setdefault(key, []) for key, _ in GEAR_COLUMNS]
    changed = 0
    for user_id, start_s, end_s, held in spans:
        if user_id not in ids:
            continue
        base = ids.index(user_id) * width + 4 * n
        columns = [base + column * n for _, column in GEAR_COLUMNS]
        first = max(0, math.ceil(start_s * hz))
        last = n if end_s == math.inf else min(n, math.ceil(end_s * hz))
        for i in range(first, last):
            if block[base + n + i] == ABSENT:
                continue
            now = [block[at + i] for at in columns]
            if any(index != NO_WEAPON and (index >= len(codes[k]) or codes[k][index] != held[k]) for k, index in enumerate(now)):
                continue
            for k, index in enumerate(now):
                if index == NO_WEAPON and held[k]:
                    if held[k] not in codes[k]:
                        if len(codes[k]) >= NO_WEAPON:
                            continue
                        codes[k].append(held[k])
                    block[columns[k] + i] = codes[k].index(held[k])
                    changed += 1
    if changed:
        head = json.dumps(header, separators=(",", ":")).encode()
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp.write_bytes(zlib.compress(struct.pack("<I", len(head)) + head + bytes(block), 6))
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
    return changed


# Decoded tracks kept in RAM (D49): player heatmaps read up to 5000 files per request. Least recently used first
# out once over the limit; keyed on the file's mtime + size, so a reprocessed replay is read again. Callers never
# change what read() returns, so one decoded copy is shared.
_cache: OrderedDict = OrderedDict()  # path -> (mtime_ns, size, cost, decoded)
_cache_lock = threading.Lock()
_cache_limit = 0
_cache_used = 0


def set_cache_limit(mb: int) -> None:
    """0 = no cache (the default, and the tests)."""
    global _cache_limit, _cache_used
    with _cache_lock:
        _cache_limit = max(0, mb) * 1024 * 1024
        _cache.clear()
        _cache_used = 0


def _cost(header: dict, players: Players) -> int:
    """Bytes in RAM: the positions, the objective series and about 4 KB for the rest. Measured on 4,000 matches: see
    Changelog 2026.12.20.3 (until then it left the series out: twice the limit was really used)."""
    series = header["series"].packed.values() if "series" in header else ()
    return 4096 + len(players.block) + sum(8 * len(s) if isinstance(s, array) else 40 * len(s) for s in series)


def read(path: Path) -> tuple[dict, Mapping] | None:
    global _cache_used
    if not _cache_limit:
        try:
            return _open(path.read_bytes())
        except FileNotFoundError:
            return None
    key = str(path)
    try:
        st = path.stat()
    except FileNotFoundError:
        with _cache_lock:
            if (gone := _cache.pop(key, None)) is not None:
                _cache_used -= gone[2]
        return None
    with _cache_lock:
        hit = _cache.get(key)
        if hit and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
            _cache.move_to_end(key)
            return hit[3]
    try:
        decoded = _open(path.read_bytes())
    except FileNotFoundError:
        return None
    cost = _cost(*decoded)
    with _cache_lock:
        if (old := _cache.pop(key, None)) is not None:
            _cache_used -= old[2]
        if cost <= _cache_limit:
            _cache[key] = (st.st_mtime_ns, st.st_size, cost, decoded)
            _cache_used += cost
            while _cache_used > _cache_limit:
                _cache_used -= _cache.popitem(last=False)[1][2]
    return decoded

# Reading many files (a player heatmap over thousands of matches): disk reads and zlib release the GIL, so a few
# threads overlap them (the cold all-matches heatmap was ~13 s of one-at-a-time reads).
READ_THREADS = 8
READ_AHEAD = 64  # files decoded ahead of the consumer at most: memory stays bounded
_readers = ThreadPoolExecutor(max_workers=READ_THREADS, thread_name_prefix="tracks-read")


def read_many(paths: Iterable[Path]) -> Iterator[tuple[dict, Mapping]]:
    """read() for each path, in order, a few files at a time in parallel; missing / unreadable files are skipped."""
    pending = []
    for path in paths:
        pending.append(_readers.submit(read, path))
        if len(pending) >= READ_AHEAD:
            if (data := pending.pop(0).result()) is not None:
                yield data
    for future in pending:
        if (data := future.result()) is not None:
            yield data
