function errorMessage(body: unknown, status: number): string {
  const message = (body as { message?: unknown } | null)?.message;
  return typeof message === "string" ? message : `Request failed (${status})`;
}

/** The server refused because of the rate limit (429); `retryAfter` is the wait it asked for, in seconds. */
export class RateLimitError extends Error {
  constructor(message: string, readonly retryAfter: number) {
    super(message);
  }
}

// When the rate limit lifts (ms since epoch); the pages show a countdown to it and reload by themselves.
let blockedUntil = 0;
const blockListeners = new Set<() => void>();
export const rateLimit = {
  subscribe(fn: () => void) {
    blockListeners.add(fn);
    return () => void blockListeners.delete(fn);
  },
  until: () => blockedUntil,
};

// The server is too busy or out of reach (time-outs, 5xx): pages keep showing the answers they have and the top bar
// says so, until any request gets through again.
let unreachable = false;
const connectionListeners = new Set<() => void>();
export const connection = {
  subscribe(fn: () => void) {
    connectionListeners.add(fn);
    return () => void connectionListeners.delete(fn);
  },
  unreachable: () => unreachable,
};
function setUnreachable(value: boolean) {
  if (value === unreachable) return;
  unreachable = value;
  connectionListeners.forEach((fn) => fn());
}

// ---- Site updates (2026-11-10) ----------------------------------------------------------------------------------------
// Every /api answer says which version of the site built it (X-EchoVR-Build, middleware.py); this page knows the version
// it was built as. An answer from a NEWER version: the site was updated while this tab was open. Its old pages may not
// understand the new answers, and its page files are gone from the server, so the next page change reloads the tab
// (App.tsx). An answer from an OLDER version: a copy Cloudflare kept from before the update: asked again past that copy.
const MY_VERSION: string = __APP_VERSION__; // "" = unknown (version.py was not there at build time): none of this happens
const versionParts = (v: string) => v.split(".").map(Number);
function compareVersions(a: string, b: string): number {
  const x = versionParts(a), y = versionParts(b);
  for (let i = 0; i < Math.max(x.length, y.length); i++) {
    const d = (x[i] || 0) - (y[i] || 0);
    if (d) return d;
  }
  return 0;
}
let updated = false;
const updateListeners = new Set<() => void>();
export const siteUpdate = {
  subscribe(fn: () => void) {
    updateListeners.add(fn);
    return () => void updateListeners.delete(fn);
  },
  /** the server runs a newer version than this tab */
  available: () => updated,
};
/** -1 = the answer is from an older version than this page, 1 = newer (noted), 0 = same or unknown */
function answerAge(res: Response): number {
  const theirs = res.headers.get("X-EchoVR-Build");
  if (!MY_VERSION || !theirs || !/^\d+(\.\d+)*$/.test(theirs)) return 0;
  const d = Math.sign(compareVersions(theirs, MY_VERSION));
  if (d > 0 && !updated) {
    updated = true;
    updateListeners.forEach((fn) => fn());
  }
  return d;
}

const RELOADED_KEY = "echovr-reloaded-at"; // not under STORE_PREFIX: it must outlive forgetting the saved answers
const RELOAD_GAP_MS = 60_000;
/** Reloads the tab to pick up the current version of the site, at most once a minute (never a reload loop).
 *  false = it was reloaded moments ago already: whatever is wrong, another reload will not fix it. */
export function reloadOnce(): boolean {
  try {
    const last = Number(window.sessionStorage.getItem(RELOADED_KEY)) || 0;
    if (Date.now() - last < RELOAD_GAP_MS) return false;
    window.sessionStorage.setItem(RELOADED_KEY, String(Date.now()));
  } catch {
    return false; // no storage to remember the reload in: do not risk a loop
  }
  window.location.reload();
  return true;
}

const TIMEOUT_MS = 30_000; // a request still unanswered is given up (and a GET asked once more)
// Heatmaps are built from every game's tracks: a cold one for a busy player takes 8-10 s on the NAS, longer while
// replays are imported. They rarely change (kept by the server once built), so waiting longer beats "Server busy";
// kept under Cloudflare's own 100 s limit (user, 2026-11-02).
const HEATMAP_TIMEOUT_MS = 90_000;
// A player's challenges with a long history took 25-60 s to work out on the NAS: the 30 s limit gave up on them and the
// Challenges row never showed (2026-11-27 review; now kept on disk and built ahead, but a first build can still be long).
const SLOW_ANSWER = /\/heatmap|\/achievements(\?|$)/;
const RETRY_MS = 2_000;
const pause = (ms: number) => new Promise((done) => setTimeout(done, ms));

interface Reply<T> {
  data: T;
  etag: string | null;
  /** the server sent an older answer while it builds a fresher one: ask again shortly */
  stale: boolean;
  /** the server allows keeping it (not an answer for this visitor only) */
  keep: boolean;
}

async function fetchReply<T>(path: string, init?: RequestInit, first?: Response): Promise<Reply<T>> {
  const retryable = !init?.method || init.method === "GET";
  let url = path;
  for (let attempt = 0; ; attempt++) {
    const timeout = new AbortController();
    const timer = setTimeout(() => timeout.abort(), SLOW_ANSWER.test(path) ? HEATMAP_TIMEOUT_MS : TIMEOUT_MS);
    let res: Response;
    try {
      // X-EchoVR: the server answers /api only to this site's own pages (scraper protection, D48)
      const ask = () => fetch(url, { ...init, signal: timeout.signal, headers: { "X-EchoVR": "1", ...init?.headers } });
      res = first ?? (await ask()); // first: the request public/early.js already made
      first = undefined;
    } catch {
      if (retryable && attempt === 0) {
        await pause(RETRY_MS);
        continue;
      }
      setUnreachable(true);
      throw new Error(timeout.signal.aborted ? "The server is taking too long to answer. Try again in a moment."
        : "Could not reach the server. Check your connection and try again.");
    } finally {
      clearTimeout(timer);
    }
    if (res.status >= 500 && retryable && attempt === 0) {
      await pause(RETRY_MS); // 502 / 503 / 504 / 524: busy for a moment
      continue;
    }
    setUnreachable(res.status >= 500);
    if (answerAge(res) < 0 && retryable && url === path && res.ok) {
      // kept by Cloudflare from before the update: the same question under an address it has no copy of
      url = `${path}${path.includes("?") ? "&" : "?"}_v=${encodeURIComponent(MY_VERSION)}`;
      attempt--;
      continue;
    }
    if (res.status === 429) {
      const seconds = Math.min(Math.max(Math.ceil(Number(res.headers.get("Retry-After"))) || 5, 1), 120);
      blockedUntil = Date.now() + seconds * 1000;
      blockListeners.forEach((fn) => fn());
      throw new RateLimitError(errorMessage(await res.json().catch(() => null), 429), seconds);
    }
    if (!res.ok) throw new Error(errorMessage(await res.json().catch(() => null), res.status));
    return {
      data: (res.status === 204 ? undefined : await res.json()) as T,
      etag: res.headers.get("ETag"),
      // ... or Cloudflare sent its older copy while it fetches the new one (stale-while-revalidate, middleware.py)
      stale: res.headers.get("X-EchoVR-Cache") === "STALE" || res.headers.get("CF-Cache-Status") === "UPDATING",
      keep: !/no-store/i.test(res.headers.get("Cache-Control") ?? ""),
    };
  }
}

// ---- The first render has its data (2026-12-20) ----------------------------------------------------------------------
// public/early.js asks for the opened page's data while the code is still downloading. Those answers are read before the
// first render (main.tsx), and a component finds an answer that is already here while it renders (useApi, peek). Before,
// every page was drawn empty first and again when its answers were handed over a moment later: everything under the late
// parts moved (layout shift 0.2 on a player page, 0.3 to 1.0 on Challenges).
interface EarlyAnswer {
  read: Promise<Reply<unknown> | null>; // null: not asked for after all, or not sent: whoever needs it asks
  reply?: Reply<unknown>;
}
const early = new Map<string, EarlyAnswer>();
const EARLY_KEPT_MS = 10_000; // an early answer no part of the page took by then is dropped, not used for a later page

/** Reads what public/early.js asked for. Done when every answer is here, or after `ms`: a slower one shows when it comes. */
export function readEarly(ms: number): Promise<void> {
  for (const [path, started] of Object.entries(window.__early ?? {})) {
    const answer: EarlyAnswer = { read: started.then((res) => fetchReply(path, undefined, res), () => null) };
    answer.read.then((reply) => (reply ? (answer.reply = reply) : early.delete(path)), () => undefined); // an error is for whoever asks
    early.set(path, answer);
  }
  window.__early = undefined;
  const all = Promise.allSettled([...early.values()].map((answer) => answer.read));
  return Promise.race([all, pause(ms)]).then(() => void setTimeout(() => early.clear(), EARLY_KEPT_MS));
}

/** The answer public/early.js asked for (each is handed out once), or a new request. */
function ask<T>(path: string): Promise<Reply<T>> {
  const first = early.get(path);
  early.delete(path);
  return first ? first.read.then((reply) => (reply as Reply<T> | null) ?? fetchReply<T>(path)) : fetchReply<T>(path);
}

/** A promise whose answer is already here carries it as `value` too, for peek(). */
const here = <T>(value: T): Promise<T> => Object.assign(Promise.resolve(value), { value });
/** p.then(fn), done at once when the answer is already here. */
function next<T, R>(p: Promise<T> & { value?: T }, fn: (data: T) => R | Promise<R>): Promise<R> {
  if (p.value === undefined) return p.then(fn);
  const result = fn(p.value);
  return result instanceof Promise ? result : here(result);
}

let peeking = false; // true: what is not here is not asked for, its promise just never answers
const unanswered = <T>() => new Promise<T>(() => undefined);

/** What `load` would answer from the answers that are already here, without asking the server; undefined if it cannot. */
export function peek<T>(load: () => Promise<T>): T | undefined {
  peeking = true;
  try {
    return (load() as Promise<T> & { value?: T }).value;
  } finally {
    peeking = false;
  }
}

/** Never cached: writes, admin pages, live status. */
function send<T>(path: string, init?: RequestInit): Promise<T> {
  if (init) return fetchReply<T>(path, init).then((reply) => reply.data);
  const first = early.get(path)?.reply as Reply<T> | undefined;
  if (first && !peeking) early.delete(path);
  if (first) return here(first.data);
  return peeking ? unanswered<T>() : ask<T>(path).then((reply) => reply.data);
}

// ---- Answers, stale-while-revalidate (D53) --------------------------------------------------------------------------
// The website is read-only: an answer is reused without asking for FRESH_MS (going back to a page is instant; two
// components asking for the same thing share one request). An older one is shown at once while a fresh one is fetched
// in the background (KEEP_MS at most); pages showing it update when it changed. Answers are kept per tab in
// sessionStorage, so a reload is instant too. Never kept: answers the server marks no-store (logins) and big ones
// (heatmaps, playback: the browser's own cache revalidates those by ETag).
const FRESH_MS = 60_000;
const KEEP_MS = 60 * 60_000;
const RECHECK_MS = 3_000;
const MAX_RECHECKS = 3;
const MAX_ENTRIES = 200;
const STORE_PREFIX = "echovr:";
const STORE_BUILD = `${STORE_PREFIX}${__BUILD_ID__}:`; // a new version never reads answers of the old one
const STORE_MAX_CHARS = 150_000;

interface Entry {
  at: number;
  data?: unknown;
  etag?: string | null;
  pending?: Promise<unknown>;
}
const entries = new Map<string, Entry>();
const changeListeners = new Set<(path: string) => void>();
const rechecks = new Map<string, number>();
let tracking: Set<string> | null = null;

function tabStore(): Storage | null {
  try {
    return window.sessionStorage;
  } catch {
    return null; // blocked (privacy settings): memory only
  }
}

function forgetStored(keep: (key: string) => boolean = () => false): void {
  const store = tabStore();
  if (!store) return;
  try {
    for (const key of Object.keys(store)) if (key.startsWith(STORE_PREFIX) && !keep(key)) store.removeItem(key);
  } catch {
    /* unavailable */
  }
}
forgetStored((key) => key.startsWith(STORE_BUILD)); // answers saved by an older version of the site

/** Forget every saved answer (memory and this tab's store): a page that crashed on one must not get it again. */
export function forgetAnswers(): void {
  entries.clear();
  rechecks.clear();
  forgetStored();
}

function setEntry(path: string, entry: Entry): void {
  entries.delete(path); // most recently used last
  entries.set(path, entry);
  while (entries.size > MAX_ENTRIES) entries.delete(entries.keys().next().value!);
}

function restore(path: string): Entry | undefined {
  try {
    const text = tabStore()?.getItem(STORE_BUILD + path);
    if (!text) return undefined;
    const saved = JSON.parse(text) as Entry;
    if (Date.now() - saved.at > KEEP_MS) return undefined;
    setEntry(path, saved);
    return saved;
  } catch {
    return undefined;
  }
}

function save(path: string, entry: Entry): void {
  const store = tabStore();
  if (!store) return;
  let text: string;
  try {
    text = JSON.stringify({ at: entry.at, data: entry.data, etag: entry.etag });
  } catch {
    return;
  }
  if (text.length > STORE_MAX_CHARS) return;
  try {
    store.setItem(STORE_BUILD + path, text);
  } catch {
    // full: start this tab's store over with the newest answer
    forgetStored();
    try {
      store.setItem(STORE_BUILD + path, text);
    } catch {
      /* not kept */
    }
  }
}

function keep(path: string, reply: Reply<unknown>): Entry {
  const entry = { at: Date.now(), data: reply.data, etag: reply.etag };
  setEntry(path, entry);
  if (reply.keep) save(path, entry);
  if (reply.stale) recheck(path);
  else rechecks.delete(path);
  return entry;
}

/** An answer public/early.js asked for, once it has been read. */
function arrived(path: string): Entry | undefined {
  const reply = early.get(path)?.reply;
  if (!reply) return undefined;
  early.delete(path);
  return keep(path, reply);
}

function load<T>(path: string): Promise<T> {
  const before = entries.get(path);
  if (before?.pending) return before.pending as Promise<T>;
  const pending = ask<T>(path).then((reply) => {
    keep(path, reply);
    return reply.data;
  });
  setEntry(path, { ...(before ?? { at: 0 }), pending });
  pending.catch(() => {
    const entry = entries.get(path);
    if (entry?.pending !== pending) return;
    if (entry.data === undefined) entries.delete(path); // never keep an error
    else delete entry.pending; // keep the older answer
  });
  return pending;
}

/** Fetch again in the background; pages showing it are told when it changed. */
function refresh(path: string): void {
  const before = entries.get(path);
  if (before?.pending) return;
  load(path).then(
    () => {
      const after = entries.get(path);
      const same = before?.etag && after?.etag ? before.etag === after.etag : JSON.stringify(before?.data) === JSON.stringify(after?.data);
      if (!same) changeListeners.forEach((fn) => fn(path));
    },
    () => undefined, // busy or unreachable: keep showing the older answer
  );
}

function recheck(path: string): void {
  const n = rechecks.get(path) ?? 0;
  if (n >= MAX_RECHECKS) return;
  rechecks.set(path, n + 1);
  setTimeout(() => refresh(path), RECHECK_MS * (n + 1));
}

// Answers that leave out stats hidden from players for everyone but admins (backend visibility.py). Asked for plainly
// they are the public version, the same for everyone, which Cloudflare keeps (2026-11-20: the home page, leaderboard
// and profiles had been asked of the NAS on every visit while stats were hidden). An admin's page asks for its own
// version with view=admin: the server set the echovr_admin cookie (/api/auth/me) and checks the login itself, and that
// answer is never shared. Kept under its own address here too, so a tab never mixes the two.
const ADMIN_VIEW = /^\/api\/(overview|leaderboard(\/stats|\/overview)?|players\/compare\/[^/?]+|players\/[^/?]+(\/trends|\/companions)?)(\?|$)/;

function adminHint(): boolean {
  try {
    return /(?:^|;\s*)echovr_admin=1(?:;|$)/.test(document.cookie);
  } catch {
    return false;
  }
}

/** The address to ask for: the admin's version of an answer with hidden stats, or the shared one. */
export function forViewer(path: string, admin: boolean = adminHint()): string {
  return admin && ADMIN_VIEW.test(path) ? `${path}${path.includes("?") ? "&" : "?"}view=admin` : path;
}

function request<T>(path: string, init?: RequestInit): Promise<T> {
  if (init) return send<T>(path, init);
  path = forViewer(path);
  tracking?.add(path);
  const entry = entries.get(path) ?? arrived(path) ?? restore(path);
  const age = entry && entry.data !== undefined ? Date.now() - entry.at : Infinity;
  if (age < KEEP_MS) {
    if (age >= FRESH_MS && !peeking) refresh(path);
    return here(entry!.data as T);
  }
  return peeking ? unanswered<T>() : load<T>(path);
}

/** Runs `fn` and lists the answers it asked for (useApi re-renders a page when one of them changes). */
export function track<T>(fn: () => T): { result: T; paths: Set<string> } {
  const outer = tracking;
  const paths = new Set<string>();
  tracking = paths;
  try {
    return { result: fn(), paths };
  } finally {
    tracking = outer;
  }
}

export function onAnswerChange(fn: (path: string) => void): () => void {
  changeListeners.add(fn);
  return () => void changeListeners.delete(fn);
}

/** After a change (icons, Console): ask the server again instead of reusing answers. */
export function forgetResponses(): void {
  entries.clear();
  forgetStored();
}

export type Team = "blue" | "orange";

export interface Page<T> {
  items: T[];
  total: number;
}

export interface MatchSummary {
  id: number;
  replay_id: number;
  session_id: string;
  map: string;
  mode: "capture_point" | "payload";
  started_at: string;
  duration_s: number;
  blue_rounds: number;
  orange_rounds: number;
  final_payload_checkpoint: number | null;
  attacking_team: Team | null;
  winner: Team | null;
  player_count: number | null;
  players?: { user_id: string; name: string; team: Team }[];
  /** match list only: close / stomp (one of them at most), full (10+ players), combat (report sent), repaired */
  tags?: MatchTag[];
  final_game_timer?: number | null;
}

export type MatchTag = "close" | "stomp" | "full" | "combat" | "repaired";

/** What the filtered match list adds up to (the strip above it). */
export interface MatchesSummary {
  total: number;
  blue_wins: number;
  orange_wins: number;
  attack_wins: number;
  defence_wins: number;
  avg_duration_s: number | null;
  close: number;
  stomp: number;
  maps: Record<string, number>;
}

/** A round won (capture point) or a checkpoint reached (payload), in match order. */
export type StoryStep =
  | { t_s: number; type: "round"; team: Team | null; blue: number | null; orange: number | null }
  | { t_s: number; type: "checkpoint"; checkpoint: number | null; time_left_s: number | null };

export interface GearItem {
  code: string;
  name: string;
  cut: boolean;
}

export interface Loadout {
  weapon: GearItem;
  tacmod: GearItem;
  ordnance: GearItem;
  frames: number;
  share: number | null;
}

/** One weapon / ordnance / tac mod: times picked (switched to it), games used (player totals only), time share. */
export interface GearUse extends GearItem {
  picks: number;
  games?: number;
  share: number | null;
}

export interface GearUseSet {
  weapons: GearUse[];
  ordnances: GearUse[];
  tacmods: GearUse[];
}

export interface MatchPlayer {
  user_id: string;
  name: string;
  team: Team;
  number: number | null;
  level: number | null;
  play_time_s: number;
  left_early: boolean;
  avg_ping: number | null;
  avg_speed: number | null;
  top_speed: number;
  pct_stopped: number | null;
  pct_upside_down: number | null;
  pct_near_mate: number | null;
  pct_near_enemy: number | null;
  dominant_arm: string | null;
  deaths_est: number;
  payload_push_s: number;
  payload_block_s: number;
  avg_packet_loss: number | null;
  emote_count: number;
  loadouts: Loadout[];
  gear: GearUseSet;
}

export interface MatchDetail extends MatchSummary {
  ended_at: string;
  frame_rate_hz: number;
  recorded_by: string | null;
  private_match: boolean;
  final_blue_points: number | null;
  final_orange_points: number | null;
  final_payload_distance: number | null;
  final_game_timer: number | null;
  contested_s: number;
  blue_capture_s: number;
  orange_capture_s: number;
  teams: Record<Team, MatchPlayer[]>;
  also_recorded_in: number[]; // other recordings of the same match
  duplicate_of: number | null; // set: that recording counts in the stats, this one does not
  replay_name: string | null; // the replay file's name (its match id), shown in the page heading
  repaired: { aggressive: boolean; frames: number | null } | null; // read from a damaged file by a repair
  has_combat: boolean; // the recorder sent a combat report for this match (Combat tab); false = do not ask for it
  story: StoryStep[]; // rounds won / checkpoints reached, for the strip under the scoreboard
}

export interface PlayerListItem {
  user_id: string;
  name: string;
  games: number;
  last_seen_at: string;
  hours_played?: number;
  favourite_map?: string | null;
}

/** Discord pictures of the players in a list: player id -> picture URL, only for players that have a visible one. */
export const getAvatars = (ids: string[]) => request<Record<string, string>>(`/api/avatars?ids=${encodeURIComponent(ids.join(","))}`);

export type Period = "day" | "week" | "month" | "all";

export interface PlayerStats {
  games: number;
  /** games behind the averages: 2+ minutes with 2+ players per team (stats/quality.py); totals count every game */
  counted_games: number;
  /** games with a recorded winner, behind the win rate */
  decided_games: number;
  /** wins / losses / result / win_rate: left out while win-loss stats are hidden (Console: Hide stats from players) */
  wins?: number;
  losses?: number;
  games_by_map: Record<string, number>;
  games_by_mode: Record<string, number>;
  hours_played: number;
  deaths_est: number;
  deaths_per_game_est: number | null;
  avg_speed: number | null;
  top_speed: number | null;
  /** where the top speed was reached (profile only) */
  top_speed_match?: { id: number; map: string; started_at: string } | null;
  avg_ping: number | null;
  pct_stopped: number | null;
  pct_upside_down: number | null;
  pct_near_mate: number | null;
  pct_near_enemy: number | null;
  pct_left_early: number | null;
  dominant_arm: string | null;
  pct_left_arm: number | null;
  payload_push_s: number;
  payload_block_s: number;
  avg_packet_loss: number | null;
  emote_count: number;
}

export interface PlayerMatch extends MatchSummary {
  team: Team;
  result?: "win" | "loss" | null;
  deaths_est: number;
  play_time_s: number;
}

export interface PlayerProfile {
  user_id: string;
  name: string;
  merged_ids: string[];
  level: number | null;
  first_seen_at: string;
  last_seen_at: string;
  period: Period;
  map: string | null;
  stats: PlayerStats;
  /** every player's shares over the same period / map */
  site_avg?: Partial<Record<"pct_stopped" | "pct_upside_down" | "pct_near_mate" | "pct_near_enemy" | "pct_left_early", number | null>>;
  loadouts: Loadout[];
  gear: GearUseSet;
  recent_matches: PlayerMatch[];
}

function query(params: Record<string, string | number | boolean | undefined | null>): string {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v !== undefined && v !== null && v !== "") q.set(k, String(v));
  const s = q.toString();
  return s ? `?${s}` : "";
}

export interface MatchFilters {
  map?: string;
  mode?: string;
  player?: string;
  from?: string;
  to?: string;
  private?: string;
  min_players?: string | number;
  result?: string;
  player_name?: string;
  with_players?: boolean | string;
  limit?: number;
  offset?: number;
}

export const listMatches = (filters: MatchFilters = {}) =>
  request<Page<MatchSummary>>(`/api/matches${query({ ...filters })}`);

export const getMatchesSummary = (filters: MatchFilters = {}) =>
  request<MatchesSummary>(`/api/matches/summary${query({ ...filters })}`);

export const getMatch = (id: number) => request<MatchDetail>(`/api/matches/${id}`);

export const searchPlayers = (q: string, limit = 50) =>
  request<Page<PlayerListItem>>(`/api/players${query({ q, limit })}`);

export const getPlayer = (userId: string, period: Period, map?: string) =>
  request<PlayerProfile>(`/api/players/${encodeURIComponent(userId)}${query({ period, map })}`);

export interface HeatmapLayer {
  key: string;
  label: string;
  cells: [number, number, number][]; // [col, row, samples], unpacked from `packed` by heatmapRequest
  max: number;
  team?: string; // "player" mode only
}

export interface Heatmap {
  map: string;
  image: string;
  cols: number;
  rows: number;
  cell_m: number;
  mode: string;
  matches: number;
  layers: HeatmapLayer[];
}

/** As sent: cells packed (heatmaps.pack_cells): d = base64 uint32 index differences, n = base64 counts (w bytes each). */
type PackedLayer = Omit<HeatmapLayer, "cells"> & { packed: { d: string; n: string; w: 2 | 4 } };
type PackedHeatmap = Omit<Heatmap, "layers"> & { layers: PackedLayer[] };

function bytes(b64: string): ArrayBuffer {
  const text = atob(b64);
  const out = new Uint8Array(text.length);
  for (let i = 0; i < text.length; i++) out[i] = text.charCodeAt(i);
  return out.buffer;
}

export function unpackCells(packed: PackedLayer["packed"], cols: number): [number, number, number][] {
  if (!packed.d) return [];
  const view = new DataView(bytes(packed.d));
  const counts = new DataView(bytes(packed.n));
  const cells = new Array<[number, number, number]>(view.byteLength / 4);
  let index = 0;
  for (let i = 0; i < cells.length; i++) {
    index += view.getUint32(i * 4, true);
    const n = packed.w === 2 ? counts.getUint16(i * 2, true) : counts.getUint32(i * 4, true);
    cells[i] = [index % cols, Math.floor(index / cols), n];
  }
  return cells;
}

// one unpacked copy per answer: the answer cache hands the same object to every page that asks
const unpacked = new WeakMap<PackedHeatmap, Heatmap>();

function heatmapRequest(path: string): Promise<Heatmap> {
  return next(request<PackedHeatmap>(path), (raw) => {
    let h = unpacked.get(raw);
    if (!h) {
      h = { ...raw, layers: raw.layers.map(({ packed, ...layer }) => ({ ...layer, cells: unpackCells(packed, raw.cols) })) };
      unpacked.set(raw, h);
    }
    return h;
  });
}

export interface MatchEvent {
  frame: number;
  t_s: number;
  type: string;
  team: Team | null;
  user_id: string | null;
  name: string | null;
  data: Record<string, unknown> | null;
}

export interface Timeline {
  hz: number;
  duration_s: number;
  series: Partial<Record<"blue_points" | "orange_points" | "payload_distance", (number | null)[]>>;
  events: MatchEvent[];
}

export interface LeaderboardRow {
  rank: number;
  user_id: string;
  name: string;
  games: number;
  value: number;
  previous_rank: number | null;
  /** same period / map, all modes and gear; null when the player has no plain match rows */
  wins?: number | null;
  losses?: number | null;
  win_rate?: number | null;
  hours_played: number | null;
}

export interface Leaderboard {
  stat: string;
  label: string;
  higher_is_better: boolean;
  /** summary column the ranks follow instead of the stat; null = the stat */
  sort?: string | null;
  total: number;
  items: LeaderboardRow[];
  /** biggest value on the whole board: the value bars are scaled to it */
  max_value?: number | null;
}

export interface StatOption {
  key: string;
  label: string;
  higher_is_better: boolean;
  /** chip group on the Leaderboard (Activity, Movement, ...) */
  group?: string;
  hint?: string;
  /** before the launch: only for visitors with the Discord preview role (getLeaderboardStats leaves it out for others) */
  preview?: boolean;
}

export interface StatCardRow {
  rank: number;
  user_id: string;
  name: string;
  games: number;
  value: number;
}

/** Leaderboard stat cards: the top 5 of every replay stat for one filter set */
export interface LeaderboardOverview {
  boards: { stat: string; label: string; group: string; hint: string; higher_is_better: boolean; total: number; items: StatCardRow[] }[];
}

export interface RecordRow {
  rank: number;
  user_id: string;
  name: string;
  value: number;
  match_id: number;
  map: string;
  started_at: string;
}

/** Best single matches, each player's best one only */
export interface LeaderboardRecords {
  records: { key: string; label: string; unit: "speed" | "metres" | "seconds" | "share" | "count"; items: RecordRow[] }[];
}

export interface LeaderboardFilter {
  period: Period;
  map?: string;
  mode?: string;
  min_games?: number;
}

export const getLeaderboardOverview = (q: LeaderboardFilter) =>
  request<LeaderboardOverview>(`/api/leaderboard/overview${query({ ...q })}`);

export const getLeaderboardRecords = (q: LeaderboardFilter) =>
  request<LeaderboardRecords>(`/api/leaderboard/records${query({ ...q })}`);

export interface GearList {
  weapons: GearItem[];
  tacmods: GearItem[];
  ordnances: GearItem[];
}

export type HeatmapMode = "team" | "weapons" | "deaths";

export const getMatchHeatmap = (id: number, player?: string) =>
  heatmapRequest(`/api/matches/${id}/heatmap${query({ player })}`);

/** Team heat PNGs (data URLs) for a page of match cards, keyed by match id; one request for the whole page. */
export const getMatchThumbnails = (ids: number[]) =>
  request<{ thumbnails: Record<string, string> }>(`/api/matches/thumbnails${query({ ids: [...ids].sort((a, b) => a - b).join(",") })}`);

export const getTimeline = (id: number) => request<Timeline>(`/api/matches/${id}/timeline`);

export const getPlayerHeatmap = (userId: string, map: string, mode: HeatmapMode, period: Period, last: number) =>
  heatmapRequest(`/api/players/${encodeURIComponent(userId)}/heatmap${query({ map, mode, period, last })}`);

export interface LeaderboardQuery {
  stat: string;
  period: Period;
  map?: string;
  mode?: string;
  min_games: number;
  weapon?: string;
  tacmod?: string;
  ordnance?: string;
  offset?: number;
  limit?: number;
  compare?: boolean;
  /** rank by this summary column (games, wins, losses, win_rate, hours_played) instead of the stat */
  sort?: string;
}

export const getLeaderboard = (q: LeaderboardQuery) =>
  request<Leaderboard>(`/api/leaderboard${query({ ...q })}`);

/** Before the launch the achievements stat comes marked "preview": shown only to a visitor with the preview role (the
 * list itself is the same for everyone, so Cloudflare keeps it). */
export const getLeaderboardStats = (): Promise<StatOption[]> =>
  next(request<StatOption[]>("/api/leaderboard/stats"), (stats) =>
    stats.some((s) => s.preview) ? getChallenges().catch(() => null).then((w) => stats.filter((s) => !s.preview || w?.preview)) : stats);

export const getGear = () => request<GearList>("/api/leaderboard/gear");

export const matchExportUrl = (id: number, format: "csv" | "json") => `/api/matches/${id}/export?format=${format}`;

export interface AchievementRule {
  id: number;
  name: string;
  description: string;
  rules?: string[]; // how it is counted (best game / day / 7 days, minimum length, 2v2+, "only" share)
  period: "game" | "day" | "week" | "month" | "all";
  icon: string | null;
  estimated: boolean;
  counted: boolean; // false: earns its card, out of overall %, totals and Medal Collector; every challenge counts since 2026-11-28 (Edit your Bio was the last one out)
  new: boolean; // added in this app (80+), not on the original ECRanked site
  group: string | null; // theme of a new achievement
  unit?: string; // ladder targets are in this unit ("%", " m/s", " min"); empty = a count
  levels?: number[] | null; // tiered achievements: count targets for bronze, silver, gold, crown
  prize?: string | null; // Mega Prize (in-game item) for completing it
  award?: boolean; // one of the game's end-of-match award cards (the "Award cards" box)
  binary?: boolean; // won or not: one tier, the crown (one-match award cards, Edit your Bio)
}

export const LEVELS = ["bronze", "silver", "gold", "crown"] as const;

export interface Achievement extends AchievementRule {
  progress: number;
  tier: "white" | "bronze" | "silver" | "gold" | "crown" | null;
  unlocked_at: string | null;
  count?: number; // tiered achievements: games counted so far
  /** What the challenge needs besides its target and how much the player has (user, 2026-11-28): games for the all-time
   *  averages; days / minutes in the player's latest 7 days (to `window`, their latest game) for the 7-day ones. */
  needs?: { what: string; have: number; need: number; window?: string }[];
  /** What the 3-day rule holds back (user, 2026-11-29): the most played in any 7 days (`count`, more than what counts),
   *  on how many rolling days of the `need`, and the medal it gives once it counts. Absent when nothing is held back. */
  held?: { count: number; days: number; need: number; tier: "bronze" | "silver" | "gold" | "crown" | null;
    /** UK time: a game that counts, started between these, is on a new day of the same 7 days. */
    from: string; until: string };
  /** "Least-used" challenges (No Gun Left Behind, Loadout Scholar Bot, Forbidden Arsenal): games with each item, least first */
  per_item?: { name: string; games: number }[];
  try_next?: { weapon: string; tacmod: string; ordnance: string; label: string }[]; // "Different loadouts": ones this player has not tried
  /** "Different loadouts": every loadout not used yet, per weapon + ordnance pair with any left (user, 2026-11-27) */
  untried?: { weapon: string; ordnance: string; tacmods: string[] }[];
}

export interface PlayerAchievements {
  user_id: string;
  name: string;
  window: { start: string | null; end: string | null };
  games: number;
  overall: number;
  completed: number;
  total: number;
  items: Achievement[];
  pins?: number[]; // the challenges this player pinned (D68), public: in this shared answer
}

export const getAchievements = (userId: string) =>
  request<PlayerAchievements>(`/api/players/${encodeURIComponent(userId)}/achievements`);

export const listAchievements = () => request<AchievementRule[]>("/api/achievements");

// ---- GUI round 2 -------------------------------------------------------------------------

export interface GearShare extends GearItem {
  hours: number;
  share: number | null;
}

export interface GlobalStats {
  recorded_hours: number;
  avg_match_s: number | null;
  longest_match: { id: number; duration_s: number } | null;
  avg_players_per_match: number | null;
  deaths_est: number;
  top_weapons: GearShare[];
  top_ordnances: GearShare[];
  top_tacmods: GearShare[];
  /** the 5 fastest, each player's best match only (counted games) */
  fastest_players: { user_id: string; name: string; top_speed: number; match_id: number; map: string; started_at: string }[];
  most_active: { user_id: string; name: string; games: number } | null;
  busiest_day: { day: string; matches: number } | null;
  /** payload_* and capture_wins: left out while win-loss stats are hidden */
  payload_attack_win_rate?: number | null;
  payload_decided?: number;
  capture_wins?: { blue: number; orange: number };
  /** the most used full set: weapon + ordnance + tac mod together, by time in use */
  top_loadout: { weapon: GearItem; ordnance: GearItem; tacmod: GearItem; hours: number; share: number | null } | null;
  avg_match_s_by_mode: Record<string, number>;
  avg_match_s_by_map: Record<string, number>;
  fun: { emotes: number; upside_down_share: number | null; left_arm_share: number | null; left_early_share: number | null };
}

export interface Newcomers {
  this_week: number;
  last_week: number;
  /** players new 8-14 days ago, and how many of them played again on a later day within return_days */
  return_group: number;
  returned: number;
  return_rate: number | null;
  return_days: number;
  /** the same share for the players new a week earlier (15-21 days ago) */
  prev_return_rate?: number | null;
}

/** The home strip: a rolling 7 days against the 7 days before, and per day for the last 28 days (today so far last). */
export interface OverviewTrend {
  days: string[];
  matches: number[];
  new_players: number[];
  matches_7d: number;
  matches_prev_7d: number;
  new_7d: number;
  new_prev_7d: number;
}

export interface Overview {
  global: GlobalStats;
  matches: number;
  players: number;
  match_hours: number;
  player_hours: number;
  today: number;
  this_week: number;
  by_map: Record<string, number>;
  most_played_map: string | null;
  first_match_at: string | null;
  last_match_at: string | null;
  top_this_week: { user_id: string; name: string; games: number; wins?: number }[];
  latest: MatchSummary[];
  newcomers: Newcomers;
  trend?: OverviewTrend;
}

export interface PlayersSeen {
  range: "24h" | "7d" | "30d";
  unit: "hour" | "day";
  anchor: "now" | "latest";
  start: string;
  end: string;
  unique_players: number;
  matches: number;
  /** matches: from 2026.11.30 (an answer cached before has none) */
  items: { bucket: string; players: number; matches?: number }[];
  /** from 2026.11.30: distinct players in the same span just before, players new in the range, players with 3+
   * matches in it, and matches per map (most first) */
  previous_unique?: number;
  new_players?: number;
  regulars?: number;
  maps?: Record<string, number>;
}

export interface SearchResult {
  players: { user_id: string; name: string; games: number }[];
  matches: MatchSummary[];
}

export interface PlaybackGear {
  code: string;
  name: string;
  cut: boolean;
}

export interface Playback {
  map: string;
  image: string;
  hz: number;
  samples: number;
  mode: "capture_point" | "payload";
  attacking_team: Team | null;
  duration_s: number;
  series: Partial<Record<"blue_points" | "orange_points" | "payload_distance", (number | null)[]>>;
  gear: { weapon: PlaybackGear[]; ordnance: PlaybackGear[]; tacmod: PlaybackGear[] };
  events: MatchEvent[];
  objects: { route?: ([number, number] | null)[]; point?: { u: number; v: number; r: number } };
  players: {
    user_id: string;
    name: string;
    points: ([number, number, number] | null)[];
    speed: (number | null)[]; // m/s between samples
    loadout: [number, number, number, number][]; // [sample, weapon, ordnance, tac mod] on every change; -1 = none
  }[];
}

/** 3D playback (5 Hz, world space): GET /api/matches/{id}/playback3d. Positions in decimetres; absent = team 0. */
export interface Playback3D {
  map: string;
  model: string | null; // /maps3d/<map>.glb, null = no 3D map for this map
  payload_model: string | null; // /maps3d/<map>_payload.glb (the flamingo, centred on itself), null = draw a box
  extent?: [number, number, number, number] | null; // play area: x min, x max, z min, z max (metres)
  hz: number;
  samples: number;
  duration_s: number;
  payload: ([number, number, number] | null)[] | null; // cart position (metres) per sample, payload maps
  objects: { route?: [number, number][]; point?: [number, number, number] }; // metres: route (x, z), point (x, z, radius)
  players: {
    user_id: string;
    name: string;
    x: number[];
    y: number[];
    z: number[];
    yaw: number[]; // 0-255 = one turn, 0 = facing +z, 64 = facing +x
    pitch: number[]; // degrees, + = up
    roll?: number[]; // 0-255 = one turn of the head around where it faces: 0 upright, 128 upside down (older files: missing)
    team: number[]; // 0 absent, 1 blue, 2 orange
    hands?: number[][]; // [lx, ly, lz, rx, ry, rz] per sample: relative to the head, 2 cm steps (older servers: missing)
  }[];
}

export interface TrendPoint {
  period: string;
  games: number;
  win_rate?: number | null;
  deaths_per_game_est: number | null;
  avg_speed: number | null;
  top_speed: number;
  avg_ping: number | null;
}

export interface Companion {
  user_id: string;
  name: string;
  games: number;
  wins?: number;
  losses?: number;
}

export interface Comparison {
  period: Period;
  players: { user_id: string; name: string; stats: PlayerStats }[];
  head_to_head: Record<"together" | "against", { games: number; wins?: number; losses?: number }>;
}

export interface ChallengeWindow {
  start: string | null;
  end: string | null;
  updated_at: string | null;
  /** false until the admin-set start date: achievements and challenges are "Coming soon" */
  launched: boolean;
  /** before the launch: this visitor has the Discord preview role and sees everything (getChallenges: `previews` from
   * the shared answer and user.preview from /api/auth/me) */
  preview?: boolean;
  /** before the launch: people with the Discord preview role see achievements (the same for every visitor) */
  previews: boolean;
  /** who may see achievements: everyone (from the start date), only the Preview role, or nobody */
  visibility: "everyone" | "preview" | "hidden";
  active: boolean;
  /** number of achievements and challenges available (public before the launch too) */
  total: number;
  /** sneak peek for the "Coming soon" page: counts per section and a few badge pictures, no names */
  peek: AchievementPeek;
  /** counted challenges per period and the tiers to reach in all (the Challenges page headline) */
  summary?: ChallengeSummary;
}

export interface ChallengeSummary {
  periods: Partial<Record<AchievementRule["period"], number>>;
  tiers: number;
}

export interface AchievementPeek {
  periods: Partial<Record<AchievementRule["period"], number>>;
  revealed: AchievementRule[]; // shown in full before the launch
  icons: string[]; // more badge pictures, shown blurred
  one_game: number; // "In one game" challenges (all 2v2 or bigger)
}

export interface Me {
  /** Discord login is set up on this server */
  enabled: boolean;
  /** console: a role from ECHOVR_DISCORD_PREVIEW_ROLES, the Console page (admin.bat on the website, D45) */
  user: { name: string; preview: boolean; admin: boolean; console: boolean; cloud: CloudAccess } | null;
}

// Writes (icons, Console, Permissions): X-EchoVR marks this site's own pages.
const ADMIN_WRITE = { "X-EchoVR": "1" };
export const getIconChoices = () => request<string[]>("/api/admin/icons");
export const setIcon = (id: number, icon: string | null) =>
  send<{ id: number; icon: string }>(`/api/admin/achievements/${id}/icon`, {
    method: "PUT",
    headers: { ...ADMIN_WRITE, "Content-Type": "application/json" },
    body: JSON.stringify({ icon }),
  });
export const uploadIcon = (id: number, file: File) =>
  send<{ id: number; icon: string }>(`/api/admin/achievements/${id}/icon`, {
    method: "POST",
    headers: { ...ADMIN_WRITE, "Content-Type": "image/png" },
    body: file,
  });

/** Console page (D45): runs an admin.bat command on the server; `output` is what it printed. */
export const runConsole = (command: string, args: Record<string, unknown>) =>
  send<{ ok: boolean; output: string }>(`/api/admin/console/${command}`, {
    method: "POST",
    headers: { ...ADMIN_WRITE, "Content-Type": "application/json" },
    body: JSON.stringify(args),
  });

/** What the icon picker needs (Console export). */
export interface IconRow {
  id: number;
  name: string;
  icon: string | null;
  default_icon: string | null;
}

export interface ConsoleAchievement extends IconRow {
  rule: string;
}

/** Console export: every achievement and challenge, name + the rule to win it + its icon. */
export const getConsoleAchievements = () => send<ConsoleAchievement[]>("/api/admin/console/achievements");
export const CONSOLE_ACHIEVEMENTS_CSV = "/api/admin/console/achievements.csv";

/** Console report: who has reached each Mega Prize target inside the challenge period (prizes are given out by hand). */
export interface MegaPrizeReport {
  period: { start: string | null; end: string | null };
  prizes: {
    prize: string;
    challenge: string;
    target: number;
    winners: { name: string; user_id: string; discord_id: string | null; count: number }[];
  }[];
}
export const getMegaPrizeWinners = () => send<MegaPrizeReport>("/api/admin/console/mega-prizes");
export const CONSOLE_MEGA_PRIZES_CSV = "/api/admin/console/mega-prizes.csv";

/** Console merge suggestions: player records that used the same name (backend/merge_suggestions.py). */
export interface MergeCandidate {
  user_id: string;
  name: string;
  /** other names this id was seen with */
  names: string[];
  games: number;
  first_seen_at: string;
  last_seen_at: string;
  /** ids already merged into this one */
  merged_ids: number;
}
export interface MergeSuggestion {
  name: string;
  /** every id's current name is the same (else they match ignoring case and punctuation, or by an older name) */
  exact: boolean;
  /** matches where two of these ids played: usually different people */
  played_together: number;
  /** suggested player to keep */
  keep: string;
  players: MergeCandidate[];
}
export const getMergeSuggestions = () => send<MergeSuggestion[]>("/api/admin/console/merge-suggestions");

/** Console audit log: one command run on the Console page or with admin.bat. */
export interface ConsoleLogEntry {
  id: number;
  at: string; // UTC
  source: "website" | "admin.bat";
  who: string;
  who_id: string | null;
  command: string;
  args: Record<string, unknown>;
  ok: boolean;
  output: string;
}

/** Console dashboard facts (processing progress comes from getProcessingStatus). */
/** Is the Public Arena counter alive? From the server's memory: resets on a restart. */
export interface ArenaStatus {
  state: "off" | "outside_period" | "waiting" | "working" | "failing";
  last_ok_at?: string | null;
  last_counted_at?: string | null;
  matches_now?: number;
  players_now?: number;
  counted_since_start?: number;
  last_error?: string | null;
  last_error_at?: string | null;
}

export interface ConsoleOverview {
  arena_status: ArenaStatus;
  players: number;
  merges: number;
  cannot_repair: number;
  repairable: number;
  aggressive_repairable: number;
  hidden_replays: number;
  challenge: { start: string | null; end: string | null; launched: boolean; visibility: "everyone" | "preview" | "hidden" };
  /** The Mega Prizes' own dates; null / null = none set, they follow the challenge period */
  mega_period: { start: string | null; end: string | null; visibility: "everyone" | "preview" | "hidden" };
  stat_groups: { key: string; label: string; hidden: boolean; players: { user_id: string; name: string }[] }[];
  recent: ConsoleLogEntry[];
}

/** Console player tools: a search result. */
export interface ConsolePlayer {
  user_id: string;
  name: string;
  games: number;
  first_seen_at: string;
  last_seen_at: string;
  merged_into: { user_id: string; name: string } | null;
  merged_ids: { user_id: string; name: string }[];
  win_loss_hidden: boolean;
  /** the Discord account the player shows now; null for a merged record (it is on the main player) */
  discord: { id: string; how: "profile" | "player_id" | "seen" | "name"; name: string | null } | null;
  /** accounts an admin took off this player */
  discord_unlinked: { id: string; name: string | null }[];
}

export const getConsoleOverview = () => send<ConsoleOverview>("/api/admin/console/overview");
export const searchConsolePlayers = (q: string) => send<ConsolePlayer[]>(`/api/admin/console/players${query({ q })}`);
export const getConsoleLog = (q = "", before?: number) =>
  send<ConsoleLogEntry[]>(`/api/admin/console/log${query({ q: q || undefined, before, limit: 100 })}`);

/** Status page (admins and console users): live replay processing progress. Never cached. */
export interface ProcessingStatus {
  source_dir: string;
  workers: number;
  busy: number;
  /** False: the replay worker thread has stopped (only a restart brings it back). */
  worker_running: boolean;
  /** "<UTC time> <error>" of the worker loop's last error, which it retried after; null = none since the start. */
  worker_error: string | null;
  counts: { queued: number; processing: number; done: number; failed: number };
  hidden_failed: number;
  redo: number;
  versions: { parser: string; stats: string };
  rate_per_min: number;
  eta_min: number | null;
  matches_by_map: Record<string, number>;
  throughput: { minute: string; replays: number }[];
  by_year: { year: string; queued: number; processing: number; done: number; failed: number }[];
  stages: { key: string; label: string; done: number; total: number | null; detail: string }[];
  current: { replay_id: number; source_path: string; seconds: number }[];
  scan: {
    reachable: boolean | null;
    scanning: boolean;
    last_scan_at: string | null;
    last_scan_s: number | null;
    files: number;
    settling: number;
    added: number;
    changed: number;
    error: string | null;
  };
  achievement_ranking: { calculating: boolean; calculated: boolean; up_to_date: boolean; age_s: number | null };
}
export const getProcessingStatus = () => send<ProcessingStatus>("/api/admin/status");

/** Permissions page: who gets Admin, the Console and the Preview, by Discord role or user id. */
export type Permission = "admin" | "console" | "preview"; // the Cloud ones: CloudPermission, set on the Cloud page
export interface DiscordEntry {
  id: string;
  name: string;
}
export interface PermissionState {
  permissions: Record<Permission, { roles: DiscordEntry[]; users: DiscordEntry[] }>;
  /** ECHOVR_DISCORD_PREVIEW_ROLES (YAML): always the Console, cannot be removed on the page */
  fixed: (DiscordEntry & { type: "role" | "user" })[];
  /** every role in the Discord server; null when the bot cannot list them */
  server_roles: DiscordEntry[] | null;
}
export const getPermissions = () => send<PermissionState>("/api/admin/permissions");
export const changePermission = (change: { permission: Permission; type: "role" | "user"; id: string; remove?: boolean }) =>
  send<PermissionState>("/api/admin/permissions", {
    method: "POST",
    headers: { ...ADMIN_WRITE, "Content-Type": "application/json" },
    body: JSON.stringify(change),
  });

export interface AchievementRarity extends AchievementRule {
  unlocked_share: number | null;
  completed_share: number | null;
}

export interface RecentUnlock {
  date: string;
  at: string; // started_at of the game that earned it, "YYYY-MM-DDTHH:MM:SS"
  medal: "bronze" | "silver" | "gold" | "crown" | null; // null = a single-step challenge, completed
  user_id: string;
  name: string;
  id: number;
  achievement: string;
  description: string;
  icon: string | null;
}

export const getMe = () => request<Me>("/api/auth/me");
/** Full-page navigation (not a fetch): Discord's login page, then back to `next`. */
export const loginUrl = (next: string) => `/api/auth/login?next=${encodeURIComponent(next)}`;
export const LOGOUT_URL = "/api/auth/logout";
/** `version` e.g. "Beta v26.11.1-7" (shown), `build` the full "2026.11.01.7", `released` local "YYYY-MM-DDTHH:MM" */
export const getHealth = () => request<{ version: string; build: string; released: string }>("/api/health");
// The home page starts its chart requests together with the overview; request() lets the charts reuse them.
export const getOverview = () => request<Overview>("/api/overview");
/** Live queue length for the top bar: always asked (Cloudflare may answer it), never reused from the cache. */
export const getProcessing = () => send<{ pending: number }>("/api/overview/processing");
/** Newest match end time for the home page. Polled: never reused from the cache (Cloudflare may answer it). */
export const getLastMatch = () => send<{ last_match_at: string | null }>("/api/overview/last-match");
/** The newest matches for the home page's list, same rows as the overview's `latest` but not held back by the
 * overview's rebuild interval. Polled: never reused from the cache (Cloudflare may answer it). */
export const getLatestMatches = () => send<MatchSummary[]>("/api/overview/latest");
/** Is a game being played now (the spectator bot is live on Twitch; live null = could not tell)? Never cached
 * anywhere: no-store for the browser and Cloudflare, and send() keeps no copy. */
type Live = { live: boolean | null; since: string | null };
const LIVE_SHARE_MS = 5_000;
let liveAsked: { at: number; answer: Promise<Live> } | null = null;
/** Never kept (it is the live status), but the two places on the home page that poll it share one request. */
export const getLive = (): Promise<Live> => {
  if (!liveAsked || Date.now() - liveAsked.at > LIVE_SHARE_MS) {
    const asked = { at: Date.now(), answer: send<Live>("/api/overview/live") };
    if (peeking) return asked.answer;
    asked.answer.catch(() => liveAsked === asked && (liveAsked = null));
    liveAsked = asked;
  }
  return liveAsked.answer;
};
export const getActivity = (bucket: "day" | "week" | "month" | "year") =>
  request<{ bucket: string; items: { period: string; matches: number; hours: number; maps: Record<string, number> }[] }>(`/api/overview/activity?bucket=${bucket}`);
export const getPlayersSeen = (range: PlayersSeen["range"], anchor: PlayersSeen["anchor"]) =>
  request<PlayersSeen>(`/api/overview/players-seen?range=${range}&anchor=${anchor}`);

/** All-time heat for the home page's map cards (map_heat.py): one transparent PNG per map, covering its minimap. */
export interface MapHeatLayer {
  key: string; // "team", or "weapon:assault", "ordnance:det", "tacmod:heal", "hand:left", "pose:upside", "payload:stop", ...
  group: "team" | "weapon" | "ordnance" | "tacmod" | "hand" | "pose" | "speed" | "death" | "payload";
  label: string;
  code?: string;
  cut?: boolean;
  share?: number; // of the time any gear of its group was held (hand, pose: of the samples it is known of)
}
export interface MapHeat {
  layer: string;
  view: "teams" | "compare" | "payload" | MapHeatView;
  against?: string | null; // "compare": the layer the chosen one is laid against
  scale?: { min: number; max: number } | null; // "payload": the values at the two ends of the ramp
  // a map with nothing to draw for this choice is left out. `top`: where the map's ramp ends ("favoured": times as
  // often as usual; "compare": share of the two - 0.5); `average` ("payload"): the value over the whole route
  maps: Record<string, { image: string; matches: number; top?: number; average?: number }>;
  /** What a palette entry of the pictures means (map_heat.READ), for the read-out under the pointer (heatRead.ts). */
  read?: { steps?: number; from?: number; share_steps?: number; alpha_steps?: number; contrast?: number };
  layers: MapHeatLayer[]; // "team" first, then per group the most held first; every piece of gear held at all
  days?: number; // 0 = all time, else the last so many days
  matches?: number; // matches the pictures are counted from (for upside down: those with 3D tracks)
  building: boolean; // the monthly count is running: the images show what has been added so far
  updated_on: string | null; // day the last complete count finished
}
/** Gear only: "favoured" = where it is held more often than on the map as a whole, "all" = everywhere it was held. */
export type MapHeatView = "favoured" | "all";
/** `against`: another layer ("team", "team:blue", "weapon:smg", ...) = the two compared, whatever the view. */
export const getMapHeat = (layer: string, view: MapHeatView, against?: string, days = 0) =>
  request<MapHeat>(`/api/overview/map-heat${query({ ...(against ? { layer, against } : layer === "team" || layer.startsWith("payload:") ? { layer } : { layer, view }), ...(days ? { days } : {}) })}`);
export const search = (q: string) => request<SearchResult>(`/api/search${query({ q })}`);
/** A server that has not been restarted after an update answers the older, smaller playback: fill in what is missing. */
export const getPlayback = (id: number) =>
  request<Playback>(`/api/matches/${id}/playback`).then(
    (p): Playback => ({
      ...p,
      mode: p.mode ?? "capture_point",
      attacking_team: p.attacking_team ?? null,
      duration_s: p.duration_s ?? p.samples / p.hz,
      series: p.series ?? {},
      gear: p.gear ?? { weapon: [], ordnance: [], tacmod: [] },
      events: p.events ?? [],
      objects: p.objects ?? {},
      players: p.players.map((q) => ({ ...q, speed: q.speed ?? [], loadout: q.loadout ?? [] })),
    }),
  );
export const getTrends = (userId: string, bucket: "week" | "month" | "year") =>
  request<{ bucket: string; items: TrendPoint[] }>(`/api/players/${encodeURIComponent(userId)}/trends?bucket=${bucket}`);
export type CompanionWindow = "24h" | "7d" | "1m" | "3m" | "6m" | "12m" | "all";

export const getPlayback3d = (id: number) => request<Playback3D>(`/api/matches/${id}/playback3d`);
export const getCompanions = (userId: string, window: CompanionWindow = "all") =>
  request<{ teammates: Companion[]; opponents: Companion[] }>(`/api/players/${encodeURIComponent(userId)}/companions?window=${window}`);
export const comparePlayers = (userIds: string[], period: Period) =>
  request<Comparison>(`/api/players/compare/${userIds.map(encodeURIComponent).join(",")}?period=${period}`);
/** The challenge period (shared by everyone, kept by Cloudflare) plus whether this visitor previews achievements before
 * the launch, which only /api/auth/me knows (asked by every page anyway: one request). */
export const getChallenges = (): Promise<ChallengeWindow> =>
  next(request<ChallengeWindow>("/api/challenges"), (w) =>
    w.launched || !w.previews ? w : getMe().catch(() => null).then((me) => ({ ...w, preview: !!me?.user?.preview })));
export const getRarity = () => request<AchievementRarity[]>("/api/achievements");
export const getRecentUnlocks = () => request<RecentUnlock[]>("/api/achievements/recent");

/** One row of the Achievements page "Top players": the ranking plus facts about the player. */
export interface Achiever {
  rank: number;
  user_id: string;
  name: string;
  games: number;
  overall: number;
  completed: number; // challenges at 100 %
  total: number;
  medals: number; // ladder steps reached (a single-step challenge counts once)
  gold_plus: number; // challenges at silver or better
  best_section: string | null; // section with the highest average progress
  best_section_share: number;
}
export const getAchievers = (limit = 10) => request<Achiever[]>(`/api/leaderboard/achievers?limit=${limit}`);

/** A challenge named in a home page fact: `players` = how many completed it (only_one: who). */
export interface HighlightChallenge {
  id: number;
  name: string;
  period: AchievementRule["period"];
  icon: string | null;
  players: number;
  user_id?: string;
  player?: string;
}
/** The home page Challenges banner: the top 3 and a pool of facts the page picks from at random. */
export interface ChallengeHighlights {
  calculating: boolean; // the ranking is still being built after a restart
  top: Achiever[];
  recent: RecentUnlock[];
  facts: {
    players?: number; // players with any progress
    challenges?: number;
    tiers?: number; // every tier reached, by everyone
    crowns?: number; // challenges fully complete, by everyone
    prizes?: number; // challenges with a Mega Prize
    most_completed?: HighlightChallenge[];
    only_one?: HighlightChallenge[];
    unclaimed_count?: number;
    unclaimed?: HighlightChallenge[];
  };
}
export const getChallengeHighlights = () => request<ChallengeHighlights>("/api/challenges/highlights");

export type HeatmapLayerMode = "team" | "weapons" | "ordnance" | "tacmod" | "loadout" | "speed" | "pose";

export const getMatchHeatmapBy = (id: number, mode: HeatmapLayerMode | "player", cell: number, player?: string) =>
  heatmapRequest(`/api/matches/${id}/heatmap${query({ mode, cell, player })}`);
export const getPlayerHeatmapBy = (userId: string, map: string, mode: HeatmapLayerMode | "deaths", period: Period, last: number, cell: number) =>
  heatmapRequest(`/api/players/${encodeURIComponent(userId)}/heatmap${query({ map, mode, period, last, cell })}`);

/** 3D heatmap (heatmaps3d.py): the layers of a heatmap as voxels in world space. Voxel (ix, iy, iz) covers the cube of
 * `vox_m` metres whose lowest corner is origin + (ix, iy, iz) * vox_m. */
export interface Heatmap3DLayer {
  key: string;
  label: string;
  count: number;
  ix: Uint16Array;
  iy: Uint16Array;
  iz: Uint16Array;
  n: Uint32Array;
  max: number;
  team?: string;
}

export interface Heatmap3D {
  map: string;
  model: string | null;
  mode: string;
  vox_m: number;
  nx: number;
  ny: number;
  nz: number;
  origin: [number, number, number];
  matches: number;
  matches_3d: number;
  layers: Heatmap3DLayer[];
}

type PackedLayer3D = Omit<Heatmap3DLayer, "count" | "ix" | "iy" | "iz" | "n"> & { packed: PackedLayer["packed"] };
type PackedHeatmap3D = Omit<Heatmap3D, "layers"> & { layers: PackedLayer3D[] };

function unpackVoxels(packed: PackedLayer3D["packed"], nx: number, nz: number): Pick<Heatmap3DLayer, "count" | "ix" | "iy" | "iz" | "n"> {
  const count = packed.d ? bytes(packed.d).byteLength / 4 : 0;
  const out = { count, ix: new Uint16Array(count), iy: new Uint16Array(count), iz: new Uint16Array(count), n: new Uint32Array(count) };
  if (!count) return out;
  const gaps = new DataView(bytes(packed.d));
  const counts = new DataView(bytes(packed.n));
  const plane = nx * nz;
  let index = 0;
  for (let i = 0; i < count; i++) {
    index += gaps.getUint32(i * 4, true);
    const iy = Math.floor(index / plane);
    const rest = index - iy * plane;
    const iz = Math.floor(rest / nx);
    out.ix[i] = rest - iz * nx;
    out.iy[i] = iy;
    out.iz[i] = iz;
    out.n[i] = packed.w === 2 ? counts.getUint16(i * 2, true) : counts.getUint32(i * 4, true);
  }
  return out;
}

const unpacked3d = new WeakMap<PackedHeatmap3D, Heatmap3D>();

function heatmap3dRequest(path: string): Promise<Heatmap3D> {
  return request<PackedHeatmap3D>(path).then((raw) => {
    let h = unpacked3d.get(raw);
    if (!h) {
      h = { ...raw, layers: raw.layers.map(({ packed, ...layer }) => ({ ...layer, ...unpackVoxels(packed, raw.nx, raw.nz) })) };
      unpacked3d.set(raw, h);
    }
    return h;
  });
}

export const getMatchHeatmap3d = (id: number, mode: HeatmapLayerMode | "player", player?: string) =>
  heatmap3dRequest(`/api/matches/${id}/heatmap3d${query({ mode, player })}`);
export const getPlayerHeatmap3d = (userId: string, map: string, mode: HeatmapLayerMode, period: Period, last: number) =>
  heatmap3dRequest(`/api/players/${encodeURIComponent(userId)}/heatmap3d${query({ map, mode, period, last })}`);

/** Discord-linked player profile (user, 2026-11-02): linked by the Discord bot; the linked person may change only the
 * bio and whether their Discord avatar is shown. Per visitor (`editable`), never cached. */
export interface PlayerBioProfile {
  linked: boolean;
  bio: string | null;
  show_avatar: boolean;
  avatar_url: string | null;
  editable: boolean;
  /** the Echo account linked to this player, seen on the live match list (no Discord id) */
  account?: { name: string; last_seen: string } | null;
  /** chosen by the player (user, 2026-11-28): flag-icons country code, game region key (regions.ts); null = none */
  country?: string | null;
  region?: string | null;
  /** true: detected from the player's connection (Cloudflare's country), not picked */
  place_detected?: boolean;
  /** true: not picked by the player, so detection may set it */
  place_auto?: boolean;
}
/** What the owner may change on their profile. place_auto: take country and region from the connection again. */
export interface ProfileEdit {
  bio: string | null;
  show_avatar: boolean;
  country: string | null;
  region: string | null;
  place_auto: boolean;
}
export const BIO_MAX = 500;
export const getPlayerBio = (userId: string) => send<PlayerBioProfile>(`/api/profiles/${encodeURIComponent(userId)}`);
/** The same profile as everybody who is not logged in sees it: one shared copy Cloudflare keeps (never editable). */
export const getPublicBio = (userId: string) => request<PlayerBioProfile>(`/api/players/${encodeURIComponent(userId)}/bio`);
export const savePlayerBio = (userId: string, edit: ProfileEdit) =>
  send<PlayerBioProfile>(`/api/profiles/${encodeURIComponent(userId)}`, {
    method: "POST",
    headers: { ...ADMIN_WRITE, "Content-Type": "application/json" },
    body: JSON.stringify(edit),
  });

/** Challenges a player pinned to work on (user, 2026-11-27): up to `max`, changed only by their own Discord account
 *  (editable), seen by everyone. Per visitor, so never from the shared answer cache. */
export interface ChallengePins {
  pins: number[];
  max: number;
  editable: boolean;
}
export const getPins = (userId: string) => send<ChallengePins>(`/api/profiles/${encodeURIComponent(userId)}/pins`);
export const savePin = (userId: string, id: number, pinned: boolean) =>
  send<ChallengePins>(`/api/profiles/${encodeURIComponent(userId)}/pins`, {
    method: "POST",
    headers: { ...ADMIN_WRITE, "Content-Type": "application/json" },
    body: JSON.stringify({ id, pinned }),
  });

/** The logged-in visitor's own profile; known = their Discord account has been seen playing. */
export type MyProfile = PlayerBioProfile & { name: string; known: boolean; user_id: string | null };
export const getMyProfile = () => send<MyProfile>("/api/profiles/me");
export const saveMyProfile = (edit: ProfileEdit) =>
  send<MyProfile>("/api/profiles/me", {
    method: "POST",
    headers: { ...ADMIN_WRITE, "Content-Type": "application/json" },
    body: JSON.stringify(edit),
  });

/** Public Echo Arena matches (Mega Prize, hidden tab, Preview role only): separate from the Combat stats. */
export interface MegaTopPlayer {
  user_id: string;
  name: string;
  matches: number;
  rank: number;
  rank_change: number | null; // + climbed, - dropped, null = new in the list (or nothing a day ago)
  gained: number; // matches in the last day
}

export interface ArenaProgress {
  target: number;
  min_minutes: number;
  combat: AchievementRule[]; // the Combat Mega Prize challenges
  players: { user_id: string; name: string; matches: number; completed: boolean }[];
  winners_combat: number; // players who reached the target
  winners_arena: number;
  closest_combat: { user_id: string; name: string; matches: number }[]; // top 2 not yet at the target
  closest_arena: { user_id: string; name: string; matches: number }[];
  /** the top 10 of each prize, with the change over the last day */
  top_combat: MegaTopPlayer[];
  top_arena: MegaTopPlayer[];
  /** the Mega Prize period (its own dates, or the challenge period); active = running today */
  period: { start: string | null; end: string | null; active: boolean };
}
// The Mega Prize answers go through request() (user, 2026-11-27: fewer requests to the NAS): reused in this tab and
// refreshed in the background after FRESH_MS. The server marks them no-store, so they stay in memory only (never in
// sessionStorage, never at Cloudflare); the server itself recounts them at most every 10 minutes (arena.py MEGA_CACHE_S).
export const getArenaProgress = () => request<ArenaProgress>("/api/arena/progress");
/** May this visitor see the Mega Prizes (Console: "Visible to" of the Mega Prize period)? Per visitor, so its own small answer. */
/** Whether this visitor may see the Mega Prizes. The shared /api/challenges answer says whether they are public; only a
 *  logged-in visitor (who may have the Preview role) asks the per-visitor /api/arena/visible (2026-11-27 review: every
 *  anonymous player and challenges page view reached the NAS for it). */
export const getMegaVisible = (): Promise<{ visible: boolean }> =>
  next(request<{ mega_public?: boolean }>("/api/challenges"), (w) =>
    w.mega_public ? MEGA_PUBLIC : getMe().catch(() => null).then((me) => (me?.user ? request<{ visible: boolean }>("/api/arena/visible") : { visible: false })));
const MEGA_PUBLIC = { visible: true }; // one object: an answer that is the same is not drawn again

/** Search a player by name: their progress toward each Mega Prize (from the challenge period on). */
export interface MegaPrizeSearch {
  target: number;
  results: { kind: "combat" | "arena"; name: string; user_id: string; matches: number }[];
}
/** One player's own progress toward each Mega Prize, for their profile (no ranking, no other players). */
export interface MegaPlayerProgress {
  period: { start: string | null; end: string | null; active: boolean };
  linked: boolean; // a game account is linked to this player (else both counts are 0)
  combat: { matches: number; target: number; prize: string | null };
  arena: { matches: number; target: number; prize: string };
}
export const getMegaPlayer = (userId: string) => request<MegaPlayerProgress>(`/api/arena/player/${encodeURIComponent(userId)}`);
/** The logged-in visitor's own progress, from their Discord login: also for players with no replay player page (Arena only). */
export const getMyMegaProgress = () => request<MegaPlayerProgress>("/api/arena/me");
export const searchMegaPrizes = (q: string) => send<MegaPrizeSearch>(`/api/arena/search?q=${encodeURIComponent(q)}`);

// ---- Combat stats (the recorder's match reports; separate from the replay-derived stats above) -----------------------
export interface CombatWeapon {
  code: string;
  name: string;
  count: number;
}

export interface CombatTotals {
  matches: number;
  present_s: number;
  kills: number;
  assists: number;
  deaths: number;
  eliminations: number;
  damage: number;
  objective_eliminations: number;
  objective_damage: number;
  objective_time: number;
  hill_captures: number;
  hill_defends: number;
  kd: number | null;
  kills_per_min: number | null;
  damage_per_min: number | null;
}

export interface CombatEvents {
  matches: number;
  events_incomplete: number;
  shots: number;
  tacmod_activations: number;
  heal_bubbles: number;
  stuns_given: number;
  stuns_received: number;
  self_kills: number;
  shots_by_weapon: CombatWeapon[];
  kills_by_weapon: CombatWeapon[];
  deaths_by_weapon: CombatWeapon[];
}

/** One of the game's end-of-match award cards (MVP, Assassin, Guard...) and how it is earned: the top player of `stat` gets it. */
export interface CombatAward {
  key: string; // the game's symbol: mvp, super_star, immovable_object...
  name: string; // as shown in game: MVP, Super Star, Immovable Object
  stat: string; // the stat it is based on, as a label ("" when unknown)
  description: string;
}

export interface CombatAwardCount extends CombatAward {
  count: number;
}

/** Null = the report predates the awards (unknown), [] = none in that match. */
export type CombatAwardsWon = CombatAward[] | null;

export interface CombatRecent {
  session_id: string;
  map: string;
  started_at: string;
  duration_s: number;
  team: Team | null;
  kills: number;
  deaths: number;
  assists: number;
  damage: number;
  objective_damage: number;
  awards: CombatAwardsWon;
}

export interface CombatPlayerStats {
  user_id: string;
  name: string | null;
  matches: number;
  stats?: CombatTotals;
  by_map?: { map: string; matches: number; kills: number; deaths: number; assists: number; damage: number; objective_damage: number }[];
  events?: CombatEvents | null;
  awards?: { matches: number; total: number; items: CombatAwardCount[] } | null; // null = no match with award data
  recent?: CombatRecent[];
}

export interface CombatBoardRow {
  rank: number;
  user_id: string;
  name: string;
  matches: number;
  value: number;
  kills: number;
  deaths: number;
  assists: number;
  damage: number;
  kd: number | null;
  awards: number;
  mvp: number;
}

export interface CombatBoard {
  stat: string;
  label: string;
  higher_is_better: boolean;
  items: CombatBoardRow[];
  total: number;
}

export interface CombatStatOption {
  key: string;
  label: string;
  higher_is_better: boolean;
  hint: string;
}

export interface CombatSummary {
  matches: number;
  players: number;
  matches_with_events: number;
  last_match_at: string | null;
}

export interface CombatMatchItem {
  session_id: string;
  map: string;
  started_at: string;
  duration_s: number;
  players: number;
  kills: number;
  damage: number;
  has_events: boolean;
}

export interface CombatMatchPlayer {
  user_id: string;
  name: string;
  team: Team | null;
  present_s: number;
  kills: number;
  assists: number;
  deaths: number;
  eliminations: number;
  damage: number;
  objective_eliminations: number;
  objective_damage: number;
  objective_time: number;
  hill_captures: number;
  hill_defends: number;
  weapons: string[];
  tacmods: string[];
  ordnance: string[];
  events: (Omit<CombatEvents, "matches" | "events_incomplete">) | null;
  awards: CombatAwardsWon;
}

/** An award card as the game showed it on the scoreboard: who won it and with what value. */
export interface CombatMatchAward extends CombatAward {
  value: number | null;
  user_id: string | null;
  winner: string | null; // the player who won the card
  team: Team | null;
}

export interface CombatMatchDetail {
  session_id: string;
  map: string;
  started_at: string;
  ended_at: string;
  duration_s: number;
  has_events: boolean;
  events_complete: boolean | null;
  replay_match_id: number | null;
  teams: Partial<Record<Team, Record<string, number>>>;
  awards: CombatMatchAward[] | null; // null = the report predates the awards
  players: CombatMatchPlayer[];
}

export const getCombatPlayer = (userId: string, period: Period = "all", map?: string) =>
  request<CombatPlayerStats>(`/api/combat/players/${encodeURIComponent(userId)}${query({ period, map })}`);

/** period "7d": the last 7 x 24 hours (the home page "This week"), not a calendar period */
export const getCombatBoard = (q: { stat: string; period: Period | "7d"; map?: string; min_games: number; offset: number; limit: number }) =>
  request<CombatBoard>(`/api/combat/leaderboard${query({ ...q })}`);

export const getCombatStats = () => request<CombatStatOption[]>("/api/combat/stats");
export const getCombatAwards = () => request<CombatAward[]>("/api/combat/awards");
export const getCombatSummary = () => request<CombatSummary>("/api/combat/summary");
export const listCombatMatches = (limit = 30, offset = 0, map?: string) =>
  request<Page<CombatMatchItem>>(`/api/combat/matches${query({ limit, offset, map })}`);
export const getCombatMatch = (id: string) => request<CombatMatchDetail>(`/api/combat/matches/${encodeURIComponent(id)}`);

// ---- Open Cloud (backend/cloud.py): files for people with Cloud view (download) / Cloud edit (also change) ----------
/** view = download; edit = also upload, new folder, rename, delete; admin = also sets permissions */
export type CloudLevel = "view" | "edit" | "admin";
export type CloudAccess = CloudLevel | null;
export interface CloudEntry {
  name: string;
  dir: boolean;
  size: number | null;
  modified: number; // unix seconds
  /** scanning: uploaded, waiting for its virus scan (not downloadable yet); unscanned: too big for the virus scan */
  state?: "scanning" | "unscanned";
  can_edit?: boolean; // this person may rename / delete it
  can_manage?: boolean; // this person is its admin: sets its permissions
  /** its admins only: the item has permissions of its own (private, and with how many roles / people it is shared) */
  private?: boolean;
  shared?: number;
}
export interface CloudListing {
  path: string;
  entries: CloudEntry[];
  can_edit: boolean; // upload and new folder here
  can_manage: boolean; // admin of this folder: sets the permissions of everything in it
  manages: boolean; // admin of something in the cloud: the list of all permissions they control is offered
  owner: boolean; // Cloud admin of the whole cloud: the whole-cloud lists, recycle bin, quarantine and audit log
  limited: boolean; // only what is shared with this person shows (no access to the folder itself)
  /** admins of this folder: the nearest rule on it or on a folder above it, which every row here inherits */
  inherited?: { path: string; private: boolean } | null;
  viewing_as: CloudPrincipal | null; // admins, "View as": whose view this is
  used_bytes: number;
  quota_bytes: number; // 0 = no limit
  trash_bytes: number; // part of used_bytes: deleted files kept in the recycle bin
}

/** Cloud recycle bin (console users): deleted files and folders, kept `days` days. */
export interface CloudTrashItem {
  id: string;
  path: string; // where it was
  dir: boolean;
  size: number;
  deleted_at: number; // unix seconds
  by_id: string;
  by_name: string;
  expires_at: number | null; // unix seconds, removed for good then
}
export const getCloudTrash = () => send<{ items: CloudTrashItem[]; bytes: number; days: number }>("/api/cloud/trash");
const trashPost = <T>(action: string, body: { id?: string; all?: boolean }) =>
  send<T>(`/api/cloud/trash/${action}`, {
    method: "POST",
    headers: { ...ADMIN_WRITE, "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
/** Cloud virus scanning (console users): the quarantine and how the scanners are doing. */
export interface CloudQuarantineItem {
  id: string;
  path: string;
  size: number;
  virus: string;
  found_at: number; // unix seconds
  by_id: string;
  by_name: string;
}
export interface CloudQuarantine {
  items: CloudQuarantineItem[];
  scanner: { enabled: boolean; reachable?: boolean; version?: string; error?: string; max_mb?: number };
  virustotal: { enabled: boolean; working?: boolean; queued?: number; today?: number; per_day?: number; checked?: number;
    found?: number; unknown?: number; min_engines?: number; error?: string | null };
  waiting: number;
  sweep: { running: boolean; done: number; total: number; found: number };
  scanner_error: string | null;
}
export const getCloudQuarantine = () => send<CloudQuarantine>("/api/cloud/quarantine");
const quarantinePost = (action: "delete" | "release", id: string) =>
  send<{ path: string }>(`/api/cloud/quarantine/${action}`, {
    method: "POST",
    headers: { ...ADMIN_WRITE, "Content-Type": "application/json" },
    body: JSON.stringify({ id }),
  });
export const deleteQuarantined = (id: string) => quarantinePost("delete", id);
export const releaseQuarantined = (id: string) => quarantinePost("release", id);
export const scanAllCloudFiles = () =>
  send<{ queued: number }>("/api/cloud/scan-all", { method: "POST", headers: { ...ADMIN_WRITE, "Content-Type": "application/json" }, body: "{}" });
export const restoreCloudTrash = (id: string) => trashPost<{ path: string }>("restore", { id });
export const purgeCloudTrash = (id: string) => trashPost<{ path: string; size: number }>("purge", { id });
export const emptyCloudTrash = () => trashPost<{ count: number; size: number }>("purge", { all: true });
const cloudPost = <T>(action: string, body: { path: string; name?: string; parents?: boolean; private?: boolean }) =>
  send<T>(`/api/cloud/${action}`, {
    method: "POST",
    headers: { ...ADMIN_WRITE, "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
/** Cloud audit log (console users only): who uploaded, downloaded, changed or was refused what. */
export interface CloudLogEntry {
  id: number;
  at: string; // UTC
  who: string;
  who_id: string;
  action: "upload" | "download" | "folder" | "rename" | "delete" | "restore" | "purge" | "scan" | "virus" | "release" | "permissions" | "move" | "denied";
  path: string;
  detail: string | null;
  size: number | null;
  ok: boolean;
  ip: string | null;
}
export const getCloudLog = (q = "", before?: number) =>
  send<CloudLogEntry[]>(`/api/cloud/log${query({ q: q || undefined, before, limit: 100 })}`);
/** A Discord role or person (console users: "View as", pickers). */
export interface CloudPrincipal {
  type: "role" | "user";
  id: string;
  name: string;
}
/** as: console users, the folder as that role or person sees it. */
export const getCloud = (path: string, as?: CloudPrincipal | null) =>
  send<CloudListing>(`/api/cloud/list?${new URLSearchParams(as ? { path, as_type: as.type, as_id: as.id } : { path })}`);
/** Opened by the browser itself (a link): no header needed, the login cookie decides. */
export const cloudDownloadUrl = (path: string) => `/api/cloud/download?${new URLSearchParams({ path })}`;
/** parents: also make the missing folders above it (empty folders of an uploaded folder tree). */
export const makeCloudFolder = (path: string, name: string, parents = false, isPrivate = false) =>
  cloudPost<{ path: string }>("folder", { path, name, parents, private: isPrivate });
export const renameCloud = (path: string, name: string) => cloudPost<{ path: string }>("rename", { path, name });
export const deleteCloud = (path: string) => cloudPost<{ ok: boolean }>("delete", { path });
/** Into another folder ("" = the top of the cloud), under its own name. */
export const moveCloud = (path: string, to: string) =>
  send<{ path: string }>("/api/cloud/move", {
    method: "POST",
    headers: { ...ADMIN_WRITE, "Content-Type": "application/json" },
    body: JSON.stringify({ path, to }),
  });

/** Permissions of one folder or file (backend/cloud_acl.py; console users set them on the Cloud page). */
export interface CloudGrant {
  type: "role" | "user";
  id: string; // Discord id
  level: CloudLevel;
  name?: string;
}
export interface CloudRule {
  path: string;
  dir: boolean;
  private: boolean; // only the roles / people listed keep access
  grants: CloudGrant[];
  above: { path: string; private: boolean; grants: CloudGrant[] }[]; // rules of the folders it is in, top first
  server_roles: DiscordEntry[] | null;
}
/** Every folder / file with permissions of its own (Console > Permissions). */
export interface CloudRuleRow {
  path: string;
  private: boolean;
  exists: boolean; // false: removed outside the site, the rule is left over
  dir: boolean;
  grants: CloudGrant[];
  updated_at: string; // UTC
  by: string;
}
/** Who ends up with what in one folder (its rules, the ones above it and the whole-cloud permissions together);
 *  level null = no access. Asked only when "Check: who gets in" is opened: it asks Discord for people's roles. */
export interface CloudEffective {
  type: "role" | "user";
  id: string;
  name: string;
  level: CloudAccess;
}
export const getCloudEffective = (path: string) =>
  send<{ effective: CloudEffective[] }>(`/api/cloud/permissions/effective?${new URLSearchParams({ path })}`);
/** The whole-cloud lists (Cloud view / edit / admin): Cloud admins set them on the Cloud page, not in the Console. */
export type CloudPermission = "cloud_view" | "cloud_edit" | "cloud_admin";
export interface CloudAccessState {
  permissions: Record<CloudPermission, { roles: DiscordEntry[]; users: DiscordEntry[] }>;
  fixed: (DiscordEntry & { type: "role" | "user" })[]; // the owner's ids (YAML): always Cloud admin
  server_roles: DiscordEntry[] | null;
}
export const getCloudAccess = () => send<CloudAccessState>("/api/cloud/access");
export const changeCloudAccess = (change: { permission: CloudPermission; type: "role" | "user"; id: string; remove?: boolean }) =>
  send<CloudAccessState>("/api/cloud/access", {
    method: "POST",
    headers: { ...ADMIN_WRITE, "Content-Type": "application/json" },
    body: JSON.stringify(change),
  });
export const getCloudRules = () =>
  send<{ rules: CloudRuleRow[]; server_roles: DiscordEntry[] | null }>("/api/cloud/permissions/all");
/** Find a person's Discord id by name (console users). */
export const findCloudPeople = (q: string) =>
  send<{ people: { id: string; name: string; from: string }[] }>(`/api/cloud/people?${new URLSearchParams({ q })}`);
export const getCloudRule = (path: string) => send<CloudRule>(`/api/cloud/permissions?${new URLSearchParams({ path })}`);
export const setCloudRule = (path: string, isPrivate: boolean, grants: CloudGrant[]) =>
  send<CloudRule | { path: string; gone: true }>("/api/cloud/permissions", {
    method: "POST",
    headers: { ...ADMIN_WRITE, "Content-Type": "application/json" },
    body: JSON.stringify({ path, private: isPrivate, grants: grants.map(({ type, id, level }) => ({ type, id, level })) }),
  });

// Cloudflare refuses bodies over 100 MB: files go up in chunks (the server allows 90 MB; smaller = finer progress and
// less to send again after a dropped connection).
const CLOUD_CHUNK = 16 * 1024 * 1024;

function sendChunk(url: string, body: Blob, onProgress: (sent: number) => void): Promise<void> {
  return new Promise((done, fail) => {
    const xhr = new XMLHttpRequest(); // fetch() cannot report upload progress
    xhr.open("POST", url);
    xhr.setRequestHeader("X-EchoVR", "1");
    xhr.setRequestHeader("Content-Type", "application/octet-stream");
    xhr.upload.onprogress = (e) => onProgress(e.loaded);
    xhr.onload = () => {
      if (xhr.status === 200) return done();
      let message = `Upload failed (${xhr.status})`;
      try {
        message = JSON.parse(xhr.responseText).message ?? message;
      } catch {
        /* not JSON */
      }
      fail(Object.assign(new Error(message), { status: xhr.status, retryAfter: Number(xhr.getResponseHeader("Retry-After")) || 0 }));
    };
    xhr.onerror = () => fail(Object.assign(new Error("Could not reach the server. Check your connection and try again."), { status: 0 }));
    xhr.send(body);
  });
}

// A dropped connection (Wi-Fi blip, laptop lid): the same chunk again after these waits, then the upload counts as failed
// (it can still be resumed: "Try the failed ones again", or choosing the same file again later).
const CLOUD_RETRY_S = [2, 5, 10, 20, 30, 60];

/** Same file (name, size, last change) to the same folder = the same upload id: an interrupted upload continues where it
 * stopped, even after the tab was closed and the file chosen again (the server keeps unfinished parts a day). */
async function uploadId(path: string, file: File): Promise<string> {
  const key = new TextEncoder().encode([path, file.name, file.size, file.lastModified].join("\n"));
  try {
    const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", key));
    return Array.from(digest.slice(0, 16), (b) => b.toString(16).padStart(2, "0")).join("");
  } catch {
    return Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) => b.toString(16).padStart(2, "0")).join("");
  }
}

/** Uploads one file into folder `path`; `onProgress` gets the bytes sent so far. Continues an interrupted upload of the same
 * file where the server stopped; a chunk that fails on the network or with a 5xx is sent again after CLOUD_RETRY_S.
 * folders: the server makes the missing folders of `path` (folder uploads). */
export async function uploadCloudFile(path: string, file: File, overwrite: boolean, onProgress: (sent: number) => void,
  folders = false): Promise<void> {
  const upload = await uploadId(path, file);
  let start = 0;
  if (file.size > 0) {
    const have = await send<{ received: number }>(`/api/cloud/upload/status?${new URLSearchParams({ upload, total: String(file.size) })}`)
      .then((r) => r.received, () => 0);
    start = have > 0 && have < file.size ? have : 0; // a whole part (never moved into place) is sent again from the start
    onProgress(start);
  }
  for (let offset = start; offset < file.size || offset === 0; offset += CLOUD_CHUNK) {
    const params = new URLSearchParams({
      path, name: file.name, upload, offset: String(offset), total: String(file.size), overwrite: String(overwrite),
      folders: String(folders),
    });
    const body = file.slice(offset, offset + CLOUD_CHUNK);
    for (let failed = 0, busy = 0; ; ) {
      try {
        await sendChunk(`/api/cloud/upload?${params}`, body, (sent) => onProgress(offset + sent));
        break;
      } catch (e) {
        const { status = 0, retryAfter = 0 } = e as { status?: number; retryAfter?: number };
        if (status === 429 && busy++ < 20) { // busy: wait as asked, then the same chunk again
          await pause(Math.min(Math.max(retryAfter, 1), 60) * 1000);
          continue;
        }
        if (failed >= CLOUD_RETRY_S.length || (status !== 0 && status < 500)) throw e;
        await pause(CLOUD_RETRY_S[failed++] * 1000);
      }
    }
    if (file.size === 0) break;
  }
  onProgress(file.size);
}

