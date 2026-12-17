import { memo, useEffect, useState } from "react";
import { requestJson } from "../../lib/api";
import { OptionsIntelligence } from "./OptionsIntelligence";
import { OptionsFeedHealth } from "./OptionsFeedHealth";
import { age, chartLines, defaults, price, providers, scopes, usd, type Feed, type QqqLine, type Settings, type Status } from "./qqqOverlay";

const stamp = (t: number) => new Date(t*1000).toLocaleString("en-US", {
  timeZone: "America/New_York", month: "short", day: "numeric", hour: "numeric", minute: "2-digit", second: "2-digit",
}) + " ET";
const labels = {live: "Live", closed: "Market closed", stale: "Stale", unavailable: "Unavailable"};
const select = "ml-1 rounded border border-app-border bg-app-surface px-1 py-0.5";
const toggles = {calls: "Call walls", puts: "Put walls", flip: "Gamma flip", secondary: "Secondary walls",
  clusters: "Gamma clusters", move: "Expected move"};

function load(key: string): Settings {
  const prefs = {...defaults};
  try {
    const saved = JSON.parse(localStorage.getItem(key) || "{}");
    for (const flag of ["show", "calls", "puts", "flip", "secondary", "clusters", "move"] as const) {
      if (typeof saved[flag] === "boolean") prefs[flag] = saved[flag];
    }
    if (Object.hasOwn(scopes, saved.scope)) prefs.scope = saved.scope;
    if ([1, 2, 3, 4, 5].includes(saved.count)) prefs.count = saved.count;
  } catch { /* Local preferences are optional. */ }
  return prefs;
}

interface Reading { feed: Feed; offset: number; filter: string }
function useLevels(contract: string, filter: string) {
  const [reading, setReading] = useState<Reading>();
  const [failed, setFailed] = useState(false);
  const [clock, setClock] = useState(() => Date.now()/1000);
  useEffect(() => {
    let done = false;
    let request: AbortController | undefined;
    async function read() {
      if (document.hidden || request) return;
      request = new AbortController();
      const timeout = window.setTimeout(() => request?.abort(), 6000);
      const start = Date.now()/1000;
      try {
        const feed = await requestJson<Feed>("/api/market-data/nasdaq-gex/qqq", {
          query: {contract, scope: filter}, signal: request.signal,
        });
        if (done) return;
        if (!Number.isFinite(feed.server_time) || !Object.hasOwn(labels, feed.status) ||
          (feed.snapshot && (!Array.isArray(feed.snapshot.walls) ||
            feed.snapshot.contract.split(".").at(-1) !== contract.split(".").at(-1)))) throw Error();
        setReading({feed, offset: feed.server_time-start, filter});
        setClock(Date.now()/1000);
        setFailed(false);
      } catch {
        if (!done) setFailed(true);
      } finally {
        window.clearTimeout(timeout);
        request = undefined;
      }
    }
    function visible() {
      setClock(Date.now()/1000);
      void read();
    }
    void read();
    const poll = window.setInterval(read, 3000);
    const timer = window.setInterval(() => setClock(Date.now()/1000), 1000);
    document.addEventListener("visibilitychange", visible);
    return () => {
      done = true;
      request?.abort();
      window.clearInterval(timer);
      window.clearInterval(poll);
      document.removeEventListener("visibilitychange", visible);
    };
  }, [contract, filter]);
  const feed = reading?.filter === filter ? reading.feed : undefined;
  const offset = reading?.offset ?? 0;
  const now = clock+offset;
  let status: Status = feed?.status ?? "unavailable";
  if (feed?.snapshot && (failed || (status === "live" && !(now < feed.expires)))) status = "stale";
  return {feed, status, now, offset, failed};
}

export const QqqLevelsPanel = memo(function QqqLevelsPanel({contract, owner, onLines}: {
  contract: string; owner: string; onLines: (lines: QqqLine[]) => void;
}) {
  const key = "topsignal.qqqLevels.v1."+owner;
  const [prefs, setPrefs] = useState(() => load(key));
  const [expanded, setExpanded] = useState(false);
  const [analysis, setAnalysis] = useState(false);
  const {feed, status, now, offset, failed} = useLevels(contract, prefs.scope);
  const data = feed?.snapshot;
  const coverage = data?.coverage;
  const update = (patch: Partial<Settings>) => {
    const next = {...prefs, ...patch};
    setPrefs(next);
    try { localStorage.setItem(key, JSON.stringify(next)); } catch { /* Keep session choices. */ }
  };
  useEffect(() => {
    onLines(data ? chartLines(data, prefs, status, offset) : []);
  }, [data, offset, onLines, prefs, status]);
  useEffect(() => () => onLines([]), [onLines]);
  const summary = data?.walls.filter(w => w.rank === 1 && (w.side === "C" ? prefs.calls : prefs.puts));
  return <section aria-label="QQQ Options Levels" className="rounded-xl border border-app-border bg-app-bg/50 px-3 py-2 text-xs text-app-muted">
    <div className="flex flex-wrap items-center gap-x-4 gap-y-1.5 tabular-nums">
      <label className="flex items-center gap-2 font-semibold text-app-text">
        <input type="checkbox" checked={prefs.show} onChange={e => update({show: e.target.checked})}/>QQQ Options Levels
      </label>
      <span role="status" className={`inline-flex items-center gap-1.5 font-medium ${status === "live" ? "text-app-positive-text" : status === "stale" ? "text-app-warning" : ""}`}>
        <span className="h-1.5 w-1.5 rounded-full bg-current"/>
        {!feed && !failed ? "Connecting" : labels[status]}
      </span>
      {data && feed && <>
        <span>{providers(data)} · {feed.scope === "today" ? "0DTE" : scopes[feed.scope]} · Updated {stamp(data.available)}</span>
        {prefs.show && summary?.map(w => <span key={w.side} className="inline-flex items-center gap-1.5 font-medium text-app-text">
          <span className={`h-0.5 w-3 ${w.side === "C" ? "bg-[#ff676e]" : "bg-[#35d599]"}`}/>
          {w.side === "C" ? "Call" : "Put"} {price(w.price)}
        </span>)}
        {prefs.show && prefs.flip && data.flip && <span className="inline-flex items-center gap-1.5 font-medium text-app-text">
          <span className="w-3 border-t border-dashed border-[#be94ff]"/>Flip {price(data.flip.price)}
        </span>}
      </>}
      <button type="button" className="ml-auto rounded px-1 font-medium text-app-text-soft hover:text-app-text"
        aria-expanded={analysis} onClick={() => setAnalysis(v => !v)}>
        Options Intelligence <span aria-hidden="true">{analysis ? "▴" : "▾"}</span>
      </button>
      <button type="button" className="rounded px-1 font-medium text-app-text-soft hover:text-app-text"
        aria-expanded={expanded} onClick={() => setExpanded(v => !v)}>
        Level settings <span aria-hidden="true">{expanded ? "▴" : "▾"}</span>
      </button>
    </div>
    {(failed || feed?.reason) && <p className="mt-1">{failed ? "QQQ feed disconnected" : feed?.reason}</p>}
    {feed?.storage_warning && <p className="mt-1 text-app-warning">Local QQQ research recording paused</p>}
    {feed?.observation_warning && <p className="mt-1 text-app-warning">Options event recording interrupted</p>}
    {analysis && (feed && data ? <OptionsIntelligence data={data} feed={feed} now={now}/> :
      <p className="mt-2">No options analysis available for this delivery and filter.</p>)}
    {analysis && feed?.health && <OptionsFeedHealth health={feed.health} now={now}
      closed={feed.health.session_open === false || status === "closed"} disconnected={failed}/>}
    {expanded && <div className="mt-2 space-y-2 border-t border-app-border pt-2">
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2 text-app-text">
        {Object.entries(toggles).map(([key, label]) => <label className="flex items-center gap-1.5" key={key}>
          <input type="checkbox" checked={prefs[key as keyof typeof toggles]} onChange={e => update({[key]: e.target.checked})}/>{label}
        </label>)}
        <label>Expiration <select className={select} value={prefs.scope} onChange={e => update({scope: e.target.value})}>
          {Object.entries(scopes).map(([id, label]) => <option key={id} value={id}>{label}</option>)}
        </select></label>
        <label>Walls per side <select className={select} value={prefs.count} disabled={!prefs.secondary}
          onChange={e => update({count: Number(e.target.value)})}>
          {[1, 2, 3, 4, 5].map(n => <option key={n}>{n}</option>)}
        </select></label>
      </div>
      {data && coverage && feed && <>
        {data.spot_source && <p>Contracts used · Webull {coverage.webull ?? 0} · Public {coverage.public ?? 0}
          {" "}· QQQ midpoint from {data.spot_source === "webull" ? "Webull" : "Public"}</p>}
        <p>QQQ ${price(data.qqq)} · MNQ {data.contract.split(".").at(-1)} {price(data.future)} · Smoothed ratio {data.ratio.toFixed(5)} ·
          {" "}Quote ages {age(now-data.qqq_at)} / {age(now-data.future_at)} · Sweep {data.duration.toFixed(1)}s · Session close {stamp(feed.close)}</p>
        <p>Estimated net GEX {usd(data.net)} per 1% QQQ move · Calls {usd(data.totals.C)} − puts {usd(data.totals.P)}.
          {" "}Assumes dealers hold long calls and short puts. Daily open interest cannot identify dealer inventory.</p>
        <p>OI only · Call ${price(data.oi_peaks.C.strike)} ({data.oi_peaks.C.oi.toLocaleString()}) · Put ${price(data.oi_peaks.P.strike)} ({data.oi_peaks.P.oi.toLocaleString()}).
          {" "}Chart walls use gamma weighting. {!data.flip && "No reliable modeled flip."}</p>
        <details><summary className="cursor-pointer">
          {data.expirations.length} of {data.available_expirations} expirations · {coverage.used_C}/{coverage.C} calls · {coverage.used_P}/{coverage.P} puts
          {" "}· Inputs and ranked strikes</summary>
          <p className="my-1">{data.expirations.join(" · ")}</p>
          <p>Excluded · {coverage.stale ?? 0} old or undated quotes · {coverage.invalid ?? 0} invalid rows · {coverage.missing_gamma ?? 0} missing gamma · {coverage.missing_oi ?? 0} missing open interest.
            {" "}{coverage.missing_iv ?? 0} rows without usable IV left out of flip modeling. Quote times do not date the Greeks or daily open interest.</p>
          <div className="mt-2 grid gap-1 sm:grid-cols-2">
            {data.walls.map(w => <p key={w.side+w.rank} className="tabular-nums">
              {w.side === "C" ? "Call" : "Put"} #{w.rank} · ${price(w.strike)} → {price(w.price)} · {usd(w.exposure)} · OI {w.oi.toLocaleString()}
            </p>)}
          </div>
        </details>
      </>}
    </div>}
  </section>;
});
