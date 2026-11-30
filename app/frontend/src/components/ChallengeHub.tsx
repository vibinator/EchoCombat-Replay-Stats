import { useEffect, useMemo, useState } from "react";
import { Link } from "react-router";
import { getChallengeHighlights, getChallenges, getRarity, type HighlightChallenge } from "../api";
import { achievementsPath, instant, int, pct } from "../format";
import { useApi } from "../useApi";
import { keepsColours } from "./AchievementsView";

/* The main Challenges page, above the list of every challenge (that list was taken off on 2026-11-30 and put back at
   the bottom the same day). First added in place of it (user, 2026-11-30: "it is confusing players, people
   should be working on their own personal challenges page ... in its place, add other random facts, winners, stats and
   guides"). Built from the same shared answer as the home page banner (/api/challenges/highlights); the picks are
   shuffled on every visit and again every hour. */

const REFRESH_MS = 3_600_000;
const UP_FOR_GRABS = 6;
const LIST_ROWS = 3; // per winners list: one row of columns on a wide screen (user, 2026-11-30: less scrolling)

function shuffle<T>(items: T[]): T[] {
  const out = [...items];
  for (let i = out.length - 1; i > 0; i--) {
    const j = Math.floor(Math.random() * (i + 1));
    [out[i], out[j]] = [out[j], out[i]];
  }
  return out;
}

/** The challenge's icon, tinted like the badge cards (uploaded and "colour_" art keep their own colours). */
function ChallengeIcon({ c }: { c: HighlightChallenge }) {
  const src = `/achievements/${c.icon ?? "happy_cubesat.png"}`;
  if (keepsColours(c.icon)) return <img className="chub-icon" src={src} alt="" loading="lazy" />;
  return <i className="chub-icon glyph" style={{ WebkitMaskImage: `url(${src})`, maskImage: `url(${src})` }} aria-hidden="true" />;
}

/** How the challenges work, in a few lines each (the full rules stay in "Rules" below). */
// the four periods are explained on the hero's tiles (user, 2026-11-30: less clutter), so only these three here
// short, one slim row (user, 2026-11-30: "i don't want people to scroll alot"); no "Your own page" card, the search row
// just above says it (user, 2026-11-30: "avoid repeating")
const GUIDES: { title: string; body: string }[] = [
  { title: "Four tiers", body: "Bronze, silver, gold, then the pink crown = complete. Every tier adds to your total." },
  { title: "What counts", body: "Matches with 2+ per team in the period. \"Only\" a weapon or gear = 90%+ of the game; Cumulative gear = 50%+." },
];

export function ChallengeHub() {
  const [ask, setAsk] = useState(0);
  const h = useApi(getChallengeHighlights, `challenge-highlights:${ask}`).data;
  useEffect(() => {
    const t = setTimeout(() => setAsk((n) => n + 1), h?.calculating ? 15_000 : REFRESH_MS);
    return () => clearTimeout(t);
  }, [h, ask]);
  const grabs = useMemo(() => shuffle(h?.facts.unclaimed ?? []).slice(0, UP_FOR_GRABS), [h, ask]);
  const solo = useMemo(() => shuffle(h?.facts.only_one ?? []).slice(0, LIST_ROWS), [h, ask]);

  const f = h?.facts;
  return (
    <section className="chub" aria-label="Challenge stats and winners">
      {h?.calculating && <p className="muted">The standings are being counted: they show here by themselves in a minute or two.</p>}
      {f && !h.calculating && (
        <>
          {/* no "Did you know?" cards nor a "Time left" tile (user, 2026-11-30: "too cluttered"): they repeated Top players,
              Recent tiers and the hero; the period's totals are a line in the hero (less scrolling) */}
          <div className="chub-two">
            {solo.length > 0 && (
              <div className="chub-card">
                <h2 className="chub-head">One of a kind <span className="muted hint">· only one player has finished these</span></h2>
                <ul className="chub-list">
                  {solo.map((c) => (
                    <li key={c.id}>
                      <ChallengeIcon c={c} />
                      <span className="chub-name">{c.name}</span>
                      {c.user_id && <Link to={achievementsPath(c.user_id, c.player ?? "")}>{c.player}</Link>}
                    </li>
                  ))}
                </ul>
              </div>
            )}
            {(f.most_completed?.length ?? 0) > 0 && (
              <div className="chub-card">
                <h2 className="chub-head">Most completed <span className="muted hint">· the ones most players have finished</span></h2>
                <ul className="chub-list">
                  {f.most_completed!.slice(0, LIST_ROWS).map((c) => (
                    <li key={c.id}>
                      <ChallengeIcon c={c} />
                      <span className="chub-name">{c.name}</span>
                      <span className="muted">{int(c.players)} {c.players === 1 ? "player" : "players"}</span>
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </div>

          {grabs.length > 0 && (
            <>
              <h2 className="chub-head">Up for grabs <span className="muted hint">· nobody has finished these yet</span></h2>
              <ul className="chub-grabs">
                {grabs.map((c) => (
                  <li key={c.id}><ChallengeIcon c={c} />{c.name}</li>
                ))}
              </ul>
            </>
          )}
        </>
      )}
    </section>
  );
}

/** The page's tabs, in their order, with a line of hype each (labels as on the tabs, so they match what players click). */
const HERO_PERIODS: [period: string, label: string, hint: string][] = [
  ["game", "Specials", "Pull it off in one match"],
  ["day", "One Day", "Your best 24 hours, any time of day"],
  ["week", "One Week", "Your best 7 days · gold and up need 3 different days"],
  ["all", "Cumulative", "Every match in the period stacks up"],
];

/** The headline of the Challenges page (user, 2026-11-30: "summarise the amount of challenges and category, hype it
 *  up" and "hype up Flamingo challenges more than the mega prizes"): the count, the tabs with how many each holds and
 *  the tiers to reach; the player search goes at its foot (children). */
export function ChallengesHero({ children }: { children?: React.ReactNode }) {
  const w = useApi(getChallenges, "challenge").data;
  const f = useApi(getChallengeHighlights, "challenge-highlights:0").data; // the same answer the standings below use
  const rarity = useApi(getRarity, "rarity").data; // per challenge: share of players with a tier / complete (the list below uses it too)
  const s = w?.summary;
  // an answer cached from before `summary` (Cloudflare keeps /api/ for a while): the search still shows
  if (!w || !s) return children ? <section className="chero">{children}</section> : null;
  const cats = HERO_PERIODS.filter(([p]) => (s.periods[p as keyof typeof s.periods] ?? 0) > 0);
  const daysLeft = w.active && w.end ? Math.max(0, Math.ceil((instant(w.end).getTime() - Date.now()) / 86_400_000)) : null;
  return (
    <section className="chero" aria-label="Flamingo Challenges at a glance">
      <div className="chero-head">
        <span className="hc-kicker">
          Echo Combat Flamingo Challenges{w.active && <> · live{daysLeft != null && <> · {int(daysLeft)} {daysLeft === 1 ? "day" : "days"} left</>}</>}
        </span>
        <h2>
          <span className="chero-num">{int(w.total)}</span> challenges. <span className="chero-num">{cats.length}</span> ways to win.{" "}
          <span className="chero-num">{int(s.tiers)}</span> tiers to claim.
        </h2>
        {/* the period's totals in one line (were a row of tiles further down; user, 2026-11-30: less scrolling) */}
        {f && !f.calculating && f.facts.players ? (
          <p>
            <b>{int(f.facts.players)}</b> players taking part · <b>{int(f.facts.tiers ?? 0)}</b> tiers reached{" "}
            <span className="muted">({int(Math.round((f.facts.tiers ?? 0) / f.facts.players))} each on average)</span> ·{" "}
            <b>{int(f.facts.crowns ?? 0)}</b> crowns won
            {/* no "still unclaimed" total nor the leader here (user, 2026-11-30: "avoid repeating"): the tiles count the
                unclaimed per tab and Top players shows the leader */}
          </p>
        ) : (
          <p>Every game you play pushes you up the ladder: bronze, silver, gold… then the pink crown.</p>
        )}
      </div>
      {/* no "Your progress" line here (user, 2026-11-30: "shouldn't the personal stuff be on their own personal challenge
          page?"): the player's own page has it; "View my challenges" below leads there */}
      <ul className="chero-cats">
        {cats.map(([p, label, hint]) => {
          // more on each tab (user, 2026-11-30: "add more info about the challenges and stats"): how many nobody has
          // finished yet, and the one most players have a tier in
          const list = (rarity ?? []).filter((r) => r.period === p && !r.prize);
          const unclaimed = list.filter((r) => r.completed_share === 0).length;
          const top = list.reduce<(typeof list)[number] | null>((b, r) => ((r.unlocked_share ?? 0) > (b?.unlocked_share ?? 0) ? r : b), null);
          return (
            <li key={p} style={{ "--tab-colour": `var(--period-${p})` } as React.CSSProperties}>
              <strong>{int(s.periods[p as keyof typeof s.periods] ?? 0)}</strong>
              <span className="chero-cat-name">{label}</span>
              <span className="chero-cat-hint">{hint}</span>
              {list.length > 0 && (
                <span className="chero-cat-stat" title={top ? `${top.name}: ${pct(top.unlocked_share)} of players (10+ games) have a tier` : undefined}>
                  <b>{int(unclaimed)}</b> still unclaimed{top && <> · most reached: {top.name} ({pct(top.unlocked_share)})</>}
                </span>
              )}
            </li>
          );
        })}
      </ul>
      {children}
    </section>
  );
}

/** "How it works": its own block, above Top players (user, 2026-11-30). */
export function ChallengeGuides() {
  return (
    <section className="chub" aria-label="How challenges work">
      <h2 className="chub-head">How it works</h2>
      <div className="chub-guides">
        {GUIDES.map((g) => (
          <div key={g.title} className="chub-guide">
            <strong>{g.title}</strong>
            <p>{g.body}</p>
          </div>
        ))}
      </div>
    </section>
  );
}
