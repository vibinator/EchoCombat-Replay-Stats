//! The samples of backend/tracks.py (2 Hz) and backend/tracks3d.py (5 Hz). Python writes the headers and the files.

use std::collections::BTreeSet;
use std::f64::consts::PI;

use crate::frames::{Hand, Num, Obj, Players};
use crate::pymath::{round, V3};
use crate::{Loadout, Rules, Unusual};

/// Decimetres.
fn dm(v: f64) -> i16 {
    round(v * 10.0).clamp(-32767.0, 32767.0) as i16
}

fn slot(t_s: f64, hz: i64) -> i64 {
    (t_s * hz as f64) as i64
}

#[derive(Default)]
struct Track {
    user_id: u64,
    x: Vec<i16>,
    z: Vec<i16>,
    team: Vec<u8>,
    gear: [Vec<u16>; 3], // weapon, tacmod, ordnance: numbers of the codes, 0 = none
    flags: Vec<u8>,
}

impl Track {
    fn resize(&mut self, n: usize) {
        self.x.resize(n, 0);
        self.z.resize(n, 0);
        self.team.resize(n, 0);
        self.gear.iter_mut().for_each(|g| g.resize(n, 0));
        self.flags.resize(n, 0);
    }
}

#[derive(Default)]
pub struct Tracks {
    pub samples: i64,
    players: Vec<Track>,
    pub series: [Vec<Option<Num>>; 3], // blue points, orange points, payload distance
}

pub struct Packed {
    pub players: Vec<u64>,
    pub codes: [Vec<String>; 3],
    pub body: Vec<u8>,
}

impl Tracks {
    pub fn add(&mut self, t_s: f64, teams: &[Players; 2], gear: &[Vec<Loadout>; 2], values: [Option<Num>; 3], r: &Rules) {
        let at = slot(t_s, r.tracks_hz);
        if at < self.samples {
            return;
        }
        self.samples = at + 1;
        let (n, at) = (self.samples as usize, at as usize);
        self.players.iter_mut().for_each(|t| t.resize(n)); // gaps: absent
        for (values, value) in self.series.iter_mut().zip(values) {
            values.resize(n, None);
            values[at] = value;
        }
        for (team, players) in teams.iter().enumerate() {
            for (p, loadout) in players.iter().zip(&gear[team]) {
                let head = p.head.position;
                if r.is_load_in(head) {
                    continue;
                }
                let i = self.players.iter().position(|t| t.user_id == p.userid).unwrap_or_else(|| {
                    let mut t = Track { user_id: p.userid, ..Default::default() };
                    t.resize(n);
                    self.players.push(t);
                    self.players.len() - 1
                });
                let t = &mut self.players[i];
                (t.x[at], t.z[at], t.team[at]) = (dm(head[0]), dm(head[2]), team as u8 + 1);
                for k in 0..3 {
                    t.gear[k][at] = loadout[k];
                }
                t.flags[at] = (p.body.up[1] < 0.0) as u8;
            }
        }
    }

    pub fn pack(&self, names: &[String]) -> Result<Packed, Unusual> {
        let mut codes: [Vec<String>; 3] = Default::default();
        let mut place: [Vec<u8>; 3] = Default::default(); // number of a code -> its place in the header's list
        for k in 0..3 {
            let used = self.players.iter().flat_map(|t| &t.gear[k]).filter(|&&c| c != 0);
            let used: BTreeSet<&str> = used.map(|&c| names[c as usize].as_str()).collect();
            if used.len() > 255 {
                return Err("too many different items");
            }
            codes[k] = used.into_iter().map(str::to_owned).collect();
            place[k] = names.iter().map(|n| codes[k].iter().position(|c| c == n).map_or(255, |i| i as u8)).collect();
        }
        let mut body = Vec::with_capacity(self.players.len() * self.samples as usize * 9);
        for t in &self.players {
            t.x.iter().chain(&t.z).for_each(|v| body.extend(v.to_le_bytes()));
            body.extend(t.gear[0].iter().map(|&c| place[0][c as usize]));
            body.extend(&t.team);
            body.extend(t.gear[1].iter().map(|&c| place[1][c as usize]));
            body.extend(t.gear[2].iter().map(|&c| place[2][c as usize]));
            body.extend(&t.flags);
        }
        Ok(Packed { players: self.players.iter().map(|t| t.user_id).collect(), codes, body })
    }
}

/// An angle as 256 steps of a turn.
fn turn(angle: f64) -> u8 {
    round(angle / (2.0 * PI) * 256.0).rem_euclid(256.0) as u8
}

fn pitch(f: V3) -> i8 {
    round(f[1].clamp(-1.0, 1.0).asin() * (180.0 / PI)).clamp(-90.0, 90.0) as i8
}

fn roll(forward: V3, up: V3) -> u8 {
    let [fx, fy, fz] = forward;
    let n = (fx * fx + fy * fy + fz * fz).sqrt();
    if n < 1e-6 {
        return 0;
    }
    let (fx, fy, fz) = (fx / n, fy / n, fz / n);
    let (rx, ry, rz) = (-fy * fx, 1.0 - fy * fy, -fy * fz);
    let rn = (rx * rx + ry * ry + rz * rz).sqrt();
    if rn < 0.05 {
        return 0;
    }
    let (rx, ry, rz) = (rx / rn, ry / rn, rz / rn);
    let [ux, uy, uz] = up;
    let d = ux * fx + uy * fy + uz * fz;
    let (ux, uy, uz) = (ux - d * fx, uy - d * fy, uz - d * fz);
    let un = (ux * ux + uy * uy + uz * uz).sqrt();
    if un < 1e-6 {
        return 0;
    }
    let (ux, uy, uz) = (ux / un, uy / un, uz / un);
    let (cx, cy, cz) = (ry * uz - rz * uy, rz * ux - rx * uz, rx * uy - ry * ux);
    turn((cx * fx + cy * fy + cz * fz).atan2(rx * ux + ry * uy + rz * uz))
}

#[derive(Default)]
struct Track3 {
    user_id: u64,
    place: [Vec<i16>; 3],
    yaw: Vec<u8>,
    pitch: Vec<i8>,
    team: Vec<u8>,
    hands: [Vec<i8>; 6],
    roll: Vec<u8>,
}

impl Track3 {
    fn resize(&mut self, n: usize) {
        self.place.iter_mut().for_each(|v| v.resize(n, 0));
        self.yaw.resize(n, 0);
        self.pitch.resize(n, 0);
        self.team.resize(n, 0);
        self.hands.iter_mut().for_each(|v| v.resize(n, 0));
        self.roll.resize(n, 0);
    }
}

#[derive(Default)]
pub struct Tracks3 {
    pub samples: i64,
    players: Vec<Track3>,
    pub payload: Vec<Option<V3>>,
}

impl Tracks3 {
    pub fn add(&mut self, t_s: f64, teams: &[Players; 2], payload: Option<V3>, r: &Rules) {
        let at = slot(t_s, r.tracks3d_hz);
        if at < self.samples {
            return;
        }
        self.samples = at + 1;
        let (n, at) = (self.samples as usize, at as usize);
        self.players.iter_mut().for_each(|t| t.resize(n));
        self.payload.resize(n, None);
        self.payload[at] = payload;
        for (team, players) in teams.iter().enumerate() {
            for p in players {
                let head = p.head.position;
                if r.is_load_in(head) {
                    continue;
                }
                let i = self.players.iter().position(|t| t.user_id == p.userid).unwrap_or_else(|| {
                    let mut t = Track3 { user_id: p.userid, ..Default::default() };
                    t.resize(n);
                    self.players.push(t);
                    self.players.len() - 1
                });
                let t = &mut self.players[i];
                let hand = |h: &Option<Obj<Hand>>| h.as_ref().and_then(|h| h.pos).unwrap_or(head);
                let hands = [hand(&p.lhand), hand(&p.rhand)];
                for k in 0..6 {
                    t.hands[k][at] = round((hands[k / 3][k % 3] - head[k % 3]) / r.hand_step_m).clamp(-127.0, 127.0) as i8;
                }
                for k in 0..3 {
                    t.place[k][at] = dm(head[k]);
                }
                let forward = p.head.forward.unwrap_or([0.0, 0.0, 1.0]);
                t.yaw[at] = turn(forward[0].atan2(forward[2]));
                t.pitch[at] = pitch(forward);
                t.roll[at] = roll(forward, p.head.up.unwrap_or([0.0, 1.0, 0.0]));
                t.team[at] = team as u8 + 1;
            }
        }
    }

    pub fn pack(&self) -> (Vec<u64>, Vec<u8>) {
        let mut body = Vec::with_capacity(self.players.len() * self.samples as usize * 16);
        for t in &self.players {
            t.place.iter().flatten().for_each(|v| body.extend(v.to_le_bytes()));
            body.extend(&t.yaw);
            body.extend(t.pitch.iter().map(|&v| v as u8));
            body.extend(&t.team);
            body.extend(t.hands.iter().flatten().map(|&v| v as u8));
            body.extend(&t.roll);
        }
        (self.players.iter().map(|t| t.user_id).collect(), body)
    }
}
