import { useEffect, useState } from "react";
import { requestJson } from "../../lib/api";
import { NasdaqGexPanel, type GexLine } from "../bot/NasdaqGexPanel";
import type { ExecutionEvidence } from "./TradeRecordingEvidence";
import type { ProgressTimeline } from "./TradeProgress";

interface Tape { coverage: string; bid: number|null; ask: number|null; bid_size: number|null; ask_size: number|null;
  volume: number|null; delta: number|null; unknown_volume: number|null; }
type Basis = {at: string; price: number};
const fmt = (n: number|null) => n?.toLocaleString("en-US",{maximumFractionDigits:2}) ?? "unavailable";

export function TradeGexReview({contract,entry,fills,timeline}: {
  contract:string; entry:Basis; fills:ExecutionEvidence["fills"]; timeline:ProgressTimeline|null;
}) {
  const [lines,setLines] = useState<GexLine[]>([]);
  const [tape,setTape] = useState<Tape|null>(null);
  const [error,setError] = useState(false);
  useEffect(()=>{
    const controller = new AbortController();
    requestJson<Tape>("/api/market-data/nasdaq-gex/entry-tape", {signal:controller.signal,query:{contract,as_of:entry.at}})
      .then(r=>{if (!controller.signal.aborted) setTape(r);})
      .catch(()=>{if (!controller.signal.aborted) setError(true);});
    return ()=>controller.abort();
  },[contract,entry.at]);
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
  return <div className="my-4 space-y-2">
    <NasdaqGexPanel contract={contract} asOf={entry.at} entryPrice={entry.price} onLines={setLines}/>
    {lines.length>0 && <svg role="img" aria-label="Entry-time gamma levels with recorded MNQ prices and broker fills" viewBox="0 0 750 154" className="w-full rounded-xl bg-slate-900">
      {[lo,entry.price,hi].map((v,i)=><text key={i} x="5" y={y(v)+4} fill="#aab4c6" fontSize="10">{v.toFixed(2)}</text>)}
      {lines.filter(l=>l.price>=lo && l.price<=hi).map(l=><g key={l.price+"-"+l.flip}>
        <line x1="64" x2="687" y1={y(l.price)} y2={y(l.price)} stroke={l.flip?"#e9a64f":"#8d83d7"} strokeDasharray="4 3"/>
        <text x="689" y={y(l.price)+3} fontSize="10" fill="#c4b5fd">{l.price.toFixed(2)}</text></g>)}
      {samples.map((s,i)=><circle key={s.id ?? i} cx={x(s.ts)} cy={y(s.mark!)} r="1.5" fill="#70b7cf"/>)}
      {fills.map(f=><circle key={f.trade_id} cx={x(f.ts)} cy={y(f.price)} r="4" fill={f.side==="BUY"?"#69d2ac":"#f89d98"}><title>{f.side} {f.quantity} @ {f.price}</title></circle>)}
      <text x="65" y="148" fill="#adb9c9" fontSize="10">Entry · broker fills and observed marks</text>
      <text x="680" y="148" textAnchor="end" fill="#adb9c9" fontSize="10">+{Math.round(end-first)} s</text>
    </svg>}
    <p className="text-xs text-app-muted">{tape ? <>Recorded 30 s before entry · {tape.coverage} · bid {fmt(tape.bid)} / ask {fmt(tape.ask)} · displayed depth {fmt(tape.bid_size)} bid / {fmt(tape.ask_size)} ask contracts · print volume {fmt(tape.volume)} · provider buy−sell delta {fmt(tape.delta)} · unclassified volume {fmt(tape.unknown_volume)}</> :
      error ? "Recorded pre-entry depth and volume unavailable." : "Reading recorded pre-entry depth and volume…"}</p>
  </div>;
}
