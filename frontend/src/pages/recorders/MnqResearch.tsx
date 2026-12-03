import { useEffect, useRef, useState, type FormEvent } from "react";
import { requestJson } from "../../lib/api";
import { usePageVisibility } from "../bot/usePageVisibility";

type Session = { day: string; eligible: number; rows: number; excluded: number; reasons: Record<string, number>; coverage_errors: number };
type Dataset = { version: string; first: string; last: string; rows: number; eligible: number; excluded: number; sessions: Session[] };
type Paper = { trades: number; ticks_per_trade: number | null };
type Bin = { bin: number[]; n: number; observed: number | null; predicted: number | null };
type Metric = { brier: number | null; paper: Paper };
type Model = Metric & { calibration: Bin[] };
type DayScore = { day: string; n: number; baseline: Metric; imbalance: Metric; difference: number | null };
type Card = { version: string; frozen_at: string; train_through: string; training_rows: number; training: string[];
  initial_holdout: string[]; evaluated_days: number; rows: number; daily: DayScore[]; pending: string[];
  difference: number | null; ci95: number[] | null; baseline: Model; imbalance: Model;
  settings: { threshold: number; latency_us: number; fee_usd_per_side: number; slippage_ticks_per_side: number } };
type Job = { id: string; state: "running" | "failed" | "ready"; message: string; version?: string;
  request: { action: "build" | "fit" | "score" } };
type Report = { account_id: number; datasets: Pick<Dataset, "version" | "first" | "last" | "rows">[]; dataset: Dataset | null;
  experiments: { version: string; train_through: string }[]; experiment: string | null; card: Card | null; job: Job | null };

const count = (v: number) => v.toLocaleString("en-US");
const metric = (v: number | null, places = 6) => v === null ? "—" : v.toFixed(places);
const percent = (v: number | null) => v === null ? "—" : (v * 100).toFixed(2) + "%";
const short = (hash: string) => hash.slice(0, 12);
const reasons: Record<string, string> = { missing_best_level_sizes: "Missing best-level sizes",
  missing_lookback_quote: "No quote at the lookback cutoff", missing_decision_quote: "No quote at decision",
  missing_outcome_quote: "No quote at the outcome cutoff" };
function reasonText(s: Session) {
  return Object.entries(s.reasons).map(([reason, n]) => `${reasons[reason] ?? reason} (${count(n)})`).join(", ") || "—";
}

function Scorecard({ card }: { card: Card }) {
  const { baseline, imbalance, settings } = card;
  return <section className="mnq-research-section" aria-labelledby="mnq-scorecard">
    <header><h3 id="mnq-scorecard">Paired forecast scorecard</h3>
      <p>Trained through {card.train_through} on {count(card.training_rows)} decisions across {card.training.length} sessions.
        {" "}Frozen {new Date(card.frozen_at).toLocaleString("en-US", { timeZone: "America/New_York" })} ET.</p></header>
    <div className="mnq-summary"><dl>
      <div><dt>Evaluated trading days</dt><dd><strong>{card.evaluated_days}</strong></dd><small>{count(card.rows)} paired forecasts</small></div>
      <div><dt>Baseline Brier</dt><dd>{metric(baseline.brier)}</dd></div>
      <div><dt>With imbalance</dt><dd>{metric(imbalance.brier)}</dd></div>
      <div><dt>Paired Brier difference</dt><dd>{metric(card.difference)}</dd><small>Imbalance minus baseline</small></div>
    </dl></div>
    <p>{card.ci95 ? `95% session-bootstrap interval [${metric(card.ci95[0])}, ${metric(card.ci95[1])}].`
      : "The session-bootstrap interval needs at least two evaluated days."} Lower Brier is better.
      {" "}The interval resamples whole trading days to keep overlapping outcomes together.
      {card.evaluated_days < 10 && " With few days, uncertainty about other sessions remains large."}</p>
    {card.pending.length > 0 && <p role="status">Awaiting scores for {card.pending.join(", ")}.</p>}
    <h4>Paper trading</h4>
    <p>Buy one MNQ at a forecast of {percent(settings.threshold)} or higher. Hold for 60 seconds and skip signals while open.
      {" "}Use the observed ask at entry and bid at exit, each with {settings.latency_us / 1000} ms latency,
      {" "}{settings.slippage_ticks_per_side} tick adverse slippage and a ${settings.fee_usd_per_side.toFixed(2)} fee per side.</p>
    <div className="mnq-scroll"><table><thead><tr><th>Forecast</th><th>Trades</th><th>Modeled net ticks / trade</th></tr></thead>
      <tbody>{([["Baseline", baseline], ["With imbalance", imbalance]] as const).map(([name, m]) =>
        <tr key={name}><th scope="row">{name}</th><td>{count(m.paper.trades)}</td><td>{metric(m.paper.ticks_per_trade, 3)}</td></tr>)}</tbody></table></div>
    <h4>Results by trading day</h4>
    <div className="mnq-scroll"><table><thead><tr><th>Trade date</th><th>Evaluation</th><th>Paired rows</th>
      <th>Baseline Brier</th><th>With imbalance</th><th>Difference</th></tr></thead>
      <tbody>{card.daily.map(d => <tr key={d.day}><th scope="row">{d.day}</th><td>{card.initial_holdout.includes(d.day) ? "Initial holdout" : "Added session"}</td>
        <td>{count(d.n)}</td><td>{metric(d.baseline.brier)}</td><td>{metric(d.imbalance.brier)}</td><td>{metric(d.difference)}</td></tr>)}</tbody></table></div>
    <h4>Calibration</h4><p>Mean forecast and observed frequency of a higher midpoint in each probability band.</p>
    <div className="mnq-scroll"><table><thead><tr><th rowSpan={2}>Probability band</th><th colSpan={3}>Baseline</th><th colSpan={3}>With imbalance</th></tr>
      <tr>{["Rows", "Forecast", "Observed", "Rows", "Forecast", "Observed"].map((v, i) => <th key={i}>{v}</th>)}</tr></thead>
      <tbody>{baseline.calibration.map((b, i) => {
        const m = imbalance.calibration[i];
        return b.n || m.n ? <tr key={i}><th scope="row">{i * 10}–{(i + 1) * 10}%</th><td>{count(b.n)}</td>
          <td>{percent(b.predicted)}</td><td>{percent(b.observed)}</td><td>{count(m.n)}</td><td>{percent(m.predicted)}</td><td>{percent(m.observed)}</td></tr> : null;
      })}</tbody></table></div>
  </section>;
}

export function MnqResearch({ accountId, initialDay, onBack }: { accountId: number; initialDay: string; onBack: () => void }) {
  const [dataset, setDataset] = useState("");
  const [experiment, setExperiment] = useState("");
  const [report, setReport] = useState<Report | null>(null);
  const [error, setError] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const watch = useRef("");
  const visible = usePageVisibility();
  const route = `/api/accounts/${accountId}/mnq-research`;
  useEffect(() => {
    if (!visible) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function load() {
      try {
        const r = await requestJson<Report>(route, { query: { dataset: dataset || null, experiment: experiment || null }, signal: controller.signal });
        if (controller.signal.aborted) return;
        if (r.account_id !== accountId) throw new Error("Research account mismatch.");
        setReport(r);
        setError("");
        const job = r.job;
        if (job?.state === "running") {
          timer = setTimeout(load, 2500);
        } else if (job && watch.current === job.id) {
          watch.current = "";
          if (job.state === "ready" && job.version) {
            if (job.request.action === "build") { setDataset(job.version); setExperiment(""); }
            else setExperiment(job.version);
          }
        }
      } catch (e) {
        if (!controller.signal.aborted) setError(e instanceof Error ? e.message : "Could not load research.");
      }
    }
    void load();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [accountId, route, dataset, experiment, refresh, visible]);

  async function submit(event: FormEvent<HTMLFormElement>, action: Job["request"]["action"], version?: string) {
    event.preventDefault();
    const fields = Object.fromEntries(new FormData(event.currentTarget));
    setSubmitting(true);
    setError("");
    try {
      const job = await requestJson<Job>(route, { method: "POST",
        body: { action, ...fields, ...(action === "fit" ? { dataset: version } : action === "score" ? { experiment: version } : {}) } });
      watch.current = job.id;
      setReport(r => r && { ...r, job });
      setRefresh(v => v + 1);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not start research.");
    } finally { setSubmitting(false); }
  }
  const data = report?.dataset;
  const busy = submitting || report?.job?.state === "running";
  return <section className="mnq-coverage" aria-labelledby="mnq-research-title">
    <header className="mnq-heading"><div><h2 id="mnq-research-title">MNQ midpoint research</h2>
      <p>Does best-bid/ask size imbalance improve the forecast of a higher midpoint in 60 seconds?</p></div>
      <button type="button" onClick={onBack}>Back to coverage</button></header>
    <section className="mnq-research-section"><h3>Build research dataset</h3>
      <p>Every eligible second from completed independent-book sessions. Both the lookback and the outcome horizon are 60 seconds.</p>
      <form className="mnq-controls" onSubmit={e => void submit(e, "build")}>
        <label>First trade date<input name="first" type="date" defaultValue={initialDay} required /></label>
        <label>Last trade date<input name="last" type="date" defaultValue={initialDay} required /></label>
        <button type="submit" disabled={busy}>Build research dataset</button>
      </form></section>
    {error && <p role="alert">{error} <button type="button" onClick={() => setRefresh(v => v + 1)}>Reload</button></p>}
    {!report && !error && <p role="status">Loading saved research…</p>}
    {report?.job?.state === "running" && <p role="status">{report.job.message}…</p>}
    {report?.job?.state === "failed" && <p role="alert">{report.job.message}</p>}
    {report && !report.datasets.length && <p>No saved datasets for these recordings.</p>}
    {report && data && <>
      <div className="mnq-controls"><label>Saved dataset<select value={data.version} disabled={busy} onChange={e => {
        setDataset(e.target.value); setExperiment(""); setReport(null);
      }}>{report.datasets.map(d => <option key={d.version} value={d.version}>{d.first} – {d.last} · {short(d.version)}</option>)}</select></label></div>
      <details className="mnq-method"><summary>{count(data.eligible)} eligible = {count(data.rows)} exported + {count(data.excluded)} excluded</summary>
        <p>Dataset SHA-256 <code>{data.version}</code></p>
        <div className="mnq-scroll"><table><thead><tr><th>Trade date</th><th>Eligible</th><th>Exported</th><th>Excluded</th><th>Reason</th><th>Recording errors</th></tr></thead>
          <tbody>{data.sessions.map(s => <tr key={s.day}><th scope="row">{s.day}</th><td>{count(s.eligible)}</td><td>{count(s.rows)}</td>
            <td>{count(s.excluded)}</td><td>{reasonText(s)}</td><td>{count(s.coverage_errors)}</td></tr>)}</tbody></table></div></details>
      <section className="mnq-research-section"><h3>Freeze the paired comparison</h3>
        <p>Both logistic regressions use spread, Eastern time of day and the prior midpoint change. The second adds best-level size imbalance.
          {" "}Training ends at the selected session close. Every later selected session is held out. Unchanged midpoints count as not higher.</p>
        {data.sessions.length > 1 ? <form key={data.version} className="mnq-controls" onSubmit={e => void submit(e, "fit", data.version)}>
          <label>Train through<select name="train_through" defaultValue={data.sessions[Math.max(0, Math.floor(data.sessions.length * .6) - 1)].day}>
            {data.sessions.slice(0, -1).map(s => <option key={s.day}>{s.day}</option>)}</select></label>
          <button type="submit" disabled={busy}>Freeze models and score holdout</button></form>
          : <p>Select at least two completed sessions to fit and evaluate.</p>}</section>
      {report.experiments.length > 0 && <div className="mnq-controls"><label>Frozen experiment<select value={report.experiment ?? ""} disabled={busy}
        onChange={e => { setExperiment(e.target.value); setReport(null); }}>{report.experiments.map(e =>
          <option key={e.version} value={e.version}>Trained through {e.train_through} · {short(e.version)}</option>)}</select></label></div>}
      {report.card && <Scorecard card={report.card} />}
      {report.experiment && <form className="mnq-controls" onSubmit={e => void submit(e, "score", report.experiment!)}>
        <label>Completed session to score<input type="date" name="day" required /></label>
        <button type="submit" disabled={busy}>Score with frozen models</button></form>}
    </>}
  </section>;
}
