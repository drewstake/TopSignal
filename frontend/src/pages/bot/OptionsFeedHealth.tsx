import { age } from "./qqqOverlay";

type Counts = Record<string, number>;
type Traffic = {
  rpm: number; limit: number; status: string; errors: number; throttles: number; retry: number;
  last_ok: number | null; median_ms: number | null; p95_ms: number | null;
};
export interface FeedHealth {
  start: number;
  session_open?: boolean;
  last_commit: number | null;
  startup: { previous?: number; first_commit?: number; reason?: string };
  fault: string | null;
  webull: Record<string, Traffic>;
  public: Record<string, Traffic>;
  public_peak: number;
  stream: { state?: string; quote?: number; tick?: number; failures?: number; queued?: number; uncommitted?: number };
  scanner: { front_seconds?: number | null; awaiting?: number; pending?: number; in_flight?: number; archive_lost?: number };
  public_pending?: number;
  trades: { pending?: number; cuts?: number };
  sync_failures: Counts;
  recoveries: Counts;
  publications: Counts;
  archives: Record<string, { ms: number; pending: number; failures: number }>;
  wide: { available?: number; duration?: number; received?: number; expected?: number; complete?: boolean };
  rows: {
    valued?: number; expected?: number; fresh?: number; stale?: number; rejected?: number; missing?: number;
    webull?: number; public?: number; webull_stale?: number; webull_rejected?: number; webull_missing?: number;
    median_age?: number | null; p95_age?: number | null; pair_ms?: number; spot?: string; duration?: number;
    etf_lag_ms?: number | null; mnq_lag_ms?: number | null; recorder_ms?: number | null; compute_ms?: number | null;
  };
}

const seconds = (n?: number | null) => n == null ? "—" : n.toFixed(2)+"s";
const percent = (n: number, total: number) => total ? (100*n/total).toFixed(1)+"%" : "—";
const label = (s: string) => s.replaceAll("_", " ");
const counts = (values: Counts) => Object.entries(values).map(([key, n]) => label(key)+" "+n).join(" · ") || "none";
const stamp = (t: number) => new Date(t*1000).toLocaleTimeString("en-US", { timeZone: "America/New_York" })+" ET";

function RequestTable({ health }: {health: FeedHealth}) {
  return <div className="overflow-x-auto">
    <table aria-label="Market data requests" className="block w-full text-left sm:table sm:whitespace-nowrap sm:text-right">
      <thead className="hidden sm:table-header-group"><tr>
        <th className="text-left">HTTP · last 60s</th><th>Starts</th><th>Use</th>
        <th>Median / p95</th><th>Errors / 429s</th><th>Last response</th>
      </tr></thead>
      <tbody className="block sm:table-row-group">{(["webull", "public"] as const).flatMap(provider => Object.entries(health[provider]).map(([name, m]) =>
        <tr key={provider+name} className="grid grid-cols-2 gap-x-2 border-t border-app-border py-1.5 sm:table-row">
          <th scope="row" className="pr-2 text-left font-medium text-app-text sm:py-1">{provider === "webull" ? "Webull" : "Public"} {name}</th>
          <td className="sm:pl-3"><span className="sm:hidden">Starts/min </span>{m.rpm}{provider === "webull" && " / "+m.limit}</td>
          <td className="sm:pl-3"><span className="sm:hidden">Use </span>{provider === "webull" ? percent(m.rpm, m.limit) : "shared"}</td>
          <td className="sm:pl-3"><span className="sm:hidden">p50/p95 </span>{m.median_ms == null ? "—" : m.median_ms+" / "+m.p95_ms+" ms"}</td>
          <td className={m.throttles ? "text-app-warning sm:pl-3" : "sm:pl-3"}><span className="sm:hidden">Errors/429s </span>{m.errors} / {m.throttles}</td>
          <td className="sm:pl-3">{m.retry > 0 ? "Retry in "+Math.ceil(m.retry)+"s" : label(m.status)}</td>
        </tr>))}
      </tbody>
    </table>
    <p className="mt-1">Starts cover the last 60s. Latency covers up to 120 responses. Errors and 429s count from startup.</p>
    <p>Public peak {health.public_peak}/10 starts in one second across all routes in this collector. Other clients share this limit.</p>
  </div>;
}

export function OptionsFeedHealth({health: h, now, closed, disconnected}: {
  health: FeedHealth; now: number; closed: boolean; disconnected: boolean;
}) {
  const {rows: r, stream, wide, scanner, startup} = h;
  const since = (t?: number | null) => t ? age(now-t)+" ago" : "—";
  const source = (n?: number) => n == null || !r.fresh ? "—" : percent(n, r.fresh);
  const live = (m?: Traffic) => disconnected ? "unknown" : closed ? "paused" : m?.retry ? "throttled" : m?.status !== "ok" ? label(m?.status ?? "waiting")
    : m.last_ok && now-m.last_ok <= 20 ? "receiving" : "delayed";
  const etf = stream.state === "subscribed" && (!stream.quote || now-stream.quote > 6) ? "awaiting quotes" : stream.state;
  const warning = disconnected || (!closed && (h.fault || !h.last_commit || now-h.last_commit >= 20));
  return <details className="mt-2 border-t border-app-border pt-2 tabular-nums">
    <summary className="cursor-pointer text-app-text">
      Feed health · 0DTE · Webull {source(r.webull)} / Public {source(r.public)}
      <span className={warning ? "text-app-warning" : "text-app-muted"}> · {disconnected ? "Disconnected · last reading" : closed ? "Session closed" :
        h.fault ? "Waiting · "+label(h.fault) : h.last_commit ? "Walls committed "+since(h.last_commit) : "Awaiting first commit"}</span>
    </summary>
    <div className="mt-2 grid gap-3 lg:grid-cols-2">
      <div className="space-y-1">
        <h4 className="font-semibold text-app-text">Same-day inputs</h4>
        <p>Webull ETF {disconnected ? "unknown" : label(etf ?? "waiting")} · Last quote {since(stream.quote)} · Last trade {since(stream.tick)}</p>
        <p>Webull options {live(h.webull.snapshots)} · Public chains {live(h.public.chains)}</p>
        <p>Last Webull pass {seconds(scanner.front_seconds)} · {scanner.awaiting ?? "—"} still due · 0DTE fetch and calculation {seconds(r.duration)}</p>
        {r.valued && <>
          <p>At {stamp(r.valued)} · {r.fresh}/{r.expected} usable · {r.stale} stale · {r.missing} missing · {r.rejected} rejected</p>
          <p>Webull {r.webull} · Public fallback {r.public} · ETF midpoint {r.spot === "webull" ? "Webull" : "Public"}</p>
          <p>Webull gaps · {r.webull_stale} stale · {r.webull_missing} missing · {r.webull_rejected} rejected</p>
          <p>Usable quote age · Median {seconds(r.median_age)} · p95 {seconds(r.p95_age)} · QQQ/MNQ gap {r.pair_ms} ms</p>
          <p>Provider to receipt · QQQ {r.etf_lag_ms ?? "—"} ms · MNQ {r.mnq_lag_ms ?? "—"} ms</p>
          <p>Receipt to recorder {r.recorder_ms ?? "—"} ms · Calculation {r.compute_ms ?? "—"} ms</p>
        </>}
        {wide.available && <p>Last broad update {since(wide.available)} · {wide.received}/{wide.expected} dates · {seconds(wide.duration)}{!wide.complete && " · partial"}</p>}
      </div>
      <div className="space-y-1">
        <h4 className="font-semibold text-app-text">Recording and synchronization</h4>
        <p>Process started {stamp(h.start)} · Counts since startup</p>
        {startup.previous && startup.first_commit && <p>{startup.reason === "release" ? "Release change" : "Restart"} · {seconds(startup.first_commit-startup.previous)} between previous publication and first commit</p>}
        <p>Committed walls {since(h.last_commit)} · 0DTE {h.publications.today ?? 0} · Broad {h.publications.wide ?? 0}</p>
        <p>Missed pairs · {counts(h.sync_failures)}</p>
        <p>Recovered on retry · {counts(h.recoveries)}</p>
        <p>Stream failures {stream.failures ?? 0} · Uncommitted events {stream.uncommitted ?? 0} · Broad misses {h.publications.wide_failed ?? 0}</p>
        <p>In flight {scanner.in_flight ?? "—"} contracts · {h.trades.pending ?? "—"} pending trade reads · {h.trades.cuts ?? "—"} truncated windows</p>
        <p>Archive · {Object.entries(h.archives).map(([k, a]) => label(k)+" "+a.ms+" ms"+(a.failures ? " ("+a.failures+" failed)" : "")).join(" · ") || "waiting"}</p>
        <p>Queued snapshots {scanner.pending ?? "—"} · Pending Public writes {h.public_pending ?? "—"} · Lost batches {scanner.archive_lost ?? 0}</p>
      </div>
    </div>
    <div className="mt-3"><RequestTable health={h}/></div>
  </details>;
}
