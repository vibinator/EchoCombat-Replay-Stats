//! One line of a replay -> a frame. The same fields as app/parser/frames.py, but strict: anything that is not exactly as
//! expected is an error, and an error means "let Python read this file" (it knows every old and damaged variant).

use std::borrow::Cow;
use std::fmt;
use std::marker::PhantomData;
use std::ops::Deref;

use pyo3::IntoPyObject;
use serde::de::value::MapAccessDeserializer;
use serde::de::{self, Deserializer, IgnoredAny, MapAccess, SeqAccess, Visitor};
use serde::Deserialize;

use crate::pymath::V3;

/// A JSON number that stays what it was: Python keeps 0 and 0.0 apart, and both are stored.
#[derive(Clone, Copy, Debug, IntoPyObject)]
pub enum Num {
    I(i64),
    F(f64),
}

impl Num {
    pub fn f(self) -> f64 {
        match self {
            Num::I(i) => i as f64,
            Num::F(f) => f,
        }
    }
}

impl<'de> Deserialize<'de> for Num {
    fn deserialize<D: Deserializer<'de>>(d: D) -> Result<Self, D::Error> {
        struct V;
        impl Visitor<'_> for V {
            type Value = Num;
            fn expecting(&self, f: &mut fmt::Formatter) -> fmt::Result {
                f.write_str("a number")
            }
            fn visit_i64<E: de::Error>(self, v: i64) -> Result<Num, E> {
                Ok(Num::I(v))
            }
            fn visit_u64<E: de::Error>(self, v: u64) -> Result<Num, E> {
                i64::try_from(v).map(Num::I).map_err(|_| E::custom("number too big"))
            }
            fn visit_f64<E: de::Error>(self, v: f64) -> Result<Num, E> {
                if v == 0.0 && v.is_sign_negative() {
                    return Err(E::custom("-0 or -0.0")); // an int or a float to Python; not told apart here
                }
                Ok(Num::F(v))
            }
        }
        d.deserialize_any(V)
    }
}

/// A string; null is an error.
#[derive(Debug, Default)]
pub struct Text<'a>(pub Cow<'a, str>);

/// `d.get(key, ...)` of something that should be a string: missing and null are different things (TacMod / Ability).
#[derive(Debug, Default)]
pub enum Slot<'a> {
    #[default]
    Missing,
    Null,
    Str(Cow<'a, str>),
}

impl<'a> Slot<'a> {
    /// This one, or the older API's name for it when this one is not there at all.
    pub fn or<'b>(&'b self, older: &'b Slot<'a>) -> &'b str {
        match self {
            Slot::Missing => older.text(),
            _ => self.text(),
        }
    }

    pub fn text(&self) -> &str {
        match self {
            Slot::Str(s) => s,
            _ => "",
        }
    }
}

struct TextVisitor {
    null: bool, // null allowed
}

impl<'de> Visitor<'de> for TextVisitor {
    type Value = Option<Cow<'de, str>>;
    fn expecting(&self, f: &mut fmt::Formatter) -> fmt::Result {
        f.write_str("a string")
    }
    fn visit_borrowed_str<E: de::Error>(self, v: &'de str) -> Result<Self::Value, E> {
        Ok(Some(Cow::Borrowed(v)))
    }
    fn visit_str<E: de::Error>(self, v: &str) -> Result<Self::Value, E> {
        Ok(Some(Cow::Owned(v.to_owned())))
    }
    fn visit_unit<E: de::Error>(self) -> Result<Self::Value, E> {
        if self.null {
            Ok(None)
        } else {
            Err(E::custom("null where a string belongs"))
        }
    }
}

impl<'de: 'a, 'a> Deserialize<'de> for Text<'a> {
    fn deserialize<D: Deserializer<'de>>(d: D) -> Result<Self, D::Error> {
        Ok(Text(d.deserialize_any(TextVisitor { null: false })?.unwrap_or_default()))
    }
}

impl<'de: 'a, 'a> Deserialize<'de> for Slot<'a> {
    fn deserialize<D: Deserializer<'de>>(d: D) -> Result<Self, D::Error> {
        Ok(d.deserialize_any(TextVisitor { null: true })?.map_or(Slot::Null, Slot::Str))
    }
}

/// A struct read from a JSON object and nothing else: serde would take a list of the fields' values as well ([] for a struct
/// whose fields may all be missing), which Python does not.
pub struct Obj<T>(T);

impl<T> Deref for Obj<T> {
    type Target = T;
    fn deref(&self) -> &T {
        &self.0
    }
}

impl<'de, T: Deserialize<'de>> Deserialize<'de> for Obj<T> {
    fn deserialize<D: Deserializer<'de>>(d: D) -> Result<Self, D::Error> {
        struct V<T>(PhantomData<T>);
        impl<'de, T: Deserialize<'de>> Visitor<'de> for V<T> {
            type Value = Obj<T>;
            fn expecting(&self, f: &mut fmt::Formatter) -> fmt::Result {
                f.write_str("an object")
            }
            fn visit_map<A: MapAccess<'de>>(self, map: A) -> Result<Self::Value, A::Error> {
                T::deserialize(MapAccessDeserializer::new(map)).map(Obj)
            }
        }
        d.deserialize_map(V(PhantomData))
    }
}

#[derive(Deserialize)]
pub struct Head {
    pub position: V3,
    pub forward: Option<V3>,
    pub up: Option<V3>,
}

#[derive(Deserialize)]
pub struct Hand {
    pub pos: Option<V3>,
}

#[derive(Deserialize)]
pub struct Body {
    pub up: V3,
}

fn minus_one() -> i64 {
    -1
}

#[derive(Deserialize)]
pub struct Player<'a> {
    pub userid: u64,
    #[serde(borrow, default)]
    pub name: Text<'a>,
    #[serde(default = "minus_one")]
    pub playerid: i64,
    #[serde(default)]
    pub number: i64,
    #[serde(default)]
    pub level: i64,
    #[serde(default)]
    pub ping: i64,
    #[serde(default)]
    pub packetlossratio: f64,
    pub head: Obj<Head>,
    pub lhand: Option<Obj<Hand>>,
    pub rhand: Option<Obj<Hand>>,
    pub body: Obj<Body>,
    pub velocity: V3,
    #[serde(borrow, default, rename = "Weapon")]
    pub weapon: Slot<'a>,
    #[serde(borrow, default, rename = "TacMod")]
    pub tacmod: Slot<'a>,
    #[serde(borrow, default, rename = "Ability")]
    pub ability: Slot<'a>,
    #[serde(borrow, default, rename = "Ordnance")]
    pub ordnance: Slot<'a>,
    #[serde(borrow, default, rename = "Grenade")]
    pub grenade: Slot<'a>,
    #[serde(borrow, default, rename = "Arm")]
    pub arm: Slot<'a>,
    #[serde(default)]
    pub is_emote_playing: bool,
}

pub type Players<'a> = Vec<Obj<Player<'a>>>;

#[derive(Deserialize)]
struct Team<'a> {
    #[serde(borrow, default)]
    players: Players<'a>,
}

/// Only looked at because Python does: something else than a list there makes the whole line unreadable.
#[derive(Deserialize)]
struct Spectators {
    #[serde(default, rename = "players")]
    _players: Vec<IgnoredAny>,
}

/// [blue, orange]; the spectators after them are not kept.
#[derive(Default)]
pub struct Teams<'a>(pub [Players<'a>; 2]);

impl<'de: 'a, 'a> Deserialize<'de> for Teams<'a> {
    fn deserialize<D: Deserializer<'de>>(d: D) -> Result<Self, D::Error> {
        struct V<'a>(PhantomData<&'a ()>);
        impl<'de: 'a, 'a> Visitor<'de> for V<'a> {
            type Value = Teams<'a>;
            fn expecting(&self, f: &mut fmt::Formatter) -> fmt::Result {
                f.write_str("the teams")
            }
            fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<Self::Value, A::Error> {
                let mut teams = Teams::default();
                for slot in &mut teams.0 {
                    match seq.next_element::<Obj<Team<'a>>>()? {
                        Some(t) => *slot = t.0.players,
                        None => return Ok(teams),
                    }
                }
                while seq.next_element::<Obj<Spectators>>()?.is_some() {}
                Ok(teams)
            }
        }
        d.deserialize_seq(V(PhantomData))
    }
}

fn zero() -> Num {
    Num::F(0.0)
}

#[derive(Deserialize)]
pub struct Payload {
    pub pos: V3,
    #[serde(default)]
    pub checkpoint: i64,
    #[serde(default = "zero")]
    pub distance: Num,
    #[serde(default)]
    pub attackers: i64,
    #[serde(default)]
    pub defenders: i64,
}

#[derive(Deserialize)]
pub struct Timers {
    pub game_timer: Option<Num>,
    pub overtime_timer: Option<Num>,
}

#[derive(Deserialize)]
pub struct LastKill<'a> {
    #[serde(borrow, default)]
    pub killed: Slot<'a>,
    #[serde(borrow, default)]
    pub killer: Slot<'a>,
    #[serde(borrow, default)]
    pub killed_with: Slot<'a>,
}

#[derive(Deserialize)]
pub struct Frame<'a> {
    #[serde(borrow)]
    pub teams: Teams<'a>,
    #[serde(default)]
    pub blue_round_score: i64,
    #[serde(default)]
    pub orange_round_score: i64,
    #[serde(default)]
    pub contested: bool,
    pub blue_points: Option<Num>,
    pub orange_points: Option<Num>,
    pub payload: Option<Obj<Payload>>,
    pub timers: Option<Obj<Timers>>,
    #[serde(borrow)]
    pub last_kill: Option<Obj<LastKill<'a>>>,
}

/// "2026-11-27 07:21:15.123" -> microseconds since 1970 (no time zone, like Python's naive datetime). None: another format.
pub fn timestamp(text: &[u8]) -> Option<i64> {
    let t = text.trim_ascii();
    if t.len() < 19 || t.len() == 20 || t.len() > 26 {
        return None;
    }
    if !matches!(t[4], b'-' | b'/') || t[7] != t[4] || t[10] != b' ' || t[13] != b':' || t[16] != b':' {
        return None;
    }
    let number = |part: &[u8]| part.iter().try_fold(0i64, |n, c| c.is_ascii_digit().then(|| n * 10 + (c - b'0') as i64));
    let (y, m, d) = (number(&t[..4])?, number(&t[5..7])?, number(&t[8..10])?);
    let (hh, mm, ss) = (number(&t[11..13])?, number(&t[14..16])?, number(&t[17..19])?);
    let mut micros = 0;
    if t.len() > 19 {
        if t[19] != b'.' {
            return None;
        }
        micros = number(&t[20..])? * 10i64.pow(26 - t.len() as u32);
    }
    let leap = y % 4 == 0 && (y % 100 != 0 || y % 400 == 0);
    let days_in = [31, if leap { 29 } else { 28 }, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];
    if y < 1 || !(1..=12).contains(&m) || d < 1 || d > days_in[m as usize - 1] || hh > 23 || mm > 59 || ss > 59 {
        return None;
    }
    // days since 1970-01-01 (Howard Hinnant's days_from_civil)
    let y = if m <= 2 { y - 1 } else { y };
    let era = y.div_euclid(400);
    let yoe = y - era * 400;
    let doy = (153 * (if m > 2 { m - 3 } else { m + 9 }) + 2) / 5 + d - 1;
    let days = era * 146097 + yoe * 365 + yoe / 4 - yoe / 100 + doy - 719468;
    Some((days * 86400 + hh * 3600 + mm * 60 + ss) * 1_000_000 + micros)
}
