import { useEffect, useState } from "react";
import { Button } from "../../components/ui/Button";
import { requestJson } from "../../lib/api";
import { usePageVisibility } from "./usePageVisibility";

type Snapshot = {
  contract?: string;
  setup?: { strike: number; side: string; direction: number; price: number };
  quote?: { bid?: number; ask?: number; imbalance?: number } | null;
  reserved?: boolean;
  params?: { initial_stop_points: number; take_profit_points: number };
};
type Item = {
  id: string; at: number; status: string; reason: string; missing_approach?: boolean;
  approach?: Snapshot; decision?: Snapshot; touch?: Snapshot;
  actual?: { net_pnl_usd?: number; entry_price?: number; exit_price?: number; fees_usd?: number; hold_seconds?: number };
  simulation?: { status: string; reason?: string; net?: number; mfe?: number; mae?: number };
};
export type WallHistory = {
  day: string; account_id: number; config_id: number; items: Item[]; interruptions: number;
  last_observation?: number; last_event_at?: number | null; losses_observed?: number;
  health: {
    running: boolean; error?: string; dropped: number; heartbeat?: number; sample?: number; reason?: string;
    last_saved?: number; pending_events?: number; oldest_pending_seconds?: number;
  };
};
const clock = new Intl.DateTimeFormat("en-US", { timeZone: "America/New_York", hour: "numeric", minute: "2-digit", second: "2-digit" });
const sessionDate = new Intl.DateTimeFormat("en-CA", { timeZone: "America/New_York", year: "numeric", month: "2-digit", day: "2-digit" });
const money = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" });
const reasons: Record<string, string> = {
  reservation: "126-second wait", level_used: "Level already used", weak_imbalance: "Weak imbalance",
  left_band: "Left 5-point band", wide_spread: "Wide spread", timeout: "30 seconds elapsed",
  strike_changed: "Primary strike changed", position_or_reconciliation_pending: "Open position or pending check",
  expired_before_evaluation: "Signal expired", interrupted: "Recording interrupted",
};
const label = (code: string) => reasons[code] ?? code.replaceAll("_", " ");
const cash = (amount?: number) => amount == null ? "—" : money.format(amount);

function flatten(data: object, prefix = "", row: Record<string, unknown> = {}) {
  for (const [key, value] of Object.entries(data)) {
    if (value && typeof value === "object" && !Array.isArray(value)) flatten(value, prefix + key + ".", row);
    else row[prefix + key] = value;
  }
  return row;
}

function asCsv(report: WallHistory) {
  const rows = report.items.map(item => flatten({ day_et: report.day, account: report.account_id, config: report.config_id,
    approach_utc: new Date(item.at * 1000).toISOString(), ...item }));
  const keys = Array.from(new Set(rows.flatMap(row => Object.keys(row))));
  const quote = (value: unknown) => {
    const text = String(value ?? "");
    const safe = typeof value !== "number" && /^\s*[=+@-]/.test(text) ? "'" + text : text;
    return '"' + safe.replaceAll('"', '""') + '"';
  };
  return [keys.join(","), ...rows.map(row => keys.map(key => quote(row[key])).join(","))].join("\r\n");
}

function download(report: WallHistory) {
  const url = URL.createObjectURL(new Blob([asCsv(report)], { type: "text/csv;charset=utf-8" }));
  const link = document.createElement("a");
  link.href = url;
  link.download = `wall-setups-${report.account_id}-${report.day}.csv`;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function SetupRow({ item }: { item: Item }) {
  const source = item.approach ?? item.decision ?? item.touch;
  const setup = source?.setup;
  const quote = item.decision?.quote ?? item.touch?.quote ?? source?.quote;
  const { actual, simulation } = item;
  return <tr>
    <td>{clock.format(new Date(item.at * 1000))}</td>
    <td>{setup?.strike != null ? `${setup.strike}${setup.side} · ${setup.direction > 0 ? "Long" : "Short"}` : "—"}</td>
    <td>{setup?.price ?? "—"}</td>
    <td>{source?.params ? `${source.params.initial_stop_points} / ${source.params.take_profit_points}` : "—"}</td>
    <td>{item.status} {item.missing_approach && "· evidence missing"}</td>
    <td>{source?.reserved && item.reason !== "reservation" && "During wait · "}{label(item.reason)}</td>
    <td>{quote?.imbalance == null ? "—" : (quote.imbalance * 100).toFixed(1) + "%"}</td>
    <td>{quote?.ask != null && quote?.bid != null ? (quote.ask - quote.bid).toFixed(2) : "—"}</td>
    <td>{actual?.entry_price != null ? `${actual.entry_price} → ${actual.exit_price ?? "…"}` : "—"}</td>
    <td>{cash(actual?.net_pnl_usd)}</td>
    <td>{simulation ? label(simulation.reason && simulation.status === "complete" ? simulation.reason : simulation.status) : "—"}</td>
    <td>{cash(simulation?.net)}</td>
    <td>{simulation?.mfe != null ? `${simulation.mfe} / ${simulation.mae}` : "—"}</td>
  </tr>;
}

export function WallSetupHistory({ account, config }: { account: number; config: number }) {
  const [day, setDay] = useState("");
  const [filter, setFilter] = useState("all");
  const [report, setReport] = useState<WallHistory | null>(null);
  const [failed, setFailed] = useState(false);
  const [limit, setLimit] = useState(30);
  const visible = usePageVisibility();
  const current = !day || day === sessionDate.format();
  useEffect(() => {
    if (!visible) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function load() {
      try {
        const path = `/api/accounts/${account}/topbot/${config}/wall-setups` + (day ? "?day=" + day : "");
        const data = await requestJson<WallHistory>(path, { signal: controller.signal });
        if (data.account_id !== account || data.config_id !== config || (day && data.day !== day)) throw new Error("Scope changed");
        if (!controller.signal.aborted) { setReport(data); setFailed(false); }
      } catch {
        if (!controller.signal.aborted) setFailed(true);
      } finally {
        if (!controller.signal.aborted) timer = setTimeout(load, current ? 3_000 : 15_000);
      }
    }
    void load();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [account, config, current, day, visible]);
  function changeDay(value: string) {
    setDay(value); setReport(null); setLimit(30); setFailed(false);
  }
  const items = report?.items ?? [];
  const closed = items.filter(item => item.status === "closed");
  const skipped = items.filter(item => item.status === "skipped");
  const scored = skipped.filter(item => item.simulation?.net != null);
  const subset = items.filter(item => filter === "all" || (filter === "fills" ? item.actual?.entry_price != null
    : filter === "simulated" ? item.status === "skipped" && item.simulation != null : item.status === filter));
  const health = report?.health;
  const pending = health?.pending_events ?? 0;
  const lag = Math.floor(health?.oldest_pending_seconds ?? 0);
  const catchingUp = current && pending > 0 && lag >= 3;
  return <section className="topbot-panel" aria-labelledby="wall-history-title">
    <div className="topbot-section-heading">
      <div><h3 id="wall-history-title" className="text-base font-semibold">Wall reclaim history</h3>
        <p>Practice fills and skipped setups · New York time</p></div>
      <Button variant="ghost" disabled={!items.length} onClick={() => report && download(report)}>Export day CSV</Button>
    </div>
    <div className="topbot-comparison-filters">
      <label>Session date<input type="date" value={day || report?.day || ""} onChange={event => changeDay(event.target.value)} /></label>
      <Button variant="ghost" onClick={() => changeDay("")} disabled={!day}>Today</Button>
      <label>Show<select value={filter} onChange={event => { setFilter(event.target.value); setLimit(30); }}>
        <option value="all">All approaches</option><option value="fills">Filled trades</option>
        <option value="skipped">All skips</option><option value="simulated">Skipped reclaims</option>
        <option value="unresolved">Unresolved</option></select></label>
    </div>
    {failed && <p role="alert">History unavailable.{report && " Showing the last response."}</p>}
    {health && (health.error || health.dropped > 0 || !health.running
      ? <p role="alert" className="text-app-warning">Recording may be incomplete. {health.dropped} unsaved events since startup. {health.error}</p>
      : <p className="topbot-muted">Current recorder · {health.heartbeat ? health.reason : "Waiting for worker"}
        {current && report?.last_event_at ? " · Last recorded event " + clock.format(report.last_event_at * 1000) + " ET" : ""}</p>)}
    {catchingUp && <p role="status" className="text-app-warning">
      History is catching up. {pending} {pending === 1 ? "event is" : "events are"} waiting to save. The oldest has waited {lag}s.
    </p>}
    {report ? <>
      <dl className="topbot-levels topbot-stat-summary">
        <div><dt>Approaches</dt><dd>{items.length}</dd></div>
        <div><dt>Closed trades</dt><dd>{closed.length}</dd></div>
        <div><dt>Practice net</dt><dd>{closed.length ? cash(closed.reduce((sum, row) => sum + (row.actual?.net_pnl_usd ?? 0), 0)) : "—"}</dd></div>
        <div><dt>Skipped</dt><dd>{skipped.length}</dd></div>
        <div><dt>Profitable skip simulations</dt><dd>{scored.length ? `${scored.filter(row => (row.simulation?.net ?? 0) > 0).length} / ${scored.length}` : "—"}</dd></div>
      </dl>
      {report.interruptions > 0 && <p className="text-app-warning">Recorded input interruptions · {report.interruptions}. Some setups may be missing.</p>}
      {!!report.losses_observed && <p className="text-app-warning">The recorder reported unsaved events during this worker session.</p>}
      {subset.length ? <div className="topbot-stat-table"><table>
        <thead><tr>{["Approach (ET)", "QQQ / side", "MNQ wall", "Stop / target (pt)", "Status", "Reason", "Imbalance", "Spread", "Practice fills", "Practice net",
          "Simulated exit", "Simulated net", "Sim. best / worst (pt)"].map(title => <th key={title}>{title}</th>)}</tr></thead>
        <tbody>{subset.slice(0, limit).map(row => <SetupRow key={row.id} item={row} />)}</tbody>
      </table></div> : <p className="topbot-muted">{items.length ? "No matches for this filter." : catchingUp
        ? "Waiting for the latest records." : report.last_observation
        ? "No recorded approaches for this session." : "No in-window observations recorded for this date."}</p>}
      {limit < subset.length && <Button variant="ghost" onClick={() => setLimit(limit + 30)}>Show more</Button>}
      <p className="topbot-footnote">New simulations follow the saved stop and target until the session cutoff. They start after a reclaim and assume a 250 ms minimum delay, one adverse tick per fill and $1.22 estimated fees. Missing paths stay unscored. Simulations may overlap and are excluded from practice net.</p>
    </> : !failed && <p>Loading history…</p>}
  </section>;
}
