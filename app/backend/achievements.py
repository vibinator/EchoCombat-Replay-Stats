"""Achievements (D17): 5-79 from the old ECRanked stat.js comments, thresholds from the rule text; 80+ are new
(user, 2026-10-30), built on data the old site never used: unreleased gear, results, payload push / block, emotes.
Progress = the best value ever reached (old app only ever raised progress): best game, best calendar
day (recorder-local), best rolling 7 days (any 7-day window, Beta 69), or the all-time total. The logic follows the description shown
on the website (user, 2026-10-30): every condition a rule applies is in its text. Computed from stored match
stats on request; nothing is stored. Tiers (user, 2026-10-30): white 25 %, bronze 50 %, silver 75 %, gold 100 %."""

import re
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from functools import cached_property, lru_cache, reduce
from itertools import accumulate
from operator import attrgetter, or_

from . import gear

WEAPONS = [("assault", "Pulsar", "pulsar"), ("blaster", "Nova", "nova"), ("scout", "Comet", "comet"), ("rocket", "Meteor", "meteor")]
ORDNANCES = [("det", "Detonator", "detonator"), ("stun", "Stun Field", "stun_field"), ("arc", "Arc Mine", "arcmine"), ("burst", "Instant Repair", "instant_repair")]
TACMODS = [("heal", "Repair Matrix", "repair_matrix"), ("sensor", "Threat Scanner", "threat_scanner"), ("shield", "Energy Barrier", "energy_barrier"), ("wraith", "Phase Shift", "phaseshift")]
SLOTS = {"weapon": 0, "tacmod": 1, "ordnance": 2}  # index into the (weapon, tacmod, ordnance) loadout key
# Unreleased gear seen in recent replays. Attack Drone, Umbral Veil and Neutron were left out at first (35 games or fewer
# in the 2026 archive, none in the 30-31 Oct 2026 replays); they got the full gear set on 2026-11-20 (user, LATE_GEAR). Overcharge got a low target (112).
MEDAL_LEVELS = (5, 10, 25, 50, 75)  # replaced by TUNED_LEVELS[126] = 25 / 75 / 100 / 120 (2026-11-29); Medal Collector: silver-or-better medals held; archive: 36 % bronze, 20 % silver, 11 % gold, 5 % diamond, 1 % platinum
MAPS = ("dyson", "combustion", "fission", "surge")
UNRELEASED_WEAPONS = [("rifle", "Starburst"), ("magnum", "Protostar"), ("smg", "Quark"), ("chain", "Blazar")]
# Badge art for the gear released 2026-10-30 (made from the loadout icons in public/icons; Dot Field from the user's
# art, 2026-11-20, like Overcharge, Attack Drone, Umbral Veil and Circuit Breaker; the sources are in images/, buff.png is Overcharge).
# Circuit Breaker (`point`) was called Neutron until 2026-12-28 (user): its art files keep that name.
GEAR_ICONS = {"rifle": "starburst", "magnum": "protostar", "smg": "quark", "chain": "blazar", "loc": "translocator", "dot": "dot_field",
              "buff": "overcharge", "drone": "attack_drone", "smoke": "umbral_veil", "point": "neutron"}
# Gear given its challenges on 2026-11-20 (user): (slot, code, name tag, "only X" in a day name, "only X" in 7 days name).
# Each gets ids from 265 on, 4 per item: Veteran, the day, the 7 days, the Test Drive. Not in _released_gear, so the
# Test Drive ids 179-197 and the 240 released loadouts stay as they were.
LATE_GEAR = (("ordnance", "drone", "Ordnance", "Attack Drone Ace", "Attack Drone Swarm"),
             ("tacmod", "smoke", "Tac Mod", "Behind the Umbral Veil", "Shrouded in the Umbral Veil"),
             ("tacmod", "point", "Tac Mod", "Tripped the Breaker", "Short Circuit"))

ONLY_SHARE = 0.90  # "use only X": X is at least 90 % of the game's loadout time (was 95; user, 2026-11-04: room for mistakes)
USED_SHARE = 0.10  # below 10 % of the game does not count as "used" (was 5 %, the old loadoutCutoff; user, 2026-11-04)
MIN_PER_TEAM = 2  # every replay challenge counts only games with 2+ players per team (user, 2026-11-28: was 3+ for the one-game, win and
# Payload ones and no minimum for the rest); api/achievements._games leaves smaller games out, the rules' own checks stay
UNTOUCHABLE_GAME_S = 360.0  # Untouchable Chassis: 6 minutes (user, 2026-11-11: 4 minutes gave 42 % of regulars a medal that is meant to be hard, almost all of them from short games; 6 minutes: 21 %)
FULL_GAME_S = 240.0  # was 180 (user, 2026-11-04); per-game rules ignore short appearances (A: avoids 0-death 10-second games)
WEEK_MIN_IN_BOUNDS_S = 600.0  # 7-day averages (user, 2026-11-05): all 16 Wings of RAD_Wyvern platinum windows had under 5 minutes
WEEK_MIN_DAYS = 3  # 7-day averages (user, 2026-11-05): "any 3 days within 7 days"
MIN_IN_BOUNDS_S = 60.0  # Lone Wolf, Untouchable, Speed Demon, Can We Talk About This?, Statue, Full Team Salvo (user, 2026-11-05): 25 of 39 Lone Wolf platinum games since 1 Aug had less; 122 of 134 Untouchable wins had none at all
# Cumulative gear counts (Veteran, and the least-used 86 / 123 / 124): a game counts for the item only at 50 %+ of it
# (user, 2026-11-30: "otherwise people could keep switching them out"; was USED_SHARE, which let one game add up to 10 items
# per slot). One item per slot per game, short of an exact 50 / 50. Targets unchanged: of the 95 regulars Aug-27 Nov,
# player x item pairs at bronze 336 -> 249, silver 91 -> 78, crown 7 -> 7.
MAIN_SHARE = 0.50
LOADOUT_USED_S = 60.0  # "different loadouts": at least 1 min each (was 3 min; user, 2026-11-04: more achievable)
SEASON_MIN_GAMES = 100  # all-time averages need 100 games of 2+ min in bounds (user, 2026-11-28: 50 was low for a 3-4 month
# period; at November's pace 61 of the 95 regulars reach 100 in 4 months, 77 reached 50); was 50 (A)
# Cyberkinetic Enhancements (user, 2026-11-28: "within 50 games, no time period"): the best average speed over any
# SPEED_MIN_GAMES games in a row, however long they took. Was the average over every game, 25+ games. The same day a 30-day
# window with 5+ days and 50 games / 3 days were tried; on the 95 regulars since 1 Aug the crown stretches took 4-12 days.
SPEED_MIN_GAMES = SEASON_MIN_GAMES  # 100 games in a row (user, 2026-11-28; 50 earlier that day)
GAME_MIN_IN_BOUNDS_S = 120.0  # all-time averages (73 speed, 71 / 72 close to a teammate / enemy, 74 upside down): a game counts
# only with 2+ minutes in bounds (user, 2026-11-28: "min of 2 mins in bounds"); shorter ones are skipped, so a short
# appearance cannot skew the average. The 7-day averages keep WEEK_MIN_IN_BOUNDS_S in total.
# One ladder per kind of gear challenge, the same for every weapon, ordnance and tac mod, new gear included (user,
# 2026-11-03). Set from the most-used gear (Pulsar, ~110k games in the archive): 500 games was out of reach in the last 500.
GEAR_VETERAN = (6, 17, 55, 170, 400)  # games using it
GEAR_DAY = (3, 6, 9, 13, 17)  # "only X" games in one day (finals 3 / 5 / 8 / 16 / 20; eased 2026-11-03 from the 1-3 Nov games)
GEAR_WEEK = (6, 12, 18, 35, 55)  # "only X" games in any 7 days
WEEK_GEAR_FREE = 10  # "only X" in 7 days: up to silver (10 games) needs no spread; gold and up needs WEEK_MIN_DAYS different days (user, 2026-11-30: "it should be gold and up"; was silver and up with a cap of 5 = bronze since 2026-11-05)
TIERS = [(1.0, "gold"), (0.75, "silver"), (0.5, "bronze"), (0.25, "white")]


@dataclass
class Game:
    """One match of one player, as needed by the rules."""

    started_at: str
    map: str
    mode: str
    private: bool
    play_time_s: float
    deaths: int
    in_bounds: int
    near_mate: int
    near_enemy: int
    upside: int
    speed_sum: float
    top_speed: float
    frame_rate: float
    loadouts: dict[tuple[str, str, str], int] = field(default_factory=dict)  # (weapon, tacmod, ordnance) -> frames
    # used by the new challenges (80+)
    team: str = ""
    winner: str | None = None  # None = no result (recording ended early)
    attacking_team: str | None = None  # payload only
    rounds_lost: int = 0  # capture point: rounds won by the other team
    push_s: float = 0.0
    block_s: float = 0.0
    emotes: int = 0
    stopped: int = 0  # in-bounds frames standing still
    left_arm: int = 0
    right_arm: int = 0
    capture_s: float = 0.0  # capture point: time the player's team's progress was rising (no challenge uses it since 2026-11-29)
    point_s: float | None = 0.0  # capture point: the player's own time on the point while a round is played (stats version 24; None: replay not read again yet, D57)
    point_contested_s: float | None = 0.0  # the part of point_s with both teams on the point (None: not read again yet)
    contested_s: float = 0.0
    lone_wolf_near: int | None = 0  # in-bounds frames within 10 m of a teammate (was 3.5 m until stats version 22): Lone Echo only (None: replay not read again yet, D57)
    full_lobby: bool = False  # both teams had 5 players for at least half of the match (Full Lobby, user 2026-11-26)
    enough_players: bool = True  # both teams had at least MIN_PER_TEAM (2) players for at least half of the match (2v2, 2v3, 3v3, 5v5 ... all fine); every challenge needs it (user, 2026-11-28; 3+ for some until then)

    @property
    def won(self) -> bool:
        return self.winner is not None and self.winner == self.team

    @cached_property
    def day(self) -> date:
        return date.fromisoformat(self.started_at[:10])

    @cached_property
    def start_dt(self) -> datetime:
        return datetime.fromisoformat(self.started_at)

    @cached_property
    def week(self) -> date:  # calendar week: only "Number of different weeks you played" uses it
        return self.day - timedelta(days=self.day.weekday())

    @cached_property
    def _shares(self) -> dict[str, dict[str, float]]:
        """slot -> code -> share of loadout time (computed once; rules ask hundreds of times)."""
        weapons: dict[str, int] = {}  # plain dicts, one pass: built for every game
        tacmods: dict[str, int] = {}
        ordnances: dict[str, int] = {}
        total = 0
        for (w, t, o), n in self.loadouts.items():
            weapons[w] = weapons.get(w, 0) + n
            tacmods[t] = tacmods.get(t, 0) + n
            ordnances[o] = ordnances.get(o, 0) + n
            total += n
        return {slot: {c: n / total for c, n in counts.items()} if total else {}
                for slot, counts in (("weapon", weapons), ("tacmod", tacmods), ("ordnance", ordnances))}

    def _with_share(self, least: float) -> dict[str, frozenset[str]]:
        """slot -> codes that are at least `least` of the game's loadout time."""
        return {slot: frozenset([c for c, v in shares.items() if v >= least and c]) for slot, shares in self._shares.items()}

    @cached_property
    def _only(self) -> dict[str, frozenset[str]]:
        """slot -> codes that are at least ONLY_SHARE of the game's loadout time ("use only")."""
        return self._with_share(ONLY_SHARE)

    def share(self, slot: str, code: str) -> float:
        return self._shares[slot].get(code, 0.0)

    def seconds_used(self, slot: str, code: str) -> float:
        """Time the item was equipped, by the game clock: its share of the game x time played. Loadout frames alone only cover
        time on the map, about 60 % of play time (the wait to respawn is left out)."""
        return self.share(slot, code) * self.play_time_s

    @cached_property
    def _used(self) -> dict[str, frozenset[str]]:
        return self._with_share(USED_SHARE)

    def used(self, slot: str) -> frozenset[str]:
        return self._used[slot]

    @cached_property
    def _main(self) -> dict[str, frozenset[str]]:
        return self._with_share(MAIN_SHARE)

    @cached_property
    def _items(self) -> int:
        """The known items used, one bit each."""
        used = 0
        for codes in self._used.values():
            for c in codes:
                used |= GEAR_BITS.get(c, 0)
        return used

    def main_items(self, slot: str) -> frozenset[str]:
        """Items that were at least MAIN_SHARE of the game (cumulative gear counts)."""
        return self._main[slot]

    def loadouts_played(self) -> int:
        """Different loadout combinations that were at least USED_SHARE of the game."""
        total = sum(self.loadouts.values())
        return sum(1 for n in self.loadouts.values() if total and n / total >= USED_SHARE)

    def main_loadout(self) -> tuple[str, str, str] | None:
        return self._main_loadout

    @cached_property
    def _main_loadout(self) -> tuple[str, str, str] | None:
        total = sum(self.loadouts.values())
        if not total:
            return None
        key, n = max(self.loadouts.items(), key=lambda kv: kv[1])
        return key if n / total >= ONLY_SHARE else None


@dataclass(frozen=True)
class Rule:
    id: int
    name: str
    description: str
    period: str  # game | day | week | month (any 30 days, Combat only so far) | all
    icon: str | None  # base name in app/images; daily / weekly variants added by period ("colour_" art has none, see icon_file)
    score: Callable[[list[Game]], float]  # games of one period -> progress (0..1+)
    estimated: bool = False
    new: bool = False  # not on the original ECRanked site
    group: str | None = None  # theme of a new rule (its own section on the website)
    # Tiered (progression) rules: all-time count targets for bronze, silver, gold, diamond, platinum (LEVELS).
    # The medal is the highest target reached instead of the percentage tiers; platinum = completed.
    levels: tuple[float, ...] = ()
    count: Callable[[list[Game]], float] | None = None  # per period group; the best group counts
    unit: str = ""  # shown after each target ("%", " m/s", " min")
    meta: bool = False  # Medal Collector: counts the medals of the other rules
    prize: str = ""  # Mega Prize (in-game item) for completing it; shown on the site, handed out outside the app
    counted: bool = True  # False: the Combat achievements (combat_achievements.py), not in RULES and out of every total
    binary: bool = False  # won or not (user, 2026-11-26: one-match award cards, Flawless Chassis, Edit your Bio): one tier, the crown
    award: bool = False  # one of the game's end-of-match award cards (combat_achievements.py): the "Award cards" box on the site

    @cached_property
    def week_key(self) -> str:
        """_week_key, worked out once per rule."""
        return _week_key(self)

    @cached_property
    def card(self) -> dict:
        """The part of evaluate()'s entry that is the same for every player (copy it before adding to it)."""
        return {
            "id": self.id, "name": self.name, "description": self.description, "rules": rule_notes(self), "period": self.period,
            "icon": icon_file(self), "estimated": self.estimated, "new": self.new, "group": self.group, "counted": self.counted,
            "binary": self.binary, "award": self.award,
        }


# Tiered rules (user, 2026-10-31): almost every rule is a ladder. Order (user, 2026-10-31): bronze, silver, gold, diamond, platinum (platinum is the top medal).
LEVELS = ("bronze", "silver", "gold", "crown")  # user, 2026-11-10: bronze > silver > gold > crown (pink) = completed (was bronze, gold, platinum, crown)


def four_medals(levels: tuple[float, ...]) -> tuple[float, ...]:
    """The five written / tuned targets (bronze, silver, gold, diamond, platinum) as the four medals: the same range, silver
    dropped (bronze = first target, silver = old gold, gold = old diamond, crown = old platinum; user, 2026-11-06, renamed 2026-11-10)."""
    return (levels[0], *levels[2:]) if len(levels) == 5 else levels


def _levelled(count, levels: tuple[float, ...]):
    """Progress spread evenly over the medals: bronze 25 %, silver 50 %, gold 75 %, crown 100 %, partial in between."""
    return lambda games: _level_progress(count(games), levels)


def _level_progress(n: float, levels: tuple[float, ...]) -> float:
    prev = 0
    for i, need in enumerate(levels):
        if n < need:
            return (i + (n - prev) / (need - prev)) / len(levels)
        prev = need
    return 1.0


def level_tier(n: float, levels: tuple[float, ...]) -> str | None:
    reached = sum(n >= need for need in levels)
    return LEVELS[reached - 1] if reached else None


def unlock_threshold(rule: "Rule") -> float:
    """Progress at which a rule counts as unlocked (rarity): the first medal."""
    return 1 / len(rule.levels) if rule.levels else TIERS[-1][0]


def _num(n: float) -> str:
    return f"{n:g}"


HARDER_TOP = 1.3  # diamond and platinum need 30 % more than the targets written below (user, 2026-11-03)


def _harder(levels: tuple[float, ...], unit: str) -> tuple[float, ...]:
    """Diamond and platinum (the last two targets) x HARDER_TOP. A percentage cannot pass 100: it only closes 30 % of
    the way to 100 when that is less. Whole-number targets stay whole and always rise by at least one step."""
    whole = all(float(v).is_integer() for v in levels)
    out = list(levels)
    for i in (3, 4):
        v = levels[i] * HARDER_TOP
        if unit == "%":
            v = min(v, levels[i] + 0.3 * (100 - levels[i]))
        v = float(int(v + 0.5)) if whole else round(v, 1)
        out[i] = max(v, out[i - 1] + (1 if whole else 0.1))
    return tuple(int(v) if whole else v for v in out)


ALL_TIME_RAISE = 1.2  # all-time count ladders need 20 % more than the targets written below (user, 2026-11-04; to be reviewed)


def _all_time(levels: tuple[float, ...], unit: str) -> tuple[float, ...]:
    """All-time count ladders x ALL_TIME_RAISE, before _harder. Averages (% and m/s) are left alone: they are not counts and
    would become unreachable. Whole-number targets stay whole and always rise by at least one step."""
    if unit in ("%", " m/s"):
        return levels
    whole = all(float(v).is_integer() for v in levels)
    out: list[float] = []
    for v in levels:
        v = float(int(v * ALL_TIME_RAISE + 0.5)) if whole else round(v * ALL_TIME_RAISE, 1)
        out.append(max(v, out[-1] + (1 if whole else 0.1)) if out else v)
    return tuple(int(v) if whole else v for v in out)


PLATINUM_EASIER = 0.9  # gear Veteran ladders (every weapon, ordnance and tac mod): platinum needs 10 % less than after _harder (user, 2026-11-04)


def _easier_platinum(levels: tuple[float, ...]) -> tuple[float, ...]:
    """Platinum (last target) x PLATINUM_EASIER, still above diamond. Whole-number targets stay whole."""
    whole = all(float(v).is_integer() for v in levels)
    v = levels[4] * PLATINUM_EASIER
    v = float(int(v + 0.5)) if whole else round(v, 1)
    v = max(v, levels[3] + (1 if whole else 0.1))
    return tuple(int(x) if whole else x for x in (*levels[:4], v))


VETERAN_HARDER = 1.32  # gear Veteran ladders (every weapon, ordnance and tac mod): every tier needs 20 % more, then another 10 % (1.2 x 1.1), after the steps above (user, 2026-11-04)


# 2026-11-26 (user: "let's say November activity holds", about 2x the games of the 4 months before): every gear Veteran ladder is 20 / 50 / 80 / 120 games (on the last 4 months Detonator crown 4 %, Repair Matrix 3 %, the typical item 1 %; with November's activity about the 7 / 5 / 2 % of 15 / 35 / 55 / 80); before that the same day 15 / 35 / 55 / 80 games (Detonator crown 7 %, Repair Matrix 5 %, the typical item 2 % in the last real 4 months); earlier that day 10 / 25 / 40 / 60 games (Detonator / Repair Matrix crown 7 %, the typical item 3 % in a few weeks of matches; a 3-4 month period lifts that), the same for all gear. Before, 2026-11-11 (user): 5 / 15 / 25 / 40 games, the same for all gear (TUNED_LEVELS): about 43 / 20 / 12 / 7 % of regulars for the gear they play
VETERAN_TOP = (115, 150)  # gear Veteran diamond and platinum: all 18 platinums = ~1,200 weapon games (was 260 = ~2,100), so completing every gear Veteran is possible; platinum is reachable for well over 10 % of active players in 3 months (user, 2026-11-04; from the 31 Oct-3 Nov pace)


def _scaled(levels: tuple[float, ...], factor: float) -> tuple[float, ...]:
    """Every target x factor, whole numbers stay whole and strictly ascending."""
    out: list[int] = []
    for v in levels:
        v = int(v * factor + 0.5)
        out.append(max(v, out[-1] + 1) if out else v)
    return tuple(out)


# Platinum for about 5 % of the active players (user, 2026-11-04). Measured on the whole archive (1,885 players with 10+ games):
# bronze / silver / gold / diamond / platinum are what 40 / 20 / 12 / 7.5 / 5 % of them reached. Every weapon, ordnance and tac mod
# has the same ladder per kind of challenge (Veteran, "only X" in a day, "only X" in 7 days). Replaces the written targets of the
# ladders below: those whose platinum was over 2 % before, and all the gear ladders together. The others keep their written targets.
TUNED_LEVELS: dict[int, tuple[float, ...]] = {
    71: (16, 18, 20, 24, 27),  # projected (user, 2026-11-28): at November's pace 65 of 95 regulars reach 100 games in 4 months; then ~65 / 40 / 20 / 7.5 % of the 74 regulars in the 3.5 m replay sample (16 / 18.5 / 20.5 / 23.5 would give 69 / 51 / 39 / 23 %); 3.5 m (user, 2026-11-28, was 2.65 m): each target moved to the 3.5 m value the same share of players reaches (1,582 recent replays, 74 regulars), was 12/13/14/16/18; Robot Wrecking Squad (2026-11-11, user: crown for about 7.5 % of regulars after the death and bounds corrections; was the written targets)
    74: (5, 10, 15, 25, 40),  # crown 40 % (user, 2026-11-28; was 35 the same day); for players who really play upside down (user, 2026-11-28: "keep the 100 games, but make it 35%"): they average 43-57 % since 1 Aug (rev2600, gfunkadelic, Alpha-Phoenix, monkeybanana), so a 17 % crown was no goal for them; was 2 / 8 / 11 / 17; toB taB m'I (2026-11-11, user: crown for about 7.5 % of regulars after the death and bounds corrections; was the written targets)
    140: (12, 13, 14, 15.5, 17),  # Marathon Bot (2026-11-11, user: crown for about 7.5 % of regulars after the death and bounds corrections; was the written targets)  # loosened 2026-11-11 (user): steps of at least 8 % of the crown, the lower medals eased; was 12/13/14/16/17
    147: (0.5, 1, 1.5, 2, 3),  # 0.5 / 1.5 / 2 / 3 min = 88 / 33 / 22 / 6.5 % on the player's own contested time on the point (point_contested_s, stats version 24; user, 2026-11-29: "Option A", personal like the capture ones), of the 92 regulars with 10+ Capture Point games in the 846 local replays 25 Oct-29 Nov (best 20.4 min); was 2 / 4 / 5 / 5.5 on the match's contested time; Contested Point (2026-11-11, user: crown for about 7.5 % of regulars after the death and bounds corrections; was the written targets)
    23: (19, 20, 24, 29, 35),  # Super Ultra Hyper Turbo (2026-11-26, user: "a tiny bit easier" at the top, 19 / 24 / 29 / 35 = 54 / 10 / 3 / 2 % of the 125 regulars; before that the same day 19 / 24 / 30 / 37, slightly harder for regrab speeds, 19 / 24 / 30 / 37 = 54 / 10 / 3 / 1 % of the 125 regulars in the 1,538 newest local replays read with the current top-speed code, 4+ min 3v3 games; 18 / 23 / 28 / 35 was 69 / 14 / 4 / 2 % there; record 37.9) (earlier that day, user: much harder, 18 / 23 / 28 / 35 = 51 / 12 / 3 / 1 % of the 348 regulars in the newest 4,000 public matches, was 84 / 32 / 12 / 3 %; record 38.5 m/s) (2026-11-25, stats version 18: top speed is the average over a second, about 10 % higher; 14 / 20 / 23 / 28 keeps 13 / 17 / 19 / 21 as hard: 100 / 54 / 22 / 11 % of the 90 regulars in the newest 1,600 matches, before 99 / 49 / 21 / 10 %; earlier that day, user: slightly easier on every medal, was 14/16/18/20/22, 88 / 34 / 13 / 7 %; 2026-11-11, user: crown for about 7.5 % of regulars after the death and bounds corrections; was the written targets)
    92: (6, 21, 36, 65, 80),  # Centurion Bot (Wins) (2026-11-11, user: crown for about 5 % (volume) of regulars after the death and bounds corrections; was the written targets)
    93: (2, 15, 30, 50, 100),  # November's pace over 4 months, round numbers (user, 2026-11-29, review of the All Time ladders: "apply all"): 87 / 43 / 21 / 7.4 % of the 95 regulars, was (2, 11, 20, 25, 30); rounder numbers (user, 2026-11-27), was (2, 10, 18, 26, 32); halfway to November's pace (user, 2026-11-26);  # Capture Point Clean Sweep (Capture Point) (2026-11-11, user: crown for about 5 % (volume) of regulars after the death and bounds corrections; was the written targets)
    94: (1, 8, 15, 30, 50),  # November's pace over 4 months, round numbers (user, 2026-11-29, review of the All Time ladders: "apply all"): 83 / 45 / 18 / 7.4 % of the 95 regulars, was (1, 5, 10, 15, 20); rounder numbers (user, 2026-11-27), was (1, 6, 11, 18, 21); Payload Delivered (Payload) (2026-11-11, user: crown for about 5 % (volume) of regulars after the death and bounds corrections; was the written targets)
    95: (2, 12, 25, 50, 80),  # November's pace over 4 months, round numbers (user, 2026-11-29, review of the All Time ladders: "apply all"): 86 / 43 / 18 / 7.4 % of the 95 regulars, was (2, 8, 15, 20, 25); rounder numbers (user, 2026-11-27), was (2, 8.5, 15, 20, 27); halfway to November's pace (user, 2026-11-26);  # Payload Shutout (Payload) (2026-11-11, user: crown for about 5 % (volume) of regulars after the death and bounds corrections; was the written targets)
    116: (4, 5, 6, 8, 10),  # Ready Every Dawn (Activity) (2026-11-11, user: crown for about 5 % (volume) of regulars after the death and bounds corrections; was the written targets)
    118: (10, 20, 30, 50, 100),  # November's pace over 4 months, round numbers (user, 2026-11-29, review of the All Time ladders: "apply all"): 74 / 37 / 19 / 7.4 % of the 95 regulars, was (10, 17, 25, 35, 45); rounder numbers (user, 2026-11-27), was (9, 17.5, 26, 36, 43); halfway to November's pace (user, 2026-11-26);  # Overtime on Kronos II (Activity) (2026-11-11, user: crown for about 5 % (volume) of regulars after the death and bounds corrections; was the written targets)
    119: (3, 5.5, 8, 12, 15),  # Hot Day Bot (Wins) (2026-11-11, user: crown for about 5 % (volume) of regulars after the death and bounds corrections; was the written targets)
    120: (10, 30, 50, 100, 150),  # November's pace over 4 months, round numbers (user, 2026-11-29, review of the All Time ladders: "apply all"): 87 / 40 / 14 / 6.3 % of the 95 regulars, was (10, 20, 30, 40, 50); rounder numbers (user, 2026-11-27), was (8, 18, 29, 40, 53); halfway to November's pace (user, 2026-11-26);  # Point Taker (Capture Point) (2026-11-11, user: crown for about 5 % (volume) of regulars after the death and bounds corrections; was the written targets)
    121: (6, 14, 22, 30, 40),  # Payload Hauler (Payload) (2026-11-11, user: crown for about 5 % (volume) of regulars after the death and bounds corrections; was the written targets)
    125: (5, 7.5, 10, 20, 30),  # November's pace over 4 months, round numbers (user, 2026-11-29, review of the All Time ladders: "apply all"): 55 / 33 / 15 / 6.3 % of the 95 regulars, was (4, 7.5, 11, 14, 17); halfway to November's pace (user, 2026-11-26);  # Nothing Leaves Kronos II (Payload) (2026-11-11, user: crown for about 5 % (volume) of regulars after the death and bounds corrections; was the written targets)
    141: (2, 10, 20, 30, 50),  # November's pace over 4 months, round numbers (user, 2026-11-29, review of the All Time ladders: "apply all"): 84 / 40 / 17 / 6.3 % of the 95 regulars, was (2, 6, 10, 15, 20); rounder numbers (user, 2026-11-27), was (2, 7, 12, 17, 19); halfway to November's pace (user, 2026-11-26);  # Capture Point Comeback (Capture Point) (2026-11-11, user: crown for about 5 % (volume) of regulars after the death and bounds corrections; was the written targets)
    # "Only <item>" (user, 2026-11-26: harder, the same for all gear): 2 / 6 / 8 / 10 games in one day and 5 / 10 / 15 / 20 in any
    # 7 days ("more even looking, with the top being 20"; first 3 / 10 / 14 / 18 that day; were 1 / 4 / 5 / 7 and 1 / 6 / 9 / 13). On 194 regulars: Repair Matrix / Detonator crown 13-16 % (22-28 %), the
    # typical item 4 % (7 %); a 3-4 month period gives more tries.
    5: (2, 4, 6, 8, 10),  # One with the Pulsar
    6: (2, 4, 6, 8, 10),  # One with the Nova
    7: (2, 4, 6, 8, 10),  # One with the Comet
    8: (2, 4, 6, 8, 10),  # One with the Meteor
    9: (2, 4, 6, 8, 10),  # Yeet and Delete
    10: (2, 4, 6, 8, 10),  # Ride the Lightning
    11: (2, 4, 6, 8, 10),  # Paralyzer
    12: (2, 4, 6, 8, 10),  # RAD_DavidN Heal Us w/5th Map
    13: (2, 4, 6, 8, 10),  # Damage Control
    14: (2, 4, 6, 8, 10),  # Search and Destroy
    15: (2, 4, 6, 8, 10),  # n00b Protector 9000
    16: (2, 4, 6, 8, 10),  # Wraith
    18: (5, 20, 35, 75, 150),  # November's pace over 4 months, round numbers (user, 2026-11-29, review of the All Time ladders: "apply all"): 84 / 41 / 16 / 7.4 % of the 95 regulars, was (5, 12, 20, 40, 60); rounder numbers (user, 2026-11-27), was (7, 14.5, 22, 43, 64); halfway to November's pace (user, 2026-11-26);  # My Other Chassis Is a Toaster (2026-11-26, user: harder, crown 6 % of 194 regulars in the local stats-version-20 matches, was 9 % at 2 / 8 / 15 / 23)
    19: (5, 7, 9, 12, 16),  # Point Captured (user, 2026-11-05: 109 / 64 / 31 / 17 / 6 players since 1 Aug; was 5/7/9/16/22)
    20: (5, 7, 9, 12, 16),  # Checkpoint Reached (user, 2026-11-05: same as Point Captured; 94 / 61 / 35 / 18 / 5 players since 1 Aug; was 5/7/9/16/22)
    21: (40, 46.25, 52.5, 60, 67.5),  # Full Team Salvo (2026-11-11, user: the crown at 3 % of regulars was too low, about 7.5 % wanted: 40 / 55 / 60 / 67.5 %; crown for about 7.5 % of regulars (the 7th best of 91 reached 67.6))  # loosened 2026-11-11 (user): steps of at least 8 % of the crown, the lower medals eased; was 40/47/55/60/67.5
    22: (20, 22, 25, 30, 40),  # Can We Talk About This? (2026-11-11, user: the crown at 3 % of regulars was too low, about 7.5 % wanted: 20 / 25 / 30 / 40 %; crown for about 7.5 % of regulars (13 of 91 reached 40))
    24: (10, 30, 45, 55, 65),  # I’m Bat Bot (2026-11-11, user: eased and rounded after the play-area bounds, spawn points and death rules were corrected (stats version 16), which made it harder; was 15/35/52/66/78)
    25: (3, 4, 5, 7, 9),  # Constant Contesting (user, 2026-11-05: the four map ladders stay equal; 5 or 6 players since 1 Aug reach platinum on each; was 3/4/6/10/13)
    26: (3, 4, 5, 7, 9),  # Blast Furnace
    27: (3, 4, 5, 7, 9),  # Meltdown on Fission (renamed 2026-11-26, user; was "Techneium-99")
    28: (3, 4, 5, 7, 9),  # Bird of Prey
    29: (10, 15, 20, 25, 30),  # rounder numbers (user, 2026-11-27), was (9, 13, 18, 24, 30); Combat on Quest When? (user, 2026-11-05: 102 / 59 / 31 / 12 / 6 players since 1 Aug; was 9/13/18/31/42)
    30: (5, 8, 10, 15, 20),  # Pulse Check
    31: (5, 8, 10, 15, 20),  # Eat My Nova!
    32: (5, 8, 10, 15, 20),  # Comet Commandments (was Silicon Assassin)
    33: (5, 8, 10, 15, 20),  # I Came to Drop Bombs
    34: (5, 8, 10, 15, 20),  # Throws Better Than an Arena Disc
    35: (5, 8, 10, 15, 20),  # Don't Taze Me Bro Bot
    36: (5, 8, 10, 15, 20),  # Electroshock Therapy
    37: (5, 8, 10, 15, 20),  # Fully Juiced
    38: (5, 8, 10, 15, 20),  # Built to Last
    39: (5, 8, 10, 15, 20),  # X-Ray Vision Implant Upgrade
    40: (5, 8, 10, 15, 20),  # Check Out My Cool Screensaver
    41: (5, 8, 10, 15, 20),  # Ghost in the Shell
    42: (5, 10, 15, 20, 25),  # Gearhead (user, 2026-11-05: 4+ min games with 3+ players per team; 41 / 19 / 11 / 7 / 5 % of the 843 regulars with 20+ such games reach these; was 4/8/15/39/65, platinum 0.5 %)
    43: (5, 12, 20, 25, 35),  # harder (user, 2026-11-28, crown was 15.8 %; "around 10 %"): 20 / 25 / 35 = 23 / 16 / 9.5 % of the 95 regulars (25+ games since 1 Aug, 2v2 rule); was 5/10/15/25; rounder numbers (user, 2026-11-27), was (4, 6, 10, 15, 25); Pew Pew Proof (user, 2026-11-05: games in a row averaging under 5 deaths, on 3+ days; 20 / 15 / 8.5 / 3.8 / 1.3 % of the same regulars reach these; 25 was the old single step)
    44: (10, 17, 25, 35, 40),  # rounder numbers (user, 2026-11-27), was (10, 18, 25, 33, 40); I'd Rather Be on Kronos II (user, 2026-11-05: 70 / 21 / 13 / 6 / 4 players since 1 Aug; was 10/18/25/52/65)
    45: (10, 17, 25, 35, 40),  # rounder numbers (user, 2026-11-27), was (10, 18, 25, 33, 40); Sakura's Dancing Flamingo (user, 2026-11-05: 69 / 22 / 13 / 6 / 4 players since 1 Aug; was 10/18/25/52/65)
    46: (24, 25.5, 27, 30, 33),  # 3-point steps (user, 2026-11-28): 45 / 28 / 19 / 9.5 % of the 74 regulars in the 3.5 m replay sample; a 30 % crown (21 / 24 / 27 / 30) was too easy at 19 %, 23 / 26 / 29 / 33 before that; 24 / 27.5 / 28 / 30.5 had silver and gold half a point apart; 3.5 m (user, 2026-11-28, was 2.65 m): each target moved to the 3.5 m value the same share of players reaches (1,582 recent replays, 74 regulars), was 18/19.5/21/23/25; Tech Support w/RAD_Natalie (2026-11-26, user: a bit harder with Hug Your Frenemy, crown 6 % of 194 regulars, was 9 % at 16 / 19 / 21 / 23) (2026-11-11, user: crown for about 7.5 % of regulars after the death and bounds corrections; was 16/20/24/26/28)
    47: (14, 15, 16, 19.5, 21.5),  # 3.5 m (user, 2026-11-28, was 2.65 m): each target moved to the 3.5 m value the same share of players reaches (1,582 recent replays, 74 regulars), was 9/10/11/13/15; Hug Your Frenemy (2026-11-26, user: a bit harder with Tech Support, crown 5 % of 194 regulars, was 9 % at 8 / 9.5 / 11 / 13) (2026-11-11, user: crown for about 7.5 % of regulars after the death and bounds corrections; was 12/14/16/18/20)  # loosened 2026-11-11 (user): steps of at least 8 % of the crown, the lower medals eased; was 10/10.5/11/12/13
    49: (15, 25, 35, 55, 70),  # crown 70 % (user, 2026-11-28: upside down counts in bounds only, so it can go near 100 %; old full-time players averaged 90-97 % for whole careers); then 10 / 20 / 35 / 50. Above toB taB m'I at every medal (user, 2026-11-28: "the 7 day ones should be harder, as it's over a shorter period"): 24 / 12 / 6.3 / 5.3 % of the 95 regulars, the crown = the five who really play upside down (59-71 % in their best week); was 9 / 12 / 20 / 27 = 25 / 19 / 12 / 6.3 %; I’ɯ ꓭɐʇ ꓭoʇ (2026-11-11, user: crown for about 7.5 % of regulars after the death and bounds corrections; was 9.3/22/36/47/57)
    50: (4, 6, 8, 12, 18),  # Frame-Drop Hell (user, 2026-11-05: the four map ladders stay equal; 4 to 6 players since 1 Aug reach platinum on each; was 4/6/8/23/44)
    51: (4, 6, 8, 12, 18),  # Combustion Chamber (renamed 2026-11-26, user; was "I've Got a Fever, and the Only Prescription Is Pew Pew Pew!")
    52: (4, 6, 8, 12, 18),  # Phoeniconaias minor
    53: (4, 6, 8, 12, 18),  # Phoenicopterus ruber
    54: (15, 30, 50, 65, 80),  # Who Do I Have to Pew Pew Pew to Get a Combat Update Around Here? (user, 2026-11-05: 99 / 27 / 11 / 6 / 5 players since 1 Aug; was 15/30/60/130/195, which nobody ever reached)
    # Every gear Veteran: 20 / 60 / 100 / 200 games (crown 200, user, 2026-11-29, was 180; user, 2026-11-28: "base it on projected data in the last 1 month"), November's
    # pace over 4 months: the typical standard item 25 / 17 / 7.4 % silver / gold / crown of the 95 regulars (Detonator crown
    # 20 %, Arc Mine 0 %; Aug-Nov as played 0-3 % crown). Was 20 / 50 / 80 / 120 (2026-11-26, "let's say November activity holds").
    55: (20, 40, 60, 100, 200),  # Pulsar Veteran
    56: (20, 40, 60, 100, 200),  # Nova Veteran
    57: (20, 40, 60, 100, 200),  # Comet Veteran
    58: (20, 40, 60, 100, 200),  # Meteor Veteran
    59: (20, 40, 60, 100, 200),  # Detonator Veteran
    60: (20, 40, 60, 100, 200),  # Stun Field Veteran
    61: (20, 40, 60, 100, 200),  # Arc Mine Veteran
    62: (20, 40, 60, 100, 200),  # Instant Repair Veteran
    63: (20, 40, 60, 100, 200),  # Repair Matrix Veteran
    64: (20, 40, 60, 100, 200),  # Threat Scanner Veteran
    65: (20, 40, 60, 100, 200),  # Energy Barrier Veteran
    66: (20, 40, 60, 100, 200),  # Phase Shift Veteran
    # 4-month challenge period (user, 2026-11-26): the ladders nobody could finish in the last real 4 months (27 Jul-26 Nov,
    # 255 regulars) made reachable; the rest already land at a 2-6 % crown and stay.
    17: (1, 3, 5, 10, 20),  # Versatile Bot: days with any 12 different items (user, 2026-11-28), November's pace over 4 months 31 / 24 / 18 / 9 % of the 95 regulars, best 30 days; was 1 / 2 / 3 / 4 with all 12 standard items (best regular 2)
    67: (5, 15, 25, 50, 100),  # crown 100 (user, 2026-11-27), was 75; rounder numbers (user, 2026-11-27), was (7, 17, 27, 54, 78); halfway to November's pace (user, 2026-11-26);  # I Use All the Loadouts (was 5th Loadout when?): crown 4 % (was 7 / 29 / 62 / 87, 0 %)
    123: (2, 5, 10, 20, 30),  # November's pace over 4 months, round numbers (user, 2026-11-29, review of the All Time ladders: "apply all"): 59 / 33 / 17 / 6.3 % of the 95 regulars, was (2, 3, 5, 10, 15); rounder numbers (user, 2026-11-27), was (2, 3.5, 5, 9, 15); halfway to November's pace (user, 2026-11-26);  # No Gun Left Behind: least-used weapon (best 20; was 1 / 18 / 78 / 156)
    86: (2, 3, 5, 10, 15),  # rounder numbers (user, 2026-11-27), was (2, 3.5, 5, 9, 15); halfway to November's pace (user, 2026-11-26);  # Forbidden Arsenal: the same ladder as No Gun Left Behind (best 11)
    124: (2, 3, 5, 10, 15),  # rounder numbers (user, 2026-11-27), was (2, 3.5, 5, 9, 15); halfway to November's pace (user, 2026-11-26);  # Loadout Scholar Bot: least-used item (best 12)
    68: (100, 500, 1000, 1500, 3000),  # November's pace over 4 months, round numbers (user, 2026-11-29, review of the All Time ladders: "apply all"): 87 / 35 / 21 / 5.3 % of the 95 regulars, was (100, 250, 400, 800, 1400); rounder numbers (user, 2026-11-27), was (95, 247, 400, 800, 1400); halfway to November's pace (user, 2026-11-26);  # Pixel Party! (2026-11-26: crown 5 % over 4 months, was 0 % at 150 / 600 / 1,200 / 2,000) (2026-11-11, user: top end 2,000, the rest spread to match; 150 / 600 / 1,200 / 2,000 as four medals. Was 205/440/810/1460/2470 before the death rules were corrected, 150/330/500/900/1500 an hour earlier. Best player in 100 days: 990 deaths, about 10 a day)
    69: (20, 60, 100, 150, 250),  # November's pace over 4 months, round numbers (user, 2026-11-29, review of the All Time ladders: "apply all"): 86 / 39 / 24 / 11.6, one ladder with Feed the Flamingo % of the 95 regulars, was (20, 47, 75, 125, 150); rounder numbers (user, 2026-11-27), was (20, 47.5, 75, 130, 150); halfway to November's pace (user, 2026-11-26);  # King of the Hill (2026-11-11, user: crown for about 5 % (volume) of regulars after the death and bounds corrections; was 14/30/54/95/165)
    70: (20, 60, 100, 150, 250),  # November's pace over 4 months, round numbers (user, 2026-11-29, review of the All Time ladders: "apply all"): 87 / 37 / 21 / 6.3, one ladder with King of the Hill % of the 95 regulars, was (20, 47, 75, 125, 150); rounder numbers (user, 2026-11-27), was (20, 47.5, 75, 130, 150); halfway to November's pace (user, 2026-11-26);  # Feed the Flamingo (2026-11-11, user: crown for about 5 % (volume) of regulars after the death and bounds corrections; was 14/29/51/90/155)
    72: (12, 13, 14.5, 17, 19.5),  # projected (user, 2026-11-28): ~70 / 40 / 20 / 7.5 % of the 74 regulars in the 3.5 m replay sample at November's pace over 4 months (10 / 14 / 15 / 16 would give 78 / 50 / 39 / 30 %); 3.5 m (user, 2026-11-28, was 2.65 m): each target moved to the 3.5 m value the same share of players reaches (1,582 recent replays, 74 regulars), was 6/7.5/9/10/11; Roboticide (2026-11-11, user: crown for about 7.5 % of regulars after the death and bounds corrections; was 6/8/9/11/14)
    73: (2.5, 2.625, 2.75, 3.0, 3.3),  # slightly easier (user, 2026-11-28, with 100 games in a row): 17 / 15 / 8.4 / 5.3 % of the 95 regulars (18 have 100 games), was 2.6 / 2.85 / 3.1 / 3.4 = 17 / 11 / 8.4 / 3.2 %; Cyberkinetic Enhancements (2026-11-11, user: crown for about 7.5 % of regulars after the death and bounds corrections; was 2.6/2.8/3.0/3.2/3.5)  # loosened 2026-11-11 (user): steps of at least 8 % of the crown, the lower medals eased; was 2.6/2.8/3/3.2/3.4  # 2026-11-11 (user): bronze back at 2.6 (held by 68 % of regulars), steps of 0.25 / 0.25 / 0.3; was 2/2.25/2.5/3/3.4
    75: (10, 25, 45, 85, 150),  # November's pace over 4 months (user, 2026-11-28: "base it on projected data in the last 1 month"): 85-78 / 51-37 / 21-17 / 9-4 % of the 95 regulars, was 10 / 40 / 60 / 75; rounder numbers (user, 2026-11-27), was (12, 26, 40, 60, 74); halfway to November's pace (user, 2026-11-26);  # Brute Force Attack (2026-11-11, user: crown for about 5 % (volume) of regulars after the death and bounds corrections; was 8/16/27/50/80)
    76: (10, 25, 45, 85, 150),  # November's pace over 4 months (user, 2026-11-28: "base it on projected data in the last 1 month"): 85-78 / 51-37 / 21-17 / 9-4 % of the 95 regulars, was 10 / 40 / 60 / 75; rounder numbers (user, 2026-11-27), was (12, 26, 40, 60, 74); halfway to November's pace (user, 2026-11-26);  # Molten Mechanical Mayhem (2026-11-11, user: crown for about 5 % (volume) of regulars after the death and bounds corrections; was 7/15/26/49/80)
    77: (10, 25, 45, 85, 150),  # November's pace over 4 months (user, 2026-11-28: "base it on projected data in the last 1 month"): 85-78 / 51-37 / 21-17 / 9-4 % of the 95 regulars, was 10 / 40 / 60 / 75; rounder numbers (user, 2026-11-27), was (12, 26, 40, 60, 74); halfway to November's pace (user, 2026-11-26);  # George and I Go Way Back (2026-11-11, user: crown for about 5 % (volume) of regulars after the death and bounds corrections; was 7/15/26/45/80)
    78: (10, 25, 45, 85, 150),  # November's pace over 4 months (user, 2026-11-28: "base it on projected data in the last 1 month"): 85-78 / 51-37 / 21-17 / 9-4 % of the 95 regulars, was 10 / 40 / 60 / 75; rounder numbers (user, 2026-11-27), was (12, 26, 40, 60, 74); halfway to November's pace (user, 2026-11-26);  # Good ol' George (2026-11-11, user: crown for about 5 % (volume) of regulars after the death and bounds corrections; was 7/15/26/46/75)
    79: (50, 150, 250, 500, 1000),  # rounder numbers (user, 2026-11-27), was (39, 89, 140, 250, 290); halfway to November's pace (user, 2026-11-26);  # King/Queen of Pubs (2026-11-11, user: crown for about 5 % (volume) of regulars after the death and bounds corrections; was 28/60/105/190/320)
    90: (3, 4, 5, 7, 10),  # crown an even 10 (user, 2026-11-27), was 9; On a Roll / Echo Streak (2026-11-26, user: harder at the top, crown 4 % of 194 regulars, was 9 % at 3 / 5 / 6 / 7)
    96: (100, 200, 210, 225, 240),  # Pedal to the Metal: harder (user, 2026-11-28, after the 2v2 rule made it 88 / 65 / 47 / 24 %): 100 / 210 / 225 / 240 s = 88 / 20 / 13 / 6 % of the 95 regulars (25+ games since 1 Aug); was 100/140/175/205  # 2026-11-11 (user): crown unchanged at about 7.5 % of regulars, steps of 40 / 35 / 30 s; was 112/160/182/198/207
    97: (22, 45, 60, 70, 90),  # harder (user, 2026-11-28, crown was 15.8 %; "around 10 %"): 60 / 70 / 90 s = 21 / 16 / 9.5 % of the 95 regulars (25+ games since 1 Aug, 2v2 rule); was 22/45/60/70; Payload Roadblock (2026-11-11, user: crown for about 7.5 % of regulars after the death and bounds corrections; was 22/44/60/73/84)
    # New periods for push / block time and wins (user, 2026-11-28): ~70 / 40 / 20 / 7.5 % of the 95 regulars (25+ games since
    # 1 Aug, 2v2 rule, local copy to 27 Nov); the crown was ~5 % until the user said "5 % crown is too low, make it 7.5 %"
    288: (4, 5, 7, 10, 13.5),  # crown 8.4 % (14 = 6.3 %); Payload Rush Hour: push, any 24 hours (best 19.7 min)
    289: (6, 9, 12, 20, 30),  # crown 7.4 %; Payload Long Haul: push, any 7 days (best 41.4 min)
    290: (0.75, 0.9, 1, 2, 3.25),  # a bit harder (user, 2026-11-28): 61 / 44 / 16 / 6.3 %, was 0.5 / 1 / 2 / 3 = 79 / 44 / 16 / 9.5 %; Payload Gridlock: block, any 24 hours (best 5.0 min)
    291: (1, 1.5, 2, 3.5, 6),  # crown 7.4 %; Payload Blockade: block, any 7 days (best 11.2 min)
    292: (10, 15, 20, 30, 38),  # crown 7.4 %; Conquest of Kronos II: wins, any 7 days (best 123)
    98: (5, 25, 50, 100, 200),  # November's pace over 4 months, round numbers (user, 2026-11-29, review of the All Time ladders: "apply all"): 86 / 39 / 21 / 4.2 % of the 95 regulars, was (5, 15, 25, 40, 50); rounder numbers (user, 2026-11-27), was (5, 14, 23, 38, 53); halfway to November's pace (user, 2026-11-26);  # Payload Freight Train (Payload) (2026-11-11, user: crown for about 5 % (volume) of regulars after the death and bounds corrections; was 3.3/8.6/15/25/46)
    100: (40, 100, 150, 250, 500),  # November's pace over 4 months, round numbers (user, 2026-11-29, review of the All Time ladders: "apply all"): 77 / 38 / 19 / 6.3 % of the 95 regulars, was (40, 82, 125, 150, 225); rounder numbers (user, 2026-11-27), was (38, 79, 120, 150, 230); halfway to November's pace (user, 2026-11-26);  # Dance Floor Legend (user, 2026-11-05: nobody had reached 12480, 5th best since 1 Aug 116; was 48/240/960/3120/12480)
    101: (2, 4, 6, 8, 10),  # Starburst Stream
    102: (2, 4, 6, 8, 10),  # Protostar Power Trip
    103: (2, 4, 6, 8, 10),  # Quark Storm
    104: (2, 4, 6, 8, 10),  # Here, There and Everywhere
    105: (20, 40, 60, 100, 200),  # Starburst Veteran
    106: (20, 40, 60, 100, 200),  # Protostar Veteran
    107: (20, 40, 60, 100, 200),  # Quark Veteran
    108: (20, 40, 60, 100, 200),  # Translocator Veteran
    112: (20, 40, 60, 100, 200),  # Overcharged (renamed 2026-11-26, user; was "Overclocked")
    114: (20, 27, 35, 50, 70),  # November's pace over 4 months, round numbers (user, 2026-11-29, review of the All Time ladders: "apply all"): 74 / 43 / 21 / 9.5 % of the 95 regulars, was (20, 22, 25, 35, 45); rounder numbers (user, 2026-11-27), was (18, 22, 26, 35, 46); halfway to November's pace (user, 2026-11-26);  # Lobby Regular (Activity) (2026-11-11, user: crown for about 5 % (volume) of regulars after the death and bounds corrections; was 10/19/31/47/75)
    115: (7, 8.5, 10, 12, 15),  # halfway to November's pace (user, 2026-11-26);  # Loyal Bot (2026-11-11, user: crown for about 5 % (volume) of regulars after the death and bounds corrections; was 6/11/16/23/32)
    117: (5, 12, 20, 40, 70),  # November's pace over 4 months (user, 2026-11-28): 82 / 44 / 21 / 9.5 % of the 95 regulars, was 5 / 20 / 30 / 35 (crown 22 % at that pace); rounder numbers (user, 2026-11-27), was (5, 12, 19, 30, 36); halfway to November's pace (user, 2026-11-26);  # Time Well Wasted on Kronos II (Activity) (2026-11-11, user: crown for about 5 % (volume) of regulars after the death and bounds corrections; was 3.5/7.7/14/26/43)
    122: (1, 5, 10, 25, 50),  # November's pace over 4 months, round numbers (user, 2026-11-29, review of the All Time ladders: "apply all"): 80 / 52 / 20 / 8.4 % of the 95 regulars, was (1, 5, 8, 13, 18); harder (user, 2026-11-28, crown was 15.8 %; "around 10 %"): 8 / 13 / 18 = 26 / 15 / 9.5 % of the 95 regulars (25+ games since 1 Aug, 2v2 rule); was 1/3/7/12;  # Grand Tour
    127: (5, 8, 10, 15, 20),  # Star Power
    128: (5, 8, 10, 15, 20),  # Protostar Powerhouse
    129: (5, 8, 10, 15, 20),  # Quark Quake
    130: (5, 8, 10, 15, 20),  # Blink and You'll Miss It
    131: (2, 4, 6, 8, 10),  # Full Charge
    132: (5, 8, 10, 15, 20),  # Charged Up
    133: (20, 40, 60, 100, 200),  # Blazar Veteran
    134: (20, 40, 60, 100, 200),  # Dot Field Veteran
    135: (2, 4, 6, 8, 10),  # Blazing Trail
    136: (2, 4, 6, 8, 10),  # Dot to Dot
    137: (5, 8, 10, 15, 20),  # Blazar Barrage
    138: (5, 8, 10, 15, 20),  # Dot Matrix
    265: (20, 40, 60, 100, 200),  # Attack Drone Veteran (user, 2026-11-20: the same gear numbers)
    266: (2, 4, 6, 8, 10),  # Attack Drone Ace
    267: (5, 8, 10, 15, 20),  # Attack Drone Swarm
    269: (20, 40, 60, 100, 200),  # Umbral Veil Veteran
    270: (2, 4, 6, 8, 10),  # Behind the Umbral Veil
    271: (5, 8, 10, 15, 20),  # Shrouded in the Umbral Veil
    273: (20, 40, 60, 100, 200),  # Circuit Breaker Veteran
    274: (2, 4, 6, 8, 10),  # Tripped the Breaker
    275: (5, 8, 10, 15, 20),  # Short Circuit
    142: (50, 55, 60, 67.5, 75),  # Statue (2026-11-11, user: eased and rounded after the play-area bounds, spawn points and death rules were corrected (stats version 16), which made it harder; was 54/61/67/73/80)  # loosened 2026-11-11 (user): steps of at least 8 % of the crown, the lower medals eased; was 50/55/60/70/75
    143: (70, 72, 75, 80, 87.5),  # crown 87.5 (user, 2026-11-28), was 85 (evenly spaced, 17 %); slightly easier (user, 2026-11-28): 70 / 75 / 80 / 88 = 68 / 48 / 27 / 10 %, was 75 / 80 / 85 / 90; Lone Echo at 10 m (user, 2026-11-28: 3.5 m was too close, "10 meters, but a lower percentage"): 75 / 80 / 85 / 90 = 48 / 27 / 17 / 8 % of the 130 regulars in the 1,657 local recent replays, 4+ min 3v3 games (the same pass at 3.5 m gave 51 / 21 / 11 / 8 % on the old targets); was (95, 96, 98, 99, 99.5) at 3.5 m (2026-11-26, user: harder, 95 / 98 / 99 / 99.5 = 53 / 24 / 13 / 9 % of the 219 regulars in the local stats-version-20 matches, 4+ min 3v3 games; 93 / 97 / 98 / 99 was 72 / 35 / 24 / 13 %) (2026-11-11, user: eased and rounded after the play-area bounds, spawn points and death rules were corrected (stats version 16), which made it harder; was 94.6/96.4/98.2/99.1/100)
    48: (2.6, 2.8, 3.0, 3.3, 3.65),  # above Cyberkinetic Enhancements at every medal (user, 2026-11-28: 7 days harder than all time): 75 / 50 / 22 / 5.3 % of the 95 regulars, was 2.25 / 2.75 / 3.25 / 3.65 = 90 / 65 / 27 / 5.3 %; The Wings of RAD_Wyvern (2026-11-11, user: crown for about 7.5 % of regulars after the death and bounds corrections; was 2.75/3/3.25/3.5/3.75)  # loosened 2026-11-11 (user): steps of at least 8 % of the crown, the lower medals eased; was 2.75/3/3.25/3.5/3.65
    145: (3.25, 3.5, 3.75, 4.25, 4.75),  # Speed Demon (2026-11-11, user: crown for about 7.5 % of regulars after the death and bounds corrections; was 3.5/3.75/4/4.5/5)  # loosened 2026-11-11 (user): steps of at least 8 % of the crown, the lower medals eased; was 3.5/3.75/4/4.5/4.75
    146: (3, 3.5, 4, 5, 6),  # 3 / 4 / 5 / 6 min = 58 / 33 / 18 / 6.5 % on the player's own time on the point (stats version 24; user, 2026-11-29: "personal, not team"), of the 92 regulars with 10+ Capture Point games in the 846 local replays 25 Oct-29 Nov (best 22.8 min); was 3.5 / 4 / 4.5 / 5 on the team's rising progress (45 / 33 / 24 / 18 % on the new count); Point Guard, back 2026-11-28 (user): 89 / 42 / 16 / 6.3 % of the 95 regulars (best 5.5 min); 2 / 3.5 / 4 / 4.5 gave everyone bronze and 16 % the crown. Was 2/3/3.5/4/4.5 (user, 2026-11-05: nobody had reached 6.5, best since 1 Aug 5; was 2/3/3.5/5.5/6.5)
    # Capture and contested time in any 24 hours / any 7 days / all time (user, 2026-11-28: the periods around the one-game
    # Point Guard / Contested Point). ~70 / 40 / 20 / 7.5 % of the 95 regulars (25+ games since 1 Aug, 2v2 rule, local copy to
    # 27 Nov; the 7-day shares with the 3-day rule); all time on November's pace over 4 months (best since 1 Aug: 483 / 225 min).
    296: (5, 7.5, 10, 20, 25),  # 5 / 10 / 20 / 25 min = 82 / 45 / 14 / 6.5 % on the player's own time on the point (stats version 24; user, 2026-11-29: "personal, not team"), of the 92 regulars with 10+ Capture Point games in the 846 local replays 25 Oct-29 Nov (best 66 min); was 12 / 20 / 28 / 35 on the team's rising progress (37 / 14 / 5 / 1 % on the new count); Capture Point Marathon: capture, any 24 hours, 77 / 35 / 20 / 7.4 % (best 56 min)
    297: (10, 15, 20, 35, 70),  # 10 / 20 / 35 / 70 min = 75 / 40 / 17 / 5.4 % on the player's own time on the point (stats version 24; user, 2026-11-29: "personal, not team"), of the 92 regulars with 10+ Capture Point games in the 846 local replays 25 Oct-29 Nov, with the 3-day rule (best 146 min); was 25 / 40 / 55 / 90 on the team's rising progress (27 / 13 / 10 / 3 % on the new count); Capture Point Landlord: capture, any 7 days, 69 / 40 / 22 / 7.4 % (best 213 min)
    298: (50, 75, 100, 250, 400),  # 50 / 100 / 250 / 400 min = 80 / 45 / 20 / 8.7 % on the player's own time on the point (stats version 24; user, 2026-11-29: "personal, not team"), of the 92 regulars with 10+ Capture Point games in the 846 local replays 25 Oct-29 Nov, their last 30 days four times over; was 90 / 180 / 340 / 600 on the team's rising progress (52 / 25 / 17 / 4 % on the new count); Capture Point Real Estate: capture, all time, 68 / 40 / 20 / 6.3 % projected
    299: (2, 2.5, 3, 5, 10),  # 2 / 3 / 5 / 10 min = 63 / 39 / 23 / 5.4 % on the player's own contested time on the point (point_contested_s, stats version 24; user, 2026-11-29: "Option A", personal like the capture ones), of the 92 regulars with 10+ Capture Point games in the 846 local replays 25 Oct-29 Nov (best 33 min); was 6 / 10 / 15 / 20 on the match's contested time; Capture Point Standoff: contested, any 24 hours, 73 / 38 / 19 / 7.4 % (best 44 min)
    300: (3, 4, 5, 10, 25),  # 3 / 5 / 10 / 25 min = 69 / 46 / 19 / 5.4 % on the player's own contested time on the point (point_contested_s, stats version 24; user, 2026-11-29: "Option A", personal like the capture ones), of the 92 regulars with 10+ Capture Point games in the 846 local replays 25 Oct-29 Nov, with the 3-day rule (best 50 min); was 12 / 20 / 30 / 50 on the match's contested time; Capture Point Stalemate: contested, any 7 days, 69 / 37 / 18 / 7.4 % (best 93 min)
    301: (15, 20, 30, 75, 150),  # 15 / 30 / 75 / 150 min = 73 / 42 / 19 / 6.5 % on the player's own contested time on the point (point_contested_s, stats version 24; user, 2026-11-29: "Option A", personal like the capture ones), of the 92 regulars with 10+ Capture Point games in the 846 local replays 25 Oct-29 Nov, their last 30 days four times over; was 40 / 80 / 160 / 325 on the match's contested time; Capture Point Gridlock: contested, all time, 72 / 42 / 20 / 7.4 % projected
    126: (25, 50, 75, 100, 120),  # Medal Collector (user, 2026-11-29: "pretty much should be one of the last achievements, its a passive one"): 25 / 75 / 100 / 120 = 62 / 26 / 13 / 1.1 % of the 95 regulars at November's pace over 4 months, the Combat cards included (best 124, then 119, 119, 118, 116, of ~200); 10 / 50 / 90 / 110 an hour earlier (8.4 % crown); was MEDAL_LEVELS after _harder, 5 / 25 / 65 / 98 (16 % crown)
    148: (5, 25, 50, 100, 200),  # November's pace over 4 months, round numbers (user, 2026-11-29, review of the All Time ladders: "apply all"): 86 / 36 / 15 / 7.4 % of the 95 regulars, was (5, 10, 15, 30, 50); rounder numbers (user, 2026-11-27), was (3, 9, 16, 29, 50); halfway to November's pace (user, 2026-11-26);  # One-Trick Pony
    149: (2, 3, 4, 5, 6),  # Loadout Roulette (user, 2026-11-05: nobody had reached 10, best since 1 Aug 6; was 4/5/6/9/10)
    150: (8, 16, 24, 32, 40),  # Mime Troupe (2026-11-27, user: doubled again; an emote takes 2-4 s with no cooldown, so 40 is 80-160 s of a 4+ min game; was 4/8/12/16/20) (2026-11-26, user: doubled, "feasible, people just don't do it regularly"; the best regular in the 1,538 newest local replays had 5, the archive's best since 1 Aug was 11) (user, 2026-11-05: nobody had reached 26, best since 1 Aug 11; was 4/8/12/21/26)
    151: (16, 20, 24, 28, 32),  # Showbot (2026-11-27, user: doubled again; an emote takes 2-4 s with no cooldown; was 8/10/12/14/16) (2026-11-26, user: doubled; 10 / 4 / 2 / 1 % of the 125 regulars in the 1,538 newest local replays, was 28 / 15 / 10 / 10 %; record 18) (2026-11-11, user: crown for about 7.5 % of regulars after the death and bounds corrections; was 4/6/8/10/14)
}


# --- quick windows --------------------------------------------------------------------------------
# A busy player has thousands of overlapping 24-hour / 7-day windows, and adding every one of them up again for every rule
# was nearly all of the time. `count.limits(windows)` gives, per window, a number the count can never be above, from
# running totals; only windows that can still beat the best one so far are then counted for real, by the same function as
# before, so the answers are the same. A count without `limits` is simply asked for every window.
LIMIT_SLACK = 2e-6  # running totals of floats and the averages' 6 decimals: closer than this is counted for real


def _next_days(starts: list[datetime]) -> list[int]:
    """For each start the position of the first one 24+ hours later (the number of starts when there is none; one more
    entry for that position itself, so it can be followed again)."""
    out, k, n = [], 0, len(starts)
    for start in starts:
        limit = start + DAY
        while k < n and starts[k] < limit:
            k += 1
        out.append(k)
    return out + [n]


class Columns:
    """One player's games in time order, with running totals shared by the rules, the periods, and evaluate /
    unlock_dates / medal_times when they are given the same one."""

    def __init__(self, games):
        self.games = sorted(games, key=lambda g: g.start_dt)
        self.starts = [g.start_dt for g in self.games]
        self._sums: dict = {}
        self._groups: dict = {}

    def sums(self, value) -> list:
        """Running total of value(game), from 0: the total of games i..j-1 is sums[j] - sums[i]."""
        got = self._sums.get(value)
        if got is None:
            got = self._sums[value] = list(accumulate(map(value, self.games), initial=0))
        return got

    def groups(self, period: str):
        got = self._groups.get(period)
        if got is None:
            got = self._groups[period] = _groups(self.games, period, self)
        return got

    @cached_property
    def next_day(self) -> list[int]:
        return _next_days(self.starts)

    @cached_property
    def last_week(self) -> list:
        """The 7 days up to the latest game."""
        return self.games[bisect_right(self.starts, self.starts[-1] - WEEK):] if self.games else []


class _Rolling(Sequence):
    """_rolling_weeks as (first, end) positions: a window's list of games is only made when it is asked for."""

    def __init__(self, columns: Columns, maximal: bool, length: timedelta):
        self.columns, self.ranges = columns, []
        self.tops: dict = {}  # _limits, per count
        starts, end, prev_end = columns.starts, 0, 0
        for i, start in enumerate(starts):
            limit = start + length
            end = max(end, i + 1)
            while end < len(starts) and starts[end] < limit:
                end += 1
            if maximal and i and end == prev_end:
                continue
            self.ranges.append((i, end))
            prev_end = end

    def __len__(self):
        return len(self.ranges)

    def __getitem__(self, k):
        i, j = self.ranges[k]
        return self.columns.games[i:j]


def _limits(count, windows) -> list | None:
    limits = getattr(count, "limits", None)
    if limits is None or not isinstance(windows, _Rolling) or not windows.ranges:
        return None
    if count not in windows.tops:
        windows.tops[count] = limits(windows)
    return windows.tops[count]


def _adds(count, value):
    """Marks `count` as adding up value(game) >= 0 over its games."""
    count.adds, count.limits, count.running = value, _sum_limits(value), lambda columns: columns.sums(value)
    return count


def _least_running(values):
    """`running` of a count that is the lowest of several totals."""
    return lambda columns: list(map(min, *(columns.sums(v) for v in values)))


def _sum_limits(value):
    """Limits of a count that adds up value(game) >= 0."""
    def limits(windows):
        total = windows.columns.sums(value)
        return [total[j] - total[i] for i, j in windows.ranges]
    return limits


def _reached_at(rule: "Rule", columns: Columns, need: float, level: float | None) -> int:
    """How many of the first games it takes until the score is `need` (the score of all of them is). Counts only grow, so
    a binary search finds it. With `count.running` (the count after 0, 1, 2 ... games) the place is looked up there, and
    the rule itself is only asked on both sides of it."""
    ordered = columns.games
    lo, hi = 1, len(ordered)
    running = getattr(rule.count, "running", None)
    if running is not None and level is not None:
        k = min(max(bisect_left(running(columns), level), 1), hi)
        if rule.score(ordered[:k]) >= need:
            hi = k
            if k == 1 or rule.score(ordered[:k - 1]) < need:
                return k
        else:
            lo = min(k + 1, hi)
    while lo < hi:
        mid = (lo + hi) // 2
        if rule.score(ordered[:mid]) >= need:
            hi = mid
        else:
            lo = mid + 1
    return lo


def _contenders(count, windows, tops):
    """(value, position) of the windows that could be the best, highest limit first."""
    best = None
    for k in sorted(range(len(tops)), key=tops.__getitem__, reverse=True):
        top = tops[k]
        if best is not None and (top < best - LIMIT_SLACK or top <= 0):
            break
        value = count(windows[k])
        best = value if best is None else max(best, value)
        yield value, k


def _best(count, windows):
    """max(count(window)) over the windows, 0 without any."""
    tops = _limits(count, windows)
    if tops is None:
        return max((count(g) for g in windows if g), default=0)
    if max(tops) <= 0:
        return count(windows[0])
    best = None
    for value, k in _contenders(count, windows, tops):
        if best is None or value > best:
            best = value
        if type(best) is int and best >= tops[k]:  # whole numbers: the windows left can only be equal
            break
    return best


def _ladder(id_: int, name: str, what: str, icon: str | None, count, levels: tuple[float, ...], period: str = "all",
            unit: str = "", raise_all_time: bool = True, **kw) -> "Rule":
    """A medal ladder: `count` is evaluated per period group (game / day / week / all time); the best group counts.
    The text lists every target. All-time count ladders are raised by _all_time; diamond and platinum are made harder by
    _harder, then platinum of the gear Veteran ladders is eased by _easier_platinum. The Mega Prize ladder and Medal Collector (meta) keep their written targets."""
    gear_veteran = levels == GEAR_VETERAN  # one ladder for all gear, so one platinum target for all gear
    if period == "all" and raise_all_time and not kw.get("meta"):
        levels = _all_time(levels, unit)
    levels = _harder(levels, unit)
    if gear_veteran:
        levels = (*_scaled(_easier_platinum(levels), VETERAN_HARDER)[:3], *VETERAN_TOP)
    levels = four_medals(levels)
    targets = ", ".join(f"{_num(n)}{unit} {medal}" for n, medal in zip(levels, LEVELS))
    return Rule(id_, name, f"{what} ({targets})", period, icon, _levelled(count, levels), levels=levels, count=count,
                unit=unit, **kw)


def _tiered(id_: int, name: str, what: str, icon: str | None, pred, levels: tuple[float, ...], period: str = "all", **kw) -> "Rule":
    """Ladder over the number of games matching `pred`."""
    def matching(games):
        return sum(1 for g in games if pred(g))
    return _ladder(id_, name, what, icon, _adds(matching, lambda g: 1 if pred(g) else 0), levels, period, **kw)


def clamp(v: float) -> float:
    return max(0.0, min(1.0, v))


def ratio(num: float, den: float) -> float:
    return num / den if den else 0.0


def _only(slot: str, code: str, need: int):
    def only(games):
        return sum(1 for g in games if g.share(slot, code) >= ONLY_SHARE) / need
    only.use_only = True
    return only


def _count(pred, need: int):
    return lambda games: sum(1 for g in games if pred(g)) / need


def rolling_days(games, enough: int | None = None) -> int:
    """The "different days" of the 3-day rule, rolling (user, 2026-11-29: "i still want it to be a rolling 24 hours", no
    cut-off at a set time of day): the first game is day 1, the first game 24+ hours after it day 2, the first 24+ hours
    after that day 3, and so on. Until then a day was the UK calendar date, so a game at 21:30 and one the next morning
    were 2 days, and the 27 Nov 21:20 launch gave 3 days in under 27 hours; now the 3rd day comes 48+ hours after the
    first game. Greedy from the first game: the most games that are each 24+ hours apart. Stops at `enough`."""
    n, last = 0, None
    for g in sorted(games, key=lambda g: g.started_at):
        if last is None or g.start_dt - last >= DAY:
            n, last = n + 1, g.start_dt
            if n == enough:
                break
    return n


_attr = lru_cache(maxsize=None)(attrgetter)  # one function per name, so its running total is kept once


def _seconds_in_bounds(g) -> float:
    return ratio(g.in_bounds, g.frame_rate)


class _AvgValue:
    """100 x sum(attr) / in-bounds frames over the games (percent), or sum(attr) / frames when scale is 1 (speed).
    0 until min_games games (all-time averages ramp: 50+ games), until min_in_bounds_s seconds in bounds in total and
    until min_days different days (7-day averages: one short game or one session cannot set the week). `game_min_s`: only
    games with at least this long in bounds count at all (all-time averages, GAME_MIN_IN_BOUNDS_S); the others are skipped."""

    def __init__(self, attr: str, scale: float = 100.0, min_games: int = 0, min_in_bounds_s: float = 0.0, min_days: int = 0,
                 game_min_s: float = 0.0):
        self.attr, self.scale, self.min_games = attr, scale, min_games
        self.min_in_bounds_s, self.min_days, self.game_min_s = min_in_bounds_s, min_days, game_min_s

    def counts(self, g) -> bool:
        """Does this game count at all (game_min_s in bounds)?"""
        return not self.game_min_s or ratio(g.in_bounds, g.frame_rate) >= self.game_min_s

    def _value(self, total: float, frames: int, n: int, seconds: float, days: int) -> float:
        if n < self.min_games or seconds < self.min_in_bounds_s or days < self.min_days:
            return 0.0
        return round(self.scale * ratio(total, frames), 6)

    def __call__(self, games) -> float:
        if self.game_min_s:
            games = [g for g in games if self.counts(g)]
        return self._value(sum(getattr(g, self.attr) for g in games), sum(g.in_bounds for g in games), len(games),
                           sum(ratio(g.in_bounds, g.frame_rate) for g in games),
                           rolling_days(games, self.min_days) if self.min_days else 0)

    def limits(self, windows) -> list | None:
        """The average from running totals; 0 for a window that is too short or on too few days."""
        if self.game_min_s or self.min_games:
            return None
        c = windows.columns
        total, frames, seconds = c.sums(_attr(self.attr)), c.sums(_attr("in_bounds")), c.sums(_seconds_in_bounds)
        out = []
        for i, j in windows.ranges:
            last = i
            for _ in range(self.min_days - 1):
                last = c.next_day[last]
            n = frames[j] - frames[i]
            out.append(self.scale * (total[j] - total[i]) / n
                       if n and last < j and seconds[j] - seconds[i] >= self.min_in_bounds_s - LIMIT_SLACK else 0.0)
        return out

    def first_reached(self, ordered: list, need: float) -> int | None:
        """Index of the game at which the running average first reached `need` (it can drop again later, so the
        binary search used for counts does not apply)."""
        total = frames = seconds = n = days = 0
        last = None
        for i, g in enumerate(ordered):
            if not self.counts(g):
                continue
            n += 1
            total += getattr(g, self.attr)
            frames += g.in_bounds
            seconds += ratio(g.in_bounds, g.frame_rate)
            if last is None or g.start_dt - last >= DAY:  # rolling_days, one game at a time
                days, last = days + 1, g.start_dt
            if self._value(total, frames, n, seconds, days) >= need:
                return i
        return None


class _BestRunAvg(_AvgValue):
    """The best average (sum(attr) / in-bounds frames x scale) over any `run` games in a row, however long they took; 0
    with fewer games. Linear: a sliding window over the games in time order. first_reached is the window's last game."""

    def __init__(self, attr: str, scale: float, run: int, game_min_s: float = 0.0):
        super().__init__(attr, scale, run, game_min_s=game_min_s)
        self.window_note = f"Best {run} games in a row"

    def _windows(self, games):
        """(value, index of the window's last game) for every run of `min_games` games, oldest first."""
        run = self.min_games
        if len(games) < run:
            return
        ordered = sorted(games, key=lambda g: g.start_dt)
        index = [i for i, g in enumerate(ordered) if self.counts(g)]  # games under game_min_s in bounds are skipped
        if len(index) < run:
            return
        ordered = [ordered[i] for i in index]
        values = [getattr(g, self.attr) for g in ordered]
        frames_of = [g.in_bounds for g in ordered]
        total, frames = sum(values[:run]), sum(frames_of[:run])
        for last in range(run - 1, len(ordered)):
            if last >= run:
                total += values[last] - values[last - run]
                frames += frames_of[last] - frames_of[last - run]
            yield round(self.scale * ratio(total, frames), 6), index[last]  # position among all the games, skipped ones too

    def __call__(self, games) -> float:
        return max((v for v, _ in self._windows(games)), default=0.0)

    def first_reached(self, ordered: list, need: float) -> int | None:
        return next((last for v, last in self._windows(ordered) if v >= need), None)


def _full(value, min_s: float = FULL_GAME_S):
    """Per-game rules: only games played at least FULL_GAME_S (or `min_s`)."""
    def full(games):
        return value(games) if games and games[0].play_time_s >= min_s else 0.0
    full.min_length = True  # shown as a rule note
    full.min_s = min_s
    return full


def _gearhead_run(games):
    """Longest run of consecutive games on one single loadout. Only games of 4+ minutes with 3+ players per team count (a
    short appearance neither extends nor breaks a run), and a game with no loadout data is skipped; a game with no single
    main loadout (90 %) ends the run (user, 2026-11-05)."""
    best = run = 0
    prev = None
    for g in sorted(games, key=lambda g: g.started_at):
        if g.play_time_s < FULL_GAME_S or not g.enough_players or not g.loadouts:
            continue
        key = g.main_loadout()
        run = run + 1 if key is not None and key == prev else (1 if key else 0)
        prev = key
        best = max(best, run)
    return best


_gearhead_run.min_length = _gearhead_run.enough_players = True  # shown as rule notes


def _gearhead_limits(windows):
    """The longest run (over all games) that any game of the window is part of so far, and no more than its games."""
    runs, run, prev = [], 0, None
    for g in windows.columns.games:
        if g.play_time_s < FULL_GAME_S or not g.enough_players or not g.loadouts:
            runs.append(0)
            continue
        key = g.main_loadout()
        run = run + 1 if key is not None and key == prev else (1 if key else 0)
        prev = key
        runs.append(run)
    return [min(max(runs[i:j]), j - i) for i, j in windows.ranges]


_gearhead_run.limits = _gearhead_limits


PEW_PEW_MIN_S = FULL_GAME_S  # recordings shorter than this are ignored (4 min = half an average game; revisit, user 2026-11-04)
PEW_PEW_MAX_DEATHS = 5  # was 3 in the original text; raised by the user (2026-10-30)


def _pew_pew_proof(games):
    """Most games in a row (4+ minutes, 3+ players per team) that average fewer than PEW_PEW_MAX_DEATHS deaths per game, on
    at least WEEK_MIN_DAYS different days. Exactly the limit is not fewer. Recordings shorter than PEW_PEW_MIN_S are
    ignored: a spectator bot that joins late only sees the tail of a game, with few deaths. Every 7-day window starting at a
    game is checked (all_windows): a later window is not a part of an earlier one for this count."""
    best = deaths = days = 0
    last = None
    for n, g in enumerate(sorted((g for g in games if g.play_time_s >= PEW_PEW_MIN_S and g.enough_players),
                                 key=lambda g: g.started_at), 1):
        deaths += g.deaths
        if last is None or g.start_dt - last >= DAY:  # rolling_days, one game at a time
            days, last = days + 1, g.start_dt
        if deaths / n < PEW_PEW_MAX_DEATHS and days >= WEEK_MIN_DAYS:
            best = n
    return best


_pew_pew_proof.min_length = _pew_pew_proof.enough_players = _pew_pew_proof.all_windows = True


def _pew_pew_limits(windows):
    """What _pew_pew_proof gives, from running totals: n games with fewer than PEW_PEW_MAX_DEATHS * n deaths means the
    total "deaths - PEW_PEW_MAX_DEATHS" is lower after the last of them than before the first."""
    games = windows.columns.games
    at = [i for i, g in enumerate(games) if g.play_time_s >= PEW_PEW_MIN_S and g.enough_players]
    over = list(accumulate((games[i].deaths - PEW_PEW_MAX_DEATHS for i in at), initial=0))
    days = _next_days([games[i].start_dt for i in at])
    out, first, end = [], 0, 0
    for i, j in windows.ranges:  # both only move forward
        while first < len(at) and at[first] < i:
            first += 1
        while end < len(at) and at[end] < j:
            end += 1
        least = first  # the game that starts the last day needed: it must be among the n
        for _ in range(WEEK_MIN_DAYS - 1):
            least = days[least]
        n = end
        while n > least and over[n] >= over[first]:
            n -= 1
        out.append(n - first if n > least else 0)
    return out


_pew_pew_proof.limits = _pew_pew_limits


# The Test Drives ("use <item> for 3 minutes in one game", ids 179-197, 268, 272, 276) were retired on 2026-11-26 (user, D63):
# 22 near-identical rules filled the one-game page; Veteran and the "only <item>" ladders cover the same gear.


def _released_gear() -> tuple[list[str], list[str], list[str]]:
    """(weapons, tac mods, ordnances) in use, the most played first (archive hours, 2026-11-04): 8 x 5 x 6 = 240 loadouts."""
    return (["assault", "scout", "blaster", "rocket", "rifle", "magnum", "smg", "chain"],
            ["heal", "wraith", "sensor", "shield", "buff"],
            ["det", "burst", "stun", "arc", "loc", "dot"])


_RELEASED_SETS = [frozenset(x) for x in _released_gear()]


def _is_released(key: tuple[str, str, str]) -> bool:
    weapons, tacmods, ordnances = _RELEASED_SETS
    return key[0] in weapons and key[1] in tacmods and key[2] in ordnances


def _loadouts_tried(games) -> set[tuple[str, str, str]]:
    """Released loadouts (weapon, tac mod, ordnance) played at least LOADOUT_USED_S in total."""
    seconds: dict[tuple[str, str, str], float] = {}
    for g in games:
        rate = g.frame_rate or 20
        for key, frames in g.loadouts.items():
            seconds[key] = seconds.get(key, 0) + frames / rate
    return {k for k, s in seconds.items() if s >= LOADOUT_USED_S and _is_released(k)}


def _loadouts_running(columns) -> list[int]:
    seconds: dict[tuple[str, str, str], float] = {}
    out, n = [0], 0
    for g in columns.games:
        rate = g.frame_rate or 20
        for key, frames in g.loadouts.items():
            before = seconds.get(key, 0)
            seconds[key] = now = before + frames / rate
            n += before < LOADOUT_USED_S <= now and _is_released(key)
        out.append(n)
    return out


def _loadouts_used(games):
    """Different released loadouts (of 240: 8 weapons x 5 tac mods x 6 ordnances) played at least 1 minute in total."""
    return len(_loadouts_tried(games))


_loadouts_used.running = _loadouts_running


@lru_cache(maxsize=None)
def _gear_name(slot: str, code: str) -> str:
    return gear.lookup({"weapon": gear.WEAPONS, "tacmod": gear.TACMODS, "ordnance": gear.ORDNANCES}[slot], code).display_name


def loadout_hints(games, n: int = 3) -> dict:
    """For "I Use All the Loadouts" (67): `try_next`, the `n` easiest loadouts not tried yet (loadouts_to_try), and `untried`, every
    loadout not tried yet (user, 2026-11-27: "show the player which combination hasn't been used yet"): per weapon and
    ordnance pair that has any left, the tac mods not used with it, by display name, in the most played order."""
    tried = _loadouts_tried(games)
    weapons, tacmods, ordnances = _released_gear()
    untried = []
    for w in weapons:
        for o in ordnances:
            left = [_gear_name("tacmod", t) for t in tacmods if (w, t, o) not in tried]
            if left:
                untried.append({"weapon": _gear_name("weapon", w), "ordnance": _gear_name("ordnance", o), "tacmods": left})
    return {"try_next": loadouts_to_try(games, n, tried), "untried": untried}


def loadouts_to_try(games, n: int = 3, tried: set | None = None) -> list[dict]:
    """The `n` loadouts this player has not tried yet, made of the most played gear (so they are easy to find a game with)."""
    tried = _loadouts_tried(games) if tried is None else tried
    weapons, tacmods, ordnances = _released_gear()
    todo = sorted(((wi + ti + oi, w, t, o) for wi, w in enumerate(weapons) for ti, t in enumerate(tacmods) for oi, o in enumerate(ordnances)
                   if (w, t, o) not in tried))
    return [{"weapon": w, "tacmod": t, "ordnance": o,
             "label": " · ".join((gear.lookup(gear.WEAPONS, w).display_name, gear.lookup(gear.ORDNANCES, o).display_name, gear.lookup(gear.TACMODS, t).display_name))}
            for _, w, t, o in todo[:n]]


LOADOUT_RULE_ID = 67
RELEASED = {c for c, _, _ in WEAPONS + ORDNANCES + TACMODS}


def _equipables_used(games):
    used = set()
    for g in games:
        for slot in SLOTS:
            used |= g.used(slot)
    return len(used & RELEASED)


ALL_GEAR = set(gear.WEAPONS) | set(gear.ORDNANCES) | set(gear.TACMODS)  # the 22 items in the game, experimental ones too
GEAR_BITS = {code: 1 << i for i, code in enumerate(sorted(ALL_GEAR))}
VERSATILE_ITEMS = 12


def _days_all_equipables(games):
    """Days (recorder-local calendar days) on which VERSATILE_ITEMS different items were used: any 12 of the 22 (user,
    2026-11-28: "this should be any 12 items"; was all 12 standard ones). Unknown codes (the medigun) do not count."""
    masks = []
    days = _groups(games, "day")
    for g in days.columns.games:
        masks.append(g._items)
    return sum(1 for i, j in days.ranges if reduce(or_, masks[i:j]).bit_count() >= VERSATILE_ITEMS)


def _games_using(slot: str, code: str):
    def games_using(games):
        return sum(1 for g in games if code in g._main[slot])
    games_using.main_item = True  # shown as a rule note
    return _adds(games_using, _is_main(slot, code))


@lru_cache(maxsize=None)
def _is_only(slot: str, code: str):
    return lambda g: 1 if code in g._only[slot] else 0


def _only_games(slot: str, code: str, min_days: int = 0):
    """Games with only this item. `min_days` (7-day rules): the count stops at WEEK_GEAR_FREE (silver) unless these games
    fall on that many different days, so one evening cannot fill the week but bronze and silver need no spread (user,
    2026-11-05; gold and up since 2026-11-30). Adding games never lowers it, so maximal windows are enough."""
    def only_games(games):
        hits = [g for g in games if code in g._only[slot]]
        if not min_days or len(hits) <= WEEK_GEAR_FREE:
            return len(hits)
        return len(hits) if rolling_days(hits, min_days) >= min_days else WEEK_GEAR_FREE
    only_games.use_only = True  # shown as a rule note
    only_games.min_days = min_days
    only_games.limits = _sum_limits(_is_only(slot, code))
    if min_days:  # "held" in evaluate: the games the 3-day rule does not count yet
        only_games.uncapped = lambda games: sum(1 for g in games if code in g._only[slot])
        only_games.cap = WEEK_GEAR_FREE
    return only_games


def _all_used(slot: str, codes: set[str]):
    """Share of `codes` used (10%+ of a game) in these games."""
    return lambda games: len(set().union(*(g.used(slot) for g in games)) & codes) / len(codes)


def _win_streak(games):
    """Longest run of wins over games with a result (games without a result are skipped)."""
    best = run = 0
    for g in sorted(games, key=lambda g: g.started_at):
        if g.winner is None:
            continue
        run = run + 1 if g.won else 0
        best = max(best, run)
    return best


def _day_streak(games):
    """Longest run of consecutive calendar days with at least one game."""
    best = run = 0
    prev = None
    for day in sorted({g.day for g in games}):
        run = run + 1 if prev is not None and (day - prev).days == 1 else 1
        best, prev = max(best, run), day
    return best


def _fewest_wins(games):
    """Wins on the map where the player has the fewest (all four maps count)."""
    return min(sum(1 for g in games if g.map == m and g.won) for m in MAPS)


_map_wins = [lambda g, m=m: 1 if g.map == m and g.won else 0 for m in MAPS]


@lru_cache(maxsize=None)
def _is_main(slot: str, code: str):
    return lambda g: 1 if code in g._main[slot] else 0


def _least_used(slot: str, items):
    def least_used(games):
        return min(sum(1 for g in games if code in g.main_items(slot)) for code, *_ in items)
    least_used.main_item = True
    least_used.running = _least_running([_is_main(slot, code) for code, *_ in items])
    return least_used


def _least_used_equipable(games):
    return min(_least_used(slot, items)(games) for slot, items in (("weapon", WEAPONS), ("ordnance", ORDNANCES), ("tacmod", TACMODS)))


_least_used_equipable.main_item = True
_least_used_equipable.running = _least_running([_is_main(slot, code) for slot, items in (("weapon", WEAPONS), ("ordnance", ORDNANCES), ("tacmod", TACMODS))
                                                for code, *_ in items])


def _v4(count):
    """Challenges that only count games with at least MIN_PER_TEAM players per team (was 4v4 only, user 2026-11-03; 3+ from 2026-11-04; 2+ from
    2026-11-28, now for every challenge)."""
    def only_enough(games):
        games = [g for g in games if g.enough_players]
        return count(games) if games else 0.0
    only_enough.enough_players = True  # shown as a rule note
    only_enough.min_length = getattr(count, "min_length", False)
    only_enough.min_s = getattr(count, "min_s", FULL_GAME_S)
    if hasattr(count, "limits"):  # leaving games out never raises these
        only_enough.limits = count.limits
    if hasattr(count, "adds"):
        only_enough.adds = lambda g: count.adds(g) if g.enough_players else 0
        only_enough.running = lambda columns: columns.sums(only_enough.adds)
    return only_enough


_fewest_wins_enough = _v4(_fewest_wins)
_fewest_wins_enough.running = _least_running([lambda g, won=won: won(g) if g.enough_players else 0 for won in _map_wins])


def _on_the_map(g) -> bool:
    return g.in_bounds > 0 and g.in_bounds >= MIN_IN_BOUNDS_S * g.frame_rate


def _away_from_mates(games):
    """% of the in-bounds time more than 10 m from every teammate (4+ minute games only, see _full; 3.5 m until 2026-11-28). Needs
    MIN_IN_BOUNDS_S in bounds: a few seconds counted in bounds would otherwise reach 100 %. None = this replay has not
    been read again since the column was added (D57): no value yet, so no false medal during the re-read."""
    g = games[0]
    return 100.0 - _pct("lone_wolf_near")(games) if g.lone_wolf_near is not None and _on_the_map(g) else 0.0


def _untouchable(games):
    g = games[0]
    return 1.0 if g.won and g.deaths == 0 and _on_the_map(g) else 0.0


def _if_on_the_map(value):
    """Per-game rules: 0 unless the game has MIN_IN_BOUNDS_S in bounds."""
    return lambda games: value(games) if _on_the_map(games[0]) else 0.0


def _both_arms(games):
    g = games[0]
    return 1.0 if g.in_bounds and min(g.left_arm, g.right_arm) / g.in_bounds >= 0.4 else 0.0


ARM_SHARE = 0.90  # a game is a "left-arm" / "right-arm" game when that setting was at least 90 % of the in-bounds time


def _arm_game(g, side: str) -> bool:
    """Both Hands (user, 2026-11-06): a full game (4+ minutes, 1+ minute in bounds) played on one arm; a win is NOT needed.
    Simplified the same day: no standing-still check any more."""
    arm = g.left_arm if side == "left" else g.right_arm
    return (g.play_time_s >= FULL_GAME_S and _on_the_map(g) and arm >= ARM_SHARE * g.in_bounds)


def _switch_hitter(games):
    """Games with the left arm and games with the right arm: the smaller of the two counts (3 left + 1 right = 1)."""
    return min(sum(1 for g in games if _arm_game(g, side)) for side in ("left", "right"))


_left_game, _right_game = (lambda g: 1 if _arm_game(g, "left") else 0), (lambda g: 1 if _arm_game(g, "right") else 0)
_switch_hitter.limits = lambda windows: list(map(min, _sum_limits(_left_game)(windows), _sum_limits(_right_game)(windows)))


def _capture(g):
    return g.mode == "capture_point"


def _capture_minutes(games):
    """Minutes the player was on the point themselves, Capture Point games only (user, 2026-11-29: "the amount of time in the
    point (personal, not team)"; until then the time the team's capture progress was rising, which it also does, slowly,
    with nobody there). A game whose replay has not been read again yet (point_s None) adds nothing."""
    return sum(g.point_s or 0.0 for g in games if _capture(g)) / 60


def _contested_minutes(games):
    """Minutes the player was on the point themselves while it was contested (both teams on it), Capture Point games only
    (user, 2026-11-29; until then the match's contested time, wherever the player was). A game whose replay has not been
    read again yet (point_contested_s None) adds nothing."""
    return sum(g.point_contested_s or 0.0 for g in games if _capture(g)) / 60


_adds(_capture_minutes, lambda g: (g.point_s or 0.0) / 60 if _capture(g) else 0.0)
_adds(_contested_minutes, lambda g: (g.point_contested_s or 0.0) / 60 if _capture(g) else 0.0)


def _minutes_of(attr: str):
    """Minutes of `attr` (seconds per game) added up."""
    def minutes(games):
        return sum(getattr(g, attr) for g in games) / 60
    return _adds(minutes, lambda g: getattr(g, attr) / 60)


def _payload(g):
    return g.mode == "payload"


def _pub(g):
    return not g.private


def _pct(attr: str) -> "_AvgValue":
    return _AvgValue(attr)


def _week_average(attr: str, scale: float = 100.0) -> "_AvgValue":
    return _AvgValue(attr, scale, min_in_bounds_s=WEEK_MIN_IN_BOUNDS_S, min_days=WEEK_MIN_DAYS)


def _build_rules() -> list[Rule]:
    rules: list[Rule] = []
    # Daily (5-29): the most games in one calendar day
    names = {
        "assault": "One with the Pulsar", "blaster": "One with the Nova", "scout": "One with the Comet", "rocket": "One with the Meteor",
        "det": "Yeet and Delete", "stun": "Ride the Lightning", "arc": "Paralyzer", "burst": "RAD_DavidN Heal Us w/5th Map",
        "heal": "Damage Control", "sensor": "Search and Destroy", "shield": "n00b Protector 9000", "wraith": "Wraith",
    }
    i = 5
    for slot, items in (("weapon", WEAPONS), ("ordnance", ORDNANCES), ("tacmod", TACMODS)):
        for code, label, icon in items:
            rules.append(_ladder(i, names[code], f"Play games using only {label} in any 24 hours", icon,
                                 _only_games(slot, code), GEAR_DAY, "day"))
            i += 1
    rules += [
        _ladder(17, "Versatile Bot", "Days on which you used any 12 different items (weapons, ordnances and tac mods, experimental ones too)", None, _days_all_equipables, (1, 2, 4, 8, 15)),
        _tiered(18, "My Other Chassis Is a Toaster", "Play games in which you die no more than 3 times", "deaths",
                lambda g: g.play_time_s >= FULL_GAME_S and g.deaths <= 3, (1, 4, 7, 16, 24), estimated=True),
        _tiered(19, "Point Captured", "Play Capture Point games in any 24 hours", "capture_point", _capture, (5, 7, 9, 12, 17), "day"),
        _tiered(20, "Checkpoint Reached", "Play Payload games in any 24 hours", "payload", _payload, (5, 7, 9, 12, 17), "day"),
        _ladder(21, "Full Team Salvo", "Share of one game spent close to a teammate, with at least 1 minute in bounds", "team_proximity",
                _full(_if_on_the_map(_pct("near_mate"))), (45, 55, 65, 80, 92), "game", "%"),
        _ladder(22, "Can We Talk About This?", "Share of one game spent close to an enemy, with at least 1 minute in bounds", "enemy_proximity",
                _full(_if_on_the_map(_pct("near_enemy"))), (10, 25, 40, 55, 75), "game", "%"),
        _ladder(23, "Super Ultra Hyper Turbo", "Reach a high top speed in one game", "launch",
                _v4(_full(lambda gs: gs[0].top_speed)), (14, 17, 20, 20, 23), "game", " m/s"),  # 4+ min games, 3+ per team (user, 2026-11-26)
        _ladder(24, "I’m Bat Bot", "Share of one game spent upside down", "inverted",
                _full(_pct("upside")), (15, 30, 55, 80, 92), "game", "%"),
    ]
    for rid, name, m in ((25, "Constant Contesting", "dyson"), (26, "Blast Furnace", "combustion"),
                         (27, "Meltdown on Fission", "fission"), (28, "Bird of Prey", "surge")):
        rules.append(_tiered(rid, name, f"Play games on {m.title()} in any 24 hours", m,
                             lambda g, m=m: g.map == m, (3, 4, 6, 8, 10), "day"))
    rules.append(_tiered(29, "Combat on Quest When?", "Play Combat pubs in any 24 hours", "colour_sweaty", _pub, (9, 13, 18, 24, 32), "day"))  # 20 % lower (user, 2026-11-03)

    # Weekly (30-54): the most in one calendar week (Monday start)
    names = {
        "assault": "Pulse Check", "blaster": "Eat My Nova!", "scout": "Comet Commandments", "rocket": "I Came to Drop Bombs",
        "det": "Throws Better Than an Arena Disc", "stun": "Don't Taze Me Bro Bot", "arc": "Electroshock Therapy", "burst": "Fully Juiced",
        "heal": "Built to Last", "sensor": "X-Ray Vision Implant Upgrade", "shield": "Check Out My Cool Screensaver", "wraith": "Ghost in the Shell",
    }
    i = 30
    for slot, items in (("weapon", WEAPONS), ("ordnance", ORDNANCES), ("tacmod", TACMODS)):
        for code, label, icon in items:
            rules.append(_ladder(i, names[code], f"Play games using only {label} in any 7 days, gold and up on at least {WEEK_MIN_DAYS} different days", icon,
                                 _only_games(slot, code, WEEK_MIN_DAYS), GEAR_WEEK, "week"))
            i += 1
    rules += [
        _ladder(42, "Gearhead", "Play games in a row with the same single loadout, within any 7 days", "loadout", _gearhead_run, (4, 8, 15, 30, 50), "week"),
        _ladder(43, "Pew Pew Proof", f"Play as many games in a row as you can while dying fewer than {PEW_PEW_MAX_DEATHS} times a game on average (within any 7 days, on at least {WEEK_MIN_DAYS} different days)",
                "deaths", _pew_pew_proof, (6, 12, 25, 40, 60), "week", estimated=True),
        _tiered(44, "I'd Rather Be on Kronos II", "Play Capture Point games in any 7 days", "capture_point", _capture, (10, 18, 25, 40, 50), "week"),
        _tiered(45, "Sakura's Dancing Flamingo", "Play Payload games in any 7 days", "payload", _payload, (10, 18, 25, 40, 50), "week"),
        _ladder(46, "Tech Support w/RAD_Natalie", "Average share of your games spent close to a teammate, over any 7 days, on at least 3 different days and with at least 10 minutes in bounds", "team_proximity", _week_average("near_mate"), (22, 27, 32, 40, 55), "week", "%"),
        _ladder(47, "Hug Your Frenemy", "Average share of your games spent close to an enemy, over any 7 days, on at least 3 different days and with at least 10 minutes in bounds", "enemy_proximity", _week_average("near_enemy"), (15, 20, 25, 35, 50), "week", "%"),
        _ladder(48, "The Wings of RAD_Wyvern", "Your average speed over any 7 days, on at least 3 different days and with at least 10 minutes in bounds", "launch", _week_average("speed_sum", 1.0), (3.5, 4, 4.5, 5, 6), "week", " m/s"),
        _ladder(49, "I’ɯ ꓭɐʇ ꓭoʇ", "Average share of your games spent upside down, over any 7 days, on at least 3 different days and with at least 10 minutes in bounds", "inverted", _week_average("upside"), (5, 10, 15, 30, 50), "week", "%"),
    ]
    for rid, name, m in ((50, "Frame-Drop Hell", "dyson"), (51, "Combustion Chamber", "combustion"),
                         (52, "Phoeniconaias minor", "fission"), (53, "Phoenicopterus ruber", "surge")):
        rules.append(_tiered(rid, name, f"Play games on {m.title()} in any 7 days", m,
                             lambda g, m=m: g.map == m, (4, 6, 8, 18, 34), "week"))
    rules.append(_tiered(54, "Who Do I Have to Pew Pew Pew to Get a Combat Update Around Here?",
                         "Play Combat pubs in any 7 days", "pubs", _pub, (15, 30, 60, 100, 150), "week"))

    # All time (55-79). 55-66 have no title in the old code (A: names generated).
    i = 55
    for slot, items in (("weapon", WEAPONS), ("ordnance", ORDNANCES), ("tacmod", TACMODS)):
        for code, label, icon in items:
            rules.append(_ladder(i, f"{label} Veteran", f"Play games using {label}", icon, _games_using(slot, code), GEAR_VETERAN))
            i += 1
    rules += [
        _ladder(67, "I Use All the Loadouts", "Use different loadouts (weapon + ordnance + tac mod), at least 1 minute each; there are 240 in total", "loadout", _loadouts_used, (6, 12, 24, 40, 56)),  # was "5th Loadout when? \"Soon™\"" (renamed by the user, 2026-11-27: there are more than 5 loadouts now)
        _ladder(68, "Pixel Party!", "Your total number of deaths, all your games added up", "deaths", lambda gs: sum(g.deaths for g in gs), (75, 225, 563, 1500, 3000), estimated=True),
        _tiered(69, "King of the Hill", "Play Capture Point games", "capture_point", _capture, (12, 29, 58, 115, 288)),
        _tiered(70, "Feed the Flamingo", "Play Payload games", "payload", _payload, (12, 29, 58, 115, 288)),
        _ladder(71, "Robot Wrecking Squad", "Average share of each game spent close to a teammate (needs 100+ games)", "team_proximity",
                _AvgValue("near_mate", 100.0, SEASON_MIN_GAMES, game_min_s=GAME_MIN_IN_BOUNDS_S), (14, 15.5, 17, 19.5, 22.5), "all", "%"),
        _ladder(72, "Roboticide", "Average share of each game spent close to an enemy (needs 100+ games)", "enemy_proximity",
                _AvgValue("near_enemy", 100.0, SEASON_MIN_GAMES, game_min_s=GAME_MIN_IN_BOUNDS_S), (6, 8, 10, 12.5, 15), "all", "%"),
        _ladder(73, "Cyberkinetic Enhancements", "Your best average speed over 100 games in a row", "launch",
                _BestRunAvg("speed_sum", 1.0, SPEED_MIN_GAMES, GAME_MIN_IN_BOUNDS_S), (2.6, 2.8, 3.0, 3.2, 3.5), "all", " m/s"),  # 33 / 25 / 16 / 7.4 % of the 95 regulars
        _ladder(74, "toB taB m'I", "Average share of each game spent upside down (needs 100+ games)", "inverted",
                _AvgValue("upside", 100.0, SEASON_MIN_GAMES, game_min_s=GAME_MIN_IN_BOUNDS_S), (2, 4, 8, 20, 40), "all", "%"),
    ]
    for rid, name, m in ((75, "Brute Force Attack", "dyson"), (76, "Molten Mechanical Mayhem", "combustion"),
                         (77, "George and I Go Way Back", "fission"), (78, "Good ol' George", "surge")):
        rules.append(_tiered(rid, name, f"Play games on {m.title()}", m, lambda g, m=m: g.map == m, (5, 10, 25, 75, 150)))
    rules.append(_tiered(79, "King/Queen of Pubs", "Play Combat pubs", "pubs", _pub, (25, 75, 150, 250, 400)))

    # New (80+): data the old site never used. Ids 80-85 and 113 were removed on 2026-11-05 as duplicates (user): 80-85 counted the
    # same games as the experimental gear Veterans, 113 the same as King/Queen of Pubs (id 79).
    rules += [
        # The same ladder as No Gun Left Behind (123) does for the 4 standard weapons (user, 2026-11-26: "should be the same ladder as
        # the normal weapons"); was "use all 4 experimental weapons", once
        _ladder(86, "Forbidden Arsenal (Weapon)", "Use every experimental weapon: Starburst, Protostar, Quark and Blazar. The target is games with each one", "loadout",
                _least_used("weapon", UNRELEASED_WEAPONS),
                (1, 5, 15, 50, 100), new=True, group="Experimental gear"),
        Rule(87, "Jack of All Trades", "Use all 4 weapons (Pulsar, Nova, Comet and Meteor) in one game", "game", "loadout",
             _all_used("weapon", {c for c, _, _ in WEAPONS}), new=True, group="Gear mastery"),
        Rule(88, "Ordnance Sampler", "Use all 4 ordnances (Detonator, Stun Field, Arc Mine and Instant Repair) in one game", "game", "loadout",
             _all_used("ordnance", {c for c, _, _ in ORDNANCES}), new=True, group="Gear mastery"),
        Rule(89, "Tac Mod Tinkerer", "Use all 4 tac mods (Repair Matrix, Threat Scanner, Energy Barrier and Phase Shift) in one game", "game",
             "loadout", _all_used("tacmod", {c for c, _, _ in TACMODS}), new=True, group="Gear mastery"),
        _ladder(90, "Echo Streak (Wins)", "Win games in a row (games with no result do not break the streak)", None, _v4(_win_streak), (2, 2, 3, 4, 5), new=True, group="Wins"),
        # id 91 (Unstoppable, win games in a row) was removed on 2026-11-04: On a Roll is the same challenge (user)
        _tiered(92, "Centurion Bot (Wins)", "Win games", None, lambda g: g.enough_players and g.won, (5, 10, 30, 100, 300), new=True, group="Wins"),
        # the attacking team wins exactly when the payload reaches the end (stats/payload.py)
        _tiered(93, "Capture Point Clean Sweep (Capture Point)", "Win Capture Point games without losing a round (2-0)", "capture_point",
                lambda g: g.enough_players and _capture(g) and g.won and g.rounds_lost == 0, (1, 5, 10, 25, 100), new=True, group="Capture Point"),
        _tiered(94, "Payload Delivered (Payload)", "Deliver the payload to the end: win Payload games as the attacking team", "payload",
                lambda g: g.enough_players and _payload(g) and g.won and g.attacking_team == g.team, (1, 5, 10, 25, 60), new=True, group="Payload"),
        _tiered(95, "Payload Shutout (Payload)", "Win Payload games as the defending team (the other team does not get the payload to the end)", "payload",
                lambda g: g.enough_players and _payload(g) and g.won and g.attacking_team not in (None, g.team), (1, 5, 10, 25, 60), new=True, group="Payload"),  # left as is 2026-11-04 (user: only ease what is unrealistic): 1/6/12/39/94 wins, platinum reached by 29 players
        _ladder(96, "Payload Pedal to the Metal (Payload)", "Longest time you push the payload yourself in one game, in seconds", "payload",
                _v4(lambda gs: gs[0].push_s), (40, 70, 100, 115, 154), "game", " s", estimated=True, new=True, group="Payload"),  # seconds, eased 2026-11-04 (user): 40/70/100/150/200 s; was 1-8 min
        _ladder(97, "Payload Roadblock (Payload)", "Longest time you block the payload in one game, in seconds", "payload",
                _v4(lambda gs: gs[0].block_s), (15, 30, 45, 48, 62), "game", " s", estimated=True, new=True, group="Payload"),  # seconds, eased 2026-11-04 (user): 15/30/45/62/81 s; was 0.5-3.9 min
        _ladder(98, "Payload Freight Train (Payload)", "Total time spent pushing the payload, in minutes", "payload",
                _v4(_minutes_of("push_s")), (5, 12, 25, 35, 54), "all", " min", raise_all_time=False, estimated=True, new=True, group="Payload"),  # eased 2026-11-04 (user): 5/12/25/46/70 min; was 12/36/72/234/468, platinum 0.3 % of players
        # Push and block time in any 24 hours / any 7 days (user, 2026-11-28: the periods between the one-game 96 / 97 and the
        # all-time 98 / 125). Crown for about 7.5 % of the 95 regulars (25+ games since 1 Aug, 2v2 rule), gold ~20 %,
        # silver ~40 %, bronze ~70 %; measured on the local copy to 27 Nov. Ids 288-291 (280-287 are taken).
        _ladder(288, "Payload Rush Hour (Payload)", "Time you push the payload yourself in any 24 hours, in minutes", "payload",
                _v4(_minutes_of("push_s")), (4, 5, 7, 10, 15), "day", " min", estimated=True, new=True, group="Payload"),  # targets: TUNED_LEVELS
        _ladder(289, "Payload Long Haul (Payload)", "Time you push the payload yourself in any 7 days, in minutes", "payload",
                _v4(_minutes_of("push_s")), (6, 9, 12, 20, 35), "week", " min", estimated=True, new=True, group="Payload"),  # best 41.4 min
        _ladder(290, "Payload Gridlock (Payload)", "Time you block the payload in any 24 hours, in minutes", "payload",
                _v4(_minutes_of("block_s")), (0.5, 0.75, 1, 2, 3.5), "day", " min", estimated=True, new=True, group="Payload"),  # best 5.0 min
        _ladder(291, "Payload Blockade (Payload)", "Time you block the payload in any 7 days, in minutes", "payload",
                _v4(_minutes_of("block_s")), (1, 1.5, 2, 3.5, 6), "week", " min", estimated=True, new=True, group="Payload"),  # best 11.2 min
        # id 99 (the first Showboat, emotes in any game) was removed on 2026-11-05: id 151, emotes in a won game, took its name (user)
        _ladder(100, "Lobby Dance Floor Legend (Emotes)", "Use emotes (total across all games)", None, lambda gs: sum(g.emotes for g in gs), (40, 200, 800, 2000, 8000),  # x4 (user, 2026-11-03)
                new=True, group="Emotes"),
    ]

    GEAR_TAG = {"weapon": "Weapon", "ordnance": "Ordnance", "tacmod": "Tac Mod"}  # name tag of the experimental gear challenges (user, 2026-11-10)
    # Unreleased gear, now in everyday use (user, 2026-10-31): the replays of 30-31 Oct 2026 show Quark in 75 of 84
    # games and Translocator in 74.
    now_public = (("weapon", "rifle", "Starburst", "Starburst Stream (Weapon)"), ("weapon", "magnum", "Protostar", "Protostar Power Trip (Weapon)"),
                  ("weapon", "smg", "Quark", "Quark Storm (Weapon)"), ("ordnance", "loc", "Translocator", "Here, There and Everywhere (Ordnance)"))
    for i, (slot, code, label, name) in enumerate(now_public, 101):
        rules.append(_ladder(i, name, f"Play games using only {label} in any 24 hours", GEAR_ICONS[code],
                             _only_games(slot, code), GEAR_DAY, "day", new=True, group="Experimental gear"))
    for i, (slot, code, label, _) in enumerate(now_public, 105):
        rules.append(_ladder(i, f"{label} Veteran ({GEAR_TAG[slot]})", f"Play games using {label}", GEAR_ICONS[code], _games_using(slot, code),
                             GEAR_VETERAN,  # released 2026-10-30: the same ladder as the older gear (user, 2026-10-31)
                             new=True, group="Experimental gear"))
    rules += [
        Rule(109, "Beam Me Up, Translocator (Ordnance)", "Use Translocator and Dot Field in one game", "game", "translocator",
             _all_used("ordnance", {"loc", "dot"}), new=True, group="Experimental gear"),
        Rule(110, "Kronos II Armory Raid (Weapon)", "Use 5 different weapons in one game", "game", None,
             lambda gs: len(gs[0].used("weapon")) / 5, new=True, group="Gear mastery"),
        Rule(111, "Bomb Bay Overload (Ordnance)", "Use 5 different ordnances in one game", "game", None,
             lambda gs: len(gs[0].used("ordnance")) / 5, new=True, group="Gear mastery"),
        _ladder(112, "Overcharged", "Play games using Overcharge (experimental tac mod)", GEAR_ICONS["buff"], _games_using("tacmod", "buff"), GEAR_VETERAN,
                new=True, group="Experimental gear"),
    ]

    # New challenges from the 2026-10-31 review (113+). Targets chosen from the archive (docs/Achievement-Tiers-Proposal.MD).
    rules += [
        _ladder(114, "Lobby Regular (Activity)", "Number of different days you played", None, lambda gs: len({g.day for g in gs}), (5, 15, 30, 60, 100), new=True, group="Activity"),
        _ladder(115, "Loyal Bot", "Number of different weeks you played", None, lambda gs: len({g.week for g in gs}), (3, 6, 9, 12, 15), new=True, group="Activity"),
        _ladder(116, "Ready Every Dawn (Activity)", "Days in a row with at least one game played", None, _day_streak, (3, 5, 7, 14, 30), new=True, group="Activity"),
        _ladder(117, "Time Well Wasted on Kronos II (Activity)", "Total hours played", "colour_sweaty", lambda gs: sum(g.play_time_s for g in gs) / 3600, (1, 5, 20, 50, 80), "all", " h",
                new=True, group="Activity"),
        _tiered(118, "Overtime on Kronos II (Activity)", "Play games where you stay in the match for 10 minutes or more", "colour_sweaty", lambda g: g.play_time_s >= 600,  # reworded (user, 2026-11-28): was "Games of 10 minutes or longer", which read as the match length
                (5, 20, 50, 100, 250), new=True, group="Activity"),
        _tiered(119, "Hot Day Bot (Wins)", "Win games in any 24 hours", None, lambda g: g.enough_players and g.won, (3, 5, 8, 12, 18), "day", new=True, group="Wins"),
        # Wins in any 7 days (user, 2026-11-28: Hot Day Bot had no week). 10 / 20 / 30 / 38 = ~76 / 35 / 13 / 7.4 % of the 95 regulars
        # (best 123). No all-time total: it would be the Capture Point + Payload wins added up (Centurion Bot, retired).
        _tiered(292, "Conquest of Kronos II (Wins)", "Win games in any 7 days", None, lambda g: g.enough_players and g.won, (10, 15, 20, 30, 50), "week", new=True, group="Wins"),
        _tiered(120, "Point Taker (Capture Point)", "Win Capture Point games", "capture_point", lambda g: g.enough_players and _capture(g) and g.won, (5, 10, 30, 80, 150), new=True, group="Capture Point"),
        _tiered(121, "Payload Hauler (Payload)", "Win Payload games", "payload", lambda g: g.enough_players and _payload(g) and g.won, (5, 10, 30, 80, 150), new=True, group="Payload"),
        _ladder(122, "Four-Map Tour (Map)", "Win games on all 4 maps (your weakest map sets the count)", None, _fewest_wins_enough, (1, 3, 6, 12, 20),
                raise_all_time=False, new=True, group="Wins"),  # eased 2026-11-04 (user): 1/3/6/16/26; was 1/4/10/39/117, platinum reached by ~10 players
        _ladder(123, "No Gun Left Behind (Weapon)", "Use every weapon: Pulsar, Nova, Comet and Meteor. The target is games with each one", "loadout", _least_used("weapon", WEAPONS),
                (1, 5, 15, 50, 100), new=True, group="Gear mastery"),
        _ladder(124, "Loadout Scholar Bot (Loadout)", "Use every standard item: 4 weapons, 4 ordnances and 4 tac mods. The target is games with each one", None, _least_used_equipable,
                (1, 5, 15, 50, 100), new=True, group="Gear mastery"),
        _ladder(125, "Nothing Leaves Kronos II (Payload)", "Total time spent blocking the payload", "payload", lambda gs: sum(g.block_s for g in gs) / 60, (2, 10, 30, 60, 120),
                "all", " min", estimated=True, new=True, group="Payload"),
        # Medal Collector counts the other rules' medals; filled in by evaluate() (meta)
        _ladder(126, "Medal Collector", "Earn silver or better on other challenges (each challenge counts once)", None, lambda gs: 0.0, MEDAL_LEVELS,
                new=True, group="Activity", meta=True),
    ]
    # Gear released on 2026-10-30 gets what the older gear has: "only X" in a week (127-130) and Overcharge in a day / week
    # (131-132), on the same ladders (user, 2026-10-31: estimated, the archive holds little of it yet).
    weekly = (("weapon", "rifle", "Starburst", "Star Power (Weapon)"), ("weapon", "magnum", "Protostar", "Protostar Powerhouse (Weapon)"),
              ("weapon", "smg", "Quark", "Quark Quake (Weapon)"), ("ordnance", "loc", "Translocator", "Blink and You'll Miss It (Ordnance)"))
    for i, (slot, code, label, name) in enumerate(weekly, 127):
        rules.append(_ladder(i, name, f"Play games using only {label} in any 7 days, gold and up on at least {WEEK_MIN_DAYS} different days", GEAR_ICONS[code],
                             _only_games(slot, code, WEEK_MIN_DAYS), GEAR_WEEK, "week", new=True, group="Experimental gear"))
    rules += [
        _ladder(131, "Full Charge (Tac Mod)", "Play games using only Overcharge in any 24 hours", GEAR_ICONS["buff"],
                _only_games("tacmod", "buff"), GEAR_DAY, "day", new=True, group="Experimental gear"),
        _ladder(132, "Charged Up (Tac Mod)", f"Play games using only Overcharge in any 7 days, gold and up on at least {WEEK_MIN_DAYS} different days", GEAR_ICONS["buff"],
                _only_games("tacmod", "buff", WEEK_MIN_DAYS), GEAR_WEEK, "week", new=True, group="Experimental gear"),
        # Blazar and Dot Field were released too (user, 2026-10-31): the same set as the other new gear
        _ladder(133, "Blazar Veteran (Weapon)", "Play games using Blazar", "blazar", _games_using("weapon", "chain"), GEAR_VETERAN,
                new=True, group="Experimental gear"),
        _ladder(134, "Dot Field Veteran (Ordnance)", "Play games using Dot Field", GEAR_ICONS["dot"], _games_using("ordnance", "dot"), GEAR_VETERAN,
                new=True, group="Experimental gear"),
        _ladder(135, "Blazing Trail (Weapon)", "Play games using only Blazar in any 24 hours", "blazar",
                _only_games("weapon", "chain"), GEAR_DAY, "day", new=True, group="Experimental gear"),
        _ladder(136, "Dot to Dot (Ordnance)", "Play games using only Dot Field in any 24 hours", GEAR_ICONS["dot"],
                _only_games("ordnance", "dot"), GEAR_DAY, "day", new=True, group="Experimental gear"),
        _ladder(137, "Blazar Barrage (Weapon)", f"Play games using only Blazar in any 7 days, gold and up on at least {WEEK_MIN_DAYS} different days", "blazar",
                _only_games("weapon", "chain", WEEK_MIN_DAYS), GEAR_WEEK, "week", new=True, group="Experimental gear"),
        _ladder(138, "Dot Matrix (Ordnance)", f"Play games using only Dot Field in any 7 days, gold and up on at least {WEEK_MIN_DAYS} different days", GEAR_ICONS["dot"],
                _only_games("ordnance", "dot", WEEK_MIN_DAYS), GEAR_WEEK, "week", new=True, group="Experimental gear"),
    ]

    # In one game (user, 2026-11-03); 4v4 games only. Targets from the archive's per-game distributions (4+ minute games):
    # standing still median 34 % / p99 70 %, average speed p50 2.8 / p99 4.6 m/s, length p50 8.5 / p99 17 min,
    # own capture time p90 3.2 / p99 4.1 min, up to 8 loadouts. Left / right arm is a handedness flag (0 or 100 % in
    # nearly every game), so there is no arm ladder, only "both arms". Glass Cannon (most deaths) was dropped by the user.
    rules += [
        # one medal, not a ladder (user, 2026-11-05): with 1 minute in bounds the most anyone has is 2 such wins
        Rule(139, "Untouchable Chassis (Wins)", "Win a game without dying", "game", "deaths",
             _v4(_full(_untouchable, UNTOUCHABLE_GAME_S)), estimated=True, new=True, group="Survival"),
        _ladder(140, "Marathon Bot", "Play one very long game (your longest game counts)", "colour_sweaty", _v4(lambda gs: gs[0].play_time_s / 60),
                (12, 15, 18, 21, 26), "game", " min", new=True, group="Activity"),
        _tiered(141, "Capture Point Comeback (Capture Point)", "Win a Capture Point game after losing the first round (a 2-1 win)", "capture_point",
                lambda g: g.enough_players and _capture(g) and g.won and g.rounds_lost == 1, (1, 5, 15, 40, 100), new=True, group="Capture Point"),
        _ladder(142, "Space Statue (Movement)", "Stand still (moving slower than 1 m/s) for part of one game, with at least 1 minute in bounds", None,
                _v4(_full(_if_on_the_map(_pct("stopped")))), (50, 60, 70, 80, 90), "game", "%", new=True, group="Movement"),
        _ladder(143, "Lone Echo (Movement)", "Stay far from your teammates (more than 10 m away) for most of one game, with at least 1 minute in bounds",
                "team_proximity", _v4(_full(_away_from_mates)), (93.2, 95.8, 97.5, 98.7, 99.6), "game", "%", new=True, group="Movement"),
        Rule(144, "Ambidextrous Bot (Movement)", "Play one game using both the left-arm and the right-arm setting, each for at least 40 % of the time", "game", None,
             _v4(_full(_both_arms)), new=True, group="Movement"),
        _ladder(145, "Boost Junkie (Movement)", "Keep a high average speed through one whole game, with at least 1 minute in bounds", "launch",
                _v4(_full(_if_on_the_map(_AvgValue("speed_sum", 1.0)))), (3.5, 4, 4.5, 5.5, 7), "game", " m/s", new=True, group="Movement"),
        _ladder(146, "Point Guard (Capture Point)", "Spend time on the point yourself in one Capture Point game",
                "capture_point", _v4(lambda gs: (gs[0].point_s or 0.0) / 60 if _capture(gs[0]) else 0.0), (2, 3, 3.5, 4.2, 5), "game", " min",
                new=True, group="Capture Point"),
        _ladder(147, "Contested Point (Capture Point)", "Spend time on the point yourself while it is contested (both teams on it) in one Capture Point game",
                "capture_point", _v4(lambda gs: (gs[0].point_contested_s or 0.0) / 60 if _capture(gs[0]) else 0.0), (2, 3.5, 5, 6.5, 8), "game", " min",
                new=True, group="Capture Point"),
        # Capture / contested time in any 24 hours, any 7 days and all time (user, 2026-11-28; targets: TUNED_LEVELS 296-301)
        _ladder(296, "Capture Point Marathon (Capture Point)", "Time you spend on the point yourself in any 24 hours, in minutes",
                "capture_point", _v4(_capture_minutes), (12, 16, 20, 28, 35), "day", " min", new=True, group="Capture Point"),
        _ladder(297, "Capture Point Landlord (Capture Point)", "Time you spend on the point yourself in any 7 days, in minutes",
                "capture_point", _v4(_capture_minutes), (25, 32, 40, 55, 90), "week", " min", new=True, group="Capture Point"),
        _ladder(298, "Capture Point Real Estate (Capture Point)", "Total time you spend on the point yourself, in minutes",
                "capture_point", _v4(_capture_minutes), (90, 135, 180, 340, 600), "all", " min", new=True, group="Capture Point"),
        _ladder(299, "Capture Point Standoff (Capture Point)", "Time you spend on the point yourself while it is contested (both teams on it) in any 24 hours, in minutes",
                "capture_point", _v4(_contested_minutes), (6, 8, 10, 15, 20), "day", " min", new=True, group="Capture Point"),
        _ladder(300, "Capture Point Stalemate (Capture Point)", "Time you spend on the point yourself while it is contested (both teams on it) in any 7 days, in minutes",
                "capture_point", _v4(_contested_minutes), (12, 16, 20, 30, 50), "week", " min", new=True, group="Capture Point"),
        _ladder(301, "Capture Point Gridlock (Capture Point)", "Total time you spend on the point yourself while it is contested (both teams on it), in minutes",
                "capture_point", _v4(_contested_minutes), (40, 60, 80, 160, 325), "all", " min", new=True, group="Capture Point"),
        _tiered(148, "One-Trick Pony (Loadout)", "Win a game using just one loadout (one weapon, one tac mod and one ordnance)",
                "loadout", lambda g: g.enough_players and g.won and g.main_loadout() is not None, (1, 10, 18, 36, 70), new=True, group="Gear mastery"),
        _ladder(149, "Quick-Change Chassis (Loadout)", "Use many different loadouts in one game (each must be used for at least 10 % of the game)",
                "loadout", _v4(lambda gs: gs[0].loadouts_played()), (4, 5, 6, 7, 8), "game", new=True, group="Gear mastery"),
        # any full game, win or lose, deaths or not (user, 2026-11-27: "one is for playing a game, it shouldn't be tied to your death";
        # Showbot is the one for winning); was a game in which you never die
        _ladder(150, "Lobby Mime Troupe (Emotes)", "Use emotes in one game: the more emotes, the higher the tier", None,
                _v4(lambda gs: gs[0].emotes if gs[0].play_time_s >= FULL_GAME_S else 0), (4, 8, 12, 16, 20), "game",  # x4 (user, 2026-11-03)
                new=True, group="Emotes"),
        _ladder(151, "Showbot (Emotes)", "Use as many emotes as you can in a game your team wins", None,
                _v4(lambda gs: gs[0].emotes if gs[0].won else 0), (12, 24, 40, 60, 100), "game", new=True, group="Emotes"),
    ]
    # "Nothing but <item>" (one game using only an item, ids 152-163) was removed on 2026-11-04: the daily "One with the <item>" ladders
    # test the same thing (user).

    # Both Hands (user, 2026-11-06): the arm is a setting (0 or 100 % in nearly every game), so both arms in ONE game is rare (Ambidextrous);
    # games on each arm over any 7 days is open to every player. Id 201: 152-163 were removed earlier and 198-200 are Combat.
    rules.append(_ladder(201, "Two-Handed Bot (Movement)", "Switch your arm setting between games: in any 7 days, play this many games "
                         "with your left arm AND this many with your right arm", None, _v4(_switch_hitter),
                         (1, 2, 3, 4, 6), "week", " games each", new=True, group="Movement"))
    # Full Lobby (user, 2026-11-26: a fun special): a full 5v5 match of 4+ minutes, won or not. 6 % of public matches in the
    # last 4 months; 148 of 306 regulars played one. Id 279 (277 Edit your Bio, 278 the dropped regrab special).
    rules.append(Rule(279, "Full Lobby on Kronos II (Activity)", "Play a full match with 5 players on each team", "game", None,
                      _full(lambda gs: 1.0 if gs[0].full_lobby else 0.0), new=True, group="Activity", binary=True))
    # Attack Drone, Umbral Veil and Neutron (user, 2026-11-20): the set every other new item has, on the same ladders (their
    # Test Drives, ids 268 / 272 / 276, retired with the others on 2026-11-26)
    tables = {"weapon": gear.WEAPONS, "tacmod": gear.TACMODS, "ordnance": gear.ORDNANCES}
    for i, (slot, code, tag, day_name, week_name) in enumerate(LATE_GEAR):
        i = 265 + 4 * i
        label, icon = gear.lookup(tables[slot], code).display_name, GEAR_ICONS[code]
        rules += [
            _ladder(i, f"{label} Veteran ({tag})", f"Play games using {label}", icon, _games_using(slot, code), GEAR_VETERAN,
                    new=True, group="Experimental gear"),
            _ladder(i + 1, f"{day_name} ({tag})", f"Play games using only {label} in any 24 hours", icon,
                    _only_games(slot, code), GEAR_DAY, "day", new=True, group="Experimental gear"),
            _ladder(i + 2, f"{week_name} ({tag})", f"Play games using only {label} in any 7 days, gold and up on at least {WEEK_MIN_DAYS} different days", icon,
                    _only_games(slot, code, WEEK_MIN_DAYS), GEAR_WEEK, "week", new=True, group="Experimental gear"),
        ]
    return rules


_NOTE_MAP_IDS = {139}  # rules that need MIN_IN_BOUNDS_S on the map, said in a tag instead of the description
_NOTE_MIN_IDS = {18, 139, 150, 201}  # rules that check the length in their own function
FULL_LOBBY_RULE_ID = 279
_NOTE_ONLY_IDS = {42, 148}


# Rules a challenge's own function applies that the generic tags cannot say (user, 2026-11-26: the speed rules in the card)
EXTRA_NOTES: dict[int, list[str]] = {
    279: ["5 players on each team for at least half of the match"],
    23: ["Top speed = your fastest average speed over 1 second", "Regrab flights and shooting backwards count",
         "Instant launches, readings over 100 m/s and jumps in the recorder's clock do not count"],
    # emotes count anywhere (user, 2026-11-28): stats/player.py counts them on every frame, before any bounds check
    150: ["Emotes count anywhere: on the map, out of bounds or in the war room"],
    151: ["Emotes count anywhere: on the map, out of bounds or in the war room"],
}


def rule_notes(rule: Rule) -> list[str]:
    """The counting rules of one achievement in short lines (shown on the site; the description says what to do)."""
    if rule.meta:
        return []
    return _rule_notes(rule) + EXTRA_NOTES.get(rule.id, [])


def _rule_notes(rule: Rule) -> list[str]:
    fn = rule.count or rule.score
    # Short tags (user, 2026-11-04): the site shows them on one line, "Best game · 4+ min · 3+ players per team · "Only" = 90%+"
    notes = [{"game": "Best game", "day": "Best 24 hours", "week": "Best 7 days", "month": "Best 30 days"}.get(rule.period)]
    if rule.period == "all":
        need = getattr(rule.count, "min_games", 0)
        notes = [getattr(rule.count, "window_note", None) or (f"Average, {need}+ games" if need else "All-time total")]
        if getattr(rule.count, "game_min_s", 0):
            notes.append(f"{rule.count.game_min_s / 60:g}+ min in bounds per game")
    if getattr(fn, "min_length", False) or rule.id in _NOTE_MIN_IDS:
        notes.append(f"{getattr(fn, 'min_s', FULL_GAME_S) / 60:g}+ min games")
    if rule.id != FULL_LOBBY_RULE_ID:  # every challenge (user, 2026-11-28); Full Lobby says its 5v5 itself (EXTRA_NOTES)
        notes.append(f"{getattr(fn, 'min_per_team', MIN_PER_TEAM)}+ players per team")
    if rule.id in _NOTE_MAP_IDS:
        notes.append(f"{MIN_IN_BOUNDS_S / 60:g}+ min on the map")
    if getattr(fn, "use_only", False) or rule.id in _NOTE_ONLY_IDS:
        notes.append(f"\"Only\" = {ONLY_SHARE:.0%}+ of the game")
    if getattr(fn, "main_item", False):
        notes.append(f"Item = {MAIN_SHARE:.0%}+ of the game")
    if getattr(fn, "min_days", 0) and rule.period == "week":
        notes.append(f"Gold+: {fn.min_days}+ different days")
    if rule.id == 67:
        notes.append(f"{LOADOUT_USED_S / 60:g}+ min per loadout")
    return [n for n in notes if n]


def _tuned(rule: Rule, levels: tuple[float, ...] | None = None) -> Rule:
    """The rule with the given targets or its TUNED_LEVELS (targets, text and scoring), if it has any."""
    levels = levels or TUNED_LEVELS.get(rule.id)
    if levels is None:
        return rule
    levels = four_medals(levels)
    what = rule.description.rsplit(" (", 1)[0]
    targets = ", ".join(f"{_num(n)}{rule.unit} {medal}" for n, medal in zip(levels, LEVELS))
    return replace(rule, description=f"{what} ({targets})", levels=levels, score=_levelled(rule.count, levels))


# Specials trimmed (user, 2026-11-26, D64): one-game challenges that repeat a One Day / One Week / Cumulative one, or each
# other, are retired: off the site, out of every total, ranking and Medal Collector; their ids are never reused. Full Team Salvo,
# Can We Talk About This?, I'm Bat Bot (week / all-time versions exist), Jack of All Trades, Ordnance Sampler, Tac Mod Tinkerer
# (Versatile Bot), Payload Pedal to the Metal and Roadblock (the all-time push / block totals), Kronos II Armory Raid and Bomb
# Bay Overload (all 4 in one game), Marathon Bot (Overtime on Kronos II), Boost Junkie (average speed, week / all time) and
# Quick-Change Chassis (5th Loadout when?); later that day Beam Me Up, Translocator (109, user), then the closest overlaps left:
# Untouchable Chassis (139, Flawless Chassis / My Other Chassis Is a Toaster), Ambidextrous Bot (144, Two-Handed Bot) and Point
# Guard (146, time on the objective), and the two counts made entirely of others: Centurion Bot (92, Capture Point + Payload wins)
# and Payload Hauler (121, attacking + defending wins); Space Statue (142, user: it rewards standing still, "it seems like
# throwing"). Their functions stay, unused, so an id can come back by taking it out.
# Payload Pedal to the Metal (96) and Roadblock (97) are back (user, 2026-11-28: Capture Point has Contested Point, Payload had no
# one-game challenge; one game is not the all-time total, so not a duplicate). Point Guard (146) is back the same day (user), with
# capture / contested time in any 24 hours, any 7 days and all time (296-301): the 200th challenge.
RETIRED_IDS = frozenset({21, 22, 24, 87, 88, 89, 92, 109, 110, 111, 121, 139, 140, 142, 144, 145, 149})
# No category tag in the names (user, 2026-11-26: "now that the challenges are organised, you don't need to put (weapon) etc in
# the title"): the site's tabs and topic boxes say it. The names themselves stay.
_TAG = re.compile(r"\s*\((?:Weapon|Ordnance|Tac Mod|Payload|Capture Point|Emotes|Movement|Activity|Wins|Loadout|Map|Combat|Award card)\)$")


def plain_name(name: str) -> str:
    return _TAG.sub("", name)


RULES = [replace(r, name=plain_name(r.name)) for r in (_tuned(r) for r in _build_rules()) if r.id not in RETIRED_IDS]


# Any 7 days is time-limited, all time is game-based (user, 2026-11-28): every 7-day challenge needs games on WEEK_MIN_DAYS
# different days of the 7 for gold and up (user, 2026-11-30; silver and up until then), like the gear ones; bronze and silver
# can be won in one session. The averages already need
# the days for every medal. Left out: the streaks, where a run of games in a row is the point (Gearhead, Pew Pew Proof,
# Two-Handed Bot). On the others it moves silver by 0-6 points and nothing above: the players who reach gold already play on
# 3+ days. The Combat award cards in 7 days (Jack of the Week, Guard Duty on Kronos II, Medic on Call) were left out earlier
# that day (cards are rare: 3 days took Guard Duty's silver from 27 to 16 % of regulars, Medic on Call's from 20 to 12 %);
# they follow the rule too since 2026-11-28 (user: "in any 3 days of a 7 day rolling week"), targets unchanged.
WEEK_SPREAD_EXEMPT = frozenset({42, 43, 201})


def _days_adding(count, games, enough: int | None = None) -> int:
    """The rolling days (rolling_days, 2026-11-29) of the games that alone add to `count`: Dyson games for a Dyson
    challenge, games with kills for kills (user, 2026-11-28: the 3 days must be days the challenge was played, not any
    3 days with a game). Until 2026-11-29 the games of one calendar day were checked together. Only a game that could
    start a new day is checked, and it stops at `enough`: this runs for every 7 days of every player."""
    return _adding_anchors(count, games, enough)[0]


def _adding_anchors(count, games, enough: int | None = None) -> tuple[int, datetime | None]:
    """_days_adding, plus the start of the game that began the latest of those days."""
    n, last = 0, None
    for g in sorted(games, key=lambda g: g.started_at):
        if (last is None or g.start_dt - last >= DAY) and count([g]) > 0:
            n, last = n + 1, g.start_dt
            if n == enough:
                break
    return n, last


def spread_week(rule: Rule) -> Rule:
    """The rule with the 3-day rule for gold and up (user, 2026-11-30: "it should be gold and up"; was silver and up), if it
    is a 7-day ladder without a day rule of its own: the count stops at the silver target until the 3rd day."""
    count = rule.count
    if (rule.period != "week" or not rule.levels or rule.id in WEEK_SPREAD_EXEMPT or isinstance(count, _AvgValue)
            or getattr(count, "min_days", 0)):
        return rule
    cap = rule.levels[1] if len(rule.levels) > 1 else rule.levels[0]  # silver

    def spread(games):
        value = count(games)
        if value <= cap:
            return value
        return value if _days_adding(count, games, WEEK_MIN_DAYS) >= WEEK_MIN_DAYS else cap
    spread.days_adding = lambda games: _days_adding(count, games)
    spread.uncapped, spread.cap = count, cap  # "held" in evaluate
    for attr in ("min_length", "min_s", "enough_players", "min_per_team", "use_only"):
        if hasattr(count, attr):
            setattr(spread, attr, getattr(count, attr))
    if hasattr(count, "limits"):  # the cap only lowers
        spread.limits = count.limits
    spread.min_days = WEEK_MIN_DAYS  # rule note "Gold+: 3+ different days"
    what, _, targets = rule.description.rpartition(" (")
    text = f"{what}, gold and up on at least {WEEK_MIN_DAYS} different days ({targets}" if what else rule.description
    return replace(rule, description=text, count=spread, score=_levelled(spread, rule.levels))


RULES = [spread_week(r) for r in RULES]

# Mega Prize (user, 2026-11-04): NOT in RULES on purpose. RULES feeds every public list, ranking, medal feed and total; the
# prize is Preview-only and only served by api/arena.py and the Console report (mega_prizes.py). Written targets are
# set directly (user, 2026-11-05: 1000 matches, was 750): platinum = 1000, diamond = 600 (was 450).
MEGA_COMBAT = _tuned(_ladder(0, "Echo Combat Veteran", "Play Echo Combat matches", None, len, (25, 100, 250, 346, 577),
                             raise_all_time=False, new=True, group="Activity", prize="Delta-13 from Lone Echo 2"),
                     (33, 133, 333, 600, 1000))


COLOUR_ART = "colour_"  # built-in icons shown in their own colours; the frontend checks the same prefix (AchievementsView keepsColours)


def icon_file(rule: Rule) -> str | None:
    """Old badge art: ids 5-29 were the daily set, 30-54 weekly, 55-79 all-time. "colour_" art keeps its own colours on
    the site (never a tier-tinted silhouette), so it has no daily / weekly variants (user, 2026-11-20: the sweaty robot)."""
    if rule.icon is None:
        return None
    if rule.icon.startswith(COLOUR_ART):
        return f"{rule.icon}.png"
    suffix = "_daily" if rule.id < 30 else "_weekly" if rule.id < 55 else ""
    return f"{rule.icon}{suffix}.png"


def tier(progress: float) -> str | None:
    return next((name for level, name in TIERS if progress >= level), None)


WEEK = timedelta(days=7)
MONTH = timedelta(days=30)  # "any 30 days" (user, 2026-11-09: one-month Combat challenges), rolling like the 7 days
DAY = timedelta(hours=24)  # "any 24 hours" (user, 2026-11-28: was the UK calendar day), rolling like the 7 days
ROLLING = ("day", "week", "month")  # periods counted over a rolling window, complete at the game that reached it (_first_reached_in_window)


def _rolling_weeks(games: list[Game], maximal: bool, length: timedelta = WEEK) -> list[list[Game]]:
    """Every 7-day (or `length`) window that starts at one of the player's games (any 7 days can be slid to start at its first game).
    `maximal`: skip windows that are a part of the one before (same last game), for rules where more games can
    never lower the value (counts); averages and ratios need every window."""
    ordered = sorted(games, key=lambda g: g.start_dt)
    out: list[list[Game]] = []
    end = prev_end = 0
    for i, g in enumerate(ordered):
        limit = g.start_dt + length
        end = max(end, i + 1)
        while end < len(ordered) and ordered[end].start_dt < limit:
            end += 1
        if maximal and i and end == prev_end:
            continue
        out.append(ordered[i:end])
        prev_end = end
    return out


def _monotone(rule: "Rule") -> bool:
    """True when adding games to a group can never lower the rule's value (so only maximal windows need checking)."""
    return bool(rule.levels) and not isinstance(rule.count, _AvgValue) and not getattr(rule.count, "all_windows", False)


def _week_key(rule: "Rule") -> str:
    if rule.period not in ROLLING:
        return rule.period
    return rule.period if _monotone(rule) else f"{rule.period}_all"


def _used_periods(rules: list["Rule"]) -> set[str]:
    """The period groups the rules need (only those are built: 30-day windows cost as much as the 7-day ones)."""
    return {_week_key(r) for r in rules if not r.meta}


def _groups(games: list[Game], period: str, columns: Columns | None = None) -> Sequence[list[Game]]:
    if period == "all":
        return [games]
    if period == "game":
        return [[g] for g in games]
    if period in ("week", "week_all"):
        return _Rolling(columns or Columns(games), period == "week", WEEK)
    if period in ("month", "month_all"):
        return _Rolling(columns or Columns(games), period == "month", MONTH)
    if period in ("day", "day_all"):
        return _Rolling(columns or Columns(games), period == "day", DAY)
    key = lambda g: g.day
    groups = defaultdict(list)
    for g in games:
        groups[key(g)].append(g)
    return list(groups.values())


def _reached_gold(entry: dict, rule: Rule) -> bool:
    """Medal Collector: a ladder counts from silver (second medal) on, a single-step rule when completed."""
    return entry["count"] >= rule.levels[1] if rule.levels else entry["progress"] >= 1


# "Least-used" challenges (user, 2026-11-28: "confusing, help the user understand it"): the popup lists the player's games
# with each item, least first, so they can see which one to play next. Rule id -> the (slot, code, name) items it takes the
# minimum of.
LEAST_USED_ITEMS = {
    86: [("weapon", code, name) for code, name in UNRELEASED_WEAPONS],
    123: [("weapon", code, name) for code, name, _ in WEAPONS],
    124: [(slot, code, name) for slot, items in (("weapon", WEAPONS), ("ordnance", ORDNANCES), ("tacmod", TACMODS))
          for code, name, _ in items],
}


def per_item(rule_id: int, games: list) -> list[dict]:
    """Games with each item of a least-used challenge, least first (ties in the game's own order)."""
    rows = [{"name": name, "games": sum(1 for g in games if code in g.main_items(slot))} for slot, code, name in LEAST_USED_ITEMS[rule_id]]
    return sorted(rows, key=lambda r: r["games"])


def requirements(rule: Rule, columns: Columns) -> list[dict]:
    """What a challenge needs besides its target and how much of it the player has (user, 2026-11-28: the challenge popup
    says how many games / days / minutes are left). All-time averages: games that count; 7-day rules with a day or time
    rule: the player's latest 7 days of play (to their latest game). [] when the rule has no such need."""
    count = rule.count
    if rule.period == "all" and isinstance(count, _AvgValue) and count.min_games:
        what = f"games with {count.game_min_s / 60:g}+ min in bounds" if count.game_min_s else "games"
        if isinstance(count, _BestRunAvg):
            what += " (in a row)"
        return [{"what": what, "have": sum(1 for g in columns.games if count.counts(g)), "need": count.min_games}]
    if rule.period != "week" or not columns.games or not (getattr(count, "min_days", 0) or getattr(count, "min_in_bounds_s", 0)):
        return []
    window = columns.last_week
    out = []
    to = columns.starts[-1].date().isoformat()
    if isinstance(count, _AvgValue):
        if count.min_days:
            out.append({"what": "different days", "have": rolling_days(window), "need": count.min_days, "window": to})
        if count.min_in_bounds_s:
            out.append({"what": "minutes in bounds", "have": round(sum(ratio(g.in_bounds, g.frame_rate) for g in window) / 60, 1),
                        "need": count.min_in_bounds_s / 60, "window": to})
    else:
        days = count.days_adding(window) if hasattr(count, "days_adding") else _days_adding(count, window)
        out.append({"what": "different days (for gold and up)", "have": days, "need": count.min_days, "window": to})
    return out


def _held(rule: Rule, groups: list[list], n: float) -> dict | None:
    """What the 3-day rule holds back (user, 2026-11-29: "Your best 7 days: 5" was misleading for 25 games on 2 days):
    the most the player got in any 7 days, and on how many rolling days, when that is more than what counts (`n`, stopped
    at the cap). The website says "25 played, 1 more day and they count". None when nothing is held back.
    `from` / `until`: a game that adds, started in between, is on a new day of those same 7 days (user, 2026-11-30:
    the page says "play 1 more Nova-only game to unlock", which must not be said before it would work)."""
    count = rule.count
    if not hasattr(count, "uncapped") or n != count.cap:  # held back = stopped exactly at the cap
        return None
    # of equally good windows the latest: it is the one still open
    tops = _limits(count, groups)
    held = (((count.uncapped(g), g) for g in groups if g) if tops is None else
            ((value, groups[k]) for value, k in sorted(_contenders(count.uncapped, groups, tops), key=lambda x: x[1])))
    best, window = max(held, key=lambda x: (x[0], x[1][-1].start_dt), default=(0, None))
    if best <= n:
        return None
    days, last = _adding_anchors(count, window)
    stamp = lambda t: t.isoformat(timespec="seconds")  # noqa: E731
    return {"count": round(best, 2), "days": days, "need": WEEK_MIN_DAYS, "tier": level_tier(best, rule.levels),
            "from": stamp(last + DAY), "until": stamp(min(g.start_dt for g in window) + WEEK)}


def _progress(rule: Rule, columns: Columns) -> tuple[float, float | None]:
    """(progress 0..1, the ladder's best count or None) of one rule that is not `meta`."""
    groups = columns.groups(rule.week_key)
    if not rule.levels:
        return round(clamp(max((rule.score(g) for g in groups if g), default=0.0)), 4), None
    n = _best(rule.count, groups)  # the best count over the period groups (once: progress follows from it)
    return round(clamp(_level_progress(n, rule.levels)), 4), n


def _medals_held(rules: list[Rule], scores: dict[int, tuple[float, float | None]]) -> int:
    """Medal Collector's count: the rules that _reached_gold."""
    def entry(r):
        progress, n = scores[r.id]
        return {"progress": progress, "count": None if n is None else round(n, 2)}
    return sum(1 for r in rules if not r.meta and _reached_gold(entry(r), r))


def progress_list(games: list, rules: list[Rule] = RULES) -> list[float]:
    """evaluate()'s `progress` per rule, without the texts and hints around it: what the everyone-ranking needs."""
    columns = Columns(games)
    scores = {rule.id: _progress(rule, columns) for rule in rules if not rule.meta}
    return [round(clamp(_level_progress(_medals_held(rules, scores), rule.levels)), 4) if rule.meta else scores[rule.id][0]
            for rule in rules]


def evaluate(games: list, rules: list[Rule] = RULES, columns: Columns | None = None) -> list[dict]:
    """Progress per rule: best period, capped at 1. Ladders also report the best count per period group. `columns`:
    Columns(games), when the caller asks unlock_dates / medal_times about the same games too."""
    columns = columns or Columns(games)
    scores = {rule.id: _progress(rule, columns) for rule in rules if not rule.meta}
    entries: dict[int, dict] = {}
    for rule in rules:
        if rule.meta:
            continue
        progress, n = scores[rule.id]
        entry = rule.card | {"rules": list(rule.card["rules"]), "progress": progress,
                             "tier": ("crown" if progress >= 1 else None) if rule.binary else tier(progress)}
        if n is not None:  # the website shows "12 / 25 for diamond"
            entry |= {"tier": level_tier(n, rule.levels), "count": round(n, 2), "levels": list(rule.levels), "unit": rule.unit}
            held = _held(rule, columns.groups(rule.week_key), n)
            if held:
                entry["held"] = held
        needs = requirements(rule, columns)
        if needs:
            entry["needs"] = needs
        if rule.id in LEAST_USED_ITEMS:
            entry["per_item"] = per_item(rule.id, columns.games)
        if rule.id == LOADOUT_RULE_ID:
            # "try these next" (the website links each to its leaderboard) and every loadout not used yet (user, 2026-11-27)
            entry |= loadout_hints(columns.games)
        entries[rule.id] = entry
    for rule in rules:
        if rule.meta:
            n = _medals_held(rules, scores)
            progress = round(clamp(_level_progress(n, rule.levels)), 4)
            entries[rule.id] = {
                "id": rule.id, "name": rule.name, "description": rule.description, "rules": rule_notes(rule), "period": rule.period, "icon": icon_file(rule),
                "estimated": False, "new": rule.new, "group": rule.group, "counted": rule.counted, "progress": progress, "tier": level_tier(n, rule.levels),
                "count": n, "levels": list(rule.levels), "unit": rule.unit,
            }
    return [entries[rule.id] for rule in rules]


PERIOD_SECTIONS = {"game": "In one game", "day": "In any 24 hours", "week": "In any 7 days", "month": "In any 30 days", "all": "All time"}
SECTION_MIN_RULES = 4  # a section needs this many challenges to be somebody's "strongest" (not a lone rule)


def section_of(rule: Rule) -> str:
    """The section of the website a rule is shown in: its period (original rules) or its theme (new ones)."""
    if rule.new and not (rule.period == "week" and rule.group in ("Experimental gear", "Gear mastery")):  # 7-day gear rules: by period
        return rule.group or "More"
    return PERIOD_SECTIONS[rule.period]


def achiever_facts(progress: list[float], rules: list[Rule] = RULES) -> dict:
    """Fun facts about one player from the progress per rule (same order as `rules`): challenges completed, medals earned
    (one per ladder step reached, a single-step rule counts once), challenges at gold or better, and the section with
    the highest average progress."""
    completed = medals = gold_plus = 0
    sections: dict[str, list[float]] = defaultdict(list)
    for rule, p in zip(rules, progress):
        sections[section_of(rule)].append(p)
        completed += p >= 1
        if rule.levels:
            reached = int(p * len(rule.levels) + 1e-6)
            medals += reached
            gold_plus += reached >= 2
        elif p >= 1:
            medals += 1
            gold_plus += 1
    best = max(((sum(v) / len(v), name) for name, v in sections.items() if len(v) >= SECTION_MIN_RULES), default=(0.0, None))
    return {"completed": completed, "total": len(rules), "medals": medals, "gold_plus": gold_plus,
            "best_section": best[1] if best[0] > 0 else None, "best_section_share": round(best[0], 4)}


def overall_of(progress: list[float]) -> float:
    return round(sum(progress) / len(progress), 4) if progress else 0.0


def overall(results: list[dict]) -> float:
    return overall_of([r["progress"] for r in results])


def mega_combat_games(games: list[Game], start: str | None, end: str | None) -> int:
    """Combat games that count for the Mega Prize (user, 2026-11-04): started inside the challenge period and 4+ minutes
    played (FULL_GAME_S), so a short appearance does not count, and 2v2 or bigger (enough_players)."""
    return sum(1 for g in in_window(games, start, end) if g.play_time_s >= FULL_GAME_S and g.enough_players)


def in_window(games: list[Game], start: str | None, end: str | None) -> list[Game]:
    """Challenge period (admin-set, D33): only games started on/after `start` (a date, or date and time "YYYY-MM-DDTHH:MM")
    and on/before the `end` day. Both UK time like started_at, so text order is time order."""
    return [g for g in games
            if (not start or g.started_at >= start) and (not end or g.started_at[:10] <= end)]


def _first_reached_in_window(rule: Rule, groups: list[list], need: float, level: float | None = None) -> str | None:
    """started_at of the first game at which some rolling window (`groups`, in start order) reached `need` (score), or
    None. Until 2026-11-29 it was the window's last game: a 7-day window that reached crown on its 3rd day was "completed"
    on its 7th, up to 6 days late (user: "fix the completion date"). Every start of a window is a window too, so the
    answer is the first start of one that reaches `need`. Counts (_monotone): the first window that reaches it holds
    the answer, found by binary search; averages and streaks can drop again, so each window that reaches it is
    scanned until a later start can no longer be earlier."""
    eps = 1e-9
    best = None
    monotone = _monotone(rule)
    tops = _limits(rule.count, groups) if level is not None else None
    for k, group in enumerate(groups) if tops is None else ((k, groups[k]) for k, top in enumerate(tops) if top >= level * (1 - 1e-6) - LIMIT_SLACK):
        if not group:
            continue
        if best is not None and group[0].started_at >= best:
            break
        if rule.score(group) < need - eps:
            continue
        if monotone:
            lo, hi = 1, len(group)
            while lo < hi:
                mid = (lo + hi) // 2
                if rule.score(group[:mid]) >= need - eps:
                    hi = mid
                else:
                    lo = mid + 1
            return group[lo - 1].started_at
        if level is not None and isinstance(rule.count, _AvgValue):
            i = rule.count.first_reached(group, level)
            when = group[i if i is not None else -1].started_at
        else:
            when = next((group[k - 1].started_at for k in range(1, len(group) + 1)
                         if rule.score(group[:k]) >= need - eps), group[-1].started_at)
        if best is None or when < best:
            best = when
    return best


def unlock_dates(games: list, rules: list[Rule] = RULES, columns: Columns | None = None) -> dict[int, str]:
    """Date each rule first reached 100 % (ISO date). Game / day / week rules: the earliest group that
    reached it; all-time rules: the first game at which the running total reached it (averages: scanned in
    order, they can go down again; counts only grow, so a binary search finds it)."""
    columns = columns or Columns(games)
    ordered = columns.games
    out: dict[int, str] = {}
    for rule in rules:
        if rule.meta:
            continue
        if rule.period == "all":
            if not ordered or rule.score(ordered) < 1:
                continue
            if isinstance(rule.count, _AvgValue):
                out[rule.id] = ordered[rule.count.first_reached(ordered, rule.levels[-1])].started_at[:10]
                continue
            out[rule.id] = ordered[_reached_at(rule, columns, 1, rule.levels[-1] if rule.levels else None) - 1].started_at[:10]
        elif rule.period in ROLLING:  # at the game that reached it, not the window's last game (2026-11-29)
            when = _first_reached_in_window(rule, columns.groups(rule.week_key), 1.0, rule.levels[-1] if rule.levels else None)
            if when:
                out[rule.id] = when[:10]
        else:
            done = [min(g.started_at for g in group) for group in columns.groups(rule.week_key) if group and rule.score(group) >= 1]
            if done:
                out[rule.id] = min(done)[:10]
    return out


def medal_times(games: list, rules: list[Rule] = RULES, columns: Columns | None = None) -> dict[int, dict[str | None, str]]:
    """When each medal of each rule was first earned: {rule id: {medal: started_at of the game that completed it}}.
    A ladder has one entry per medal (bronze ... platinum); a single-step rule one entry under the key None (completed).
    Same rules as unlock_dates (a rolling window is complete at the game that reached the medal, a game at itself), but for
    every medal and with the full time, not just the date."""
    columns = columns or Columns(games)
    ordered = columns.games
    out: dict[int, dict[str | None, str]] = {}
    eps = 1e-9
    for rule in rules:
        if rule.meta or not ordered:
            continue
        n = len(rule.levels)
        steps = [((k + 1) / n, LEVELS[k] if n == len(LEVELS) else None) for k in range(n)] if n else [(1.0, None)]
        found: dict[str | None, str] = {}
        if rule.period == "all":
            reached = rule.score(ordered)
            for k, (thr, medal) in enumerate(steps):
                if reached < thr - eps:
                    break
                if isinstance(rule.count, _AvgValue):
                    i = rule.count.first_reached(ordered, rule.levels[k])
                    if i is None:
                        break
                    found[medal] = ordered[i].started_at
                    continue
                found[medal] = ordered[_reached_at(rule, columns, thr - eps, rule.levels[k] if n else None) - 1].started_at
        elif rule.period in ROLLING:  # at the game that reached each medal (2026-11-29, as unlock_dates)
            for k, (thr, medal) in enumerate(steps):
                when = _first_reached_in_window(rule, columns.groups(rule.week_key), thr, rule.levels[k] if rule.levels else None)
                if when is None:
                    break
                found[medal] = when
        else:
            for group in columns.groups(rule.week_key):
                if not group:
                    continue
                score = rule.score(group)
                when = None
                for thr, medal in steps:
                    if score >= thr - eps:
                        when = when or min(g.started_at for g in group)
                        if medal not in found or when < found[medal]:
                            found[medal] = when
        if found:
            out[rule.id] = found
    return out
