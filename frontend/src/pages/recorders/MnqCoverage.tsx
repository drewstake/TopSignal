import { useEffect, useState, type FormEvent } from "react";
import { useSearchParams } from "react-router-dom";
import { requestJson } from "../../lib/api";
import { usePageVisibility } from "../bot/usePageVisibility";
import { MnqResearch } from "./MnqResearch";
import "./MnqCoverage.css";

type Profile = "market" | "worker";
type Section = "gaps" | "windows";
type Session = {
  day: string; status: string; elapsed?: number; scheduled?: number; complete?: boolean;
  eligible?: number; usable?: number; longest?: number; window_count?: number;
};
type Range = { start: number; end: number; contract: string | null; reason: string };
type Part = { name: string; start: number; end: number; elapsed: number; usable: number; eligible: number };
type Detail = Required<Session> & {
  as_of: string; through: number | null; errors: number; gap_count: number; parts: Part[];
  rows: Range[]; total: number; offset: number; page_size: number;
};
type Report = { account_id: number; day: string; state: string; current: boolean; refreshing: boolean; detail: Detail | null; recent: Session[] };
const et = new Intl.DateTimeFormat("en-US", {
  timeZone: "America/New_York", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
});
const hours = new Intl.DateTimeFormat("en-GB", { timeZone: "America/New_York", hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
const stamp = (seconds: number) => et.format(seconds * 1000);
function duration(seconds: number | undefined) {
  if (seconds === undefined) return "—";
  if (seconds < 60) return `${seconds}s`;
  const h = Math.floor(seconds / 3600);
  const m = Math.floor(seconds % 3600 / 60);
  return [h ? `${h}h` : "", m ? `${m}m` : "", seconds % 60 ? `${seconds % 60}s` : ""].filter(Boolean).join(" ");
}
const percent = (n: number, d: number) => d ? `${(100 * n / d).toLocaleString("en-US", { maximumFractionDigits: 2 })}%` : "—";

export function MnqCoverage({ accountId }: { accountId: number }) {
  const [search, setSearch] = useSearchParams();
  const research = search.get("research") === "imbalance";
  function showResearch(open: boolean) {
    const next = new URLSearchParams(search);
    if (open) next.set("research", "imbalance");
    else next.delete("research");
    setSearch(next);
  }
  const [day, setDay] = useState("");
  const [profile, setProfile] = useState<Profile>("market");
  const [model, setModel] = useState({ lookback: 60, horizon: 60 });
  const [section, setSection] = useState<Section>("gaps");
  const [offset, setOffset] = useState(0);
  const [attempt, setAttempt] = useState(0);
  const [snapshot, setSnapshot] = useState<{ key: string; data: Report } | null>(null);
  const [failed, setFailed] = useState("");
  const key = [accountId, day, profile, model.lookback, model.horizon, section, offset, attempt].join("/");
  const visible = usePageVisibility();
  useEffect(() => {
    if (!visible || research) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function refresh() {
      try {
        const data = await requestJson<Report>(`/api/accounts/${accountId}/mnq-coverage`, {
          query: { day: day || null, profile, ...model, section, offset }, signal: controller.signal,
        });
        if (controller.signal.aborted) return;
        if (data.account_id !== accountId || (day && data.day !== day)) throw new Error("Coverage scope mismatch");
        setSnapshot({ key, data });
        setFailed("");
        const waiting = data.refreshing || data.state === "preparing" || data.recent.some(s => s.status === "Preparing");
        if (waiting || data.state === "unavailable" || data.current || !day) {
          timer = setTimeout(refresh, waiting ? 5000 : 60000);
        }
      } catch {
        if (!controller.signal.aborted) setFailed(key);
      }
    }
    void refresh();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [accountId, day, profile, model, section, offset, key, visible, research]);

  const data = snapshot?.key === key ? snapshot.data : null;
  const detail = data?.detail;
  const chooseDay = (value: string) => { setDay(value); setOffset(0); };
  function applyModel(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const fields = new FormData(event.currentTarget);
    setModel({ lookback: Number(fields.get("lookback")), horizon: Number(fields.get("horizon")) });
    setOffset(0);
  }
  if (research) return <MnqResearch accountId={accountId} initialDay={data?.recent.find(s => s.complete)?.day ?? ""}
    onBack={() => showResearch(false)} />;
  return <section className="mnq-coverage" aria-labelledby="mnq-coverage-title">
    <header className="mnq-heading"><div><h2 id="mnq-coverage-title">Daily MNQ coverage</h2>
      <p>Choose a trade date and the inputs your model needs. All times are Eastern.</p></div>
      <button type="button" onClick={() => showResearch(true)}>Build research dataset</button></header>
    <div className="mnq-controls">
      <label>Trade date<input type="date" value={day || data?.day || ""} onChange={e => chooseDay(e.target.value)} /></label>
      <label>Model inputs<select value={profile} onChange={e => { setProfile(e.target.value as Profile); setOffset(0); }}>
        <option value="market">Independent book observations</option><option value="worker">Recorded TopBot worker inputs</option>
      </select></label>
      <form onSubmit={applyModel}>
        <label>Lookback (s)<input name="lookback" type="number" min={0} max={14400} step={1} defaultValue={60} required /></label>
        <label>Outcome horizon (s)<input name="horizon" type="number" min={0} max={14400} step={1} defaultValue={60} required /></label>
        <button type="submit">Apply</button>
      </form>
    </div>
    {failed === key || data?.state === "unavailable" ? <p role="alert">The coverage check could not finish. <button type="button"
      onClick={() => setAttempt(n => n + 1)}>Retry</button></p> : !detail && <p role="status">Checking saved MNQ recordings…</p>}
    {detail && <>
      <div className="mnq-summary"><div><h3>{detail.day} · {detail.status}</h3>
        <p>{detail.complete ? "Completed session" : detail.scheduled && detail.elapsed ? "Session in progress" : detail.status} · Checked {et.format(Date.parse(detail.as_of))} ET</p></div>
        <dl><div><dt>Usable / elapsed</dt><dd>{percent(detail.usable, detail.elapsed)}</dd><small>{duration(detail.usable)} / {duration(detail.elapsed)}</small></div>
          <div><dt>Eligible decision time</dt><dd>{duration(detail.eligible)}</dd><small>{detail.window_count.toLocaleString()} windows · {model.lookback}s back / {model.horizon}s forward</small></div>
          <div><dt>Longest usable stretch</dt><dd>{duration(detail.longest)}</dd></div></dl>
      </div>
      {detail.errors > 0 && <p className="text-app-warning" role="status">Some recording evidence could not be verified. Affected time is excluded.</p>}
      <details className="mnq-method"><summary>How coverage is measured</summary>
        <p>A decision second qualifies when the preceding {model.lookback}s and following {model.horizon}s stay inside the same usable stretch and contract. Each second counts once. Overlapping windows can share observations.</p>
        <p>{profile === "market" ? "Each second needs a saved observation. Every sampled bid and ask in that second must be present and uncrossed, with receipt and provider ages of at most two seconds. Resets split stretches. This supports sampled quote and imbalance research. Queue position and fills require other evidence."
          : "Worker capture files show when TopBot saved inputs. A verified replay checkpoint must also show a ready book, continuous event indexes and receipt gaps below one second. An unchecked capture is shown separately from missing inputs."}</p>
        <p>Sessions use the MNQ exchange schedule. Coverage uses elapsed open time. {detail.through ? `The last saved second in this session was ${stamp(detail.through - 1)} ET.` : "There are no confirmed saved seconds in this session."}</p>
      </details>
      <h3>Coverage by time of day</h3>
      <div className="mnq-scroll"><table><thead><tr><th>Period (ET)</th><th>Elapsed open time</th><th>Usable</th><th>Eligible decision time</th></tr></thead>
        <tbody>{detail.parts.map(p => <tr key={p.name}><th scope="row">{p.name}<small>{hours.format(p.start * 1000)}–{hours.format(p.end * 1000)}</small></th>
          <td>{duration(p.elapsed)}</td><td>{percent(p.usable, p.elapsed)}</td><td>{duration(p.eligible)}</td></tr>)}</tbody></table></div>
      <div className="mnq-sections" role="group" aria-label="Time ranges">
        {(["gaps", "windows"] as const).map(s => <button type="button" key={s} aria-pressed={section === s}
          onClick={() => { setSection(s); setOffset(0); }}>{s === "gaps" ? "Gaps & exclusions" : "Eligible decision windows"}</button>)}</div>
      <p>{section === "gaps" ? "Longest exclusions first." : "Decision windows in chronological order."} End times are exclusive.</p>
      {detail.total ? <><div className="mnq-scroll"><table><thead><tr><th>Start (ET)</th><th>End (ET)</th><th>Duration</th><th>{section === "gaps" ? "Reason" : "Contract"}</th></tr></thead>
        <tbody>{detail.rows.map(row => <tr key={row.start}><td>{stamp(row.start)}</td><td>{stamp(row.end)}</td><td>{duration(row.end - row.start)}</td>
          <td>{section === "gaps" ? row.reason : row.contract}</td></tr>)}</tbody></table></div>
        <div className="mnq-pager"><button type="button" disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - detail.page_size))}>Previous</button>
          <span>{Math.min(offset + 1, detail.total)}–{Math.min(offset + detail.page_size, detail.total)} of {detail.total.toLocaleString()}</span>
          <button type="button" disabled={offset + detail.page_size >= detail.total} onClick={() => setOffset(offset + detail.page_size)}>Next</button></div></>
        : <p>{section === "gaps" ? "No exclusions in elapsed open time." : "No decision seconds meet these settings."}</p>}
    </>}
    {data && <><h3>Five trading sessions through {data.day}</h3>
      <div className="mnq-scroll"><table><thead><tr><th>Trade date</th><th>Coverage</th><th>Eligible decision time</th><th>Longest usable stretch</th></tr></thead>
        <tbody>{data.recent.map(s => <tr key={s.day}><th scope="row"><button type="button" onClick={() => chooseDay(s.day)}>{s.day}</button></th>
          <td>{s.status}</td><td>{duration(s.eligible)}</td><td>{duration(s.longest)}</td></tr>)}</tbody></table></div></>}
  </section>;
}
