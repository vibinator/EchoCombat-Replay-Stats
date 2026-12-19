//! echostats_native: one pass over a clean replay file, the per-frame part of parser + backend/stats + the position tracks.
//! backend/native.py calls it and turns the raw counters into the objects the Python pass leaves; every rule's number
//! comes from Python (Rules), and whatever is unusual about a file is left to Python (`Unusual`). See README.md.

mod frames;
mod heat;
mod player;
mod pymath;
mod tracks;

use std::collections::HashMap;
use std::fs::File;
use std::io::{BufRead, BufReader, Read, Seek};
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::path::PathBuf;

use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict};

use frames::{Frame, Num, Obj, Slot};
use player::{Accumulator, Now};
use pymath::{dist, V3};

/// The versions of the Python code this is a copy of (stats.STATS_VERSION, parser.PARSER_VERSION). backend/native.py only
/// uses the module when they are the same: after a rule changed in Python only, every replay is simply read by Python.
const STATS_VERSION: &str = "24";
const PARSER_VERSION: &str = "3";
/// backend/heatmaps.py HEAT_RULES: how a path becomes cells
const HEAT_RULES: u32 = 1;

pub const TEAMS: [&str; 2] = ["blue", "orange"];
const DAY: i64 = 86_400_000_000; // microseconds
const READ_CHUNK: usize = 1024 * 1024; // few large reads: the replays live on a network share

/// Why a file is left to Python.
pub type Unusual = &'static str;
/// Numbers of the weapon, tac mod and ordnance codes; 0 = ""
pub type Loadout = [u16; 3];

/// The numbers behind the rules, from the Python modules (native.py).
#[derive(FromPyObject)]
#[pyo3(from_item_all)]
pub struct Rules {
    started_at: i64,
    max_bytes: u64,
    bounds: Option<(f64, f64, f64, f64)>,
    load_in: Option<(f64, f64, f64)>,
    spawns: Vec<(f64, f64, f64)>,
    zone: Option<(f64, f64, f64, f64, f64)>,
    hex_codes: HashMap<String, String>,
    max_frame_gap_s: f64,
    point_live_s: f64,
    point_round_won: f64,
    capture_rounds_to_win: i64,
    final_checkpoint: i64,
    on_payload_radius_m: f64,
    ping_placeholder: f64,
    ping_cap: f64,
    near_distance_sq: f64,
    lone_wolf_distance_sq: f64,
    stopped_speed: f64,
    top_speed_window_s: f64,
    top_speed_legs: f64,
    top_speed_mismatch: f64,
    top_speed_mismatch_m: f64,
    top_speed_max_gap_s: f64,
    top_speed_impossible: f64,
    launch_step_s: f64,
    launch_from: f64,
    launch_gain: f64,
    launch_near_m: f64,
    launch_partner_speed: f64,
    launch_spent: f64,
    frozen_s: f64,
    tracks_hz: i64,
    tracks3d_hz: i64,
    hand_step_m: f64,
}

impl Rules {
    pub fn is_load_in(&self, p: V3) -> bool {
        self.load_in.is_some_and(|(x, y, z)| p == [x, y, z])
    }

    pub fn in_bounds(&self, p: V3) -> bool {
        self.bounds.is_none_or(|(x0, x1, z0, z1)| x0 <= p[0] && p[0] <= x1 && z0 <= p[2] && p[2] <= z1)
    }

    pub fn at_spawn(&self, p: V3) -> bool {
        self.spawns.iter().any(|&(x, z, radius)| (p[0] - x) * (p[0] - x) + (p[2] - z) * (p[2] - z) <= radius * radius)
    }

    fn on_point(&self, p: V3) -> bool {
        self.zone.is_some_and(|(x, z, radius, low, high)| {
            low <= p[1] && p[1] <= high && (p[0] - x) * (p[0] - x) + (p[2] - z) * (p[2] - z) <= radius * radius
        })
    }
}

pub enum Data {
    None,
    Spot(f64, f64),
    Loadout(Loadout),
    Rounds(i64, i64),
    Checkpoint(i64, Option<Num>),
}

pub struct Event {
    frame: i64,
    t_s: f64,
    kind: &'static str,
    user_id: Option<u64>,
    team: Option<&'static str>,
    data: Data,
}

struct Kill {
    frame: i64,
    t_s: f64,
    victim: Option<u64>,
    killer: Option<u64>,
    weapon: String,
    spot: Option<(f64, f64)>,
}

/// What the next frame (and the end) needs of a frame.
struct Last {
    index: i64,
    micros: i64,
    rounds: [i64; 2],
    points: [Option<Num>; 2],
    contested: bool,
    payload: Option<(i64, Num)>, // checkpoint, distance
    game_timer: Option<Num>,
}

#[derive(Default)]
struct Pass {
    count: i64,
    last: Option<Last>,
    players: Vec<Accumulator>,
    events: Vec<Event>,
    kills: Vec<Kill>,
    standing: Option<[String; 3]>, // last_kill of the frame before
    has_kills: bool,
    contested_s: f64,
    capture_s: [f64; 2],
    points_moved_s: Option<f64>,
    has_payload: bool,
    capture_end: Option<i64>,
    payload_end: Option<i64>,
    end_s: Option<f64>,
    live: Option<(i64, f64)>,
    attacker_presence: Vec<(usize, i64)>, // in the order the teams were first seen
    codes: Vec<String>,
    code_of: HashMap<String, u16>, // as written in the replay -> its place in `codes`
    tracks: tracks::Tracks,
    tracks3d: tracks::Tracks3,
}

impl Pass {
    /// parser.frames.gear_code, as a number.
    fn code(&mut self, text: &str, r: &Rules) -> Result<u16, Unusual> {
        if text.is_empty() {
            return Ok(0);
        }
        if let Some(&n) = self.code_of.get(text) {
            return Ok(n);
        }
        if !text.is_ascii() {
            return Err("odd item code");
        }
        let mut name = text.to_owned();
        if text.len() >= 2 && text[..2].eq_ignore_ascii_case("0x") {
            if let Some(known) = r.hex_codes.get(&format!("0x{}", text[2..].to_ascii_uppercase())) {
                name = known.clone();
            }
        }
        let place = self.codes.iter().position(|c| *c == name).unwrap_or_else(|| {
            self.codes.push(name);
            self.codes.len() - 1
        });
        if place > 2000 {
            return Err("too many different items");
        }
        self.code_of.insert(text.to_owned(), place as u16);
        Ok(place as u16)
    }

    /// The loop body of stats.compute(), and the recorders' add(). `stats` false: only the 3D tracks.
    fn add(&mut self, micros: i64, f: &Frame, r: &Rules, stats: bool) -> Result<(), Unusual> {
        let index = self.count;
        let teams = &f.teams.0;
        let now_s = (micros - r.started_at) as f64 / 1e6;
        let points = [f.blue_points, f.orange_points];
        let (game_timer, overtime_timer) = f.timers.as_ref().map_or((None, None), |t| (t.game_timer, t.overtime_timer));
        let now = Last {
            index,
            micros,
            rounds: [f.blue_round_score, f.orange_round_score],
            points,
            contested: f.contested,
            payload: f.payload.as_ref().map(|p| (p.checkpoint, p.distance)),
            game_timer,
        };
        self.count += 1;
        let prev = self.last.take();
        self.tracks3d.add(now_s, teams, f.payload.as_ref().map(|p| p.pos), r);
        if !stats {
            self.last = Some(now);
            return Ok(());
        }

        let mut gear: [Vec<Loadout>; 2] = Default::default();
        for (players, gear) in teams.iter().zip(&mut gear) {
            for p in players {
                gear.push([self.code(p.weapon.text(), r)?, self.code(p.tacmod.or(&p.ability), r)?, self.code(p.ordnance.or(&p.grenade), r)?]);
            }
        }
        let dt = prev.as_ref().map_or(0.0, |p| ((micros - p.micros) as f64 / 1e6).max(0.0).min(r.max_frame_gap_s));
        if f.contested {
            self.contested_s += dt;
        }
        if let Some(p) = &prev {
            for t in 0..2 {
                if let (Some(value), Some(before)) = (points[t], p.points[t]) {
                    if value.f() > before.f() {
                        self.capture_s[t] += dt;
                    }
                }
            }
        }
        self.tracks.add(now_s, teams, &gear, [points[0], points[1], f.payload.as_ref().map(|p| p.distance)], r);
        self.has_payload |= f.payload.is_some();

        let mut round_on = false; // a round is being played: time on the point counts
        if let (Some(_), Some(p), [Some(blue), Some(orange)]) = (r.zone, &prev, points) {
            let moved = |a: Num, b: Option<Num>| b.is_none_or(|b| a.f() != b.f());
            if moved(blue, p.points[0]) || moved(orange, p.points[1]) {
                self.points_moved_s = Some(now_s);
            }
            let lately = self.points_moved_s.is_some_and(|at| now_s - at <= r.point_live_s);
            round_on = blue.f().max(orange.f()) < r.point_round_won && (f.contested || lately);
        }
        if self.capture_end.is_none() && f.blue_round_score.max(f.orange_round_score) >= r.capture_rounds_to_win {
            self.capture_end = Some(index);
            if !self.has_payload {
                self.end_s = Some(now_s);
            }
        }
        if let (None, Some(pl)) = (self.payload_end, &f.payload) {
            let running = |t: Option<Num>| t.is_some_and(|t| t.f() > 0.0);
            if pl.checkpoint >= r.final_checkpoint {
                self.payload_end = Some(index);
                self.end_s = Some(now_s);
            } else if running(game_timer) || running(overtime_timer) {
                self.live = Some((index, now_s));
            }
        }
        if let Some(p) = &prev {
            self.match_events(&now, p, now_s);
        }
        if let Some(kill) = &f.last_kill {
            self.kill(kill, f, index, now_s);
        }
        for team in 0..2 {
            for (me, p) in teams[team].iter().enumerate() {
                let moment = Now { index, micros, t_s: now_s, dt, team, me, teams };
                let i = self.players.iter().position(|a| a.user_id == p.userid).unwrap_or_else(|| {
                    let new = Accumulator::new(p.userid, team);
                    if index > 0 {
                        self.events.push(new.event(&moment, "player_join", Data::None));
                    }
                    self.players.push(new);
                    self.players.len() - 1
                });
                let a = &mut self.players[i];
                a.add(&moment, p, gear[team][me], r, &mut self.events)?;
                let head = p.head.position;
                if round_on && !r.is_load_in(head) && r.on_point(head) {
                    a.point_s += dt;
                    if f.contested {
                        a.point_contested_s += dt;
                    }
                }
                // payload.py PayloadAccumulator.add
                if let Some(pl) = f.payload.as_ref().filter(|pl| pl.attackers != 0 || pl.defenders != 0) {
                    if dist(head, pl.pos) < r.on_payload_radius_m {
                        if pl.attackers != 0 {
                            a.near_while_attackers[team] += dt;
                            if pl.defenders == 0 {
                                match self.attacker_presence.iter_mut().find(|t| t.0 == team) {
                                    Some(t) => t.1 += 1,
                                    None => self.attacker_presence.push((team, 1)),
                                }
                            }
                        }
                        if pl.defenders != 0 {
                            a.near_while_defenders[team] += dt;
                        }
                    }
                }
            }
        }
        self.last = Some(now);
        Ok(())
    }

    /// stats._MatchEvents
    fn match_events(&mut self, now: &Last, prev: &Last, t_s: f64) {
        let mut push = |kind, team, data| self.events.push(Event { frame: now.index, t_s, kind, user_id: None, team, data });
        for t in 0..2 {
            if now.rounds[t] > prev.rounds[t] {
                push("round_won", Some(TEAMS[t]), Data::Rounds(now.rounds[0], now.rounds[1]));
            }
        }
        if let (Some(p), Some(before)) = (now.payload, prev.payload) {
            if p.0 > before.0 {
                push("payload_checkpoint", None, Data::Checkpoint(p.0, prev.game_timer));
            }
        }
        if now.contested != prev.contested {
            push(if now.contested { "contest_start" } else { "contest_end" }, None, Data::None);
        }
    }

    /// stats._kill, when the game's record of the latest kill has changed
    fn kill(&mut self, kill: &frames::LastKill, f: &Frame, index: i64, t_s: f64) {
        let names = [&kill.killed, &kill.killer, &kill.killed_with].map(Slot::text);
        let changed = self.standing.as_ref().is_none_or(|s| s.iter().zip(names).any(|(a, b)| a != b));
        if self.has_kills && changed && !names[0].is_empty() {
            let who = |text: &str| {
                let number = text.strip_prefix("playerid:").filter(|n| !n.is_empty() && n.bytes().all(|c| c.is_ascii_digit()));
                // the low 16 bits of a number of any length
                let slot = number.map(|n| n.bytes().fold(0u64, |v, c| (v * 10 + (c - b'0') as u64) & 0xFFFF) as i64);
                f.teams.0.iter().flatten().find(|p| slot.map_or_else(|| p.name.0 == text, |s| p.playerid == s))
            };
            let (victim, by) = (who(names[0]), who(names[1]));
            self.kills.push(Kill {
                frame: index,
                t_s,
                victim: victim.map(|p| p.userid),
                killer: by.map(|p| p.userid),
                weapon: names[2].to_owned(),
                spot: victim.map(|p| (p.head.position[0], p.head.position[2])),
            });
        }
        self.has_kills = true;
        if changed {
            self.standing = Some(names.map(str::to_owned));
        }
    }
}

fn read(input: impl Read, r: &Rules, stats: bool) -> Result<Pass, Unusual> {
    let mut input = BufReader::with_capacity(READ_CHUNK, input);
    let mut pass = Pass { codes: vec![String::new()], ..Default::default() };
    let (mut line, mut total, mut before) = (Vec::new(), 0u64, None::<i64>);
    loop {
        line.clear();
        if input.read_until(b'\n', &mut line).map_err(|_| "could not be read")? == 0 {
            break;
        }
        total += line.len() as u64;
        if total > r.max_bytes {
            return Err("too big");
        }
        if line.iter().all(|c| matches!(c, b' ' | b'\t' | b'\n' | b'\r' | 0x0b | 0x0c)) {
            continue;
        }
        let mut parts = line.split(|&c| c == b'\t'); // <stamp> <frame> [<bones>, not read]
        let micros = parts.next().and_then(frames::timestamp).ok_or("unusual timestamp")?;
        let body = std::str::from_utf8(parts.next().ok_or("unreadable line")?).map_err(|_| "unreadable line")?;
        // a step of about an hour can be a daylight-saving change (parser.reader.ClockJumps)
        if before.is_some_and(|b| ((micros - b).abs() - 3_600_000_000).abs() <= 120_000_000) {
            return Err("clock jump");
        }
        if micros < r.started_at {
            return Err("a frame from before the start");
        }
        if micros - r.started_at > DAY {
            return Err("longer than a day"); // a clock put right: the tracks would be filled up for all that time
        }
        before = Some(micros);
        let frame: Obj<Frame> = serde_json::from_str(body).map_err(|_| "unusual or unreadable line")?;
        pass.add(micros, &frame, r, stats)?;
    }
    if pass.count < 2 {
        return Err("too short");
    }
    Ok(pass)
}

fn open(path: PathBuf, r: &Rules, stats: bool) -> Result<Pass, Unusual> {
    let mut file = File::open(path).map_err(|_| "could not be opened")?;
    let mut magic = [0u8; 4];
    let zipped = file.read_exact(&mut magic).is_ok() && &magic == b"PK\x03\x04";
    file.rewind().map_err(|_| "could not be read")?;
    if !zipped {
        return read(file, r, stats);
    }
    let mut zip = zip::ZipArchive::new(BufReader::with_capacity(READ_CHUNK, file)).map_err(|_| "damaged zip")?;
    for i in 0..zip.len() {
        let entry = zip.by_index(i).map_err(|_| "damaged zip")?;
        if entry.name().is_ok_and(|n| n.to_lowercase().ends_with(".echoreplay")) {
            return if entry.size() > r.max_bytes { Err("too big") } else { read(entry, r, stats) };
        }
    }
    Err("no replay in the zip")
}

fn to_python(py: Python<'_>, pass: Pass, stats: bool) -> PyResult<Result<Bound<'_, PyDict>, Unusual>> {
    let out = PyDict::new(py);
    let ids = |v: Vec<u64>| v.into_iter().map(|u| u.to_string()).collect::<Vec<_>>();
    let (players, body) = pass.tracks3d.pack();
    out.set_item("tracks3d", (pass.tracks3d.samples, ids(players), pass.tracks3d.payload.clone(), PyBytes::new(py, &body)))?;
    out.set_item("count", pass.count)?;
    if !stats {
        return Ok(Ok(out));
    }
    let packed = match pass.tracks.pack(&pass.codes) {
        Ok(packed) => packed,
        Err(why) => return Ok(Err(why)),
    };
    let series = PyDict::new(py);
    for (name, values) in ["blue_points", "orange_points", "payload_distance"].iter().zip(&pass.tracks.series) {
        series.set_item(name, values.clone())?;
    }
    out.set_item("tracks", (pass.tracks.samples, packed.codes, ids(packed.players), series, PyBytes::new(py, &packed.body)))?;
    let last = pass.last.as_ref().expect("two frames at least");
    out.set_item("last", (last.index, last.micros, last.rounds, last.points, last.payload, last.game_timer))?;
    out.set_item("contested_s", pass.contested_s)?;
    out.set_item("capture_s", pass.capture_s)?;
    out.set_item("has_payload", pass.has_payload)?;
    out.set_item("has_kills", pass.has_kills)?;
    out.set_item("capture_end", pass.capture_end)?;
    out.set_item("payload_end", pass.payload_end)?;
    out.set_item("end_s", pass.end_s)?;
    out.set_item("live", pass.live)?;
    out.set_item("attacker_presence", pass.attacker_presence.iter().map(|&(t, n)| (TEAMS[t], n)).collect::<Vec<_>>())?;
    let gear = |l: Loadout| l.map(|c| pass.codes[c as usize].as_str());
    let mut events = Vec::with_capacity(pass.events.len());
    for e in &pass.events {
        let data = match &e.data {
            Data::None => None,
            Data::Spot(x, z) => Some((*x, *z).into_pyobject(py)?.into_any()),
            Data::Loadout(l) => Some(gear(*l).into_pyobject(py)?.into_any()),
            Data::Rounds(blue, orange) => Some((*blue, *orange).into_pyobject(py)?.into_any()),
            Data::Checkpoint(n, timer) => Some((*n, *timer).into_pyobject(py)?.into_any()),
        };
        events.push((e.frame, e.t_s, e.kind, e.user_id.map(|u| u.to_string()), e.team, data));
    }
    out.set_item("events", events)?;
    let id = |u: Option<u64>| u.map(|u| u.to_string());
    let kills = pass.kills.iter().map(|k| (k.frame, k.t_s, id(k.victim), id(k.killer), k.weapon.as_str(), k.spot));
    out.set_item("kills", kills.collect::<Vec<_>>())?;
    let mut players = Vec::with_capacity(pass.players.len());
    for a in &pass.players {
        let d = PyDict::new(py);
        macro_rules! same {
            ($($name:ident),*) => { $(d.set_item(stringify!($name), a.$name.clone())?;)* };
        }
        same!(
            name, slot, number, level, first_frame, last_frame, last_seen, frames, play_time_s, ping_sum, ping_capped_sum,
            ping_frames, packet_loss_sum, emote_count, frames_in_bounds, speed_sum, top_speed, frames_stopped, frames_upside_down,
            frames_near_mate, frames_lone_wolf_near, frames_near_enemy, frames_left_arm, frames_right_arm, deaths,
            near_while_attackers, near_while_defenders, point_s, point_contested_s
        );
        d.set_item("user_id", a.user_id.to_string())?;
        d.set_item("team", TEAMS[a.team])?;
        d.set_item("team_frames", a.team_frames.iter().map(|&(t, n)| (TEAMS[t], n)).collect::<Vec<_>>())?;
        d.set_item("loadouts", a.loadouts.iter().map(|&(l, n)| (gear(l), n)).collect::<Vec<_>>())?;
        players.push(d);
    }
    out.set_item("players", players)?;
    Ok(Ok(out))
}

/// One pass over the replay at `path`: (result, None), or (None, why) when the file is for Python to read. `stats` False:
/// only the 3D tracks.
#[pyfunction]
fn run(py: Python<'_>, path: PathBuf, rules: Rules, stats: bool) -> PyResult<(Option<Bound<'_, PyDict>>, Option<String>)> {
    let pass = py.detach(|| catch_unwind(AssertUnwindSafe(|| open(path, &rules, stats))).unwrap_or(Err("the native reader failed")));
    let done = match pass {
        Ok(pass) => to_python(py, pass, stats)?,
        Err(why) => Err(why),
    };
    Ok(match done {
        Ok(out) => (Some(out), None),
        Err(why) => (None, Some(why.to_owned())),
    })
}

/// math.hypot of three numbers as this module works it out (the tests compare it with Python's).
#[pyfunction]
fn norm(x: f64, y: f64, z: f64) -> f64 {
    pymath::norm([x, y, z])
}

#[pymodule]
fn echostats_native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("STATS_VERSION", STATS_VERSION)?;
    m.add("PARSER_VERSION", PARSER_VERSION)?;
    m.add("HEAT_RULES", HEAT_RULES)?;
    m.add_function(wrap_pyfunction!(run, m)?)?;
    m.add_function(wrap_pyfunction!(heat::heat_cells, m)?)?;
    m.add_function(wrap_pyfunction!(norm, m)?)
}
