import { useEffect, useRef, useState } from "react";
import { useOutletContext, useSearchParams } from "react-router-dom";
import type { AppShellOutletContext } from "../../app/AppShell";
import { ACCOUNT_QUERY_PARAM } from "../../lib/accountSelection";
import { requestJson } from "../../lib/api";
import { marketClock, marketNow } from "../bot/heatmapClock";
import type { Layout } from "./layout";
import { count, direction, etClock, etDate, px, type Desk, useRead } from "./market";
import { countdown, Crossing, currentDecision, references, type Decision, type History } from "./sessionReferences";

type Event = {title:string; source:string; expires:number};
type Calendar = {as_of:number; timed:(Event & {at:number})[]; dates:(Event & {date:string})[]};
type Alert = {label:string; price:number; hit?:number};
const currency = new Intl.NumberFormat("en-US", {style:"currency",currency:"USD"});
const dollars = (n?:number) => n == null ? "—" : currency.format(n);

function useReadout<T>(path:string|null, delay:number) {
  const [sample,set] = useState<{path:string; value:T}>();
  useEffect(() => {
    if (!path) return;
    let active = true;
    let pending:AbortController | undefined;
    async function refresh() {
      if (pending || !path || document.hidden) return;
      const controller = pending = new AbortController();
      const timeout = window.setTimeout(() => controller.abort(),Math.min(8000,delay));
      const sent = Date.now();
      try {
        const value = await requestJson<T>(path,{signal:controller.signal});
        if (!active || controller.signal.aborted) return;
        const server = (value as Decision)?.server_time;
        if (typeof server === "number") marketClock.observe(server*1000,sent,Date.now());
        set({path,value});
      } catch {
        if (active) set(undefined);
      } finally {
        window.clearTimeout(timeout);
        pending = undefined;
      }
    }
    const resume = () => { if (document.hidden) { pending?.abort(); set(undefined); } else void refresh(); };
    void refresh();
    const interval = window.setInterval(refresh,delay);
    document.addEventListener("visibilitychange",resume);
    return () => {
      active = false;
      pending?.abort();
      window.clearInterval(interval);
      document.removeEventListener("visibilitychange",resume);
    };
  },[path,delay]);
  return sample?.path === path ? sample.value : undefined;
}

function CalendarReadout({now}:{now:number}) {
  const data = useReadout<Calendar>("/api/terminal/calendar",60000);
  const sec = now/1000;
  const fresh = data && data.as_of <= sec && sec-data.as_of < 90;
  const next = fresh && data.timed.find(e => e.at > sec && e.expires > sec);
  const date = fresh && data.dates.find(e => e.expires > sec);
  return <div className="tm-event">
    <span title={next ? next.source+" · "+next.title : "Fresh calendar coverage unavailable or no verified upcoming release"}>
      Next {next ? etDate.format(next.at*1000)+" ET · "+next.title : "· unverified"}
    </span>
    {date && <span title={date.source+" · "+date.title}>{date.date} · time unknown · {date.title}</span>}
  </div>;
}

type Metric = "depth" | "spread" | "volume";
type Conditions = {
  contract:string; at:number; version:string; sessions:string[]; excluded:Record<string,number>; reason?:string;
  metrics:Record<Metric,{value:number;median:number;percentile:number}> | null;
  observed?:Record<Metric,number>; shocks:{start:number;recovery:number|null}[];
};
const metrics = [["spread","Spread · ticks"],["depth","10 levels · both sides"],["volume","5 s volume"]] as const;

function ConditionsPanel({desk}:{desk:Desk}) {
  const data = useReadout<Conditions>("/api/terminal/conditions?contract_id="+desk.id,60000);
  if (data?.contract !== desk.id) return <p className="tm-ref-note">Conditions · awaiting verified history</p>;
  const last = data.shocks.at(-1);
  const excluded = Object.values(data.excluded).reduce((a,b)=>a+b,0);
  return <section className="tm-conditions">
    <h3>Trading conditions <small>{etDate.format(data.at*1000)} ET · recorded minute</small></h3>
    {data.reason && <p className="tm-partial">Comparison unavailable · {data.reason.replaceAll("_"," ")}</p>}
    {data.observed && <table>
      <thead><tr><th>Median</th><th>Minute</th><th>Prior</th><th>Percentile</th></tr></thead>
      <tbody>{metrics.map(([key,label])=>{
        const result = data.metrics?.[key];
        return <tr key={key}><td>{label}</td><td>{count(data.observed?.[key])}</td>
          <td>{count(result?.median)}</td><td>{result ? result.percentile.toFixed(1) : "—"}</td></tr>;
      })}</tbody>
    </table>}
    {data.metrics && <p>{data.shocks.length} shocks in minute{last && " · last "+etClock.format(last.start*1000)+" ET · "+
      (last.recovery == null ? "recovery unobserved by cutoff" : "recovered in "+last.recovery+" s")}</p>}
    <p className="tm-ref-note" title={data.sessions.join(", ")}>Same ET minute · {data.sessions.length} prior sessions · {excluded} excluded · {data.version}</p>
  </section>;
}

function SessionWindow({desk,now,alert,change}:{desk:Desk; now:number; alert?:Alert; change:(alert?:Alert)=>void}) {
  const [clock,setClock] = useState("09:30");
  const [hour,minute] = clock.split(":").map(Number);
  const offset = ((hour+6)%24)*60+minute;
  const valid = Number.isInteger(offset) && offset < 1380;
  const history = useReadout<History>(valid ?
    `/api/terminal/session-references?contract_id=${desk.id}&anchor_minute=${offset}` : null,60000);
  const refs = references(desk.tape,now,offset,history);
  const levels = useRead(desk.lines);
  const [price,setPrice] = useState("");
  const [label,setLabel] = useState("Custom");
  const candidates = [
    ...refs.profiles.flatMap(p => p.profile ? [{label:p.name+" POC"+(p.partial?" · partial":""), price:p.profile.poc.price}] : []),
    ...(valid && refs.vwap != null ? [{label:"VWAP "+clock+(refs.partial?" · partial":""),price:Math.round(refs.vwap*4)/4}] : []),
    ...levels.filter(l => !l.muted && Number.isFinite(l.price)),
  ];
  return <>
    <h3>Session references <small>{desk.id}</small></h3>
    <div className="tm-profiles">{refs.profiles.map(({name,partial,profile}) =>
      <div key={name}>
        <strong>{name}</strong> <small className={partial ? "tm-partial" : ""}>{partial ? "Partial" : profile ? "Observed" : "Unavailable"}</small>
        <p>{count(profile?.total)} contracts</p>
        <p>POC <b>{px(profile?.poc.price)}</b></p>
        <p>70% area {px(profile?.low)} – {px(profile?.high)}</p>
        {profile && <svg viewBox="0 0 220 42" role="img" aria-label={name+" volume by price, low to high"}>
          {profile.rows.map((r,i) => {
            const width = 220/profile.rows.length, height = 40*r.volume/profile.poc.volume;
            return <rect key={r.price} x={width*i} y={42-height} width={width} height={height}
              fill={r===profile.poc?"var(--up)":r.price>=profile.low && r.price<=profile.high?"var(--accent)":"var(--muted)"}>
              <title>{px(r.price)} · {count(r.volume)}</title></rect>;
          })}
        </svg>}
      </div>)}</div>
    <label>VWAP from <input aria-label="Anchor ET" type="time" value={clock} onChange={e=>setClock(e.target.value)}/> ET
      <strong>{valid ? px(refs.vwap) : "Outside session"}</strong>
      <small className={refs.partial?"tm-partial":""}>{valid && refs.volume ? count(refs.volume)+" contracts"+(refs.partial?" · partial":"") : "No prints"}</small>
    </label>
    <p className="tm-ref-note">{refs.cut > (history?.start ?? Infinity)
      ? "Recorded groups before "+etClock.format(refs.cut)+" ET · tape from that minute" : "Retained tape only"}
      . Overnight ends at 09:30 ET. Regular hours end by 16:00 ET. Recorded groups can use receipt time. Exchange totals are unverified.</p>
    <h3>Level alert</h3>
    <form onSubmit={e => {
      e.preventDefault();
      if (Number(price)>0 && Number.isFinite(Number(price))) change({price:Number(price),label});
    }}>
      <select aria-label="Choose level" value="" onChange={e => {
        const item = candidates[Number(e.target.value)];
        if (item) { setPrice(String(item.price)); setLabel(item.label); }
      }}>
        <option value="" disabled>Named levels</option>
        {candidates.map((c,i) => <option key={i} value={i}>{c.label} · {px(c.price)}</option>)}
      </select>
      <input aria-label="Alert price" type="number" required min="0.01" step="any" placeholder="Price" value={price}
        onChange={e=>{ setPrice(e.target.value); setLabel("Custom"); }}/>
      <button type="submit">{alert ? "Replace" : "Set alert"}</button>
      {alert && <button type="button" onClick={()=>change()}>Clear</button>}
    </form>
    <p className="tm-ref-note">One fixed price · on-screen alert on a live trade crossing while this chart is open.</p>
    {!desk.mes && <ConditionsPanel desk={desk}/>}
  </>;
}

function ReferenceControl({desk,now}:{desk:Desk;now:number}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [open,setOpen] = useState(false);
  const [alert,setAlert] = useState<Alert>();
  useEffect(() => {
    if (!alert || alert.hit) return;
    const crossing = new Crossing();
    return desk.tape.subscribe(desk.id,{
      onState:s=>{ if (s.state !== "connected") crossing.reset(); },
      onTrades:batch=>{
        if (batch.dropped || batch.gap_from_ms != null || desk.tape.connection !== "connected") {
          crossing.reset();
          return;
        }
        const now = marketNow();
        for (const t of batch.trades) {
          if (crossing.observe(alert.price, Date.parse(t.timestamp), t.price, now)) {
            setAlert(old => old === alert ? {...alert,hit:now} : old);
            break;
          }
        }
      },
    });
  },[desk,alert]);
  return <>
    <button aria-label="Session references and level alerts" onClick={()=>{setOpen(true);dialog.current?.showModal();}}>
      Profiles & alerts
    </button>
    {alert && <span role="status" className={alert.hit ? "tm-partial" : ""}>{alert.label} · {px(alert.price)}
      {alert.hit ? " crossed "+etClock.format(alert.hit)+" ET" : " watching"}</span>}
    <dialog ref={dialog} className="tm-references" aria-label="Session references" onClose={()=>setOpen(false)}>
      <button className="tm-ref-close" onClick={()=>dialog.current?.close()}>Close</button>
      {open && <SessionWindow desk={desk} now={now} alert={alert} change={setAlert}/>}
    </dialog>
  </>;
}

export function DecisionStrip({desk,frame}:{desk:Desk;frame:Layout["frame"]}) {
  const {accounts,selectedAccountId:account} = useOutletContext<AppShellOutletContext>();
  const [params,setParams] = useSearchParams();
  const now = Math.max(useRead(desk.now),marketNow());
  const selected = accounts.find(a=>a.id===account);
  const usable = selected && !selected.provider_data_stale && selected.account_state==="ACTIVE" && !selected.is_archived && selected.trade_data_source==="projectx";
  const snapshot = useReadout<Decision>(usable ?
    `/api/accounts/${account}/terminal-decision?contract_id=${desk.id}` : null,2000);
  const p = currentDecision(usable ? snapshot : undefined,account,desk.id,now);
  const room = p?.room;
  return <div className="tm-decision" aria-label="Decision strip">
    <select value={account ?? ""} aria-label="Terminal account" onChange={e=>{
      const query = new URLSearchParams(params);
      query.set(ACCOUNT_QUERY_PARAM,e.target.value);
      setParams(query);
    }}>
      {!account && <option value="" disabled>Select account</option>}
      {accounts.map(a=><option key={a.id} value={a.id}>{a.custom_display_name || a.name} · {a.id}</option>)}
    </select>
    <span>{p ? p.quantity ? (p.quantity>0 ? "Long " : "Short ")+Math.abs(p.quantity) : "Flat" : "Unavailable"}
      {p?.other ? " · "+p.other+" elsewhere" : ""}</span>
    <span>Avg <b>{px(p?.average)}</b></span>
    <span title={p?.basis?.replaceAll("_"," ")}>Open <b className={direction(p?.pnl ?? 0)}>{dollars(p?.pnl)}</b></span>
    <span title={room ? "Observed daily limit "+dollars(room.limit) : "No recent daily loss observation"}>
      {room ? room.scope+" " : ""}Loss room <b>{room?.stopped ? "Stopped" : dollars(room?.remaining)}</b>
    </span>
    <span>{frame} <b>{(marketClock.uncertaintyMs ?? Infinity)>1000 ? "≈" : ""}{countdown(now,frame,desk.id)}</b></span>
    <CalendarReadout now={now}/>
    {!desk.paired && <ReferenceControl desk={desk} now={now}/>}
  </div>;
}
