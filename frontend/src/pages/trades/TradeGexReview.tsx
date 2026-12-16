import { useEffect, useState } from "react";
import { requestJson } from "../../lib/api";
import { NasdaqGexPanel, type GexLine } from "../bot/NasdaqGexPanel";
import { price, usd, type OptionsContext } from "../bot/qqqOverlay";
import type { ExecutionEvidence } from "./TradeRecordingEvidence";
import type { ProgressTimeline } from "./TradeProgress";

interface Tape { coverage: string; bid: number|null; ask: number|null; bid_size: number|null; ask_size: number|null;
  volume: number|null; delta: number|null; unknown_volume: number|null; }
type Basis = {at: string; price: number};
const fmt = (n: number|null) => n?.toLocaleString("en-US",{maximumFractionDigits:2}) ?? "unavailable";
type Fill = ExecutionEvidence["fills"][number];
const et = new Intl.DateTimeFormat("en-US", {timeZone:"America/New_York", month:"short", day:"numeric",
  hour:"2-digit", minute:"2-digit", second:"2-digit", hour12:false});

function FillContext({contract,fill,entry}: {contract:string; fill:Fill; entry?:OptionsContext|null}) {
  const [view,setView] = useState<OptionsContext|null>();
  const [failed,setFailed] = useState(false);
  useEffect(()=>{
    const controller = new AbortController();
    // Broker timestamps have six fractional digits. A Date alone would truncate to milliseconds.
    const micros = Math.round(fill.ts*1e6);
    const as_of = new Date(Math.floor(micros/1e6)*1000).toISOString().slice(0,19)
      +"."+String(micros%1e6).padStart(6,"0")+"Z";
    requestJson<{snapshot: OptionsContext|null}>("/api/market-data/nasdaq-gex/qqq/at",
      {signal:controller.signal,query:{contract,as_of}})
      .then(({snapshot})=>{
        if (!controller.signal.aborted) setView(snapshot && snapshot.available<=fill.ts ? snapshot : null);
      })
      .catch(()=>{if (!controller.signal.aborted) setFailed(true);});
    return ()=>controller.abort();
  },[contract,fill.ts]);
  if (failed) return <p>Options history unavailable for this fill.</p>;
  if (!view) return <p>{view===null ? "No fresh QQQ publication at this fill." : "Reading QQQ history…"}</p>;
  const prior = entry && entry.contract===view.contract && entry.expiration===view.expiration &&
    entry.available<=view.available ? entry : null;
  return <div className="flex flex-wrap gap-x-4 gap-y-1" aria-live="polite">
    <span>{view.expiration} · published {(fill.ts-view.available).toFixed(2)}s before fill</span>
    {view.walls.map(w=><span key={w.side} className={w.side==="C" ? "text-[#ff858b]" : "text-[#51d5ab]"}>
      {w.side==="C" ? "Call" : "Put"} {price(w.price)} · {(w.price-fill.price).toFixed(2)} pts from fill</span>)}
    {view.flip && <span>Flip {price(view.flip.price)}</span>}
    <span>Net GEX {usd(view.net)}{prior && (prior.available===view.available ? " · same publication as entry" :
      " · change since entry "+usd(view.net-prior.net))}</span>
    <span>{view.regime ?? "Earlier model"}{view.confidence && " · "+view.confidence+" confidence"}</span>
  </div>;
}

export function FillOptions({contract,fills,entry,truncated}: {
  contract:string; fills:Fill[]; entry?:OptionsContext|null; truncated?:boolean;
}) {
  const [open,setOpen] = useState(false);
  const [index,setIndex] = useState<number>();
  const selected = index!=null && fills[index] ? index : fills.length-1;
  const fill = fills[selected];
  if (!fill) return null;
  return <details className="my-2 text-xs text-app-muted" onToggle={e=>setOpen(e.currentTarget.open)}>
    <summary className="cursor-pointer text-app-text">QQQ at broker fills · {fills.length}{truncated && " shown · history truncated"}</summary>
    {open && <>
      <select aria-label="Broker fill for QQQ history" value={selected} onChange={e=>setIndex(Number(e.target.value))}
        className="my-2 max-w-full rounded border border-app-border bg-slate-950 px-2 py-1 text-app-text">
        {fills.map((f,i)=><option key={f.trade_id} value={i}>
          {i+1} · {et.format(f.ts*1000)} ET · {f.realized_dollars===undefined ? "Fill" : f.realized_dollars===null ? "Opening" : "Closing"}
          {" "}{f.side} {f.quantity} @ {price(f.price)}
        </option>)}
      </select>
      <FillContext key={contract+"-"+fill.trade_id+"-"+fill.ts} contract={contract} fill={fill} entry={entry}/>
    </>}
  </details>;
}

export function TradeGexReview({contract,entry,fills,timeline,truncated}: {
  contract:string; entry:Basis; fills:ExecutionEvidence["fills"]; timeline:ProgressTimeline|null; truncated?:boolean;
}) {
  const [lines,setLines] = useState<GexLine[]>([]);
  const [tape,setTape] = useState<Tape|null>(null);
  const [error,setError] = useState(false);
  const [options, setOptions] = useState<OptionsContext|null>();
  const [show, setShow] = useState(true);
  const micro = contract.includes(".MNQ.");
  useEffect(()=>{
    const controller = new AbortController();
    requestJson<{snapshot: OptionsContext|null}>("/api/market-data/nasdaq-gex/qqq/at",
      {signal:controller.signal,query:{contract,as_of:entry.at}})
      .then(r=>{if (!controller.signal.aborted) setOptions(r.snapshot ?? null);})
      .catch(()=>{if (!controller.signal.aborted) setOptions(null);});
    if (micro) requestJson<Tape>("/api/market-data/nasdaq-gex/entry-tape", {signal:controller.signal,query:{contract,as_of:entry.at}})
      .then(r=>{if (!controller.signal.aborted) setTape(r);})
      .catch(()=>{if (!controller.signal.aborted) setError(true);});
    return ()=>controller.abort();
  },[contract,entry.at,micro]);
  const first = Date.parse(entry.at)/1000;
  const samples = (timeline?.samples ?? []).filter(s=>s.mark!=null && !s.issue && s.ts>=first);
  const marks = samples.map(s=>s.mark!);
  const prices = [entry.price,...fills.map(f=>f.price),...marks];
  const min = Math.min(...prices), max = Math.max(...prices);
  const padding = Math.max(4,(max-min)*.2);
  const lo = min-padding, hi = max+padding;
  const end = Math.max(first+1,...fills.map(f=>f.ts),...samples.map(s=>s.ts));
  const x = (ts:number) => 65+(ts-first)/(end-first)*615;
  const y = (p:number) => 130-110*(p-lo)/(hi-lo);
  const levels = show && options ? [
    ...options.walls.map(w=>({label:w.side === "C" ? "Call" : "Put", price:w.price, color:w.side === "C" ? "#ff858b" : "#51d5ab"})),
    ...(options.flip ? [{label:"Flip", price:options.flip.price, color:"#be94ff"}] : []),
  ] : [];
  return <div className="my-4 space-y-2">
    {micro && <NasdaqGexPanel contract={contract} asOf={entry.at} entryPrice={entry.price} onLines={setLines}/>}
    <div className="flex flex-wrap gap-x-3 gap-y-1 text-xs text-app-muted">
      {options ? <>
        <label className="flex items-center gap-1 text-app-text"><input type="checkbox" checked={show}
          onChange={e=>setShow(e.target.checked)}/>QQQ at entry · {options.expiration}</label>
        {levels.map(l=><span key={l.label} style={{color:l.color}}>{l.label} {price(l.price)} ({(l.price-entry.price).toFixed(2)} pts)</span>)}
        <span>Net {usd(options.net)} · {options.regime ?? "Earlier model"} · published {(first-options.available).toFixed(1)}s before entry</span>
      </> : options === null ? "No fresh QQQ publication at entry." : "Reading QQQ history…"}
    </div>
    {(lines.length>0 || levels.length>0) && <svg role="img" aria-label="Entry-time gamma levels with recorded prices and broker fills" viewBox="0 0 750 154" className="w-full rounded-xl bg-slate-900">
      {[lo,entry.price,hi].map((v,i)=><text key={i} x="5" y={y(v)+4} fill="#aab4c6" fontSize="10">{v.toFixed(2)}</text>)}
      {lines.filter(l=>l.price>=lo && l.price<=hi).map(l=><g key={l.price+"-"+l.flip}>
        <line x1="64" x2="687" y1={y(l.price)} y2={y(l.price)} stroke={l.flip?"#e9a64f":"#8d83d7"} strokeDasharray="4 3"/>
        <text x="689" y={y(l.price)+3} fontSize="10" fill="#c4b5fd">{l.price.toFixed(2)}</text></g>)}
      {levels.filter(l=>l.price>=lo && l.price<=hi).map(l=><line key={l.label} x1="64" x2="687"
        y1={y(l.price)} y2={y(l.price)} stroke={l.color} strokeDasharray="6 3"><title>QQQ {l.label} {price(l.price)}</title></line>)}
      {samples.map((s,i)=><circle key={s.id ?? i} cx={x(s.ts)} cy={y(s.mark!)} r="1.5" fill="#70b7cf"/>)}
      {fills.map(f=><circle key={f.trade_id} cx={x(f.ts)} cy={y(f.price)} r="4" fill={f.side==="BUY"?"#69d2ac":"#f89d98"}><title>{f.side} {f.quantity} @ {f.price}</title></circle>)}
      <text x="65" y="148" fill="#adb9c9" fontSize="10">Entry · broker fills and observed marks</text>
      <text x="680" y="148" textAnchor="end" fill="#adb9c9" fontSize="10">+{Math.round(end-first)} s</text>
    </svg>}
    <FillOptions contract={contract} fills={fills} entry={options} truncated={truncated}/>
    {micro && <p className="text-xs text-app-muted">{tape ? <>Recorded 30 s before entry · {tape.coverage} · bid {fmt(tape.bid)} / ask {fmt(tape.ask)} · displayed depth {fmt(tape.bid_size)} bid / {fmt(tape.ask_size)} ask contracts · print volume {fmt(tape.volume)} · provider buy−sell delta {fmt(tape.delta)} · unclassified volume {fmt(tape.unknown_volume)}</> :
      error ? "Recorded pre-entry depth and volume unavailable." : "Reading recorded pre-entry depth and volume…"}</p>}
  </div>;
}
