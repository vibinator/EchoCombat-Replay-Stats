"""Finds replays in the read-only share (D25) and queues new or changed files. Never writes to the share.

A full scan lists every folder of the share except the ones that never hold replays (`scan_skip`: hidden folders,
the GitHub actions runner, game extracts, ...), every `scan_interval_s` and at start. In between, every `quick_check_s`
the scanner stats only the folders it watches: the ones that held a replay (or nothing at all) at the last scan, and
the folders above them, about 15 on the NAS. Adding, removing or renaming a file changes its folder's modified time;
only that folder is then listed again, only names not seen before are stat-ed, and only a subfolder that is new is
walked. Files still settling get their folder looked at again as soon as they are old enough.

Until 2026-12-06 every quick check stat-ed every folder of the whole share (thousands: the share also holds an actions
runner and a game extract, 458,000 files in all) and any change anywhere started a full walk of all of it: the NAS's
disks were read at ~6 MB/s without a pause, and ZFS's metadata cache could never keep up."""

import logging
import os
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from .config import Settings
from .db import utcnow
from .models import Replay

log = logging.getLogger(__name__)

EXTENSION = ".echoreplay"


@dataclass
class ScanState:
    reachable: bool | None = None  # None = not scanned yet
    scanning: bool = False
    last_scan_at: str | None = None
    last_scan_s: float | None = None
    files: int = 0
    settling: int = 0  # modified too recently; picked up by a later scan
    added: int = 0
    changed: int = 0
    error: str | None = None


@dataclass
class Snapshot:
    """What the last scans saw, to decide what to look at next (scanner thread only)."""
    dirs: dict[str, int] = field(default_factory=dict)  # watched folder -> st_mtime_ns
    subdirs: dict[str, set[str]] = field(default_factory=dict)  # watched folder -> its subfolders' names (a new one is walked)
    known: set[str] = field(default_factory=set)  # settled replays seen (path under the root): not stat-ed again by a quick look
    settling: dict[str, tuple[float, int]] = field(default_factory=dict)  # folder -> (wall time its first settling file is ready, how many)
    # (rows and highest id of the replays table, the files found) at the last full scan that had nothing to add or change
    matched: tuple[tuple, dict] | None = None

    @property
    def settle_due(self) -> float | None:
        return min((due for due, _ in self.settling.values()), default=None)

    def settling_count(self) -> int:
        return sum(n for _, n in self.settling.values())


@dataclass
class _Folder:
    path: str
    mtime_ns: int
    subdirs: list[str]  # names, skipped ones left out
    replays: list[os.DirEntry]
    empty: bool  # nothing at all in it (a folder just made for new recordings: watched too)


def _skipped(name: str, skip: frozenset[str]) -> bool:
    """Folders that never hold replays: hidden ones (.git, @Recycle, ...) and the names in settings.scan_skip."""
    return name[:1] in (".", "@") or name.lower() in skip


def _list(folder: str, skip: frozenset[str]) -> _Folder:
    # os.scandir: the type comes with the listing (no extra call per entry); on Windows the size and times do too
    mtime = os.stat(folder).st_mtime_ns  # before listing: a file added meanwhile still shows as a change
    subdirs, replays, empty = [], [], True
    with os.scandir(folder) as entries:
        for entry in entries:
            empty = False
            if entry.is_dir(follow_symlinks=False):
                if not _skipped(entry.name, skip):
                    subdirs.append(entry.name)
            elif entry.name.lower().endswith(EXTENSION):
                replays.append(entry)
    return _Folder(folder, mtime, subdirs, replays, empty)


def _walk(root: Path | str, skip: frozenset[str] = frozenset()) -> Iterator[_Folder]:
    # A folder that vanishes or cannot be read while walking (a temporary folder, a permission problem) is skipped:
    # it must not stop the scan, or no new replay would be found at all. Only the root failing is an error.
    root = os.fspath(root)
    stack = [root]
    while stack:
        folder = stack.pop()
        try:
            listed = _list(folder, skip)
        except (FileNotFoundError, PermissionError, NotADirectoryError) as e:
            if folder == root:
                raise
            log.warning("Skipped %s while scanning: %s", folder, e)
            continue
        stack.extend(os.path.join(folder, name) for name in listed.subdirs)
        yield listed


def _written_at(st: os.stat_result) -> float:
    """Latest write to the file. A copy keeps the original modified time, so also count when it was created
    (Windows: st_birthtime) / last changed (Linux: st_ctime): a replay still being copied in is not read half-written."""
    return max(st.st_mtime, getattr(st, "st_birthtime", st.st_ctime))


def dirs_changed(dirs: dict[str, int]) -> bool:
    return bool(changed_dirs(dirs))


def changed_dirs(dirs: dict[str, int]) -> list[str]:
    changed = []
    for folder, mtime in dirs.items():
        try:
            if os.stat(folder).st_mtime_ns != mtime:
                changed.append(folder)
        except OSError:
            changed.append(folder)  # folder gone or share offline: the quick look sorts it out
    return changed


class _Pass:
    """Collects the replays of the folders one scan (full or quick) lists."""

    def __init__(self, settings: Settings, snapshot: Snapshot, skip_known: bool):
        self.root = os.fspath(settings.source_dir)
        self.settle_s, self.now = settings.settle_s, time.time()
        self.snapshot, self.skip_known = snapshot, skip_known
        self.found: dict[str, tuple[int, float]] = {}
        self.listed: list[_Folder] = []
        self.waiting = 0  # changed files left alone by save(): the replay was being read

    def rel(self, path: str) -> str:
        # the path under the root as text: pathlib's relative_to took 2.9 s of CPU for 60,000 files on the development PC
        # at every full scan (measured 2026-11-30), cutting the text 0.02 s. Same result: "dyson/rec.echoreplay"
        if path.startswith(self.root):
            return path[len(self.root):].lstrip(os.sep).replace(os.sep, "/")
        return Path(path).relative_to(self.root).as_posix()  # never seen; the slow way gives the same text

    def add(self, listed: _Folder) -> None:
        self.listed.append(listed)
        self.snapshot.settling.pop(listed.path, None)
        due, settling = None, 0
        for entry in listed.replays:
            rel = self.rel(entry.path)
            if self.skip_known and rel in self.snapshot.known:
                continue  # a quick look only stats new names; a file rewritten in place is found by the next full scan
            try:
                st = entry.stat()
            except FileNotFoundError:  # removed since it was listed
                continue
            ready_at = _written_at(st) + self.settle_s
            if self.settle_s and self.now < ready_at:
                settling += 1
                due = ready_at if due is None else min(due, ready_at)
                continue
            self.found[rel] = (st.st_size, st.st_mtime)
        if settling:
            self.snapshot.settling[listed.path] = (due, settling)

    def watch(self) -> None:
        """Watch the folders listed that hold replays (or nothing), and the folders above them up to the root."""
        snap, mtimes = self.snapshot, {f.path: f for f in self.listed}
        for f in self.listed:
            if not (f.replays or f.empty or f.path == self.root):
                continue
            path = f.path
            while path not in snap.dirs or path == f.path:
                listed = mtimes.get(path)
                if listed is None:  # above the folders this pass listed: already watched (a quick look's folder)
                    break
                snap.dirs[path], snap.subdirs[path] = listed.mtime_ns, set(listed.subdirs)
                if path == self.root:
                    break
                parent = os.path.dirname(path)
                if parent == path:
                    break
                path = parent

    def save_all(self, sessions: sessionmaker) -> tuple[int, int]:
        """Full scan: compare what was found with the whole table, unless the last full scan found exactly the same files, they
        all were in the table as they are, and no row was added or deleted since. Reading the 60,000 rows was half the
        processor time of a full scan (0.48 s on the dev PC, every 5 minutes), nearly always to find nothing."""
        with sessions() as db:
            table = tuple(db.execute(select(func.count(), func.max(Replay.id)).select_from(Replay)).one())
        if self.snapshot.matched == (table, self.found):
            return 0, 0
        added, changed = self.save(sessions, everything=True)
        self.snapshot.matched = None if added or changed or self.waiting else (table, self.found)
        return added, changed

    def save(self, sessions: sessionmaker, everything: bool) -> tuple[int, int]:
        """Queue the new and changed replays found. everything: compare with the whole table (full scan); otherwise
        only the rows of the paths found are read."""
        added = changed = self.waiting = 0
        with sessions() as db:
            # columns only: loading every full row on each scan would cost more than the folder listing
            columns = select(Replay.id, Replay.source_path, Replay.size_bytes, Replay.source_mtime, Replay.status)
            if everything:
                rows = db.execute(columns).all()
            else:
                paths, rows = list(self.found), []
                for i in range(0, len(paths), 500):
                    rows += db.execute(columns.where(Replay.source_path.in_(paths[i:i + 500]))).all()
            known = {path: (rid, size, mtime, status) for rid, path, size, mtime, status in rows}
            for rel, (size, mtime) in self.found.items():
                row = known.get(rel)
                if row is None:
                    db.add(Replay(source_path=rel, size_bytes=size, source_mtime=mtime,
                                  discovered_at=utcnow(), status="queued"))
                    added += 1
                elif (row[1], row[2]) != (size, mtime):
                    if row[3] == "processing":  # being read: queued by a later full scan
                        self.waiting += 1
                        continue
                    replay = db.get(Replay, row[0])
                    replay.size_bytes, replay.source_mtime, replay.status = size, mtime, "queued"
                    changed += 1
            db.commit()
        return added, changed


def scan_once(sessions: sessionmaker, settings: Settings, state: ScanState, snapshot: Snapshot | None = None) -> int:
    """Sync the replays table with the share (a full scan). Returns the number of replays queued."""
    root = settings.source_dir
    snapshot = snapshot if snapshot is not None else Snapshot()
    started = time.monotonic()
    state.scanning = True
    try:
        if not root.is_dir():
            state.reachable, state.error = False, f"Replay folder not reachable: {root}"
            return 0
        fresh = Snapshot(matched=snapshot.matched)
        scan = _Pass(settings, fresh, skip_known=False)
        for listed in _walk(root, settings.scan_skip):
            scan.add(listed)
        scan.watch()
        added, changed = scan.save_all(sessions)
        fresh.known = set(scan.found)
        snapshot.dirs, snapshot.subdirs, snapshot.known, snapshot.settling = fresh.dirs, fresh.subdirs, fresh.known, fresh.settling
        snapshot.matched = fresh.matched
        state.reachable, state.error = True, None
        state.files, state.settling, state.added, state.changed = len(scan.found), fresh.settling_count(), added, changed
        return added + changed
    except OSError as e:
        snapshot.dirs, snapshot.subdirs, snapshot.known, snapshot.settling = {}, {}, set(), {}  # retry on the normal interval
        log.warning("Scan of %s failed: %s", root, e)
        state.reachable, state.error = False, f"Scan failed: {e}"
        return 0
    finally:
        state.scanning = False
        state.last_scan_at = utcnow()
        state.last_scan_s = round(time.monotonic() - started, 1)


def check_folders(sessions: sessionmaker, settings: Settings, state: ScanState, snapshot: Snapshot,
                  folders: list[str]) -> int | None:
    """Quick look at the watched folders that changed (or have a settling file now ready): list each again, stat only
    the names not seen before, walk only new subfolders. Returns replays queued; None = a full scan is needed (the
    root is gone or unreadable)."""
    root = os.fspath(settings.source_dir)
    skip = settings.scan_skip
    look = _Pass(settings, snapshot, skip_known=True)
    try:
        for folder in folders:
            try:
                listed = _list(folder, skip)
            except (FileNotFoundError, PermissionError, NotADirectoryError):
                if folder == root:
                    return None
                # gone: stop watching it (and what was below it); its parent changed too and is looked at as well
                for watched in [d for d in snapshot.dirs if d == folder or d.startswith(folder + os.sep)]:
                    snapshot.dirs.pop(watched, None)
                    snapshot.subdirs.pop(watched, None)
                    snapshot.settling.pop(watched, None)
                continue
            seen = snapshot.subdirs.get(folder, set())
            look.add(listed)
            for name in listed.subdirs:
                if name not in seen:  # a new folder: everything in it is new (a folder that existed but held no replay
                    for below in _walk(os.path.join(folder, name), skip):  # is only looked at by full scans)
                        look.add(below)
            snapshot.dirs[folder], snapshot.subdirs[folder] = listed.mtime_ns, set(listed.subdirs)
        look.watch()
        added, changed = look.save(sessions, everything=False) if look.found else (0, 0)
    except OSError as e:
        log.warning("Quick look at the replay folders failed: %s", e)
        return None
    snapshot.known.update(look.found)
    state.files += added
    state.settling = snapshot.settling_count()
    if added or changed:
        state.added, state.changed = added, changed
        log.info("New replays: %d new, %d changed (quick look at %d folder(s))", added, changed, len(folders))
    return added + changed


class Scanner:
    def __init__(self, sessions: sessionmaker, settings: Settings, on_queued: Callable[[], None]):
        self.sessions, self.settings, self.on_queued = sessions, settings, on_queued
        self.state = ScanState()
        self._stop = threading.Event()
        self._now = threading.Event()
        self._thread = threading.Thread(target=self._run, name="replay-scanner", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def scan_soon(self) -> None:
        self._now.set()

    def stop(self) -> None:
        self._stop.set()
        self._now.set()
        self._thread.join()

    def _run(self) -> None:
        snapshot = Snapshot()
        folders: list[str] | None = None  # None = full scan
        while not self._stop.is_set():
            queued = None
            if folders is not None:
                try:
                    queued = check_folders(self.sessions, self.settings, self.state, snapshot, folders)
                except Exception:  # noqa: BLE001 - a full scan sorts it out
                    log.exception("Quick look at the replay folders failed")
            if queued is None:
                full_at = time.monotonic() + self.settings.scan_interval_s
                queued = scan_once(self.sessions, self.settings, self.state, snapshot)
            if queued:
                self.on_queued()
            folders = self._wait_for_change(snapshot, full_at)

    def _wait_for_change(self, snapshot: Snapshot, full_at: float) -> list[str] | None:
        """Return what to look at next: None = a full scan (interval over, scan_soon()), otherwise the watched folders
        that changed or hold a settling file that is ready now."""
        quick = self.settings.quick_check_s or float("inf")
        while not self._stop.is_set():
            timeout = min(quick, full_at - time.monotonic())
            due = snapshot.settle_due
            if due is not None:
                timeout = min(timeout, due + 1 - time.time())
            if self._now.wait(max(timeout, 0)):
                self._now.clear()
                return None
            if time.monotonic() >= full_at:
                return None
            ready = [f for f, (when, _) in snapshot.settling.items() if time.time() >= when + 1]
            changed = changed_dirs(snapshot.dirs) if quick != float("inf") or ready else []
            if ready or changed:
                return list(dict.fromkeys(changed + ready))
        return None
