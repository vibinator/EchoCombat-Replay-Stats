import { useEffect, useMemo, useState } from "react";
import { Link } from "react-router";
import { getChallengeHighlights, getChallenges, type HighlightChallenge } from "../api";
import { achievementsPath, instant, int } from "../format";
import { useApi } from "../useApi";
import { keepsColours } from "./AchievementsView";
import { buildFacts } from "./HomeChallenges";

/* The main Challenges page, in place of the list of every challenge (user, 2026-11-30: "it is confusing players, people
   should be working on their own personal challenges page ... in its place, add other random facts, winners, stats and
   guides"). Built from the same shared answer as the home page banner (/api/challenges/highlights); the picks are
   shuffled on every visit and again every hour. */

const REFRESH_MS = 3_600_000;
const FACT_CARDS = 3;
const UP_FOR_GRABS = 6;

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
const GUIDES: { title: string; body: string }[] = [
  { title: "Start on your own page", body: "Log in with Discord or search your name: your page shows every challenge with your progress, the next target and what is still missing." },
  { title: "Four tiers", body: "Bronze, silver, gold and the pink crown. A challenge counts as complete at the crown; every tier you reach adds to your total." },
  { title: "Specials", body: "Done in one match: one good game is enough." },
  { title: "One Day", body: "Your best 24 hours in a row, at any time of day, not a calendar day." },
  { title: "One Week", body: "Your best 7 days in a row. Bronze and silver can be won in one session; gold and the crown need games on 3 different days, each 24+ hours after the last." },
  { title: "Cumulative", body: "Everything you play during the challenge period adds up." },
  { title: "What counts", body: "Matches with 2+ players per team inside the challenge period. \"Only\" a weapon or gear means 90%+ of the game." },
];

export function ChallengeHub() {
  const [ask, setAsk] = useState(0);
  const h = useApi(getChallengeHighlights, `challenge-highlights:${ask}`).data;
  const w = useApi(getChallenges, "challenge").data;
  useEffect(() => {
    const t = setTimeout(() => setAsk((n) => n + 1), h?.calculating ? 15_000 : REFRESH_MS);
    return () => clearTimeout(t);
  }, [h, ask]);
  // not the kinds the lists below already show (one of a kind, most completed, up for grabs, the stats tiles)
  const facts = useMemo(() => (h ? buildFacts(h, w).filter((x) => !/^(solo|most|open|unclaimed|tiers|players|ends|since)/.test(x.key)).slice(0, FACT_CARDS) : []), [h, w, ask]);
  const grabs = useMemo(() => shuffle(h?.facts.unclaimed ?? []).slice(0, UP_FOR_GRABS), [h, ask]);
  const solo = useMemo(() => shuffle(h?.facts.only_one ?? []).slice(0, 5), [h, ask]);

  const f = h?.facts;
  const daysLeft = w?.end ? Math.max(0, Math.ceil((instant(w.end).getTime() - Date.now()) / 86_400_000)) : null;
  return (
    <section className="chub" aria-label="Challenge facts, winners and guides">
      {h?.calculating && <p className="muted">The standings are being counted: they show here by themselves in a minute or two.</p>}
      {f && !h.calculating && (
        <>
          <div className="chub-stats">
            <div><span className="label">Players taking part</span><strong>{int(f.players ?? 0)}</strong></div>
            <div><span className="label">Tiers reached</span><strong>{int(f.tiers ?? 0)}</strong><span className="muted">by everyone</span></div>
            <div><span className="label">Fully complete</span><strong>{int(f.crowns ?? 0)}</strong><span className="muted">crowns won</span></div>
            <div><span className="label">Still unclaimed</span><strong>{int(f.unclaimed_count ?? 0)}</strong><span className="muted">of {int(f.challenges ?? 0)} challenges</span></div>
            {daysLeft != null && <div><span className="label">Time left</span><strong>{int(daysLeft)}</strong><span className="muted">{daysLeft === 1 ? "day" : "days"} in the period</span></div>}
          </div>

          {facts.length > 0 && (
            <>
              <h2 className="chub-head">Did you know?</h2>
              <div className="chub-facts">
                {facts.map((x) => (
                  <div key={x.key} className="chub-card">
                    <span className="hc-kicker">{x.kicker}</span>
                    <p>{x.body}</p>
                  </div>
                ))}
              </div>
            </>
          )}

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
                  {f.most_completed!.slice(0, 5).map((c) => (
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
