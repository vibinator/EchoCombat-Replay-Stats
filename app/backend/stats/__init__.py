"""Frames -> MatchStats in a single pass. No database imports.

The pass over the frames (read_frames) exists twice: here, and compiled in app/native for clean replay files
(backend/native.py). finish() is shared. A rule changed in the pass is changed in both, with a new STATS_VERSION in both;
until app/native has the new number, every replay is read by this one."""

from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field

from parser import Frame, ReplayMeta

from .map_objects import CAPTURE_ZONES, POINT_LIVE_S, POINT_ROUND_WON, on_point
from .maps import BOUNDS, LOAD_IN_SPOTS, MAP_MODES, SPAWN_CIRCLES, map_name
from .payload import FINAL_CHECKPOINT, PayloadAccumulator
from .player import PlayerAccumulator
from .results import EventRecord, MatchStats, PlayerStats

STATS_VERSION = "24"  # 24: point_s / point_contested_s, each player's own time on the capture point (map_objects.CAPTURE_ZONES; user 2026-11-29: "personal, not team", the "capture progress is rising" challenges count this now). 23: close to a teammate / enemy (frames_near_mate, frames_near_enemy) means within 3.5 m (player.NEAR_DISTANCE_SQ; user 2026-11-28, was 2.65 m). 22: frames_lone_wolf_near counts teammates within 10 m (Lone Echo; user 2026-11-28, was 3.5 m); rows from an older read are NULL until read again (db._forget_old_lone_echo). 21: for top speed, a velocity of exactly 0 while the head moves counts at the head's speed since the frame before (regrab flights read 0 for runs of frames). 20: an instant launch (under 10 m/s, then 20+ m/s more within a twentieth of a second, nobody moving within 2.5 m) and the coast after it give no top speed (player.LAUNCH_GAIN); a step back in the recorder's clock starts a new top-speed window. 19: a second with a reading over 100 m/s gives no top speed (player.TOP_SPEED_IMPOSSIBLE). 18: top speed is the fastest average over one second, never more than the distance travelled (player.TOP_SPEED_WINDOW_S). 17: top speed only counts where the player really moved that way, and a frozen player's stale velocity is no distance or average speed (player.TOP_SPEED_MISMATCH, FROZEN_S). 16: deaths are the game's own kill records where the recording has them (KILL_TO_EXIT_S); a payload run no longer ends when the game timer first reaches zero (overtime, the next checkpoint: its deaths were all dropped); nobody can be killed once a round is won (ROUND_OVER): after KILL_SHOWS_S no exit is a death until the next round, and the kills from just before the round that decides the match count again. 15: the move to the war room after a round that does not decide the match is not a death. 14: the spawn points are the measured ones (1.5 m, Dyson's two entry tubes too; its bounds reach x = +-110 for them). 13: leaving the play area from a spawn point (maps.SPAWN_CIRCLES) is not a death. 12: play-area bounds of Combustion, Surge and Fission had x and z swapped (maps.BOUNDS): deaths, in-bounds time and everything counted in bounds change on those maps. 11: ping_capped_sum (ping spikes capped at 400 ms in averages, DATA-5; in place, D57). 10: frames_lone_wolf_near (3.5 m, Lone Wolf). 9: no deaths / respawns after the capture match is decided or the payload run is over. 8: the map's load-in spot (maps.LOAD_IN_SPOTS) is no longer a death, in-bounds time or track sample

CAPTURE_ROUNDS_TO_WIN = 2  # best of three: the round that makes it 2 decides the match
# Once a round is won nobody can be killed (user, 2026-11-11), and the recorded API data bears it out: `last_kill`
# changes 0.87 times a round in the 10 s before a round is won and practically never after it. What the app counts
# as a death is the player leaving the map, and that comes after the kill: 6.6 s after it (median; 95 % within
# 6.8 s, the killed player lies where they fell first). So:
# - a death up to KILL_SHOWS_S after a round is won is a kill from just before it, and counts;
# - after that, a player leaving the map was not killed. About 18.65 s after the round everybody still on it is
#   moved to the war room (8,388 such exits in 1,660 rounds: half between 18.65 and 18.72 s), which was counted as
#   3.7 to 5.2 deaths a round, about 7 % of all deaths on Dyson; a few leave by themselves earlier or later;
# - after a round that does not decide the match this lasts until ROUND_BACK_S: the first players are back on the
#   map 30.8 s after the round was won, and the next round is on. After the round that decides the match (or the
#   end of a payload run) it lasts to the end of the recording.
# The round's end is the round score in the API data going up (blue_round_score / orange_round_score), the end of
# a payload run its last checkpoint or the game timer reaching zero: no clock of the app's own.
KILL_SHOWS_S = 8.0
ROUND_BACK_S = 30.0

# Recordings from 2026-11-04 on carry the game's own record of the latest kill (Frame.last_kill). Where a replay has
# it, a death is a kill (user, 2026-11-11: "if the new data makes current / future matches more accurate, build
# this out"); older replays keep the estimate above, the only thing they have. Measured on 100 matches, 2,353 kills
# against 2,441 estimated deaths: 96 % of the kills had their estimated death, always 6.5 to 6.95 s later (median
# 6.67 s: the killed player lies where they fell, then is moved out); 3 % of the estimated deaths were no kill at
# all (somebody leaving the map another way), and 4 % of the kills had no estimated death (the recording ended
# first, or the exit was not seen).
# The record only says who was killed last, by whom and with what: the same player killed again by the same player
# with the same weapon leaves it unchanged, so that kill does not show (4 % of all deaths in those matches). Those
# are taken from the estimate: a player leaving the map with no kill of theirs KILL_TO_EXIT_S before, while the
# standing record names them, was killed again.
KILL_TO_EXIT_S = (6.0, 7.5)  # an exit this long after a kill of the same player is that kill
KILL_TO_EXIT_TYPICAL_S = 6.67

MAX_FRAME_GAP_S = 1.0  # cap per-frame time credit so a recording gap does not count as play time

# Top speeds taken out by hand (user, 2026-11-28: "can you remove these people"): (session id, user id). The two
# fastest flights on record, both in Dyson's entry tubes in one match (2023-07-17 01:32): Caprison- 42.1 m/s and
# Chroined 39.9, smooth runs from 0 to 45-53 m/s out of the tube ends at x = +-105. Tube runs as such still count
# (user chose these two only): 15 of the 22 Dyson top speeds of 30+ m/s in the newest 422 Dyson replays are one.
# The rest of their stats in that match stay. Their match just before, Fission 2023-07-17 01:25 (Caprison- 41.9,
# Chroined 37.8), went too (user, same day: "there speed on fission looks fake/cheating"), and so did 255hp's 33.8 in
# it: the same flight, 1-3 m beside Caprison-, the same speed-up across open space into the same wall.
# Lag, hidden by hand the same day (user chose this over a rule; the same lag elsewhere still counts):
# - longthegreat 35.4 (Combustion 2022-12-02 02:32): 0.5 m/s, a 0.67 s hole in the recording, then 60 m/s and in 0.1 s
#   11.5 m/s the other way. A launch inside a gap over TOP_SPEED_MAX_GAP_S is not seen by the launch rule.
# - Bree_Plays 33.2 (Dyson 2022-08-28 22:44) and Checkyour6 32.6 (Surge 2022-12-01 23:49): rubber-banding as ping jumps
#   to 170, the head snapping back and forth; the way travelled counts both ways, the straight line is 20.5 / 19.4 m.
# In the top 25 of the live list (2026-11-28) every other second covered its top speed in a straight line.
HIDDEN_TOP_SPEEDS = {
    ("6439ECE9-3B1E-48A9-A095-8E684642AE88", "5768612813157473"),  # Caprison-, Dyson
    ("6439ECE9-3B1E-48A9-A095-8E684642AE88", "3566203946796124"),  # Chroined, Dyson
    ("9EDD0D45-78A4-4785-9174-B6073C57CCAA", "5768612813157473"),  # Caprison-, Fission
    ("9EDD0D45-78A4-4785-9174-B6073C57CCAA", "3566203946796124"),  # Chroined, Fission
    ("9EDD0D45-78A4-4785-9174-B6073C57CCAA", "4650551985052108"),  # 255hp, Fission
    ("EC608911-CEA2-4373-96DB-3BCF1445FA09", "6418887628183184"),  # longthegreat, Combustion
    ("A7591FBC-4D6A-4D1A-AAFC-44D43C61FEA6", "2659289784148280"),  # Bree_Plays, Dyson
    ("869081BB-DDED-42C1-A063-F41EC9A3C62F", "1080726748697791"),  # Checkyour6, Surge
}


class _MatchEvents:
    """Round, payload-checkpoint and contest transitions."""

    def __init__(self, meta: ReplayMeta, events: list[EventRecord]):
        self.started_at = meta.started_at
        self.events = events
        self.prev: Frame | None = None

    def _event(self, frame: Frame, type_: str, team: str | None = None, data: dict | None = None) -> None:
        t_s = round((frame.timestamp - self.started_at).total_seconds(), 3)
        self.events.append(EventRecord(frame.index, t_s, type_, team=team, data=data))

    def add(self, frame: Frame) -> None:
        prev = self.prev
        self.prev = frame
        if prev is None:
            return
        scores = {"blue": frame.blue_round_score, "orange": frame.orange_round_score}
        for team, before in (("blue", prev.blue_round_score), ("orange", prev.orange_round_score)):
            if scores[team] > before:
                self._event(frame, "round_won", team, scores)
        if frame.payload and prev.payload and frame.payload.checkpoint > prev.payload.checkpoint:
            data = {"checkpoint": frame.payload.checkpoint, "time_left_s": prev.game_timer}
            self._event(frame, "payload_checkpoint", data=data)
        if frame.contested != prev.contested:
            self._event(frame, "contest_start" if frame.contested else "contest_end")


def _kill(frame: Frame, t_s: float):
    """(frame, seconds, killed user id, killer user id, weapon, where the killed player is) of the kill the frame's
    last_kill has just changed to. A player is named by name or as "playerid:<n>" (the slot in the low 16 bits);
    None when nobody in the frame answers to it."""
    everyone = frame.blue + frame.orange

    def who(text: str):
        if text.startswith("playerid:") and text[9:].isdigit():
            slot = int(text[9:]) & 0xFFFF
            return next((p for p in everyone if p.slot == slot), None)
        return next((p for p in everyone if p.name == text), None)

    killed, killer, weapon = frame.last_kill
    victim, by = who(killed), who(killer)
    spot = (victim.head_position[0], victim.head_position[2]) if victim else None
    return frame.index, round(t_s, 3), victim.user_id if victim else None, by.user_id if by else None, weapon, spot


def _deaths_from_kills(events: list[EventRecord], kills: list, players: dict) -> None:
    """Replace the estimated deaths (players leaving the map) by the game's kills (the comment at KILL_TO_EXIT_S):
    one death for every kill, where the killed player was, with the killer and the weapon; an estimated death stays
    only when it must be a kill the record could not show."""
    estimated = [e for e in events if e.type == "death_est"]
    deaths: list[EventRecord] = []
    for frame, t_s, victim, killer, weapon, spot in kills:
        if victim is None or victim not in players:
            continue  # nobody in that frame answers to the name: a player who dropped out of the match at that
            # very moment (the game writes a kill for it; 43 of 2,353 kills, 33 of them never came back). Not a death
        data = {"x": round(spot[0], 2), "z": round(spot[1], 2), "with": weapon}
        if killer:
            data["by"] = killer
        deaths.append(EventRecord(frame, t_s, "death_est", victim, players[victim].team, data))
    for e in estimated:
        mine = [t for _, t, victim, *_ in kills if victim == e.user_id]
        if any(KILL_TO_EXIT_S[0] <= e.t_s - t <= KILL_TO_EXIT_S[1] for t in mine):
            continue  # this exit is one of the kills above
        before = [victim for _, t, victim, *_ in kills if t <= e.t_s - KILL_TO_EXIT_TYPICAL_S]
        if before and before[-1] == e.user_id:  # the record still names them: killed again the same way
            deaths.append(EventRecord(e.frame, e.t_s, "death_est", e.user_id, e.team, {**(e.data or {}), "repeat": True}))
    events[:] = [e for e in events if e.type != "death_est"] + deaths
    events.sort(key=lambda e: e.frame)
    counts = Counter(e.user_id for e in deaths)
    for user_id, acc in players.items():
        acc.deaths = counts.get(user_id, 0)


def _capture_point_winner(last: Frame) -> str | None:
    if last.blue_round_score == last.orange_round_score:
        return None
    return "blue" if last.blue_round_score > last.orange_round_score else "orange"


@dataclass
class FramePass:
    """What the pass over the frames leaves for finish()."""

    last: Frame | None = None  # the last frame (backend/native.py: without its players)
    count: int = 0
    events: list[EventRecord] = field(default_factory=list)
    players: dict[str, PlayerAccumulator] = field(default_factory=dict)  # in the order they were first seen
    payload: PayloadAccumulator = field(default_factory=PayloadAccumulator)
    contested_s: float = 0.0
    capture_s: dict[str, float] = field(default_factory=lambda: {"blue": 0.0, "orange": 0.0})  # time each team's capture progress was rising
    point_s: dict[str, float] = field(default_factory=lambda: defaultdict(float))  # user id -> own time on the point while a round is played
    point_contested_s: dict[str, float] = field(default_factory=lambda: defaultdict(float))  # the contested part of it
    has_payload: bool = False
    # first frame after which nothing counts as play: players are moved out (fake deaths)
    capture_end: int | None = None
    payload_end: int | None = None
    end_s: float | None = None  # when that was, seconds into the match
    # A payload run is over at its last checkpoint, or when the attackers fail: the last frame a timer was running in.
    # Not the first time the game timer reaches zero (the rule until 2026-11-11): overtime follows while the
    # attackers hold on, and a checkpoint reached in it sets the timer to 120 s again and the run goes on. That rule
    # threw away every death after that moment: about a fifth of the kills in the API data of 50 recent matches.
    live_frame: int | None = None
    live_s: float | None = None
    kills: list[tuple[int, float, str | None, str | None, str, tuple[float, float] | None]] = field(default_factory=list)  # _kill, in order
    has_kills: bool = False  # the recording carries last_kill


def compute(meta: ReplayMeta, frames: Iterable[Frame], recorder=None, use_kills: bool = True) -> MatchStats:
    """`recorder` (backend.tracks.TrackRecorder) optionally collects 2 Hz position tracks. `use_kills=False`: deaths
    by the estimate even when the recording has the game's kill records (app/tools/check_deaths.py compares the two)."""
    return finish(meta, read_frames(meta, frames, recorder), use_kills)


def read_frames(meta: ReplayMeta, frames: Iterable[Frame], recorder=None) -> FramePass:
    name = map_name(meta.map_code)
    bounds = BOUNDS.get(name)
    load_in = LOAD_IN_SPOTS.get(name)
    spawns = SPAWN_CIRCLES.get(name)
    seen = FramePass()
    events, players, payload, kills = seen.events, seen.players, seen.payload, seen.kills
    match_events = _MatchEvents(meta, events)
    prev: Frame | None = None
    count = 0
    contested_s = 0.0
    capture_s = seen.capture_s
    zone = CAPTURE_ZONES.get(name)
    point_s, point_contested_s = seen.point_s, seen.point_contested_s
    points_moved_s = None  # when the capture progress last changed, seconds into the match
    has_payload = False
    capture_end = payload_end = end_s = live_frame = live_s = None
    standing: tuple[str, str, str] | None = None  # last_kill of the previous frame
    has_kills = False

    for frame in frames:
        dt = 0.0 if prev is None else min(max((frame.timestamp - prev.timestamp).total_seconds(), 0.0), MAX_FRAME_GAP_S)
        if frame.contested:
            contested_s += dt
        if prev is not None:
            for team, now_points, before in (("blue", frame.blue_points, prev.blue_points),
                                             ("orange", frame.orange_points, prev.orange_points)):
                if now_points is not None and before is not None and now_points > before:
                    capture_s[team] += dt
        if recorder is not None:
            recorder.add(frame)
        has_payload = has_payload or frame.payload is not None
        now_s = (frame.timestamp - meta.started_at).total_seconds()
        if zone is not None and prev is not None and frame.blue_points is not None and frame.orange_points is not None:
            if frame.blue_points != prev.blue_points or frame.orange_points != prev.orange_points:
                points_moved_s = now_s
            # a round is being played: progress moves (the owner's rises slowly with nobody there, user 2026-11-29) or the
            # point is contested, and no team is at 100 yet. Not the wait before a round, between rounds or after the match
            if (max(frame.blue_points, frame.orange_points) < POINT_ROUND_WON
                    and (frame.contested or (points_moved_s is not None and now_s - points_moved_s <= POINT_LIVE_S))):
                for p in (*frame.blue, *frame.orange):
                    if p.head_position != load_in and on_point(zone, p.head_position):  # not while loading in (Dyson: 1 m from the centre)
                        point_s[p.user_id] += dt
                        if frame.contested:
                            point_contested_s[p.user_id] += dt
        if capture_end is None and max(frame.blue_round_score, frame.orange_round_score) >= CAPTURE_ROUNDS_TO_WIN:
            capture_end = frame.index
            end_s = end_s if has_payload else now_s
        if payload_end is None and frame.payload is not None:
            if frame.payload.checkpoint >= FINAL_CHECKPOINT:
                payload_end = frame.index
                end_s = now_s
            elif (frame.game_timer or 0) > 0 or (frame.overtime_timer or 0) > 0:
                live_frame, live_s = frame.index, now_s  # the run is on: a timer is running
        match_events.add(frame)
        payload.add(frame, dt)
        if frame.last_kill is not None:
            if has_kills and frame.last_kill != standing and frame.last_kill[0]:
                kills.append(_kill(frame, now_s))
            has_kills, standing = True, frame.last_kill
        for team, own, other in (("blue", frame.blue, frame.orange), ("orange", frame.orange, frame.blue)):
            for p in own:
                acc = players.get(p.user_id)
                if acc is None:
                    acc = players[p.user_id] = PlayerAccumulator(p.user_id, bounds, meta.started_at, events, load_in, spawns)
                    if frame.index > 0:
                        acc.team = team
                        acc.event(frame, "player_join")
                acc.add(frame, team, p, dt, own, other)
        prev = frame
        count += 1

    seen.last, seen.count, seen.contested_s, seen.has_payload, seen.has_kills = prev, count, contested_s, has_payload, has_kills
    seen.capture_end, seen.payload_end, seen.end_s, seen.live_frame, seen.live_s = capture_end, payload_end, end_s, live_frame, live_s
    return seen


def finish(meta: ReplayMeta, seen: FramePass, use_kills: bool = True) -> MatchStats:
    """The stats of the match from what the pass over its frames left."""
    name = map_name(meta.map_code)
    last, events, players, payload, has_payload = seen.last, seen.events, seen.players, seen.payload, seen.has_payload
    capture_end, payload_end, end_s = seen.capture_end, seen.payload_end, seen.end_s
    live_frame, live_s, capture_s = seen.live_frame, seen.live_s, seen.capture_s
    if has_payload and payload_end is None and live_frame is not None and live_frame < last.index:
        payload_end, end_s = live_frame, live_s  # the timers stopped and the recording went on: the attackers failed
    for acc in players.values():
        if acc.last_frame < last.index:
            t_s = round((acc.last_seen - meta.started_at).total_seconds(), 3)
            events.append(EventRecord(acc.last_frame, t_s, "player_leave", acc.user_id, acc.team))
    events.sort(key=lambda e: e.frame)
    end_frame = payload_end if has_payload else capture_end
    breaks = [(e.frame, e.t_s) for e in events if e.type == "round_won" and e.data
              and max(e.data.values()) < CAPTURE_ROUNDS_TO_WIN]

    def not_killed(e: EventRecord) -> bool:
        """A death that is no kill: the player left the map after a round was over (the comment at KILL_SHOWS_S)."""
        if end_s is not None and e.frame > end_frame and e.t_s > end_s + KILL_SHOWS_S:
            return True
        return any(won_s + KILL_SHOWS_S < e.t_s <= won_s + ROUND_BACK_S for _, won_s in breaks)

    if end_frame is not None or breaks:
        late = Counter(e.user_id for e in events if e.type == "death_est" and not_killed(e))
        for user_id, n in late.items():
            players[user_id].deaths -= n
        # respawns after the match is over are the players being moved on, as before
        events[:] = [e for e in events if not ((e.type == "death_est" and not_killed(e))
                                                or (e.type == "respawn" and end_frame is not None and e.frame > end_frame))]
    if seen.has_kills and use_kills:
        _deaths_from_kills(events, seen.kills, players)

    duration_s = (last.timestamp - meta.started_at).total_seconds()
    mode = MAP_MODES.get(name) or ("payload" if has_payload else "capture_point")
    player_stats = [acc.result(last.timestamp) for acc in players.values()]
    for p in player_stats:
        p.payload_push_s, p.payload_block_s = payload.push_block(p.user_id)
        p.point_s, p.point_contested_s = round(seen.point_s.get(p.user_id, 0.0), 3), round(seen.point_contested_s.get(p.user_id, 0.0), 3)
        if (meta.session_id.upper(), p.user_id) in HIDDEN_TOP_SPEEDS:
            p.top_speed = 0.0
    return MatchStats(
        map=name,
        mode=mode,
        started_at=meta.started_at,
        ended_at=last.timestamp,
        duration_s=round(duration_s, 3),
        frame_count=seen.count,
        frame_rate_hz=round(seen.count / duration_s, 3) if duration_s > 0 else 0.0,
        blue_rounds=last.blue_round_score,
        orange_rounds=last.orange_round_score,
        final_blue_points=last.blue_points,
        final_orange_points=last.orange_points,
        final_payload_checkpoint=last.payload.checkpoint if last.payload else None,
        final_payload_distance=last.payload.distance if last.payload else None,
        contested_s=round(seen.contested_s, 3),
        blue_capture_s=round(capture_s["blue"], 3),
        orange_capture_s=round(capture_s["orange"], 3),
        winner=payload.winner(last) if mode == "payload" else _capture_point_winner(last),
        attacking_team=payload.attacking_team() if mode == "payload" else None,
        final_game_timer=last.game_timer,
        players=player_stats,
        events=events,
    )


__all__ = ["STATS_VERSION", "EventRecord", "FramePass", "MatchStats", "PlayerStats", "compute", "finish", "read_frames"]
