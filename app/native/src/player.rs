//! backend/stats/player.py PlayerAccumulator, line by line. What the rules mean is explained there; change both together.

use std::collections::VecDeque;

use crate::frames::{Player, Players};
use crate::pymath::{dist, dist_sq, norm, V3};
use crate::{Data, Event, Loadout, Rules, Unusual, TEAMS};

#[derive(Default)]
pub struct Accumulator {
    pub user_id: u64,
    pub name: String,
    pub slot: i64,
    pub number: i64,
    pub level: i64,
    pub team: usize,
    pub first_frame: i64,
    pub last_frame: i64,
    pub last_seen: i64,
    pub frames: i64,
    pub play_time_s: f64,
    pub team_frames: Vec<(usize, i64)>, // in the order the teams were first seen
    pub ping_sum: f64,
    pub ping_capped_sum: f64,
    pub ping_frames: i64,
    pub packet_loss_sum: f64,
    pub emote_count: i64,
    pub frames_in_bounds: i64,
    pub speed_sum: f64,
    pub top_speed: f64,
    pub frames_stopped: i64,
    pub frames_upside_down: i64,
    pub frames_near_mate: i64,
    pub frames_lone_wolf_near: i64,
    pub frames_near_enemy: i64,
    pub frames_left_arm: i64,
    pub frames_right_arm: i64,
    pub deaths: i64,
    pub loadouts: Vec<(Loadout, i64)>, // in the order they were first used
    // these four are kept apart from the accumulator in Python (payload.py, stats/__init__.py)
    pub near_while_attackers: [f64; 2], // seconds near the payload, per team
    pub near_while_defenders: [f64; 2],
    pub point_s: f64,
    pub point_contested_s: f64,
    emoting: bool,
    was_in_bounds: Option<bool>,
    last_in_bounds: V3,
    loadout: Option<Loadout>,
    window: VecDeque<(f64, f64, V3, V3)>, // time, speed, head, velocity
    window_m: f64,
    impossible_at: f64,
    recent: VecDeque<(f64, V3, f64)>, // time, head, speed
    launched: bool,
    last_head: Option<(f64, V3)>,
    still_at: Option<V3>,
    still_from: f64,
    still_sum: f64,
}

/// One moment: what a player's own frame needs to know of the rest.
pub struct Now<'a, 'b> {
    pub index: i64,
    pub micros: i64,
    pub t_s: f64,
    pub dt: f64,
    pub team: usize,
    pub me: usize, // position in teams[team]
    pub teams: &'a [Players<'b>; 2],
}

impl Accumulator {
    pub fn new(user_id: u64, team: usize) -> Self {
        Accumulator { user_id, team, first_frame: -1, last_frame: -1, impossible_at: f64::NEG_INFINITY, ..Default::default() }
    }

    pub fn event(&self, now: &Now, kind: &'static str, data: Data) -> Event {
        Event { frame: now.index, t_s: now.t_s, kind, user_id: Some(self.user_id), team: Some(TEAMS[self.team]), data }
    }

    pub fn add(&mut self, now: &Now, p: &Player, loadout: Loadout, r: &Rules, events: &mut Vec<Event>) -> Result<(), Unusual> {
        if self.first_frame < 0 {
            self.first_frame = now.index;
        }
        self.last_frame = now.index;
        self.last_seen = now.micros;
        self.frames += 1;
        self.play_time_s += now.dt;
        match self.team_frames.iter_mut().find(|t| t.0 == now.team) {
            Some(t) => t.1 += 1,
            None => self.team_frames.push((now.team, 1)),
        }
        self.team = now.team;
        if self.name != *p.name.0 {
            self.name = p.name.0.to_string();
        }
        (self.slot, self.number, self.level) = (p.playerid, p.number, p.level);
        self.packet_loss_sum += p.packetlossratio;
        if p.is_emote_playing && !self.emoting {
            self.emote_count += 1;
        }
        self.emoting = p.is_emote_playing;
        let ping = p.ping as f64;
        if ping < r.ping_placeholder {
            self.ping_sum += ping;
            self.ping_capped_sum += ping.min(r.ping_cap);
            self.ping_frames += 1;
        }

        let head = p.head.position;
        let loading_in = r.is_load_in(head); // parked at the load-in spot: neither in nor out
        let inside = !loading_in && r.in_bounds(head);
        if inside {
            if self.was_in_bounds == Some(false) {
                events.push(self.event(now, "respawn", Data::None));
            }
            self.last_in_bounds = head;
            self.add_in_bounds(now, p, loadout, r, events)?;
        } else {
            if self.was_in_bounds == Some(true) && !loading_in && !r.at_spawn(self.last_in_bounds) {
                self.deaths += 1;
                events.push(self.event(now, "death_est", Data::Spot(self.last_in_bounds[0], self.last_in_bounds[2])));
            }
            self.window.clear();
            self.window_m = 0.0;
            self.recent.clear();
            self.launched = false;
            self.still_at = None;
            self.last_head = None;
        }
        self.was_in_bounds = Some(inside);
        Ok(())
    }

    fn add_in_bounds(&mut self, now: &Now, p: &Player, loadout: Loadout, r: &Rules, events: &mut Vec<Event>) -> Result<(), Unusual> {
        self.frames_in_bounds += 1;
        if p.body.up[1] < 0.0 {
            self.frames_upside_down += 1;
        }
        let (t_s, head) = (now.t_s, p.head.position);
        let speed = norm(p.velocity);
        self.track_speed_sum(t_s, speed, head, r);
        if speed < r.stopped_speed {
            self.frames_stopped += 1;
        }
        self.track_launch(now, speed, head, r)?;
        let mut velocity = p.velocity;
        if let Some((before_s, before)) = self.last_head {
            let gap = t_s - before_s;
            if speed == 0.0 && 0.0 < gap && gap <= r.top_speed_max_gap_s {
                velocity = [(head[0] - before[0]) / gap, (head[1] - before[1]) / gap, (head[2] - before[2]) / gap];
            }
        }
        self.last_head = Some((t_s, head));
        self.track_top_speed(t_s, norm(velocity), head, velocity, r);

        match p.arm.text() {
            "Right" => self.frames_right_arm += 1,
            "Left" => self.frames_left_arm += 1,
            _ => {}
        }

        let mut closest = r.lone_wolf_distance_sq;
        for (i, o) in now.teams[now.team].iter().enumerate() {
            if i != now.me {
                closest = closest.min(dist_sq(head, o.head.position));
                if closest < r.near_distance_sq {
                    self.frames_near_mate += 1;
                    break;
                }
            }
        }
        if closest < r.lone_wolf_distance_sq {
            self.frames_lone_wolf_near += 1;
        }
        if now.teams[1 - now.team].iter().any(|o| dist_sq(head, o.head.position) < r.near_distance_sq) {
            self.frames_near_enemy += 1;
        }

        if loadout == [0; 3] {
            return Ok(()); // no loadout info (replays before ~2021 Q4)
        }
        match self.loadouts.iter_mut().find(|l| l.0 == loadout) {
            Some(l) => l.1 += 1,
            None => self.loadouts.push((loadout, 1)),
        }
        if self.loadout != Some(loadout) {
            self.loadout = Some(loadout);
            events.push(self.event(now, "loadout_change", Data::Loadout(loadout)));
        }
        Ok(())
    }

    fn track_speed_sum(&mut self, t_s: f64, speed: f64, head: V3, r: &Rules) {
        if self.still_at != Some(head) {
            (self.still_at, self.still_from, self.still_sum) = (Some(head), t_s, 0.0);
        } else if t_s - self.still_from >= r.frozen_s {
            self.speed_sum = f64::max(0.0, self.speed_sum - self.still_sum);
            self.still_sum = 0.0;
            return;
        }
        self.speed_sum += speed;
        self.still_sum += speed;
    }

    fn track_launch(&mut self, now: &Now, speed: f64, head: V3, r: &Rules) -> Result<(), Unusual> {
        let t_s = now.t_s;
        let recent = &mut self.recent;
        if let Some(last) = recent.back() {
            let gap = t_s - last.0;
            if !(0.0 <= gap && gap <= r.top_speed_max_gap_s) {
                recent.clear();
                self.launched = false;
            }
        }
        recent.push_back((t_s, head, speed));
        while recent.len() > 2 && recent[1].0 <= t_s - 3.0 * r.launch_step_s {
            recent.pop_front();
        }
        let n = recent.len();
        if n < 3 {
            return Ok(());
        }
        let (t1, h1, _) = recent[n - 2];
        if !self.launched && dist(h1, head) < r.launch_gain * (t_s - t1) {
            return Ok(()); // this frame is no fast move: nothing launched (the common case)
        }
        let a = (0..n - 1).rev().find(|&i| recent[i].0 <= t_s - r.launch_step_s / 2.0 + 1e-3).unwrap_or(0);
        let (ta, ha, _) = recent[a];
        if t_s == ta {
            return Err("frames at the same time"); // Python stops there with a division by zero
        }
        let speed_now = dist(ha, head) / (t_s - ta);
        if self.launched {
            self.launched = speed_now >= r.launch_spent;
        } else {
            let c = (0..=a).rev().find(|&i| recent[i].0 <= ta - r.launch_step_s + 1e-3).unwrap_or(0);
            if c == 0 {
                return Ok(());
            }
            let ((tb, hb, _), (tc, hc, _)) = (recent[0], recent[c]);
            if tc == tb {
                return Err("frames at the same time");
            }
            let mut before = dist(hb, hc) / (tc - tb);
            if (0..c).any(|i| recent[i].1 == recent[i + 1].1) {
                before = (0..=c).fold(before, |b, i| b.max(recent[i].2)); // stale: the velocity says what happened
            }
            if before < r.launch_from && speed_now - before >= r.launch_gain {
                let near = r.launch_near_m * r.launch_near_m;
                let partner = |team: usize, i: usize, o: &Player| {
                    (team, i) != (now.team, now.me)
                        && dist_sq(head, o.head.position) < near
                        && norm(o.velocity) >= r.launch_partner_speed
                };
                self.launched = !(0..2).any(|team| now.teams[team].iter().enumerate().any(|(i, o)| partner(team, i, o)));
            }
        }
        if self.launched {
            self.impossible_at = t_s;
        }
        Ok(())
    }

    fn track_top_speed(&mut self, t_s: f64, speed: f64, head: V3, velocity: V3, r: &Rules) {
        if speed > r.top_speed_impossible {
            self.impossible_at = t_s;
        }
        let window = &mut self.window;
        if let Some(&(t0, before, ..)) = window.back() {
            let gap = t_s - t0;
            if !(0.0 <= gap && gap <= r.top_speed_max_gap_s) {
                window.clear();
                self.window_m = 0.0;
            } else {
                self.window_m += (before + speed) / 2.0 * gap;
            }
        }
        window.push_back((t_s, speed, head, velocity));
        // keep the shortest run of samples that still spans the window
        while window.len() > 1 && window[1].0 <= t_s - r.top_speed_window_s {
            let (t0, before, ..) = window[0];
            window.pop_front();
            self.window_m -= (before + window[0].1) / 2.0 * (window[0].0 - t0);
        }
        let span = t_s - window[0].0;
        if span < r.top_speed_window_s || window[0].0 <= self.impossible_at {
            return;
        }
        if self.window_m > self.top_speed * span {
            self.top_speed = self.top_speed.max(self.window_m.min(self.travelled(span, r)) / span);
        }
    }

    fn travelled(&self, span: f64, r: &Rules) -> f64 {
        let (mut distance, mut travelled, mut d, mut leg) = (0.0, 0.0, [0.0; 3], 1i64);
        let (mut t0, mut v0, start, mut c0) = self.window[0];
        let (began, mut corner, mut head) = (t0, start, start);
        for &(t1, v1, h, c1) in self.window.iter().skip(1) {
            head = h;
            let half = (t1 - t0) / 2.0;
            distance += (v0 + v1) * half;
            for k in 0..3 {
                d[k] += (c0[k] + c1[k]) * half;
            }
            if t1 - began >= span * leg as f64 / r.top_speed_legs {
                travelled += dist(corner, head);
                corner = head;
                leg = ((t1 - began) / span * r.top_speed_legs) as i64 + 1;
            }
            (t0, v0, c0) = (t1, v1, c1);
        }
        travelled += dist(corner, head);
        let carried = [start[0] + d[0], start[1] + d[1], start[2] + d[2]];
        if dist(carried, head) <= r.top_speed_mismatch_m.max(r.top_speed_mismatch * distance) {
            travelled
        } else {
            0.0
        }
    }
}
