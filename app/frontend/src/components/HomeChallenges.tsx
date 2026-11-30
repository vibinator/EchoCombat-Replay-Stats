import { useEffect, useMemo, useState, type ReactNode } from "react";
import { Link } from "react-router";
import { getChallengeHighlights, getChallenges, type ChallengeHighlights, type ChallengeWindow } from "../api";
import { useAchievementsAccess } from "../achievementsAccess";
import { achievementsPath, instant, int, pct } from "../format";
import { useApi } from "../useApi";
import { Avatar, useAvatars } from "./Avatar";

/* The home page Challenges banner (user, 2026-11-30: "add a banner for the Challenges, and include the current top winners
   and other interesting facts (that are randomised)"). The facts come as one shared answer (Cloudflare keeps it); the
   page shuffles them on every visit and turns to the next one every few seconds, held while pointed at. */

const FACT_MS = 7_000;
const RECHECK_MS = 15_000; // the standings are still being counted (after a restart): ask again this often
const REFRESH_MS = 3_600_000; // new facts every hour, also for a page left open (user, 2026-11-30)
const PLACES = ["gold", "silver", "bronze"] as const;

export type Fact = { key: string; kicker: string; body: ReactNode };

function shuffle<T>(items: T[]): T[] {
  const out = [...items];
  for (let i = out.length - 1; i > 0; i--) {
    const j = Math.floor(Math.random() * (i + 1));
    [out[i], out[j]] = [out[j], out[i]];
  }
  return out;
}
const pick = <T,>(items: T[] | undefined): T | undefined => (items && items.length ? items[Math.floor(Math.random() * items.length)] : undefined);

function ago(iso: string): string {
  const min = Math.max(0, (Date.now() - instant(iso).getTime()) / 60000);
  if (min < 60) return `${Math.max(1, Math.round(min))} min ago`;
  if (min < 48 * 60) return `${Math.round(min / 60)} h ago`;
  return `${Math.round(min / 1440)} days ago`;
}

function days(ms: number): number {
  return Math.max(0, Math.round(ms / 86_400_000));
}

/** Also used by the Challenges page (ChallengeHub). */
export function buildFacts(h: ChallengeHighlights, w: ChallengeWindow | null): Fact[] {
  const f = h.facts;
  const out: Fact[] = [];
  const name = (id: number | string, text: string) => <strong key={id} className="hc-hl">{text}</strong>;
  if (f.players && f.challenges)
    out.push({ key: "players", kicker: "Taking part", body: <><strong className="hc-hl">{int(f.players)} players</strong> are chasing {int(f.challenges)} challenges.</> });
  if (f.tiers)
    out.push({ key: "tiers", kicker: "So far", body: <><strong className="hc-hl">{int(f.tiers)} tiers</strong> reached and {int(f.crowns)} challenges fully complete across everyone.</> });
  const most = pick(f.most_completed?.slice(0, 5));
  if (most)
    out.push({ key: `most-${most.id}`, kicker: "Most completed", body: <>{name(most.id, most.name)} is done by {int(most.players)} {most.players === 1 ? "player" : "players"}.</> });
  const solo = pick(f.only_one);
  if (solo?.user_id)
    out.push({ key: `solo-${solo.id}`, kicker: "One of a kind", body: <>Only <Link to={achievementsPath(solo.user_id, solo.player)}>{solo.player}</Link> has completed {name(solo.id, solo.name)}.</> });
  const open = pick(f.unclaimed);
  if (open)
    out.push({ key: `open-${open.id}`, kicker: "Up for grabs", body: <>Nobody has completed {name(open.id, open.name)} yet. Be the first.</> });
  if (f.unclaimed_count)
    out.push({ key: "unclaimed", kicker: "Still unclaimed", body: <><strong className="hc-hl">{int(f.unclaimed_count)} challenges</strong> have no finisher yet.</> });
  const recent = pick(h.recent);
  if (recent)
    out.push({ key: `recent-${recent.id}-${recent.user_id}`, kicker: "Just in", body: (
      <><Link to={achievementsPath(recent.user_id, recent.name)}>{recent.name}</Link> reached{" "}
        <span className={`medal-chip ${recent.medal ?? "crown"}`}>{recent.medal ?? "completed"}</span> on {name(recent.id, recent.achievement)}{" "}
        <span className="muted">· {ago(recent.at)}</span></>
    ) });
  const [first, second] = h.top;
  if (first && second && first.completed > second.completed)
    out.push({ key: "lead", kicker: "Leader", body: <><Link to={achievementsPath(first.user_id, first.name)}>{first.name}</Link> leads by{" "}
      <strong className="hc-hl">{int(first.completed - second.completed)}</strong> {first.completed - second.completed === 1 ? "challenge" : "challenges"}.</> });
  const strong = pick(h.top.filter((p) => p.best_section));
  if (strong)
    out.push({ key: `best-${strong.user_id}`, kicker: "Specialist", body: <><Link to={achievementsPath(strong.user_id, strong.name)}>{strong.name}</Link>'s strongest
      category is <strong className="hc-hl">{strong.best_section}</strong>, {pct(strong.best_section_share)} done.</> });
  if (f.prizes)
    out.push({ key: "prizes", kicker: "Mega Prizes", body: <><strong className="hc-hl">{int(f.prizes)} challenges</strong> come with an in-game Mega Prize.</> });
  if (w?.end && instant(w.end).getTime() > Date.now())
    out.push({ key: "ends", kicker: "Time left", body: <>The challenge period ends in <strong className="hc-hl">{days(instant(w.end).getTime() - Date.now())} days</strong>.</> });
  else if (w?.start && instant(w.start).getTime() < Date.now())
    out.push({ key: "since", kicker: "Running", body: <>The challenge period started <strong className="hc-hl">{days(Date.now() - instant(w.start).getTime())} days</strong> ago.</> });
  return shuffle(out);
}

function Facts({ facts }: { facts: Fact[] }) {
  const [at, setAt] = useState(0);
  const [held, setHeld] = useState(false);
  useEffect(() => {
    if (held || facts.length < 2) return;
    const t = setTimeout(() => setAt((i) => (i + 1) % facts.length), FACT_MS);
    return () => clearTimeout(t);
  }, [at, held, facts.length]);
  if (facts.length === 0) return null;
  const fact = facts[at % facts.length];
  return (
    // held only while pointed at (user, 2026-11-30: "auto scroll through the facts"); it was also held while the "Next
    // fact" button had the focus, so one click stopped the turning for good
    <div className={`hc-facts${held ? " held" : ""}`} onMouseEnter={() => setHeld(true)} onMouseLeave={() => setHeld(false)}>
      <div className="hc-fact-window" aria-live="polite">
        <div className="hc-fact" key={fact.key}>
          <span className="hc-kicker">{fact.kicker}</span>
          <p>{fact.body}</p>
        </div>
      </div>
      {facts.length > 1 && <span className="hc-progress" key={`p-${at}`} style={{ animationDuration: `${FACT_MS}ms` }} aria-hidden="true" />}
      {facts.length > 1 && (
        <div className="hc-fact-nav">
          <span className="hc-dots" aria-hidden="true">
            {facts.map((x, i) => <i key={x.key} className={i === at % facts.length ? "on" : ""} />)}
          </span>
          <button type="button" className="hc-next" onClick={() => setAt((i) => (i + 1) % facts.length)} aria-label="Next fact">Next fact ›</button>
        </div>
      )}
    </div>
  );
}

function Podium({ top }: { top: ChallengeHighlights["top"] }) {
  const avatars = useAvatars(top.map((p) => p.user_id));
  if (top.length === 0) return null;
  return (
    <ol className="hc-podium" aria-label="Top challenge winners">
      {top.map((p, i) => (
        <li key={p.user_id} className={`hc-place ${PLACES[i]}`} title={`${int(p.completed)} of ${int(p.total)} challenges fully complete · ${int(p.medals)} tiers reached`}>
          <span className="hc-rank">#{p.rank}</span>
          <Avatar name={p.name} url={avatars[p.user_id]} size={24} />
          <span className="hc-who">
            <Link to={achievementsPath(p.user_id, p.name)} className="hc-name">{p.name}</Link>
            <span className="hc-score">
              <img className="hc-crown" src="/achievements/crown.png" alt="" />
              {int(p.completed)} <span className="muted">/ {int(p.total)} · {int(p.medals)} tiers</span>
            </span>
          </span>
        </li>
      ))}
    </ol>
  );
}

function Launched({ w }: { w: ChallengeWindow | null }) {
  // after a restart the first count takes a minute or two: ask again by itself until the standings are there (user,
  // 2026-11-30: the "being counted" line stayed until the page was reloaded)
  const [ask, setAsk] = useState(0);
  const h = useApi(getChallengeHighlights, `challenge-highlights:${ask}`).data;
  useEffect(() => {
    const t = setTimeout(() => setAsk((n) => n + 1), h?.calculating ? RECHECK_MS : REFRESH_MS); // and every hour: new facts, shuffled again
    return () => clearTimeout(t);
  }, [h, ask]);
  const facts = useMemo(() => (h ? buildFacts(h, w) : []), [h, w, ask]); // ask: shuffled again every hour even if nothing changed
  return (
    <section className="hc-banner" aria-labelledby="hc-title">
      <div className="hc-intro">
        <span className="hc-kicker">Flamingo Challenges &amp; Mega Prizes</span>
        <h2 id="hc-title">Who is winning the challenges?</h2>
        <Link className="ach-all-big compact" to="/challenges">See all challenges <span aria-hidden="true">→</span></Link>
      </div>
      {h && !h.calculating ? (
        <>
          <Podium top={h.top} />
          <Facts facts={facts} />
        </>
      ) : (
        <p className="muted hc-wait">{h?.calculating ? "The standings are being counted: they show here by themselves in a minute or two." : "Loading the standings…"}</p>
      )}
    </section>
  );
}

/** Nothing while the period is unknown; a teaser before the launch; the full banner once the challenges are visible. */
export function HomeChallenges() {
  const access = useAchievementsAccess();
  const w = useApi(getChallenges, "challenge").data;
  if (access.visible === null) return null;
  if (!access.visible)
    return (
      <section className="hc-banner teaser">
        <div className="hc-intro">
          <span className="hc-kicker">Coming soon</span>
          <h2>Flamingo Challenges &amp; Mega Prizes</h2>
          <p className="muted">{access.total ? `${int(access.total)} challenges to chase` : "Challenges to chase"}, with in-game prizes for the best.</p>
          <Link className="ach-all-big compact" to="/challenges">Take a look <span aria-hidden="true">→</span></Link>
        </div>
      </section>
    );
  return <Launched w={w} />;
}
