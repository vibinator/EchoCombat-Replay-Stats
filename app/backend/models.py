"""Tables as specified in docs/DataModel.MD."""

from sqlalchemy import ForeignKey, Index, text
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base


class Replay(Base):
    """One file in the replay share. Identified by its path relative to the share root."""

    __tablename__ = "replays"
    __table_args__ = (
        Index("ix_replays_status_mtime", "status", "source_mtime"),
        Index("ix_replays_status_processed", "status", "processed_at"),  # data_stamp (cache keys)
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    source_path: Mapped[str] = mapped_column(unique=True)  # e.g. "surge/ABC.echoreplay", forward slashes
    size_bytes: Mapped[int]
    source_mtime: Mapped[float] = mapped_column(index=True)  # file modified time (epoch s); size or mtime change -> reprocess
    discovered_at: Mapped[str]
    container: Mapped[str | None]
    status: Mapped[str]
    error_code: Mapped[str | None]
    error_message: Mapped[str | None]
    warnings: Mapped[str | None]  # JSON list
    parser_version: Mapped[str | None]
    stats_version: Mapped[str | None]
    processed_at: Mapped[str | None]


class Match(Base):
    __tablename__ = "matches"
    __table_args__ = (Index("ix_matches_private_started", "private_match", "started_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    replay_id: Mapped[int] = mapped_column(ForeignKey("replays.id", ondelete="CASCADE"), unique=True)
    session_id: Mapped[str] = mapped_column(index=True)
    map_code: Mapped[str]
    map: Mapped[str] = mapped_column(index=True)
    mode: Mapped[str]
    private_match: Mapped[bool]
    tournament_match: Mapped[bool]
    recorded_by: Mapped[str | None]
    started_at: Mapped[str] = mapped_column(index=True)
    ended_at: Mapped[str]
    duration_s: Mapped[float]
    frame_count: Mapped[int]
    frame_rate_hz: Mapped[float]
    blue_rounds: Mapped[int]
    orange_rounds: Mapped[int]
    final_blue_points: Mapped[float | None]
    final_orange_points: Mapped[float | None]
    final_payload_checkpoint: Mapped[int | None]
    final_payload_distance: Mapped[float | None]
    contested_s: Mapped[float]
    winner: Mapped[str | None]
    attacking_team: Mapped[str | None]  # payload only
    final_game_timer: Mapped[float | None]  # payload only
    has_tracks: Mapped[bool]  # position tracks file saved (heatmaps / timeline chart)
    blue_capture_s: Mapped[float]  # capture-point: time blue's progress was rising
    orange_capture_s: Mapped[float]
    # 1 = counts for averages (stats/quality.py: 2+ minutes, 2+ per team), 0 = totals only; NULL = older row, filled at startup
    counted_for_stats: Mapped[int | None]


class DuplicateMatch(Base):
    """The same match recorded in more than one file (D13): `match_id` is a copy that does not count towards stats,
    because `counted_match_id` (same session, overlapping time) does. Its match page still works. Set by duplicates.py."""

    __tablename__ = "duplicate_matches"

    match_id: Mapped[int] = mapped_column(ForeignKey("matches.id", ondelete="CASCADE"), primary_key=True)
    counted_match_id: Mapped[int] = mapped_column(ForeignKey("matches.id", ondelete="CASCADE"), index=True)


class Player(Base):
    __tablename__ = "players"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[str] = mapped_column(unique=True)
    name: Mapped[str] = mapped_column(index=True)
    first_seen_at: Mapped[str]
    last_seen_at: Mapped[str] = mapped_column(index=True)  # players list order


class MatchPlayer(Base):
    __tablename__ = "match_players"
    # per-player counts that leave duplicate recordings out (D13) read only this index
    __table_args__ = (Index("ix_match_players_player_match", "player_id", "match_id"),)

    match_id: Mapped[int] = mapped_column(ForeignKey("matches.id", ondelete="CASCADE"), primary_key=True)
    player_id: Mapped[int] = mapped_column(ForeignKey("players.id"), primary_key=True, index=True)
    team: Mapped[str]
    name: Mapped[str]
    slot: Mapped[int | None]
    number: Mapped[int | None]
    level: Mapped[int | None]
    first_frame: Mapped[int]
    last_frame: Mapped[int]
    frames_present: Mapped[int]
    play_time_s: Mapped[float]
    left_early: Mapped[bool]
    ping_sum: Mapped[float]
    ping_frames: Mapped[int]
    ping_capped_sum: Mapped[float | None]  # readings capped at stats.player.PING_CAP, for averages (DATA-5); NULL until the replay is read again (D57)
    frames_in_bounds: Mapped[int]
    speed_sum: Mapped[float]
    top_speed: Mapped[float] = mapped_column(index=True)  # home page "top 5 fastest players"
    frames_stopped: Mapped[int]
    frames_upside_down: Mapped[int]
    frames_near_mate: Mapped[int]
    frames_lone_wolf_near: Mapped[int | None]  # within 10 m of a teammate (stats version 22; was 3.5 m): Lone Echo only. Added in place, NULL until the replay is read again (D57)
    frames_near_enemy: Mapped[int]
    frames_left_arm: Mapped[int]
    frames_right_arm: Mapped[int]
    deaths_est: Mapped[int]
    payload_push_s: Mapped[float]
    payload_block_s: Mapped[float]
    packet_loss_sum: Mapped[float]
    emote_count: Mapped[int]
    point_s: Mapped[float | None]  # capture point: own time inside the point's zone while a round is played (stats version 24). Added in place, NULL until the replay is read again (D57)
    point_contested_s: Mapped[float | None]  # the part of point_s with both teams on the point; NULL until the replay is read again (D57)


class MatchPlayerLoadout(Base):
    __tablename__ = "match_player_loadouts"
    # covering index for the home page's most-used gear (one pass in gear order, no temp table): 330 -> 95 ms
    __table_args__ = (Index("ix_loadouts_gear", "weapon", "ordnance", "tacmod", "match_id", "frames"),)

    match_id: Mapped[int] = mapped_column(ForeignKey("matches.id", ondelete="CASCADE"), primary_key=True)
    player_id: Mapped[int] = mapped_column(ForeignKey("players.id"), primary_key=True)
    weapon: Mapped[str] = mapped_column(primary_key=True)
    tacmod: Mapped[str] = mapped_column(primary_key=True)
    ordnance: Mapped[str] = mapped_column(primary_key=True)
    frames: Mapped[int]


class Event(Base):
    __tablename__ = "events"
    __table_args__ = (
        Index("ix_events_match_t", "match_id", "t_s"),
        # a player's gear changes, in match and frame order (gear_use.picks_of_player: the picks on a profile). Without it
        # they were found through ix_events_match_t: every event of every match the player was in, 1.3 million rows for
        # the most active player (2026-11-16: 235 ms -> 46 ms on the dev PC; 13 s on the NAS just after a restart, when
        # those rows had to come from the disk). Only the gear-change rows are in it (a tenth of the table, ~8 MB): the
        # query has to name the type as it is written here for SQLite to use it.
        Index("ix_events_loadout_player", "player_id", "match_id", "frame", sqlite_where=text("type = 'loadout_change'")),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    match_id: Mapped[int] = mapped_column(ForeignKey("matches.id", ondelete="CASCADE"))
    frame: Mapped[int]
    t_s: Mapped[float]
    type: Mapped[str]
    player_id: Mapped[int | None] = mapped_column(ForeignKey("players.id"))
    team: Mapped[str | None]
    data: Mapped[str | None]  # JSON


class AppSetting(Base):
    """Admin-editable settings (e.g. the Flamingo Challenge period, D33). Not rebuilt from the share."""

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(primary_key=True)
    value: Mapped[str | None]
    updated_at: Mapped[str]


class PlayerProfile(Base):
    """Discord link + what the player may change about their page (user, 2026-11-02): the bio and whether their
    Discord avatar is shown. Linked by the Discord bot (trusted, POST /api/bot/link); edited on the website by the
    linked Discord account only. Kept across rebuilds."""

    __tablename__ = "player_profiles"

    user_id: Mapped[str] = mapped_column(primary_key=True)  # EchoVR user id (the main id when merged, D34)
    discord_id: Mapped[str] = mapped_column(unique=True)  # one player per Discord account
    bio: Mapped[str | None]
    show_avatar: Mapped[bool] = mapped_column(default=True)
    linked_at: Mapped[str]
    updated_at: Mapped[str]
    # chosen by the player with the bio (user, 2026-11-28; regions.py): flag and game region, NULL = not chosen
    country: Mapped[str | None]
    region: Mapped[str | None]
    place_set_by: Mapped[str | None]  # "player" (chosen, never overwritten), "ip" (detected, user 2026-11-28), NULL = neither


class DiscordProfile(Base):
    """Bio and avatar choice of a Discord account that has no bot-linked player (user, 2026-11-05): the Discord id comes
    from the Nakama match list, so anyone who plays can log in with Discord and edit their profile. When the account is
    also linked to a replay player (PlayerProfile) that row holds the bio instead. Kept across rebuilds."""

    __tablename__ = "discord_profiles"

    discord_id: Mapped[str] = mapped_column(primary_key=True)
    bio: Mapped[str | None]
    show_avatar: Mapped[bool] = mapped_column(default=True)
    updated_at: Mapped[str]
    country: Mapped[str | None]  # as on PlayerProfile (user, 2026-11-28)
    region: Mapped[str | None]
    place_set_by: Mapped[str | None]


class DiscordLinkBlock(Base):
    """An admin took this Discord account off this player (user, 2026-11-25): no automatic route, nor the bot, links the two
    again (discord_links.py); linking them by hand does. Kept across rebuilds."""

    __tablename__ = "discord_link_blocks"

    user_id: Mapped[str] = mapped_column(primary_key=True)  # EchoVR user id
    discord_id: Mapped[str] = mapped_column(primary_key=True, index=True)
    created_at: Mapped[str]


class NakamaAccount(Base):
    """Every account seen on the Nakama match list, at every poll, whatever the lobby (user, 2026-11-05): Nakama user id,
    Discord id and names, and the replay player it is linked to. A recent replay player's id IS the Discord id, so the link
    is exact; an admin link (PlayerProfile) counts too. Kept across rebuilds: it cannot be recomputed."""

    __tablename__ = "nakama_accounts"

    user_id: Mapped[str] = mapped_column(primary_key=True)  # Nakama user id
    discord_id: Mapped[str | None] = mapped_column(index=True)
    username: Mapped[str]
    display_name: Mapped[str | None]
    first_seen_at: Mapped[str]
    last_seen_at: Mapped[str]
    replay_user_id: Mapped[str | None] = mapped_column(index=True)  # the linked replay player, when there is one
    link: Mapped[str | None]  # how: "player_id" (replay id is the Discord id), "profile" (bot / admin link)


class LeagueMember(Base):
    """A Discord account seen in the Echo Combat George League, Rookie or Varsity League (ecgleague.com; Rookie only until
    user 2026-11-28 added Varsity), for its Specials (profile_achievements.py). Only the Discord id and the dates are kept,
    no names. Once seen it stays: leaving the league or a team later does not take a completed challenge away. Kept across
    rebuilds: the league's past rosters cannot be read again. Dates are ISO date and time, UTC, of the read that first saw it."""

    __tablename__ = "league_members"

    discord_id: Mapped[str] = mapped_column(primary_key=True)
    # the cards (league.settle, user 2026-11-28): Join and Team = on a team's roster (now or before) and a match played,
    # Sub = the League Sub role and a match played; dated when both were first seen
    joined_at: Mapped[str | None]
    team_at: Mapped[str | None]
    last_seen_at: Mapped[str]  # last seen in any of the reads
    # (user, 2026-11-27: three more Specials) first seen with a match played / won (any season, either league)
    played_at: Mapped[str | None]
    won_at: Mapped[str | None]
    sub_at: Mapped[str | None]
    roster_at: Mapped[str | None]  # first seen on a team's roster, current or former (raw, for joined_at / team_at)
    sub_role_at: Mapped[str | None]  # first seen with the League Sub role (raw, for sub_at)
    archive_checked: Mapped[bool | None]  # earlier Rookie seasons read once from the player's own page (/api/player/<id>)
    varsity_checked: Mapped[bool | None]  # the same for earlier Varsity seasons (user, 2026-11-28)


class ChallengePin(Base):
    """A challenge a player pinned to work on (user, 2026-11-27): at most 3 per player, set on the website by the Discord
    account that may edit that player's bio (api/pins.py), shown to every visitor of their page. Removed by itself once
    the challenge is completed. Keyed by the main player id (D34). Kept across rebuilds."""

    __tablename__ = "challenge_pins"

    user_id: Mapped[str] = mapped_column(primary_key=True)
    achievement_id: Mapped[int] = mapped_column(primary_key=True)
    pinned_at: Mapped[str]


class PlayerAlias(Base):
    """Admin player merge (D34): `alias_user_id` is the same person as `main_user_id`. Kept across rebuilds."""

    __tablename__ = "player_aliases"

    alias_user_id: Mapped[str] = mapped_column(primary_key=True)
    main_user_id: Mapped[str] = mapped_column(index=True)
    created_at: Mapped[str]


class RepairRequest(Base):
    """Replays to process in repair (salvage) mode (D36). Kept across rebuilds, keyed by file path."""

    __tablename__ = "repair_requests"

    source_path: Mapped[str] = mapped_column(primary_key=True)
    requested_at: Mapped[str]


class AggressiveRepair(Base):
    """Replays to process in aggressive repair mode (D36b): failed ones that repair mode could not fix. Kept across
    rebuilds, keyed by file path."""

    __tablename__ = "aggressive_repairs"

    source_path: Mapped[str] = mapped_column(primary_key=True)
    requested_at: Mapped[str]


class PriorityReplay(Base):
    """Queued replays to process before the backlog (admin console merges / repairs). Removed when claimed."""

    __tablename__ = "priority_replays"

    replay_id: Mapped[int] = mapped_column(primary_key=True)


class HiddenReplay(Base):
    """Failed replays an admin chose to hide (they cannot be repaired): left out of the failed lists and
    counts and of "repair all". Set in the admin console; kept across rebuilds, keyed by file path."""

    __tablename__ = "hidden_replays"

    source_path: Mapped[str] = mapped_column(primary_key=True)
    hidden_at: Mapped[str]


class CloudLog(Base):
    """Open Cloud audit log (user, 2026-11-10): who uploaded, downloaded, renamed, deleted or made a folder, and who
    was refused. Console users read it in Console > Audit log > Cloud audit log. Kept across rebuilds."""

    __tablename__ = "cloud_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[str] = mapped_column(index=True)  # UTC, ISO
    who_id: Mapped[str]  # Discord user id
    who_name: Mapped[str]
    action: Mapped[str]  # upload / download / folder / rename / delete / denied
    path: Mapped[str]  # in the cloud folder; a rename's old path
    detail: Mapped[str | None]  # rename: the new path; upload: "replaced"; denied: what was tried
    size: Mapped[int | None]  # bytes: uploads and downloads
    ok: Mapped[bool]
    ip: Mapped[str | None]


class CloudRule(Base):
    """Open Cloud permissions of one folder or file (cloud_acl.py; user, 2026-11-16). Kept across rebuilds."""

    __tablename__ = "cloud_rules"

    key: Mapped[str] = mapped_column(primary_key=True)  # the path in lower case (casefold): how rules are matched
    path: Mapped[str]  # in the cloud folder, as written
    private: Mapped[bool]  # only the people listed here (and console users) have access
    grants: Mapped[str]  # JSON list: {"type": "role" | "user", "id": Discord id, "level": "view" | "edit"}
    updated_at: Mapped[str]
    by_id: Mapped[str]  # the console user who set it
    by_name: Mapped[str]


class ConsoleLog(Base):
    """Audit log of console commands (user, 2026-11-02): who ran what, from the website's Console page or admin.bat.
    Kept across rebuilds."""

    __tablename__ = "console_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[str] = mapped_column(index=True)  # UTC, ISO
    source: Mapped[str]  # "website" / "admin.bat"
    who_id: Mapped[str | None]  # Discord user id (website)
    who_name: Mapped[str]
    command: Mapped[str]
    args: Mapped[str | None]  # JSON
    ok: Mapped[bool]
    output: Mapped[str | None]  # what it printed, cut to OUTPUT_MAX


class ArenaPlayer(Base):
    """Public Echo Arena matches per player, counted from the live Nakama match list (arena.py). Completely separate
    from the Combat stats (user, 2026-11-04). Kept across rebuilds: it cannot be recomputed from anything. `matches` is the
    all-time total; the Mega Prize counts only the ArenaCounted rows inside its period (user, 2026-11-27)."""

    __tablename__ = "arena_players"

    user_id: Mapped[str] = mapped_column(primary_key=True)  # Nakama user id
    username: Mapped[str]
    display_name: Mapped[str | None]
    discord_id: Mapped[str | None] = mapped_column(index=True)  # links the visitor (Discord login) to their Arena matches
    matches: Mapped[int] = mapped_column(default=0, index=True)
    last_match_at: Mapped[str]


class ArenaCounted(Base):
    """A (match, player) counted, with its time: the Arena history the Mega Prize period is counted from. Kept for good since
    2026-11-27 (it was pruned after 2 days before), and a restart or a rejoin never counts a match twice."""

    __tablename__ = "arena_counted"

    match_id: Mapped[str] = mapped_column(primary_key=True)
    user_id: Mapped[str] = mapped_column(primary_key=True)
    counted_at: Mapped[float] = mapped_column(index=True)  # epoch s
    # What the match list showed when the match was counted (user, 2026-11-29: "saving more Arena API data in the future",
    # after the 4v4 rule could not be applied to matches already counted: no team sizes were kept). All empty (NULL) for
    # matches counted before 2026.11.29.5; none of it changes what counts, it is there for a later rule change or dispute.
    present_s: Mapped[float | None]  # seconds this player was seen in the match
    blue: Mapped[int | None]  # players on each team (not spectators) at that poll
    orange: Mapped[int | None]
    spectators: Mapped[int | None]
    seen: Mapped[int | None]  # players in the match who were not watching (blue + orange + not on a team yet)
    team: Mapped[str | None]  # this player's team ("blue", "orange"; None = not set on the list yet)
    level: Mapped[str | None]  # the map, as the list names it ("mpl_arena_a")
    match_started_at: Mapped[str | None]  # the match's start time on the list (UTC, ISO)
    blue_score: Mapped[int | None]  # the score at that poll (not the final score: the match goes on)
    orange_score: Mapped[int | None]
    region: Mapped[str | None]  # the game server's region ("Louisiana")


class NakamaCombatPlayer(Base):
    """Echo Combat matches per player for the Mega Prize, counted from the live Nakama match list like ArenaPlayer
    (user, 2026-11-05). Counted from Nakama only; the replay files are not merged in. Kept across rebuilds: it cannot be recomputed."""

    __tablename__ = "nakama_combat_players"

    user_id: Mapped[str] = mapped_column(primary_key=True)  # Nakama user id
    username: Mapped[str]
    display_name: Mapped[str | None]
    discord_id: Mapped[str | None] = mapped_column(index=True)
    matches: Mapped[int] = mapped_column(default=0, index=True)
    last_match_at: Mapped[str]


class NakamaCombatCounted(Base):
    """A (Nakama match, player) already counted for Combat, so a restart or a rejoin never counts it twice. Never pruned:
    it is the Combat history."""

    __tablename__ = "nakama_combat_counted"

    match_id: Mapped[str] = mapped_column(primary_key=True)  # "<session uuid>.<node>"
    user_id: Mapped[str] = mapped_column(primary_key=True)
    counted_at: Mapped[float] = mapped_column(index=True)  # epoch s
    # audit trail for a disputed win: what the list showed when the match was counted
    present_s: Mapped[float | None]  # seconds this player was seen in the match
    blue: Mapped[int | None]  # players on each team (not spectators) at that poll
    orange: Mapped[int | None]
    spectators: Mapped[int | None]


class CombatFile(Base):
    """One match report (`matches/<MatchID>.json`) in the recorder's data folder: the combat-stats twin of `Replay`.
    Completely separate from the replay data (user, 2026-11-04): own tables, own reader (combat.py), own endpoints."""

    __tablename__ = "combat_files"

    id: Mapped[int] = mapped_column(primary_key=True)
    source_path: Mapped[str] = mapped_column(unique=True)  # relative to the recorder folder, e.g. "matches/ABC.json"
    size_bytes: Mapped[int]
    source_mtime: Mapped[float]
    status: Mapped[str]  # done / failed
    error_message: Mapped[str | None]
    parser_version: Mapped[str | None]
    processed_at: Mapped[str | None]


class CombatMatch(Base):
    __tablename__ = "combat_matches"

    id: Mapped[int] = mapped_column(primary_key=True)
    file_id: Mapped[int] = mapped_column(ForeignKey("combat_files.id", ondelete="CASCADE"), unique=True)
    session_id: Mapped[str] = mapped_column(unique=True)  # upper-case match id
    map: Mapped[str] = mapped_column(index=True)  # combustion / dyson / fission / surge (or the raw level name)
    started_at: Mapped[str] = mapped_column(index=True)  # recorder-local time, no zone (same clock as replay matches)
    ended_at: Mapped[str]
    duration_s: Mapped[float]
    has_events: Mapped[bool]  # the event log (shots, weapons...) was available for this match
    events_complete: Mapped[bool | None]  # False = event counts of this match are too low
    teams: Mapped[str | None]  # JSON {"blue": {...stats}, "orange": {...}}
    # the game's end-of-match award cards: JSON [{"award", "stat", "value", "user_id", "name", "team"}]; NULL = unknown
    # (report or events file older than 2026-11-09), [] = the match handed out none
    awards: Mapped[str | None]


class CombatPlayer(Base):
    """One player in one match, keyed by the account id as TEXT (64-bit). `damage_taken` is not stored: spectator
    captures always have 0 there (not available)."""

    __tablename__ = "combat_players"
    __table_args__ = (Index("ix_combat_players_user_match", "user_id", "match_id"),)

    match_id: Mapped[int] = mapped_column(ForeignKey("combat_matches.id", ondelete="CASCADE"), primary_key=True)
    user_id: Mapped[str] = mapped_column(primary_key=True)
    name: Mapped[str]
    team: Mapped[str | None]
    present_s: Mapped[float]
    kills: Mapped[int]
    assists: Mapped[int]
    deaths: Mapped[int]
    eliminations: Mapped[int]
    damage: Mapped[float]
    objective_eliminations: Mapped[int]
    objective_damage: Mapped[float]
    objective_time: Mapped[float]
    hill_captures: Mapped[int]
    hill_defends: Mapped[int]
    loadouts: Mapped[str | None]  # JSON {"weapons": [...], "tacmods": [...], "ordnance": [...]}
    # event-log numbers: NULL = no event log for this match (unknown, not zero)
    shots: Mapped[int | None]
    tacmod_activations: Mapped[int | None]
    heal_bubbles: Mapped[int | None]
    stuns_given: Mapped[int | None]
    stuns_received: Mapped[int | None]
    self_kills: Mapped[int | None]
    shots_by_weapon: Mapped[str | None]  # JSON {weapon: count}
    kills_by_weapon: Mapped[str | None]
    deaths_by_weapon: Mapped[str | None]
    awards: Mapped[str | None]  # JSON ["mvp", "guard", ...] of the game's award cards; NULL = unknown, "[]" = none
