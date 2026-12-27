import io
import json
import zipfile
import zlib
from datetime import timedelta

import pytest
import replay_factory as rf
from app_helpers import act, add, app_client, make_settings, replay_by_path

from backend import admin_actions as actions

from parser import CorruptReplay, IncompleteReplay, open_replay


def big_zip(frames=400, extra_png=False):
    return rf.zipped(rf.lines(frames), extra_png=extra_png)


def snapshot(root):
    return sorted((str(p.relative_to(root)), p.stat().st_size, p.stat().st_mtime) for p in root.rglob("*"))


def test_truncated_zip_is_salvaged(tmp_path):
    content = big_zip()
    path = tmp_path / "r.echoreplay"
    path.write_bytes(content[: len(content) * 2 // 3])  # cut off: no central directory, partial data
    with pytest.raises(CorruptReplay):
        open_replay(path)
    replay = open_replay(path, repair=True)
    frames = list(replay.frames())
    assert 2 <= len(frames) < 400
    assert replay.warnings[0].startswith("Repaired:") and "later frames lost" in replay.warnings[0]


def test_damaged_central_directory_recovers_everything(tmp_path):
    content = bytearray(big_zip())
    cd = content.rfind(b"PK\x01\x02")
    content[cd : cd + 4] = b"XXXX"  # break the zip index only
    path = tmp_path / "r.echoreplay"
    path.write_bytes(bytes(content))
    with pytest.raises(CorruptReplay):
        open_replay(path)
    replay = open_replay(path, repair=True)
    assert len(list(replay.frames())) == 400


def test_many_bad_lines_and_bad_first_line(tmp_path):
    lines = ["garbage"] * 30 + rf.lines(10) + ["garbage"] * 30 + rf.lines(10)
    path = tmp_path / "r.echoreplay"
    path.write_bytes(rf.plain(lines))
    with pytest.raises(CorruptReplay):
        open_replay(path)
    replay = open_replay(path, repair=True)
    assert len(list(replay.frames())) == 20
    assert any("unreadable line" in w for w in replay.warnings)


def test_nothing_readable_stays_failed(tmp_path):
    path = tmp_path / "r.echoreplay"
    path.write_bytes(b"\n".join([b"garbage"] * 10))
    with pytest.raises(IncompleteReplay):
        open_replay(path, repair=True)


def test_repair_from_admin_console(tmp_path):
    settings = make_settings(tmp_path)
    content = big_zip()
    with app_client(settings) as client:
        add(client, {"dyson/broken.echoreplay": content[: len(content) * 2 // 3],
                     "dyson/arena.echoreplay": rf.plain(rf.lines(5, match_type="Echo_Arena")),
                     "dyson/ok.echoreplay": rf.plain(rf.lines(5))})
        before = snapshot(settings.source_dir)
        broken = replay_by_path(client, "dyson/broken.echoreplay")
        assert broken["status"] == "failed" and broken["error_code"] == "corrupt"

        act(client, actions.repair, broken["id"])
        assert replay_by_path(client, "dyson/broken.echoreplay")["repair_requested"]
        client.app.state.worker.wait_idle()
        repaired = replay_by_path(client, "dyson/broken.echoreplay")
        assert repaired["status"] == "done" and repaired["match_id"]
        assert repaired["warnings"][0].startswith("Repaired:")

        arena = replay_by_path(client, "dyson/arena.echoreplay")
        with pytest.raises(actions.AdminError, match="Only damaged"):
            act(client, actions.repair, arena["id"])
        ok = replay_by_path(client, "dyson/ok.echoreplay")
        with pytest.raises(actions.AdminError, match="processed successfully"):
            act(client, actions.repair, ok["id"])

        # repair stays in effect on later reprocessing
        act(client, actions.reprocess, repaired["id"])
        client.app.state.worker.wait_idle()
        assert replay_by_path(client, "dyson/broken.echoreplay")["status"] == "done"
        assert snapshot(settings.source_dir) == before  # share never modified


def test_repair_all_failed(tmp_path):
    content = big_zip()
    with app_client(make_settings(tmp_path)) as client:
        add(client, {f"dyson/b{i}.echoreplay": content[: len(content) // 2] for i in range(2)})
        assert len(act(client, actions.repair_all_failed)) == 2
        client.app.state.worker.wait_idle()
        assert client.get("/api/import").json()["counts"]["failed"] == 0


# --- aggressive repair (D36b) ---------------------------------------------------------------------

def noisy_lines(count=600, seed=1, **kw):
    """Frames whose positions change every frame: compresses like a real replay (one 4 KB block = many frames). The
    session id comes from the seed, not from replay_factory's counter: where the damage of a test lands in the zip, and
    what its junk bytes decode into, must not depend on which tests ran before."""
    import random
    rnd = random.Random(seed)
    kw.setdefault("sessionid", f"00000000-0000-4000-8000-9{seed:011d}")
    frames = []
    for _ in range(count):
        blue, orange = rf.player(), rf.player(42, "Other", 1)
        for p in (blue, orange):
            p["head"] = dict(p["head"], position=[round(rnd.uniform(-50, 50), 3) for _ in range(3)])
            p["velocity"] = [round(rnd.uniform(-5, 5), 3) for _ in range(3)]
        frames.append(rf.frame(teams=[{"players": [blue]}, {"players": [orange]}, {}], **kw))
    return [f"{(rf.START + timedelta(seconds=i / 20)).strftime('%Y-%m-%d %H:%M:%S.%f')}\t{json.dumps(f)}" for i, f in enumerate(frames)]


def entries(content):
    """(local header offset, data start, compressed size) of each zip entry."""
    with zipfile.ZipFile(io.BytesIO(content)) as z:
        return [(i.header_offset, i.header_offset + 30 + len(i.filename.encode()) + len(i.extra), i.compress_size)
                for i in z.infolist()]


def damage(content, start, size, junk=False):
    import random
    data = bytearray(content)
    data[start : start + size] = bytes(random.Random(start).randrange(256) for _ in range(size)) if junk else bytes(size)
    return bytes(data)


def frame_lines(replay):
    return [f.timestamp for f in replay.frames()]


def test_aggressive_takes_wiped_parts_from_the_second_copy(tmp_path):
    lines = noisy_lines()
    content = rf.zipped(lines)
    (h1, d1, size), (_, d2, _) = entries(content)
    content = damage(content, 0, d1 + size // 3)  # local header and the first third of copy 1 wiped
    content = damage(content, d2 + size * 2 // 3, 2048, junk=True)  # copy 2 damaged elsewhere (foreign data)
    path = tmp_path / "r.echoreplay"
    path.write_bytes(content)
    with pytest.raises((CorruptReplay, IncompleteReplay)):
        list(open_replay(path, repair=True).frames())
    replay = open_replay(path, repair="aggressive")
    assert len(frame_lines(replay)) == len(lines)  # every frame back
    assert replay.warnings[0].startswith("Repaired (aggressive): 600 readable frames")
    assert "second copy" in replay.warnings[0]


def test_aggressive_never_guesses_past_damage_in_both_copies(tmp_path):
    lines = noisy_lines()
    content = rf.zipped(lines)
    (_, d1, size), (_, d2, _) = entries(content)
    for start in (d1, d2):  # the same part of the frames lost in both copies
        content = damage(content, start + size // 2, 4096, junk=start == d2)
    path = tmp_path / "r.echoreplay"
    path.write_bytes(content)
    replay = open_replay(path, repair="aggressive")
    got = [f for f in replay.frames()]
    assert 2 <= len(got) < len(lines)
    original = [f for f in open_replay(_write(tmp_path / "ok.echoreplay", rf.zipped(lines))).frames()]
    assert got == original[: len(got)]  # exactly the frames before the damage, nothing invented
    assert "frames after the damage lost" in replay.warnings[0]


def _write(path, content):
    path.write_bytes(content)
    return path


def junk_without_a_line_end():
    """(lines, zip, junk) where the junk, put in the middle of the frames, is decoded by zlib without an error into
    text with no line end, and so is everything after it up to the stream's end: a line end is stored as a copy of
    the one before, so once one is lost none comes back. About one block of random bytes in nine does this here; which
    one depends on the zlib build, so it is looked for."""
    import random
    for seed in range(300):
        lines = noisy_lines(seed=seed)
        content = rf.zipped(lines)
        _, d1, size = entries(content)[0]
        junk = bytes(random.Random(seed).randrange(256) for _ in range(4096))
        inflater = zlib.decompressobj(-15)
        inflater.decompress(content[d1 : d1 + size // 2])
        try:
            text = inflater.decompress(junk + content[d1 + size // 2 + 4096 : d1 + size])
        except zlib.error:
            continue
        if inflater.eof and b"\n" not in text and len(text) > 100_000:
            return lines, content, junk
    raise AssertionError("no such junk in 300 tries")


def test_aggressive_is_not_fooled_by_junk_that_decodes_without_a_line_end(tmp_path):
    lines, content, junk = junk_without_a_line_end()
    (_, d1, size), (_, d2, _) = entries(content)
    original = [f for f in open_replay(_write(tmp_path / "ok.echoreplay", content)).frames()]

    def put(data, start):
        return data[:start] + junk + data[start + len(junk) :]

    # the same part lost in both copies (zero bytes in one, the junk in the other): the junk is not "the good copy"
    both = _write(tmp_path / "both.echoreplay", put(damage(content, d1 + size // 2, 4096), d2 + size // 2))
    # one copy only, with the junk in it: zlib reads on to the stream's end and reports nothing
    single = rf.zipped(lines, extra_png=False)
    (_, d, single_size), = entries(single)
    assert single[d : d + single_size] == content[d1 : d1 + size]
    one = _write(tmp_path / "one.echoreplay", put(single, d + size // 2))
    for path in (both, one):
        replay = open_replay(path, repair="aggressive")
        got = [f for f in replay.frames()]
        assert 2 <= len(got) < len(lines)
        assert got == original[: len(got)]  # the frames before the junk, nothing after it
        assert "frames after the damage lost" in replay.warnings[0], replay.warnings
        assert "second copy" not in replay.warnings[0]


def test_aggressive_keeps_only_the_replays_own_session(tmp_path):
    ours, theirs = noisy_lines(200, seed=2), noisy_lines(200, seed=3)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:  # another match's data ended up in the file
        z.writestr("a.echoreplay", rf.plain(theirs))
        z.writestr("b.echoreplay", rf.plain(ours))
    session = ours[0].split('"sessionid": "')[1][:36]
    path = tmp_path / f"[2026-10-28 20-45-44] {session}.echoreplay"
    path.write_bytes(damage(buf.getvalue(), 0, 64))
    replay = open_replay(path, repair="aggressive")
    assert replay.meta.session_id == session
    assert len(frame_lines(replay)) == 200


def test_aggressive_repair_from_admin_console(tmp_path):
    content = rf.zipped(noisy_lines())
    _, d1, size = entries(content)[0]
    broken = damage(content, 0, d1 + size // 2)  # header gone: repair mode finds no .echoreplay entry
    settings = make_settings(tmp_path)
    with app_client(settings) as client:
        add(client, {"dyson/broken.echoreplay": broken, "dyson/ok.echoreplay": rf.plain(rf.lines(5))})
        before = snapshot(settings.source_dir)
        replay = replay_by_path(client, "dyson/broken.echoreplay")
        assert replay["status"] == "failed"
        ok = replay_by_path(client, "dyson/ok.echoreplay")
        with pytest.raises(actions.AdminError, match="processed successfully"):
            act(client, actions.repair_aggressive, ok["id"])

        assert act(client, actions.aggressive_failures) == []  # repair mode first
        act(client, actions.repair_all_failed)
        client.app.state.worker.wait_idle()
        assert replay_by_path(client, "dyson/broken.echoreplay")["status"] == "failed"
        with client.app.state.sessionmaker() as db:
            from sqlalchemy import func, select
            from backend.models import Replay
            assert db.scalar(select(func.count()).select_from(Replay).where(actions.unrepairable())) == 0

        assert len(act(client, actions.repair_aggressive_all_failed)) == 1
        client.app.state.worker.wait_idle()
        repaired = replay_by_path(client, "dyson/broken.echoreplay")
        assert repaired["status"] == "done" and repaired["match_id"]
        assert repaired["warnings"][0].startswith("Repaired (aggressive): 600 readable frames")
        assert act(client, actions.aggressive_failures) == []
        assert snapshot(settings.source_dir) == before  # share never modified


def test_repaired_match_says_so(tmp_path):
    content = rf.zipped(noisy_lines())
    _, d1, size = entries(content)[0]
    with app_client(make_settings(tmp_path)) as client:
        add(client, {"dyson/broken.echoreplay": damage(content, 0, d1 + size // 2),
                     "dyson/ok.echoreplay": rf.plain(rf.lines(5))})
        assert client.get(f"/api/matches/{replay_by_path(client, 'dyson/ok.echoreplay')['match_id']}").json()["repaired"] is None
        act(client, actions.repair_aggressive, replay_by_path(client, "dyson/broken.echoreplay")["id"])
        client.app.state.worker.wait_idle()
        match = client.get(f"/api/matches/{replay_by_path(client, 'dyson/broken.echoreplay')['match_id']}").json()
        assert match["repaired"] == {"aggressive": True, "frames": 600}


def test_nothing_recoverable_says_why(tmp_path):
    empty, wiped, lost = (tmp_path / n for n in ("empty.echoreplay", "wiped.echoreplay", "lost.echoreplay"))
    empty.write_bytes(b"")
    wiped.write_bytes(bytes(3 * 1024 * 1024))
    lost.write_bytes(b"\x9d" * 5000)
    for path, text in ((empty, "empty (0 bytes)"), (wiped, "3.0 MB of zero bytes"), (lost, "start of the recorded data is gone")):
        for mode in (True, "aggressive"):
            with pytest.raises(IncompleteReplay, match="no readable frames: .*" + text.replace("(", r"\(").replace(")", r"\)")):
                open_replay(path, repair=mode)
