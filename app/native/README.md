# The compiled replay reader

The per-frame part of reading a replay, in Rust: unzip, JSON, `stats.read_frames` and both track recorders, in one pass. 4-5
times faster than the same code in Python; most of what is left is unzipping. Also the counting of 2D heatmaps (`heat.rs`, 5
times faster than numpy). Decision D70 in `docs/Decisions.MD`.

- **Optional.** `backend/native.py` uses the module when it is there and made for today's rules. Otherwise, and for any file
  that is not perfectly ordinary (an unreadable or odd line, a damaged zip, a clock that jumped, repair mode), the Python
  reader reads the replay. The results are the same, to the last digit. The start-up line in the log says which is in use.
- **Built by** `run.bat` (when Rust is on the PC, https://rustup.rs) and by the `Dockerfile`. By hand:
  `cargo build --release`, then copy `echostats_native.dll` to `.venv\Lib\site-packages\echostats_native.pyd`
  (Linux: `libechostats_native.so` to `site-packages/echostats_native.abi3.so`).
- **Switch it off:** `ECHOVR_NATIVE_READER=0`.

## Changing a rule

| What changes | What to do |
|---|---|
| A number (a speed, a distance, a map's bounds, a spawn point) | Only Python: `native.py` hands every number over |
| How a rule works (`stats/player.py`, `stats/__init__.py` `read_frames`, `stats/payload.py` `add`, `tracks.py` / `tracks3d.py` `add`, `parser/frames.py`) | Python first, with the new `STATS_VERSION` / `PARSER_VERSION`. The module stands aside from then on, by itself. Then the same change in `src/`, and the new number in `lib.rs` |
| How a heatmap path becomes cells (`heatmaps.py` `_densify`, `cells_of`) | Python first, with the next `HEAT_RULES`; then `src/heat.rs` and the number in `lib.rs` |
| What happens after the last frame (`stats.finish`) | Only Python: both readers use it |

`tests/backend/test_native.py` compares the two on made-up matches, odd files and the sample replays, and fails while the
version numbers differ.

## Files

- `src/lib.rs`: opening the file, the loop over the frames, the match-wide counts, handing the result to Python
- `src/frames.rs`: one line -> a frame, strict
- `src/player.rs`: `PlayerAccumulator`
- `src/tracks.rs`: the samples of `tracks.bin` and `tracks3d.bin`
- `src/heat.rs`: points -> heatmap cells
- `src/pymath.rs`: `math.hypot`, `math.dist` and `round` exactly as Python works them out
