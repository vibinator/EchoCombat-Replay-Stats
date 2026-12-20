"""Heatmap grids in minimap image space (D18). Cells are `cell_m` metres (0.1 m, user 2026-11-01); consecutive
2 Hz samples are joined with a line unless the player jumped (respawn / teleport)."""

import base64
import math
import struct
import zlib
from collections import Counter
from collections.abc import Callable, Iterable
from functools import lru_cache

import numpy as np

from .stats.maps import HEATMAP_LAYOUTS, HeatmapLayout, minimap_url

CELL_M = 0.25  # playback position snapping
HEATMAP_CELL_M = 0.1  # heatmaps: super fine only (positions are stored to 0.1 m)
CELL_SIZES = (HEATMAP_CELL_M,)
MAX_STEP_M = 12.0  # > 24 m/s between 0.5 s samples = respawn or teleport: do not draw a line
HEAT_RULES = 1  # another number (here and in app/native/src/lib.rs) when _densify or cells_of works differently: numpy counts until both agree
NO_GEAR = 255  # tracks.NO_WEAPON


def grid_size(layout: HeatmapLayout, cell_m: float = CELL_M) -> tuple[int, int]:
    width_m = (layout.z_max - layout.z_min) if layout.u_axis == "z" else (layout.x_max - layout.x_min)
    height_m = (layout.x_max - layout.x_min) if layout.u_axis == "z" else (layout.z_max - layout.z_min)
    return math.ceil(width_m / cell_m), math.ceil(height_m / cell_m)


@lru_cache(maxsize=64)
def _geometry(layout: HeatmapLayout, cell_m: float) -> tuple:
    """Layout worked out once per (layout, cell size): heatmaps map millions of points."""
    x_min, x_max, z_min, z_max = layout.x_min, layout.x_max, layout.z_min, layout.z_max
    swap = layout.u_axis == "z"
    u_min, u_max, v_min, v_max = (z_min, z_max, x_min, x_max) if swap else (x_min, x_max, z_min, z_max)
    cols, rows = grid_size(layout, cell_m)
    return x_min, x_max, z_min, z_max, swap, u_min, u_max, v_min, v_max, layout.u_flip, layout.v_flip, cols - 1, rows - 1


def cell_mapper(layout: HeatmapLayout, cell_m: float = CELL_M) -> Callable[[float, float], tuple[int, int] | None]:
    """to_cell for one layout and cell size."""
    x_min, x_max, z_min, z_max, swap, u_min, u_max, v_min, v_max, u_flip, v_flip, last_col, last_row =         _geometry(layout, cell_m)

    def cell_of(x: float, z: float) -> tuple[int, int] | None:
        if not (x_min <= x <= x_max and z_min <= z <= z_max):
            return None
        u, v = (z, x) if swap else (x, z)
        col = (u_max - u) if u_flip else (u - u_min)
        row = (v - v_min) if v_flip else (v_max - v)
        return min(int(col / cell_m), last_col), min(int(row / cell_m), last_row)

    return cell_of


def to_cell(layout: HeatmapLayout, x: float, z: float, cell_m: float = CELL_M) -> tuple[int, int] | None:
    return cell_mapper(layout, cell_m)(x, z)


def rasterise(layout: HeatmapLayout, path: Iterable[tuple[float, float] | None], into: Counter,
              cell_m: float = CELL_M) -> None:
    """Add one player's path (metres; None = gap) to `into` as cell counts."""
    paths, current = [], []
    for point in path:
        if point is None:
            paths.append(current)
            current = []
        else:
            current.append(point)
    paths.append(current)
    into.update(rasterise_many(layout, paths, cell_m))


def rasterise_many(layout: HeatmapLayout, paths: list[list[tuple[float, float]]], cell_m: float = CELL_M) -> Counter:
    """Cell counts for many paths (lists of (x, z) metres)."""
    lengths = np.fromiter((len(p) for p in paths), dtype=np.int64, count=len(paths))
    total = int(lengths.sum())
    xz = np.fromiter((c for p in paths for point in p for c in point), dtype=np.float64, count=2 * total).reshape(-1, 2)
    return _rasterise_arrays(layout, xz[:, 0], xz[:, 1], lengths, cell_m)


def _densify(x: np.ndarray, z: np.ndarray, lengths: np.ndarray, cell_m: float,
             y: np.ndarray | None = None) -> tuple[np.ndarray, np.ndarray, np.ndarray | None]:
    """Paths (flat arrays cut into `lengths`) with a point every half cell between consecutive samples of a path,
    unless the step is a jump (> MAX_STEP_M). With `y` (3D heatmaps) the step is the distance in space and y is
    carried along; without it the horizontal distance, exactly as the 2D heatmaps have always done."""
    total = len(x)
    first = np.zeros(total, dtype=bool)
    first[np.cumsum(lengths[lengths > 0])[:-1]] = True
    first[0] = True
    # points per sample: the sample itself, plus the in-between points from the previous sample (same path)
    dx, dz = np.zeros(total), np.zeros(total)
    dx[1:], dz[1:] = x[1:] - x[:-1], z[1:] - z[:-1]
    dy = None
    if y is None:
        dist = np.hypot(dx, dz)
        # np.hypot can differ from math.hypot in the last bit: where that could change a step count (positions are
        # whole decimetres, so exact multiples of half a cell are common), use math.hypot as before
        ratio = dist / (cell_m / 2)
        edge = np.flatnonzero((dist > 0) & ((np.abs(ratio - np.rint(ratio)) < 1e-6) | (np.abs(dist - MAX_STEP_M) < 1e-6)))
        for i in edge.tolist():
            dist[i] = math.hypot(dx[i], dz[i])
    else:
        dy = np.zeros(total)
        dy[1:] = y[1:] - y[:-1]
        dist = np.sqrt(dx * dx + dy * dy + dz * dz)
    joined = ~first & (dist <= MAX_STEP_M)
    steps = np.where(joined, np.maximum(1, (dist / (cell_m / 2)).astype(np.int64)), 1)
    owner = np.repeat(np.arange(total), steps)
    j = np.arange(len(owner)) - np.repeat(np.cumsum(steps) - steps, steps) + 1  # 1..steps
    k = steps[owner]
    inner = j < k
    t = j / k

    def along(v: np.ndarray, dv: np.ndarray) -> np.ndarray:
        prev = np.zeros(total)
        prev[1:] = v[:-1]
        return np.where(inner, prev[owner] + dv[owner] * t, v[owner])

    return along(x, dx), along(z, dz), None if y is None else along(y, dy)


def cells_of(layout: HeatmapLayout, xs: np.ndarray, zs: np.ndarray, cell_m: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(col, row, inside): the cell of every point (metres) inside the layout, and which points those are (points
    outside are left out of col / row). to_cell for arrays."""
    x_min, x_max, z_min, z_max, swap, u_min, u_max, v_min, v_max, u_flip, v_flip, last_col, last_row =         _geometry(layout, cell_m)
    keep = (x_min <= xs) & (xs <= x_max) & (z_min <= zs) & (zs <= z_max)
    xs, zs = xs[keep], zs[keep]
    u, v = (zs, xs) if swap else (xs, zs)
    col = np.minimum((((u_max - u) if u_flip else (u - u_min)) / cell_m).astype(np.int64), last_col)
    row = np.minimum((((v - v_min) if v_flip else (v_max - v)) / cell_m).astype(np.int64), last_row)
    return col, row, keep


def _rasterise_arrays(layout: HeatmapLayout, x: np.ndarray, z: np.ndarray, lengths: np.ndarray,
                      cell_m: float = CELL_M) -> Counter:
    """Cell counts for paths given as flat x / z arrays (metres) cut into `lengths` (numpy: the 1000-match player
    heatmap maps ~7 million points). Consecutive points are joined with a point every half cell unless the step is a
    jump (> MAX_STEP_M); same arithmetic as to_cell, so both give the same cells."""
    if len(x) == 0:
        return Counter()
    from . import native  # here: it reads tracks and stats, which this module does not need
    geometry = _geometry(layout, cell_m)
    last_col, last_row = geometry[-2:]
    counts = native.heat_cells(x, z, lengths, cell_m, MAX_STEP_M, geometry, HEAT_RULES)
    if counts is None:
        xs, zs, _ = _densify(x, z, lengths, cell_m)
        col, row, _ = cells_of(layout, xs, zs, cell_m)
        counts = np.bincount(col * (last_row + 1) + row, minlength=(last_col + 1) * (last_row + 1))
    cells = np.flatnonzero(counts)
    cols, rows = np.divmod(cells, last_row + 1)
    return Counter(dict(zip(zip(cols.tolist(), rows.tolist()), counts[cells].tolist())))


SPEED_BANDS = [(1.0, "stopped", "Stopped (< 1 m/s)"), (3.0, "slow", "Slow (1-3 m/s)"),
               (6.0, "medium", "Medium (3-6 m/s)"), (float("inf"), "fast", "Fast (6+ m/s)")]


GEAR_FIELDS = {"weapons": "weapon", "ordnance": "ordnance", "tacmod": "tacmod"}
_SPEED_LIMITS = np.array([limit for limit, _, _ in SPEED_BANDS[:-1]])


def _sample_keys(t: dict, mode: str, hz: int) -> np.ndarray:
    """Layer of every sample as an int (-1 = skip): team code, gear index, weapon << 16 | ordnance << 8 | tacmod,
    speed band index (speed from the movement to the next sample; none after a jump or before an absence), or pose
    (0 upright, 1 upside down, from the flags of a version-3 tracks file; a file without them gives no layer)."""
    team = np.frombuffer(t["team"], dtype=np.uint8)
    if mode == "team":
        keys = team.astype(np.int64)
    elif mode in GEAR_FIELDS:
        value = np.frombuffer(t[GEAR_FIELDS[mode]], dtype=np.uint8).astype(np.int64)
        keys = np.where(value == NO_GEAR, -1, value)
    elif mode == "loadout":
        w, o, tm = (np.frombuffer(t[f], dtype=np.uint8).astype(np.int64) for f in ("weapon", "ordnance", "tacmod"))
        keys = np.where((w == NO_GEAR) | (o == NO_GEAR) | (tm == NO_GEAR), -1, (w << 16) | (o << 8) | tm)
    elif mode == "speed":
        x, z = np.frombuffer(t["x"], dtype=np.int16), np.frombuffer(t["z"], dtype=np.int16)
        keys = np.full(len(team), -1, dtype=np.int64)
        if len(team) > 1:
            metres = np.hypot(np.diff(x.astype(np.float64)), np.diff(z.astype(np.float64))) / 10
            band = np.searchsorted(_SPEED_LIMITS, metres * hz, side="right")
            keys[:-1] = np.where((team[1:] != 0) & (metres <= MAX_STEP_M), band, -1)
    elif mode == "pose":
        flags = t.get("flags", b"")
        if len(flags) == len(team):
            keys = (np.frombuffer(flags, dtype=np.uint8) & 1).astype(np.int64)  # tracks.UPSIDE_DOWN
        else:  # processed before the flags were kept: not known
            keys = np.full(len(team), -1, dtype=np.int64)
    else:
        raise ValueError(mode)
    return np.where(team != 0, keys, -1)


def key_value(mode: str, key: int):
    """The int from _sample_keys as layer_label takes it."""
    if mode == "speed":
        return SPEED_BANDS[key][1]
    if mode == "loadout":
        return key >> 16, (key >> 8) & 255, key & 255
    return key


def layer_paths(players: dict, user_ids: set[str] | None = None, mode: str = "team", hz: int = 2):
    """Yield (user_id, key, x, z, lengths): one player's paths in one layer, flat x / z (metres) cut into lengths.
    A path is a run of samples in the same layer, plus the next sample while the player is still present
    (joins it up to the next layer's path); absent samples end it."""
    for uid, key, idx, lengths in layer_runs(players, user_ids, mode, hz):
        t = players[uid]
        yield uid, key, np.frombuffer(t["x"], dtype=np.int16)[idx] / 10, np.frombuffer(t["z"], dtype=np.int16)[idx] / 10, lengths


def layer_runs(players: dict, user_ids: set[str] | None = None, mode: str = "team", hz: int = 2):
    """Yield (user_id, key, idx, lengths): the paths of layer_paths as sample indexes into the player's track."""
    for uid in players:
        if user_ids is not None and uid not in user_ids:
            continue
        keys = _sample_keys(players[uid], mode, hz)  # only who is asked for is cut out (tracks.Players)
        n = len(keys)
        if n == 0:
            continue
        change = np.flatnonzero(keys[1:] != keys[:-1]) + 1
        starts = np.concatenate(([0], change))
        ends = np.concatenate((change, [n]))
        run_keys = keys[starts]
        keep = run_keys >= 0
        starts, ends, run_keys = starts[keep], ends[keep], run_keys[keep]
        if len(starts) == 0:
            continue
        joins = ends < n
        joins[joins] = keys[ends[joins]] >= 0
        lengths = ends - starts + joins
        for key in np.unique(run_keys).tolist():
            sel = run_keys == key
            run_starts, run_lengths = starts[sel], lengths[sel]
            idx = np.repeat(run_starts, run_lengths) + (
                np.arange(int(run_lengths.sum())) - np.repeat(np.cumsum(run_lengths) - run_lengths, run_lengths))
            yield uid, key, idx, run_lengths


def _merge(parts: list) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    return tuple(np.concatenate([p[i] for p in parts]) for i in range(3))


def layer_label(mode: str, header: dict, key) -> tuple[str, str]:
    """(layer key used in the response, display label)."""
    from .gear import ORDNANCES, TACMODS, WEAPONS
    from .gear import lookup as gear_lookup

    if mode == "team":
        return ("blue", "Blue") if key == 1 else ("orange", "Orange")
    if mode == "speed":
        return key, next(label for _, k, label in SPEED_BANDS if k == key)
    if mode == "pose":
        return ("upside", "Upside down") if key == 1 else ("upright", "Upright")
    tables = {"weapons": ("weapons", WEAPONS), "ordnance": ("ordnances", ORDNANCES), "tacmod": ("tacmods", TACMODS)}
    if mode in tables:
        field, table = tables[mode]
        code = header[field][key]
        return code, gear_lookup(table, code).display_name
    w, o, t = header["weapons"][key[0]], header["ordnances"][key[1]], header["tacmods"][key[2]]
    names = [gear_lookup(table, code).display_name for code, table in ((w, WEAPONS), (o, ORDNANCES), (t, TACMODS))]
    return f"{w}|{o}|{t}", " · ".join(names)


MAX_LOADOUT_LAYERS = 7  # the rest fold into "Other" (categorical palette has 8 slots)


def fold_layers(layers: dict[str, Counter], labels: dict[str, str]) -> tuple[dict[str, Counter], dict[str, str]]:
    """Keep the busiest MAX_LOADOUT_LAYERS loadouts, fold the rest into 'other'."""
    if len(layers) <= MAX_LOADOUT_LAYERS:
        return layers, labels
    ranked = sorted(layers, key=lambda k: -sum(layers[k].values()))
    keep = ranked[:MAX_LOADOUT_LAYERS]
    other = Counter()
    for k in ranked[MAX_LOADOUT_LAYERS:]:
        other.update(layers[k])
    out = {k: layers[k] for k in keep} | {"other": other}
    return out, {k: labels[k] for k in keep} | {"other": "Other loadouts"}


def player_layers(layout: HeatmapLayout, players: dict, user_ids: set[str] | None,
                  cell_m: float) -> dict[str, Counter]:
    """One layer per player (keyed by raw user id), for a single match."""
    parts: dict[str, list] = {}
    for uid, _, x, z, lengths in layer_paths(players, user_ids, "team"):
        parts.setdefault(uid, []).append((x, z, lengths))
    return {uid: _rasterise_arrays(layout, *_merge(p), cell_m) for uid, p in parts.items()}


def pack_cells(counts: Counter, cols: int) -> dict:
    """A layer's cells, compact (0.1 m heatmaps reach ~800k cells: as [col, row, n] JSON that was 2.5 MB gzipped,
    this is a third of it and the browser decodes it far faster). Cells sorted by index = row * cols + col;
    d = base64 little-endian uint32 differences between consecutive indices (the first from 0), n = base64 counts
    as uint16 (w = 2) or uint32 (w = 4) in the same order. Decoded by unpackCells in api.ts."""
    if not counts:
        return {"d": "", "n": "", "w": 2}
    index = np.fromiter((r * cols + c for c, r in counts.keys()), dtype=np.int64, count=len(counts))
    n = np.fromiter(counts.values(), dtype=np.int64, count=len(counts))
    order = np.argsort(index, kind="stable")
    index, n = index[order], n[order]
    width = 2 if n.max() < 65536 else 4
    return {"d": base64.b64encode(np.diff(index, prepend=0).astype("<u4").tobytes()).decode("ascii"),
            "n": base64.b64encode(n.astype("<u2" if width == 2 else "<u4").tobytes()).decode("ascii"), "w": width}


def unpack_cells(packed: dict, cols: int) -> list[tuple[int, int, int]]:
    """[(col, row, n)], the inverse of pack_cells (tests, tools)."""
    index = np.cumsum(np.frombuffer(base64.b64decode(packed["d"]), dtype="<u4").astype(np.int64))
    n = np.frombuffer(base64.b64decode(packed["n"]), dtype="<u2" if packed["w"] == 2 else "<u4")
    return [(int(i % cols), int(i // cols), int(v)) for i, v in zip(index, n)]


def response(map_name: str, layers: dict[str, Counter], labels: dict[str, str] | None = None, matches: int = 0,
             cell_m: float = CELL_M, mode: str = "team", teams: dict[str, str] | None = None) -> dict:
    layout = HEATMAP_LAYOUTS[map_name]
    cols, rows = grid_size(layout, cell_m)
    return {
        "map": map_name,
        "image": minimap_url(map_name),
        "mode": mode,
        "cols": cols,
        "rows": rows,
        "cell_m": cell_m,
        "matches": matches,
        "layers": [
            {"key": key, "label": (labels or {}).get(key, key), "packed": pack_cells(counts, cols),
             "max": max(counts.values(), default=0)}
            | ({"team": teams[key]} if teams and key in teams else {})
            for key, counts in layers.items() if counts
        ],
    }


TRACK_MODES = ("team", "weapons", "ordnance", "tacmod", "loadout", "speed", "pose")


def build_layers(layout: HeatmapLayout, decoded: Iterable[tuple[dict, dict]], user_ids: set[str] | None,
                 mode: str, cell_m: float) -> tuple[dict[str, Counter], dict[str, str]]:
    """Rasterise every (header, players) track file into one Counter per layer."""
    parts: dict[str, list] = {}
    labels: dict[str, str] = {}
    for header, players in decoded:
        for _, key, x, z, lengths in layer_paths(players, user_ids, mode, header.get("hz", 2)):
            layer, label = layer_label(mode, header, key_value(mode, key))
            labels[layer] = label
            parts.setdefault(layer, []).append((x, z, lengths))
    layers = {layer: _rasterise_arrays(layout, *_merge(p), cell_m) for layer, p in parts.items()}
    if mode == "loadout":
        layers, labels = fold_layers(layers, labels)
    if mode == "speed":  # keep the band order
        order = [k for _, k, _ in SPEED_BANDS]
        layers = {k: layers[k] for k in order if k in layers}
    if mode == "pose":
        layers = {k: layers[k] for k in ("upside", "upright") if k in layers}
    return layers, labels


# Match card thumbnails: both teams' heat drawn server-side into one small transparent PNG laid over the minimap
# thumbnail, so a page of cards costs one request instead of one heatmap each. 1 m cells: about one cell per pixel on a
# card (the browser smooths it); ~5 KB each. Colours and alpha curve as HeatCanvas in HeatmapView.tsx.
THUMB_CELL_M = 1.0
TEAM_RGB = {"blue": (0x19, 0xD9, 0xFC), "orange": (0xEA, 0x79, 0x24)}


PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _png(rgba: np.ndarray) -> bytes:
    """Minimal 8-bit RGBA PNG (no filters) from a rows x cols x 4 uint8 array."""
    height, width, _ = rgba.shape
    raw = np.concatenate([np.zeros((height, 1), np.uint8), rgba.reshape(height, width * 4)], axis=1).tobytes()

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)  # 8 bits, RGBA
    return PNG_SIGNATURE + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b"")


def png_indexed(index: np.ndarray, palette: np.ndarray) -> bytes:
    """8-bit palette PNG from a rows x cols uint8 array of palette entries and a (up to 256) x 4 RGBA palette: one
    byte per pixel instead of four, a quarter to a third of the RGBA file for a heat overlay."""
    height, width = index.shape
    raw = np.concatenate([np.zeros((height, 1), np.uint8), index], axis=1).tobytes()

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    palette = np.asarray(palette, dtype=np.uint8)
    header = struct.pack(">IIBBBBB", width, height, 8, 3, 0, 0, 0)  # 8 bits, palette
    return (PNG_SIGNATURE + chunk(b"IHDR", header) + chunk(b"PLTE", palette[:, :3].tobytes())
            + chunk(b"tRNS", palette[:, 3].tobytes()) + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def thumbnail_png(layout: HeatmapLayout, decoded: tuple[dict, dict]) -> bytes | None:
    """Team heat of one match as a PNG covering the whole minimap; None when nobody was on the map."""
    layers, _ = build_layers(layout, [decoded], None, "team", THUMB_CELL_M)
    if not any(layers.values()):
        return None
    cols, rows = grid_size(layout, THUMB_CELL_M)
    out = np.zeros((rows, cols, 4))
    for team in ("blue", "orange"):  # composited "over", blue first, like the full heatmap
        counts = layers.get(team)
        if not counts:
            continue
        cells = np.array(list(counts.keys()))
        n = np.array(list(counts.values()), dtype=np.float64)
        col, row = cells[:, 0], cells[:, 1]
        a = 0.25 + 0.75 * np.log1p(n) / math.log1p(n.max())
        prev = out[row, col, 3]
        alpha = a + prev * (1 - a)
        for ch, value in enumerate(TEAM_RGB[team]):
            out[row, col, ch] = (value * a + out[row, col, ch] * prev * (1 - a)) / alpha
        out[row, col, 3] = alpha
    out[..., 3] *= 255
    return _png(np.clip(np.rint(out), 0, 255).astype(np.uint8))
