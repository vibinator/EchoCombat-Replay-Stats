import dataclasses
import gzip
import hashlib
import logging
import mimetypes
import os
import sqlite3
import stat
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

import anyio

from fastapi import FastAPI
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException

from parser import PARSER_VERSION

from . import antivirus, arena, auth, cloud, combat, gear_fill, gear_from_equipment, guard, heights_warm, icons, league, map_heat, native, popular, tracks
from .api import achievements, admin, avatars, arena as arena_api, auth as auth_api, cloud as cloud_api, combat as combat_api, console, imports, profiles, leaderboard, matches, overview, permissions, players, public, remote_worker, replays, pins as pins_api
from .config import PROJECT_ROOT, Settings
from .db import open_db, warm
from fastapi.exceptions import RequestValidationError

from .errors import ApiError, api_error_handler, overflow_error_handler, validation_error_handler
from .cache import etag_matches
from .middleware import SiteMiddleware
from .stats import STATS_VERSION
from .version import APP_VERSION, RELEASED, VERSION
from .scanner import Scanner
from .worker import Worker

FRONTEND_DIST = PROJECT_ROOT / "app" / "frontend" / "dist"
# Python's own table of file types depends on the machine (none for .webp / .woff2 on Windows, nor in a slim Linux
# image): the minimaps, background and font would go out as application/octet-stream
mimetypes.add_type("image/webp", ".webp")
mimetypes.add_type("font/woff2", ".woff2")


log = logging.getLogger(__name__)

# The page itself and its scripts / styles are sent from memory, compressed once (2026-11-16). Until then every page
# address went to the disk twice (the address as a file: not there; then index.html) and every script was compressed
# again for each request (the 283 KB main script: 7.4 ms on the dev PC each time, 5-12x that on the NAS).
# Pictures and map models too (2026-12-19), for the ETag made from their content. The usual one is made from the file's
# date, which every update of the site changes: returning visitors then downloaded the same pictures again (180 KB for the
# home page). A map model is also compressed once instead of for every 3D view (558 KB, 39 ms on the dev PC).
KEPT_SUFFIXES = (".js", ".css", ".html", ".json", ".svg", ".txt", ".png", ".webp", ".jpg", ".glb")
KEPT_MAX_BYTES = 2 * 1024 * 1024
KEPT_CHECK_S = 2.0  # a kept file is looked at on the disk again at most this often (a rebuilt site shows within it)


@dataclasses.dataclass
class KeptFile:
    checked: float  # time.monotonic() of the last look at the file
    mtime_ns: int
    size: int
    body: bytes
    gz: bytes  # b"" when compressing does not make it clearly smaller (pictures)
    br: bytes  # the brotli copy the website build put beside it (map models, vite.config.ts), else b""
    etag: str
    media_type: str


class SinglePageApp(StaticFiles):
    """Serve index.html for client-side routes such as /matches/12."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.kept: dict[str, KeptFile] = {}
        # what an address without a dot can be besides a page: a folder with its own index.html, or a file without an
        # extension. The built site has neither; if it ever does, those addresses take the usual way
        self.not_pages: set[str] = set()
        for folder in self.all_directories:
            for here, _, files in os.walk(folder):
                rel = os.path.relpath(here, folder)
                if rel != "." and "index.html" in files:
                    self.not_pages.add(rel)
                self.not_pages.update(os.path.normpath(os.path.join(rel, f)) for f in files if "." not in f)

    def _keep(self, rel: str) -> KeptFile | None:
        """The file as it is on the disk now (in a worker thread: it reads and compresses). None: not a file to keep."""
        full, info = self.lookup_path(rel)  # as StaticFiles finds it: never outside the site's folder
        if info is None or not stat.S_ISREG(info.st_mode) or info.st_size > KEPT_MAX_BYTES:
            self.kept.pop(rel, None)
            return None
        entry = self.kept.get(rel)
        if entry is not None and (entry.mtime_ns, entry.size) == (info.st_mtime_ns, info.st_size):
            entry.checked = time.monotonic()
            return entry
        with open(full, "rb") as f:
            body = f.read()
        gz = gzip.compress(body, 9, mtime=0)
        br = Path(full + ".br").read_bytes() if rel.endswith(".glb") and os.path.isfile(full + ".br") else b""
        entry = KeptFile(time.monotonic(), info.st_mtime_ns, info.st_size, body, gz if len(gz) < len(body) * 0.95 else b"", br,
                         f'W/"{hashlib.blake2b(body, digest_size=12).hexdigest()}"',
                         mimetypes.guess_type(full)[0] or "application/octet-stream")
        self.kept[rel] = entry
        return entry

    async def _kept_response(self, rel: str, scope) -> Response | None:
        entry = self.kept.get(rel)
        if entry is None or time.monotonic() - entry.checked > KEPT_CHECK_S:
            entry = await anyio.to_thread.run_sync(self._keep, rel)
            if entry is None:
                return None
        asked = {k: v for k, v in scope["headers"] if k in (b"if-none-match", b"accept-encoding")}
        headers = {"ETag": entry.etag, "Vary": "Accept-Encoding"}
        if etag_matches(asked.get(b"if-none-match", b"").decode("latin-1"), entry.etag):
            return Response(status_code=304, headers=headers)
        if entry.br and b"br" in asked.get(b"accept-encoding", b""):
            return Response(entry.br, media_type=entry.media_type, headers=headers | {"Content-Encoding": "br"})
        if entry.gz and b"gzip" in asked.get(b"accept-encoding", b""):
            return Response(entry.gz, media_type=entry.media_type, headers=headers | {"Content-Encoding": "gzip"})
        return Response(entry.body, media_type=entry.media_type, headers=headers)

    async def get_response(self, path, scope):
        if scope["method"] == "GET":
            name = os.path.basename(path)
            rel = None
            if path in (".", ""):
                rel = "index.html"
            elif "." not in name:  # a page address (same rule as below), unless the site has such a folder / file
                rel = None if path.startswith("api") or path in self.not_pages else "index.html"
            elif name.endswith(KEPT_SUFFIXES):
                rel = path
            if rel is not None and (response := await self._kept_response(rel, scope)) is not None:
                return response
        try:
            return await super().get_response(path, scope)
        except HTTPException as e:
            # only page routes (/matches/12) fall back to index.html; a missing file (/x.txt, /a.echoreplay) stays a 404
            # `path` uses the OS separator (backslashes on Windows): basename, so a dot in an earlier segment (a player
            # name in /players/<name>/<id>) does not make it look like a file
            if e.status_code != 404 or path.startswith("api") or "." in os.path.basename(path):
                raise
            return await super().get_response("index.html", scope)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        engine, app.state.sessionmaker = open_db(settings.db_path, settings.db_cache_mb)
        tracks.set_cache_limit(settings.track_cache_mb)
        # gear a recording left empty (gear_fill.py): named as a match is saved, and in the matches saved before
        events_dir = settings.combat_dir / gear_from_equipment.FOLDER if settings.combat_scan_s > 0 else None
        gear_fill.configure(events_dir, settings.processed_dir)
        map_heat.set_refills(gear_fill.refills(engine))
        app.state.gear_fill = gear_fill.Backfill(engine, events_dir, settings.processed_dir)
        app.state.gear_fill.start()
        db_warm = warm(settings.db_path, settings.db_cache_mb) if settings.db_cache_mb > 0 else None
        try:  # for whoever reads the log when something is slow: which SQLite, how big the database is
            log.warning("Started %s: SQLite %s, database %.0f MB (up to %d MB of it kept in memory); replays are read by: %s",
                        VERSION, sqlite3.sqlite_version, settings.db_path.stat().st_size / 1e6, settings.db_cache_mb, native.status())
        except OSError:
            pass
        app.state.warm_stop = threading.Event()
        if settings.warm_answers > 0:
            app.state.popular = popular.Popular(settings.data_dir)
        app.state.worker = Worker(app.state.sessionmaker, settings)
        app.state.scanner = Scanner(app.state.sessionmaker, settings, on_queued=app.state.worker.notify)
        app.state.worker.start()
        if settings.workers > 0:  # achievement calculations in the worker's side processes, not in the web server's threads
            achievements.offload(app.state.sessionmaker, app.state.worker, settings)
        app.state.combat = combat.CombatIngest(app.state.sessionmaker, settings)

        def cloud_audit(user, action, path, ok=True, detail=None, size=None):  # the scanners write the cloud audit log
            cloud.log(app.state.sessionmaker, user, action, path, ok, detail, size, None)

        app.state.virustotal = antivirus.VirusTotal(settings, cloud_audit)
        app.state.antivirus = antivirus.Scanner(settings, cloud_audit, after_clean=app.state.virustotal.enqueue)
        if settings.virustotal_key:
            app.state.virustotal.start()
        if antivirus.enabled(settings):
            app.state.antivirus.start()  # also picks up files still waiting from before a restart
        if settings.auto_scan:
            app.state.scanner.start()
            app.state.combat.start()  # the recorder's match reports (combat stats), apart from the replays

            def warm_caches():  # the home page first (the first thing people open), then the heavy achievements ranking
                # ... and all of it only once the database is in memory (db.warm): an update of the site pushes it out
                # (the new image is written through the same file cache), and builds that had to fetch their rows from
                # the disk took 10-100x as long (2026-11-16, the live site minutes after a restart)
                if db_warm is not None:
                    db_warm.join(timeout=180)
                overview.warm(app)
                auth.check_fixed_ids(settings)  # a mistyped staff id in the YAML is logged, not silently granted (SEC-2)
                achievements.warm(app.state.sessionmaker, previews=auth.enabled(settings))
                # then what people were opening before the restart, most asked first (popular.py)
                popular.rebuild(app, settings.warm_answers, app.state.warm_stop, lambda: app.state.worker.busy)

            threading.Thread(target=warm_caches, name="warm-caches", daemon=True).start()
            app.state.arena = arena.Tracker(app.state.sessionmaker, settings)
            app.state.arena.start()
            # the Echo Combat George League rosters, for its two Specials (user, 2026-11-27): every hour
            app.state.league = league.LeagueSync(app.state.sessionmaker)
            app.state.league.start()
            # heights.bin of the most active players' older matches and their long heatmaps, while no replay is being processed
            app.state.heights = heights_warm.HeightsWarmer(app.state.sessionmaker, settings, app.state.worker, app)
            app.state.heights.start()
        yield
        app.state.warm_stop.set()
        if getattr(app.state, "popular", None) is not None:
            app.state.popular.save()
        if settings.auto_scan:
            app.state.scanner.stop()
            app.state.combat.stop()
            app.state.arena.stop()
            app.state.league.stop()
            app.state.heights.stop()
        achievements.stop_offload(app.state.sessionmaker)
        app.state.gear_fill.stop()
        app.state.worker.stop()
        app.state.antivirus.stop()
        app.state.virustotal.stop()
        engine.dispose()

    # no /docs, /redoc or /openapi.json on the public site: they list every route, the admin ones included
    app = FastAPI(title="Echo Combat Stats", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings
    app.add_exception_handler(ApiError, api_error_handler)
    app.add_exception_handler(RequestValidationError, validation_error_handler)  # same {error_code, message} shape (BUG-9)
    app.add_exception_handler(OverflowError, overflow_error_handler)  # ids beyond 64 bits: 404, not 500 (BUG-4)
    # Large answers that are not cached (cached ones are gzipped once, cache.py). Level 4: 12x faster than the
    # default 9 for 8 % more bytes
    app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=4)

    per_min = settings.rate_limit_per_min
    limiter = guard.RateLimiter(per_min, 2 * per_min) if per_min > 0 else None
    per_hour = settings.rate_limit_per_hour
    hourly = guard.RateLimiter(per_hour / 60, per_hour) if per_hour > 0 else None
    # replay files, read-only site, scraper protection, security and cache headers (middleware.py); outside GZip
    app.add_middleware(SiteMiddleware, settings=settings, limiter=limiter, hourly=hourly)

    if settings.import_api:
        app.include_router(replays.router)
        app.include_router(imports.router)
    app.include_router(matches.router)
    app.include_router(players.router)
    app.include_router(public.router)  # /api/v1: the public player-stats API, with API keys
    app.include_router(leaderboard.router)
    app.include_router(achievements.router)
    app.include_router(overview.router)
    app.include_router(auth_api.router)
    app.include_router(remote_worker.router)
    app.include_router(admin.router)
    app.include_router(console.router)
    app.include_router(pins_api.router)  # before profiles: /api/profiles/{user_id}/pins
    app.include_router(profiles.router)
    app.include_router(avatars.router)
    app.include_router(profiles.bot_router)
    app.include_router(permissions.router)
    app.include_router(arena_api.router)
    app.include_router(combat_api.router)
    app.include_router(cloud_api.router)

    @app.get("/api/health")
    def health():
        return {"status": "ok", "version": APP_VERSION, "build": VERSION, "released": RELEASED, "parser_version": PARSER_VERSION, "stats_version": STATS_VERSION}

    @app.get("/achievements/custom/{name}")
    def custom_icon(name: str):
        """Icons uploaded on the Console page (D43). Before the site mount, which serves the built-in ones."""
        path = icons.custom_dir(settings) / name
        if not icons.CUSTOM_NAME.match(name) or not path.is_file():
            raise HTTPException(404)
        return FileResponse(path, media_type="image/png", headers={"Cache-Control": "public, max-age=31536000, immutable"})

    # Built frontend (npm run build); in development Vite serves it instead.
    if FRONTEND_DIST.is_dir():
        app.mount("/", SinglePageApp(directory=FRONTEND_DIST, html=True), name="frontend")

    return app


app = create_app()
