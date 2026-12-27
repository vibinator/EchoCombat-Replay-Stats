"""Processes queued replays, newest file first (D25). Parsing + stats run in a process pool;
results are saved by this one thread, because SQLite allows a single writer."""

import json
import logging
import os
import signal
import sys
import threading
import time
import traceback
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, Executor, Future, ProcessPoolExecutor, ThreadPoolExecutor, wait
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path

from sqlalchemy import delete, func, or_, select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from parser import PARSER_VERSION, ReplayError, open_replay

from .cache import bump_generation
from .config import Settings
from .db import commits, utcnow
from .models import AggressiveRepair, Match, PriorityReplay, RepairRequest, Replay
from . import duplicates, heatmaps3d, native, remote, totals, tracks, tracks3d
from .persist import delete_match, save_match
from .stats import STATS_VERSION, compute, finish
from .stats.maps import load_in_spot
from .tracks import TrackRecorder, tracks_path
from .tracks3d import Recorders, Track3DRecorder

log = logging.getLogger(__name__)

LOOP_RETRY_MAX_S = 60  # longest wait between tries after errors in a row in the worker loop
TOTALS_EVERY_S = 60  # while replays keep coming in, the sums of the months they belong to are brought up to date this often
IDLE_LOOK_S = 60  # with nothing to do and nothing committed since, the queue is still looked at this often (a claim the PC never answered)
MAX_CRASHES = 2  # a file in flight during this many pool crashes is marked failed ("crashed")
SIDE_WORKERS = 2  # processes for one-off jobs (3D tracks on first view, a busy player's achievements), apart from the replay pool
# Side pools by name. "ranking": the everyone-ranking of the achievements has a process to itself, so a long build never
# makes a one-off job wait, and that process keeps every player's results in memory between builds (api/achievements.py)
LANES = {"side": SIDE_WORKERS, "ranking": 1}


def _pool_process_start() -> None:
    # Pool processes share the console: let only the main process handle Ctrl+C, so a stop
    # never kills workers mid-file (their replays are re-queued on the next start instead).
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    _lower_priority()


def _lower_priority() -> None:
    """The website first (D53): replay processing still uses every core the website leaves idle, but when both want
    the CPU the visitors' requests win, so pages do not crawl while a big import runs."""
    try:
        if hasattr(os, "nice"):
            os.nice(10)  # Linux / the NAS container: 10 of 19 below normal
        elif sys.platform == "win32":
            import ctypes
            below_normal = 0x4000
            ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), below_normal)
    except Exception:  # noqa: BLE001 - not allowed or not supported: process at normal priority
        pass


def save_heights(tracks_file: Path, two: tuple | None = None, three: tuple | None = None) -> None:
    """heights.bin of a match whose two track files were just written (heatmaps3d: what 3D player heatmaps read);
    two, three: their decoded contents, when they are at hand. Never an error: a heatmap makes the file itself when it
    is not there."""
    try:
        heatmaps3d.save_heights(tracks_file, tracks_file.with_name("tracks3d.bin"), two, three)
    except Exception as e:  # noqa: BLE001
        log.warning("Heights of %s not saved: %s: %s", tracks_file.parent, type(e).__name__, e)


CLOCK_SLACK_S = 1200  # a match may be this much longer than its longest-present player's time (checked on 33,500 matches: none is, bar the daylight-saving ones)


def clock_warning(stats) -> str | None:
    """A note when the match length cannot be right: zero or negative, or far longer than anyone was in it. That is
    what a jump of the recorder's PC clock (daylight saving, a manual change) in the middle of a match looks like; the
    reader (parser.reader.ClockJumps) takes out the UK changes, anything else lands here for the admin to see."""
    present = max((p.play_time_s for p in stats.players), default=0.0)
    if stats.duration_s <= 0:
        return f"Match length {stats.duration_s:.0f} s is impossible: the recorder's clock probably jumped (daylight saving?)"
    if stats.duration_s > present + CLOCK_SLACK_S:
        return (f"Match length {stats.duration_s / 60:.0f} min but nobody was in it for more than {present / 60:.0f} min: "
                "the recorder's clock probably jumped (daylight saving?)")
    return None


def analyse(path: str, tracks_file: str | None = None, repair: bool | str = False) -> tuple:
    """Runs in a pool process. Returns ("ok", meta, stats, warnings, tracks_saved) or ("failed", code, message).
    Also writes the 2 Hz position tracks (for heatmaps / timeline) to `tracks_file`, and the 5 Hz 3D tracks (3D playback)
    next to it (tracks3d.bin). A clean file is read by the compiled reader (native.py), any other by the Python one."""
    try:
        parsed = open_replay(Path(path), repair=repair)
        recorder = recorder3d = None
        if (done := native.read(parsed)) is not None:
            stats = finish(parsed.meta, done.seen)
            if tracks_file:
                recorder, recorder3d = done.tracks, done.tracks3d
        else:
            if tracks_file:
                load_in = load_in_spot(parsed.meta.map_code)
                recorder = TrackRecorder(parsed.meta.started_at, load_in)
                recorder3d = Track3DRecorder(parsed.meta.started_at, load_in)
            stats = compute(parsed.meta, parsed.frames(), Recorders(recorder, recorder3d) if recorder else None)
            recorder = recorder.result() if recorder else None
        warnings = list(parsed.warnings)
        if (note := clock_warning(stats)) is not None:
            warnings.append(note)
        saved = False
        if recorder is not None:
            try:
                tracks.write(Path(tracks_file), recorder)
                saved = True
            except OSError as e:
                warnings.append(f"Position tracks not saved: {e}")
            try:
                tracks3d.write(Path(tracks_file).with_name("tracks3d.bin"), recorder3d)
                if saved:
                    save_heights(Path(tracks_file))
            except OSError as e:
                warnings.append(f"3D position tracks not saved: {e}")
        return "ok", parsed.meta, stats, warnings, saved
    except ReplayError as e:
        return "failed", e.code, str(e)
    except OSError as e:
        return "failed", "unreadable", f"Could not read file: {e}"
    except Exception as e:
        return "failed", "internal", f"Internal error: {e}\n{traceback.format_exc(limit=5)}"


def timed_analyse(path: str, tracks_file: str | None = None, repair: bool | str = False) -> tuple[float, tuple]:
    """analyse() plus the seconds it really took in the pool process (the remote PC shows them)."""
    t = time.perf_counter()
    outcome = analyse(path, tracks_file, repair)
    return time.perf_counter() - t, outcome


def save_result(sessions: sessionmaker, replay_id: int, result: tuple) -> None:
    try:
        _save_result(sessions, replay_id, result)
    finally:
        bump_generation()  # invalidates cached responses (cache.py)


def _save_result(sessions: sessionmaker, replay_id: int, result: tuple) -> None:
    with sessions() as db:
        replay = db.get(Replay, replay_id)
        if replay is None:
            return
        try:
            had_match = db.scalar(select(func.count()).select_from(Match).where(Match.replay_id == replay_id))
            if result[0] == "failed" and result[1] == "unreadable" and had_match:
                # Share offline / file locked during a reprocess: keep the previous results (no data loss).
                replay.status = "done"
                replay.warnings = json.dumps([f"Re-read failed, previous results kept: {result[2]}"])
                replay.processed_at = utcnow()
                db.commit()
                return
            if result[0] == "ok":
                _, meta, stats, warnings, has_tracks = result
                save_match(db, replay_id, meta, stats, has_tracks)
                replay.status, replay.error_code, replay.error_message = "done", None, None
                replay.container = meta.container
                replay.warnings = json.dumps(warnings) if warnings else None
                replay.stats_version = STATS_VERSION
            else:
                delete_match(db, replay_id)
                _, code, message = result
                if code == "internal":
                    log.error("Replay %s (%s) failed: %s", replay_id, replay.source_path, message)
                replay.status, replay.error_code, replay.error_message = "failed", code, message
                replay.warnings = replay.stats_version = None
            replay.parser_version = PARSER_VERSION
            replay.processed_at = utcnow()
            db.commit()
        except OperationalError as e:
            # the database was busy / locked (another writer, a full disk, the NAS stalling): nothing is wrong with the
            # replay, so it goes back into the queue and its previous match stays (Review BUG-1)
            db.rollback()
            log.warning("Saving replay %s postponed, the database was busy: %s", replay_id, str(e).splitlines()[0][:160])
            db.execute(update(Replay).where(Replay.id == replay_id, Replay.status == "processing").values(status="queued"))
            db.commit()
        except Exception as e:
            db.rollback()
            log.exception("Saving replay %s failed", replay_id)
            delete_match(db, replay_id)
            replay = db.get(Replay, replay_id)
            replay.status, replay.error_code, replay.error_message = "failed", "internal", f"Save failed: {e}"
            replay.parser_version, replay.stats_version, replay.processed_at = PARSER_VERSION, None, utcnow()
            db.commit()


BONE_DATA_SINCE = 1795046400.0  # 2026-11-19 00:00 UTC: the recorder started adding a bones part to every frame line


def _failed_on_bone_data():
    """Replays the parser before bone data could not read (every line after the first looked unreadable): re-read once.
    The current parser words that failure differently ("unreadable frame lines"), so a row never matches twice."""
    return ((Replay.status == "failed") & (Replay.source_mtime >= BONE_DATA_SINCE)
            & Replay.error_message.like("Too many unreadable lines (%"))


def requeue_unfinished_and_outdated(sessions: sessionmaker) -> int:
    """Startup: interrupted rows, and rows processed by an older parser / stats version (D19). That includes every row with
    the older API's hex gear codes (the parser knows them since stats version 7): until 2026-12-19 each start also looked
    through all 456,000 loadouts for those (0.07 s on the dev PC)."""
    with sessions() as db:
        result = db.execute(
            update(Replay)
            .where(
                or_(
                    Replay.status == "processing",
                    Replay.parser_version.is_(None) & (Replay.status != "queued"),
                    Replay.parser_version != PARSER_VERSION,
                    (Replay.status == "done")
                    & or_(Replay.stats_version.is_(None), Replay.stats_version != STATS_VERSION),
                    _failed_on_bone_data(),
                )
            )
            .values(status="queued")
        )
        db.commit()
        return result.rowcount


def claim_queued(sessions: sessionmaker, count: int, server: bool = False) -> list[tuple[int, str, bool | str]]:
    """Marks up to `count` queued replays 'processing' and returns (id, source path relative to the share, repair mode).
    Used by this server's own worker (`server=True`: nothing is claimed when remote processing is set to the PC only,
    checked in the same transaction so a mode switch cannot slip in between, Review BUG-5) and by the remote PC (remote.py)."""
    with sessions() as db:
        if server:
            # The write lock first. A SELECT alone opens no transaction here (Python's sqlite3), so the check and the
            # claim were two looks at the database: a switch to "PC only" and a new replay could land between them and
            # this server read a replay meant for the PC (2026-12-27: tests/backend/test_remote.py, 7 runs in 12, once
            # another thread was busy at the start).
            db.execute(text("BEGIN IMMEDIATE"))
            if not remote.server_works(db):
                return []
        # admin console merges / repairs first (priority_replays), then the backlog, newest file first. Priority
        # replays go newest match first (user, 2026-10-31: a merged player's latest games are right first);
        # ones without a match yet (e.g. repairs) by newest file.
        replays = db.scalars(
            select(Replay).join(PriorityReplay, PriorityReplay.replay_id == Replay.id)
            .outerjoin(Match, Match.replay_id == Replay.id)
            .where(Replay.status == "queued")
            .order_by(Match.started_at.desc().nulls_last(), Replay.source_mtime.desc()).limit(count)
        ).all()
        db.execute(delete(PriorityReplay).where(or_(
            PriorityReplay.replay_id.in_([r.id for r in replays]),
            PriorityReplay.replay_id.not_in(select(Replay.id).where(Replay.status.in_(("queued", "processing")))),
        )))
        if len(replays) < count:
            replays += db.scalars(
                select(Replay).where(Replay.status == "queued", Replay.id.not_in([r.id for r in replays]))
                .order_by(Replay.source_mtime.desc()).limit(count - len(replays))
            ).all()
        for r in replays:
            r.status = "processing"
        db.commit()
        paths = [r.source_path for r in replays]
        repair = set(db.scalars(select(RepairRequest.source_path).where(RepairRequest.source_path.in_(paths))))
        aggressive = set(db.scalars(select(AggressiveRepair.source_path)
                                    .where(AggressiveRepair.source_path.in_(paths))))
        # repair mode: False, True, or "aggressive" (D36b)
        return [(r.id, r.source_path, "aggressive" if r.source_path in aggressive else r.source_path in repair) for r in replays]



class Worker:
    def __init__(self, sessions: sessionmaker, settings: Settings):
        self.sessions, self.settings = sessions, settings
        self.slots = max(1, settings.workers)
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._in_flight: dict[Future, int] = {}
        self._started: dict[int, tuple[str, float]] = {}  # replay_id -> (source_path, monotonic start)
        self._crashes: Counter[int] = Counter()
        self.last_error: str | None = None  # "<UTC time> <error>" of the last error in the worker loop (Status page)
        self._pool: Executor | None = None
        self._sides: dict[str, Executor] = {}  # lane -> pool for one-off jobs: a crash there never touches replay processing
        self._side_lock = threading.Lock()
        self._totals_at = -TOTALS_EVERY_S  # time.monotonic() of the last totals.refresh
        self._commits: tuple | None = None  # db.commits() when the idle loop last looked
        self._thread = threading.Thread(target=self._run, name="replay-worker", daemon=True)

    def start(self) -> None:
        requeue_unfinished_and_outdated(self.sessions)
        duplicates.refresh_all(self.sessions)
        self._pool = self._new_pool()
        self._thread.start()

    def _new_pool(self, workers: int | None = None) -> Executor:
        if self.settings.workers > 0:
            return ProcessPoolExecutor(workers or self.settings.workers, initializer=_pool_process_start)
        return ThreadPoolExecutor(1)  # tests: same process, deterministic

    def notify(self) -> None:
        self._wake.set()

    def run_side(self, fn, *args, lane: str = "side") -> Future:
        """A one-off job (3D tracks on first view, achievement calculations) in a small pool of low-priority processes
        of its own (LANES): it does not wait behind a backlog of replays, it never holds up the web server's own
        threads, and a crash in it (a damaged replay running out of memory) is not blamed on the replays in flight.
        A pool that broke is replaced. RuntimeError = the worker is stopping."""
        future = pool = None
        with self._side_lock:
            for _attempt in range(2):
                if self._stop.is_set():
                    raise RuntimeError("The worker is stopping")
                pool = self._sides.get(lane)
                if pool is None:
                    pool = self._sides[lane] = self._new_pool(LANES[lane])
                try:
                    future = pool.submit(fn, *args)
                    break
                except (BrokenProcessPool, RuntimeError):
                    pool.shutdown(wait=False, cancel_futures=True)
                    self._sides.pop(lane, None)
        if future is None:
            raise RuntimeError("The side pool could not be started")
        # outside the lock: a job that is already finished runs the callback at once, and the callback takes the lock
        future.add_done_callback(lambda f: self._side_done(f, pool))
        return future

    def _side_done(self, future: Future, pool: Executor) -> None:
        """A job that died with its pool: drop that pool so the next job gets a fresh one."""
        if future.cancelled() or not isinstance(future.exception(), BrokenProcessPool):
            return
        # no shutdown() here: this runs inside the broken pool's own thread, under its lock (it would wait for itself);
        # a broken pool has already ended its processes
        with self._side_lock:
            for lane in [name for name, p in self._sides.items() if p is pool]:
                del self._sides[lane]

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        self._thread.join()
        self._pool.shutdown(wait=True, cancel_futures=True)
        with self._side_lock:
            sides, self._sides = list(self._sides.values()), {}
        for side in sides:
            side.shutdown(wait=True, cancel_futures=True)

    @property
    def busy(self) -> int:
        return len(self._in_flight)

    @property
    def running(self) -> bool:
        """The worker thread is alive (False before start and after stop)."""
        return self._thread.is_alive()

    def current(self) -> list[dict]:
        """Files being processed right now."""
        now = time.monotonic()
        running = [(rid, *self._started[rid]) for rid in list(self._in_flight.values()) if rid in self._started]
        return [{"replay_id": rid, "source_path": path, "seconds": round(now - t0, 1)}
                for rid, path, t0 in sorted(running, key=lambda r: r[2])]

    def wait_idle(self, timeout: float = 60.0) -> None:
        """Tests: block until nothing is queued or processing."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self.sessions() as db:
                pending = db.scalar(
                    select(func.count()).select_from(Replay).where(Replay.status.in_(("queued", "processing")))
                )
            if not pending and not self._in_flight:
                return
            self.notify()
            time.sleep(0.02)
        raise TimeoutError("worker did not become idle")

    def _claim(self, count: int) -> list[tuple[int, str, bool | str]]:
        """(id, absolute path, repair mode) of up to `count` queued replays, now marked 'processing'. Nothing while
        remote processing is set to the PC only (remote.py); with "both" this server takes replays too."""
        read_at = time.monotonic()
        with self.sessions() as db:
            pc_on = remote.enabled(db)
        # off: whatever the PC still held when the mode was read is ours again (claims made after that read belong to
        # a mode switched on meanwhile and stay with the PC)
        remote.requeue_abandoned(self.sessions, everything=not pc_on, before=read_at)
        claimed = claim_queued(self.sessions, count, server=True)  # nothing while the PC alone reads them
        for replay_id, path, _ in claimed:
            self._started[replay_id] = (path, time.monotonic())
        return [(rid, str(self.settings.source_dir / path), repair) for rid, path, repair in claimed]

    def _tracks_file(self, replay_id: int) -> str:
        return str(tracks_path(self.settings.processed_dir, replay_id))

    def _requeue(self, replay_ids: list[int]) -> None:
        with self.sessions() as db:
            db.execute(update(Replay).where(Replay.id.in_(replay_ids)).values(status="queued"))
            db.commit()

    def _recover_from_crash(self) -> None:
        """The pool died: re-queue everything in flight, except files that keep crashing it."""
        crashed = list(self._in_flight.values())
        self._in_flight.clear()
        self._pool.shutdown(wait=False, cancel_futures=True)
        if self._stop.is_set():
            self._started.clear()
            return  # stopping: rows stay "processing" and are re-queued on the next start
        log.warning("Worker pool crashed with %d replay(s) in flight; restarting it", len(crashed))
        retry = []
        for replay_id in crashed:
            self._crashes[replay_id] += 1
            if self._crashes[replay_id] >= MAX_CRASHES:
                save_result(self.sessions, replay_id,
                            ("failed", "crashed", "Processing crashed repeatedly (file too large or damaged?)"))
                self._started.pop(replay_id, None)
            else:
                retry.append(replay_id)
        self._requeue(retry)
        # only now: if a write above failed, _started still holds them and _after_error puts them back in the queue
        self._started.clear()
        self._pool = self._new_pool()

    def _run(self) -> None:
        # Rows still "processing" when stopped are re-queued on the next start. An error never ends the loop: twice
        # (2026-11-16, 2026-11-18) one stopped it for good and the queue sat until the container was restarted. It is
        # logged, the loop cleans up and tries again, waiting a little longer after each error in a row (up to a minute).
        failures = 0
        while not self._stop.is_set():
            try:
                self._step()
                failures = 0
            except Exception as e:
                failures += 1
                delay = min(LOOP_RETRY_MAX_S, 2 ** min(failures, 6))
                self.last_error = f"{utcnow()} {type(e).__name__}: {str(e).splitlines()[0][:200] if str(e) else ''}"
                log.exception("Replay worker error (%d in a row); trying again in %d s", failures, delay)
                self._after_error()
                self._stop.wait(delay)

    def _step(self) -> None:
        """One round: claim work for the free slots, then save whatever finished."""
        free = self.slots - len(self._in_flight)
        if free > 0:
            claimed = self._claim(free)
            try:
                for replay_id, path, repair in claimed:
                    future = self._pool.submit(analyse, path, self._tracks_file(replay_id), repair)
                    self._in_flight[future] = replay_id
            except BrokenProcessPool:
                self._requeue([rid for rid, _, _ in claimed if rid not in self._in_flight.values()])
                self._recover_from_crash()
                return
        if not self._in_flight or time.monotonic() - self._totals_at >= TOTALS_EVERY_S:
            self._refresh_totals()
        if not self._in_flight:
            # nothing to do. A round takes 8 statements and the database's write lock (every 5 s, day and night, until
            # 2026-12-19): the next one waits for a commit (a replay queued, also by the Console), a notify() or IDLE_LOOK_S
            until = time.monotonic() + IDLE_LOOK_S
            while not self._wake.wait(5) and time.monotonic() < until:
                before, self._commits = self._commits, commits(self.sessions)
                if self._commits != before:  # taken before the round that follows: nothing committed during it is missed
                    break
            self._wake.clear()
            return
        done, _ = wait(list(self._in_flight), timeout=1, return_when=FIRST_COMPLETED)
        if self._stop.is_set():
            return
        broken = False
        for future in done:
            try:
                result = future.result()
            except BrokenProcessPool:
                broken = True
                continue
            except Exception as e:
                result = ("failed", "internal", f"Processing error: {e}")
            replay_id = self._in_flight.pop(future)
            self._crashes.pop(replay_id, None)
            save_result(self.sessions, replay_id, result)
            self._started.pop(replay_id, None)  # after the save: a failed save leaves it for _after_error
        if broken:
            self._recover_from_crash()

    def _refresh_totals(self) -> None:
        """The sums of the months in which something changed (totals.py): as soon as there is nothing to process, and now and
        then during a long import. An error only makes pages slower, never wrong: the next round tries again."""
        self._totals_at = time.monotonic()
        try:
            totals.refresh(self.sessions, self._stop.is_set)
        except OperationalError as e:
            log.warning("Player totals not brought up to date, the database was busy: %s", str(e).splitlines()[0][:160])

    def _after_error(self) -> None:
        """After an error in _step: replays this worker claimed but no longer has in flight go back into the queue
        (only rows still 'processing'), and with nothing in flight the pool is replaced (it may be shut down or
        broken). Errors here are logged and left for the next round."""
        orphans = [rid for rid in self._started if rid not in self._in_flight.values()]
        try:
            if orphans:
                with self.sessions() as db:
                    db.execute(update(Replay).where(Replay.id.in_(orphans), Replay.status == "processing")
                               .values(status="queued"))
                    db.commit()
                for rid in orphans:
                    self._started.pop(rid, None)
                log.warning("Put %d replay(s) back in the queue after the error", len(orphans))
        except Exception:
            log.exception("Could not put %d replay(s) back in the queue; trying again after the next error or restart",
                          len(orphans))
        if not self._in_flight and not self._stop.is_set():
            try:
                if self._pool is not None:
                    self._pool.shutdown(wait=False, cancel_futures=True)
                self._pool = self._new_pool()
            except Exception:
                log.exception("Could not restart the worker pool")
