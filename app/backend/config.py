import os
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SOURCE = r"Z:\ECRanked\Replays"
# Folders of the replay share the scanner never walks into, wherever they are (names, any case; hidden folders such as
# .git and @Recycle are always left out): the share also holds a GitHub actions runner, a game extract, an old website
# and the recorder's per-match stats, nearly all of its 458,000 files and folders and none of them replays (2026-12-06).
# ECHOVR_SCAN_SKIP replaces the list (comma-separated)
DEFAULT_SCAN_SKIP = "actions-runner,_game_extract,htdocs,combat_stats,node_modules,__pycache__"
# Discord login for achievement previews (D41): the bot's application and the EchoVR Combat server (user, 2026-10-30)
DISCORD_CLIENT_ID = "1214456381466222683"
DISCORD_GUILD_ID = "779349159852769310"


def _secret(value: str | None) -> str:
    """docker-compose.yml placeholders (YOUR_...) count as not set: the Discord login stays off."""
    return "" if not value or value.startswith("YOUR_") else value


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    source_dir: Path  # read-only replay share (D25); never written to
    workers: int = 8  # parallel processes for parsing; 0 = run in a thread (tests)
    scan_interval_s: float = 300.0  # full scan (lists every file)
    arena_poll_s: float = 60.0  # Arena match counting (arena.py): one small request per interval (60 s, user 2026-11-30; was 10); 0 = off
    quick_check_s: float = 15.0  # between full scans: stat only the watched folders, list again the ones that changed; 0 = off
    scan_skip: frozenset[str] = frozenset(DEFAULT_SCAN_SKIP.split(","))  # folder names (lower case) never scanned
    settle_s: float = 120.0  # skip files modified more recently (may still be recording / copying)
    auto_scan: bool = True  # tests turn this off and call scan_once() themselves
    # /api/import and /api/replays: off on the website, import progress is only in the admin console (user,
    # 2026-10-30); tests turn it on to inspect replays
    import_api: bool = False
    # Recorder folder with the combat match reports (matches/*.json), read-only like the replay share; None = the folder
    # above the replay share (Z:\ECRanked). combat.py reads them the same way the scanner/worker read replays
    combat_source_dir: Path | None = None
    combat_scan_s: float = 60.0  # between looks at the match report folder (one stat of the folder); 0 = combat stats off
    # Discord login (D41): on only when the secret, bot token and preview role(s) are all set
    public_url: str = "http://127.0.0.1:8000"  # Discord sends people back to <public_url>/api/auth/callback
    discord_client_id: str = DISCORD_CLIENT_ID
    discord_client_secret: str = ""
    discord_bot_token: str = ""
    discord_guild_id: str = DISCORD_GUILD_ID
    discord_preview_roles: tuple[str, ...] = ()  # role ids; any one of them gives preview access
    # role and / or user ids that are always Cloud admin (ECHOVR_DISCORD_CLOUD_ADMINS): separate from the preview roles
    discord_cloud_admins: tuple[str, ...] = ()
    # Shared secret the Discord bot sends (Authorization: Bearer ...) to link Discord accounts to players; "" = off
    bot_link_secret: str = ""
    # "Process replays on another PC" (remote.py): the PC (remote_worker.bat) sends this secret; "" = the endpoints do not exist
    remote_worker_secret: str = ""
    # Scraper protection (D48, guard.py): /api only for the site's own pages, no bots; tests turn it off
    scraper_guard: bool = True
    rate_limit_per_min: int = 30  # /api requests per visitor per minute (bursts up to 2x); 0 = no limit
    rate_limit_per_hour: int = 1500  # ... and per hour (no burst above it); 0 = no hourly limit
    # RAM caches (D49): database memory-mapped up to db_cache_mb, decoded tracks.bin files up to track_cache_mb; 0 = off
    db_cache_mb: int = 0
    track_cache_mb: int = 0
    # Answer caches (D53, cache.py): an out-of-date answer is sent at once and rebuilt in the background once it is
    # this many seconds old (0 = rebuilt before answering, the tests); Cloudflare may keep public API answers this
    # many seconds (Cloudflare-CDN-Cache-Control; 0 = no shared cache keeps them, browsers still revalidate by ETag)
    cache_refresh_s: float = 0.0
    edge_cache_s: int = 0
    # Player heatmaps are also kept on disk (data/cache/answers, cache.py), up to this many MB: a restart does not
    # lose them, and the idle pass writes the long ones of the most active players there. 0 = not kept on disk
    answer_cache_mb: int = 0
    # RAM for the answers kept ready (gzipped JSON, cache.py): pages, leaderboards, profiles, heatmaps. Once it is full the
    # ones not asked for the longest go, and their next visitor waits for a rebuild (a heatmap: seconds). 64 MB (the fixed
    # size until 2026-11-16) holds ~400 player heatmaps
    response_cache_mb: int = 64
    # After a restart (every update of the site) the answers people asked for most before it are built again in the
    # background, most asked first (popular.py): this many of them. 0 = none, and no list of them is kept (the tests)
    warm_answers: int = 0
    # The everyone-ranking of the achievements (leaderboard, rarity, medal feed) is the costliest answer to keep current:
    # every refresh reads all games of all players (3.5 s of CPU on the dev PC, 5-12x that on the NAS). It is recalculated
    # at most this often, never more often than cache_refresh_s (user, 2026-11-10: 15 minutes on the website)
    ranking_refresh_s: float = 0.0
    # Twitch channel of the spectator bot: live = a game is being played now (twitch.py); "" = not checked (the tests)
    twitch_channel: str = ""
    # Averages, rates and win rates on profiles / trends / compare / leaderboard count only games of 2+ minutes with 2+
    # players per team (stats/quality.py, user 2026-11-07); totals count everything. Tests switch it off
    counted_stats: bool = True
    # Player pictures matched by name from the Discord server's member list (discord_names.py, user 2026-11-10). Needs the
    # bot's Server Members intent; without it Discord's refusal is logged once per start and the list is not asked again.
    # Off = the member list is never asked for. Linked players and people whose Discord id is known get their picture
    # either way, looked up one by one (auth.avatar_url), which needs no privileged intent
    discord_name_pictures: bool = True
    # Open Cloud (cloud.py): at most this many GB of files in <data>/cloud; 0 = no limit (the disk still keeps 5 GB free)
    cloud_quota_gb: float = 250.0
    # Deleted cloud files stay in the recycle bin this many days (console users restore them), then go for good
    cloud_trash_days: int = 30
    # Virus scanning of cloud uploads (antivirus.py, user 2026-11-10): ClamAV's daemon "host:port" ("" = off), files up to
    # clamav_max_mb are scanned before they can be downloaded; VirusTotal fingerprint check in the background ("" = off)
    clamav_address: str = ""
    clamav_max_mb: int = 100
    virustotal_key: str = ""
    virustotal_min_engines: int = 3  # engines that must call a file malicious before it is quarantined

    @classmethod
    def from_env(cls) -> "Settings":
        env = os.environ.get
        return cls(
            data_dir=Path(env("ECHOVR_DATA_DIR", PROJECT_ROOT / "data")),
            source_dir=Path(env("ECHOVR_REPLAY_SOURCE", DEFAULT_SOURCE)),
            workers=int(env("ECHOVR_WORKERS", 8)),
            combat_source_dir=Path(env("ECHOVR_COMBAT_SOURCE")) if env("ECHOVR_COMBAT_SOURCE") else None,
            combat_scan_s=float(env("ECHOVR_COMBAT_SCAN_S", 60)),
            scan_interval_s=float(env("ECHOVR_SCAN_INTERVAL_S", 300)),
            arena_poll_s=float(env("ECHOVR_ARENA_POLL_S", 60)),
            quick_check_s=float(env("ECHOVR_QUICK_CHECK_S", 15)),
            scan_skip=frozenset(n.strip().lower() for n in env("ECHOVR_SCAN_SKIP", DEFAULT_SCAN_SKIP).split(",") if n.strip()),
            public_url=env("ECHOVR_PUBLIC_URL", "http://127.0.0.1:8000"),
            discord_client_id=env("ECHOVR_DISCORD_CLIENT_ID", DISCORD_CLIENT_ID),
            discord_client_secret=_secret(env("ECHOVR_DISCORD_CLIENT_SECRET")),
            discord_bot_token=_secret(env("ECHOVR_DISCORD_BOT_TOKEN")),
            discord_guild_id=env("ECHOVR_DISCORD_GUILD_ID", DISCORD_GUILD_ID),
            rate_limit_per_min=int(env("ECHOVR_RATE_LIMIT_PER_MIN", 60)),
            rate_limit_per_hour=int(env("ECHOVR_RATE_LIMIT_PER_HOUR", 1500)),
            db_cache_mb=int(env("ECHOVR_DB_CACHE_MB", 1024)),
            track_cache_mb=int(env("ECHOVR_TRACK_CACHE_MB", 512)),
            cache_refresh_s=float(env("ECHOVR_CACHE_REFRESH_S", 300)),
            answer_cache_mb=int(env("ECHOVR_ANSWER_CACHE_MB", 1024)),
            response_cache_mb=int(env("ECHOVR_RESPONSE_CACHE_MB", 1024)),
            warm_answers=int(env("ECHOVR_WARM_ANSWERS", 150)),
            ranking_refresh_s=float(env("ECHOVR_RANKING_REFRESH_S", 900)),
            edge_cache_s=int(env("ECHOVR_EDGE_CACHE_S", 300)),
            twitch_channel=env("ECHOVR_TWITCH_CHANNEL", "combat_stream_bot"),
            bot_link_secret=_secret(env("ECHOVR_BOT_LINK_SECRET")),
            remote_worker_secret=_secret(env("ECHOVR_REMOTE_WORKER_SECRET")),
            discord_name_pictures=env("ECHOVR_DISCORD_NAME_PICTURES", "1").strip().lower() in ("1", "true", "yes", "on"),
            cloud_trash_days=int(env("ECHOVR_CLOUD_TRASH_DAYS", 30)),
            clamav_address=_secret(env("ECHOVR_CLAMAV")),
            clamav_max_mb=int(env("ECHOVR_CLAMAV_MAX_MB", 100)),
            virustotal_key=_secret(env("ECHOVR_VIRUSTOTAL_KEY")),
            virustotal_min_engines=int(env("ECHOVR_VIRUSTOTAL_MIN_ENGINES", 3)),
            cloud_quota_gb=float(env("ECHOVR_CLOUD_QUOTA_GB", 250)),
            discord_preview_roles=tuple(r.strip() for r in _secret(env("ECHOVR_DISCORD_PREVIEW_ROLES")).split(",") if r.strip()),
            discord_cloud_admins=tuple(r.strip() for r in _secret(env("ECHOVR_DISCORD_CLOUD_ADMINS")).split(",") if r.strip()),
        )

    @property
    def processed_dir(self) -> Path:
        return self.data_dir / "processed"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "database" / "echovr-stats.db"

    @property
    def combat_dir(self) -> Path:
        r"""The recorder folder holding matches/: set explicitly, else the replay folder itself when matches/ is inside it
        (the NAS mounts the whole recorder folder as the replay share), else the folder above it (Z:\ECRanked\Replays)."""
        if self.combat_source_dir:
            return self.combat_source_dir
        return self.source_dir if (self.source_dir / "matches").is_dir() else self.source_dir.parent
