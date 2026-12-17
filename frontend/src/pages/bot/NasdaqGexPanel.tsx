import { memo, useEffect, useState } from "react";
import { requestJson } from "../../lib/api";
import { NasdaqGexImport } from "./NasdaqGexImport";

interface Level {
  price: number; distance: number; rank: number; call: number; put: number; gross: number; signed: number;
  expirations: [number, number][]; strikes: [string,number][];
}
export interface Snapshot {
  as_of: number; source: string | null; reason?: string; mode: string; id: string; model: string; assumption: string; unit: string;
  trade_date: string; received: number; published: number | null; valued_at: number; stage: string; session: string;
  reference: number | null; mark: {market_at: number; price: number} | null; time_precision: string;
  proof: string | null; reconstructed: boolean; oi_oldest: number | null; vol_oldest: number | null;
  major: Level[]; ranked_above: Level[]; ranked_below: Level[]; flips: number[]; flip_range: [number,number] | null;
  inspected?: Level|null; mode_detail?: string; basis_method: string; expiry_totals?: {expiry:number; gross:number; call:number; put:number}[];
  coverage?: {included: number; in_scope: number; total: number; unknown_oi_age: number; vol_sources: Record<string,number>; excluded: Record<string,number>};
}
export interface GexLine { price: number; flip: boolean }
const iso = (v: number) => new Date(v*1000).toLocaleString("en-US",{timeZone:"America/New_York", month:"short", day:"numeric", hour:"numeric", minute:"2-digit", second:"2-digit"})+" ET";
const expiration = (at: number) => new Date(at*1000).toLocaleDateString("en-US",{timeZone:"America/New_York",month:"short",day:"numeric",year:"numeric"});
const price = (p: number) => p.toLocaleString("en-US",{minimumFractionDigits:2,maximumFractionDigits:2});
const usd = (p: number) => Intl.NumberFormat("en-US",{style:"currency",currency:"USD",notation:"compact",maximumFractionDigits:2}).format(p);
const distance = (d: number) => (d>0 ? "+" : "")+d.toFixed(2)+" pts";
const ages = (at: number|null, cutoff: number) => at == null ? "unreported" : Math.floor((cutoff-at)/360)/10+" h";
const modes: Record<string,string> = {daily:"Daily snapshot",intraday:"Intraday estimate",live:"Live options quotes"};
const selectStyle = "rounded border border-app-border bg-app-bg px-1 py-0.5";

export const NasdaqGexPanel = memo(function NasdaqGexPanel({contract, asOf, entryPrice, onLines}: {
  contract: string; asOf?: string; entryPrice?: number | null; onLines: (lines: GexLine[]) => void;
}) {
  const [show,setShow] = useState(true);
  const [scope,setScope] = useState("all");
  const [mode,setMode] = useState("auto");
  const [reconstruct,setReconstruct] = useState(false);
  const [refresh,setRefresh] = useState(0);
  const [strike,setStrike] = useState<number|null>(null);
  const [inspect,setInspect] = useState(false);
  const [data,setData] = useState<Snapshot|null>(null);
  const [error,setError] = useState("");
  useEffect(() => {
    setData(null); setError(""); onLines([]);
    if (!show) return;
    const controller = new AbortController();
    let pending = false;
    async function read() {
      if (pending) return;
      pending = true;
      try {
        const result = await requestJson<Snapshot>("/api/market-data/nasdaq-gex/levels", {signal:controller.signal,
          query:{contract,scope,mode,as_of:asOf,reconstruct,strike}});
        if (controller.signal.aborted) return;
        if (!Array.isArray(result.major) || !Array.isArray(result.flips)) throw new Error("GEX response unavailable.");
        setData(result); setError("");
        const nearFlip = result.flips.slice().sort((a,b)=>Math.abs(a-(result.reference ?? 0))-Math.abs(b-(result.reference ?? 0)))[0];
        onLines([...result.major.map(r=>({price:r.price,flip:false})), ...(nearFlip === undefined ? [] : [{price:nearFlip,flip:true}])]);
      } catch(e) {
        if (!controller.signal.aborted) {setData(null); onLines([]); setError(e instanceof Error ? e.message : "GEX unavailable.");}
      } finally {pending=false;}
    }
    void read();
    const timer = asOf ? undefined : window.setInterval(() => {if (!document.hidden) void read();},30000);
    return () => {controller.abort(); window.clearInterval(timer); onLines([]);};
  },[contract,asOf,scope,mode,reconstruct,show,refresh,onLines,strike]);
  const c=data?.coverage;
  const main = data?.major ?? [];
  const levels = data?.source ? [...new Map([...main,...(data.ranked_above ?? []),...(data.ranked_below ?? []),...(data.inspected ? [data.inspected] : [])].map(l=>[l.price,l])).values()].sort((a,b)=>a.rank-b.rank) : [];
  return <section aria-label="Nasdaq gamma exposure" className="rounded-xl border border-app-border bg-app-bg/50 px-3 py-2 text-xs text-app-muted">
    <div className="flex flex-wrap items-center gap-x-4 gap-y-1">
      <label className="flex items-center gap-2 font-semibold text-app-text"><input type="checkbox" checked={show} onChange={e=>setShow(e.target.checked)}/>NQ gamma levels</label>
      {show && <><label>Expiries <select className={selectStyle} value={scope} onChange={e=>setScope(e.target.value)}><option value="all">All included</option><option value="today">Expiring this session</option></select></label>
        <label>Pricing <select className={selectStyle} value={mode} onChange={e=>setMode(e.target.value)}><option value="auto">Automatic</option>
          {Object.entries(modes).map(([key,v])=><option key={key} value={key}>{v}</option>)}</select></label>
        {asOf && <label><input type="checkbox" checked={reconstruct} onChange={e=>setReconstruct(e.target.checked)}/> Include verified reconstructions</label>}</>}
    </div>
    {show && <><p className="mt-1" role="status">{error || (data ? data.reason || `${modes[data.mode]} · ${data.source} · ${data.trade_date} (${data.stage}) · valued ${data.valued_at ? iso(data.valued_at) : "time unavailable"}${data.reconstructed ? " · Reconstructed" : ""}` : "Reading option snapshots…")}</p>
      {asOf && <p>Entry cutoff {iso(Date.parse(asOf)/1000)}{entryPrice != null && " · fill "+price(entryPrice)}</p>}
      {data?.mode_detail && <p>{data.mode_detail}</p>}
      {c && data && <><p className="mt-1">MNQ reference {data.reference == null ? "unavailable" : price(data.reference)} · {c.included.toLocaleString()}/{c.in_scope.toLocaleString()} rows · OI age {ages(data.oi_oldest,data.as_of)} · IV age {ages(data.vol_oldest,data.as_of)}{data.time_precision==="session date" ? " (session-dated)" : ""}</p>
        <div className="mt-1 flex flex-wrap gap-x-4">{main.map(l=><span key={l.price} className="text-app-text">Gross #{l.rank} · <b>{price(l.price)}</b> · {entryPrice == null ? distance(l.distance) : distance(l.price-entryPrice)+" from fill"}</span>)}</div>
        {main.length===0 && <p>No positive gross concentration in the covered rows.</p>}
        <p>Modeled flip (dealers long calls, short puts) · {data.flips.length ? data.flips.map(f=>price(f)).join(", ") :
          data.flip_range ? "no sign crossing in the scanned range" : "unavailable"}</p>
        <details className="mt-1" open={inspect} onToggle={e=>setInspect(e.currentTarget.open)}><summary className="cursor-pointer">Inspect strikes, inputs and coverage</summary>
          {inspect && <>
          <p className="my-2">{data.assumption} Gross sums both sides. Exposure is {data.unit}. The chart shows the nearest of the three largest gross concentrations on each side and the nearest flip.</p>
          <form onSubmit={e=>{e.preventDefault();const value=new FormData(e.currentTarget).get("strike");setStrike(value ? Number(value) : null);}}>
            <label>MNQ-scale strike <input className={selectStyle} type="number" name="strike" step="any" min="0.000001" max="10000000" defaultValue={strike ?? ""}/></label>
            <button type="submit" className="ml-2 underline">Inspect strike</button>
          </form>
          {strike && <p>{data.inspected ? `Gross rank #${data.inspected.rank} · calls ${usd(data.inspected.call)} · puts ${usd(data.inspected.put)}` : "No covered exposure at this mapped price."}</p>}
          {levels.map(l=><details key={l.price} className="border-t border-app-border py-1"><summary className="cursor-pointer">
            #{l.rank} · {price(l.price)} · gross {usd(l.gross)} · {distance(l.distance)}{entryPrice!=null && " · from fill "+distance(l.price-entryPrice)}</summary>
            <p>Calls {usd(l.call)} · puts {usd(l.put)} · estimated signed dealer GEX {usd(l.signed)} (long calls, short puts).</p>
            <p>{l.strikes.map(([delivery,k])=>delivery+" "+price(k)).join(" · ")}</p>
            <p>Gross by expiry · {l.expirations.map(([at,value])=>expiration(at)+" "+usd(value)).join(" · ")}</p></details>)}
          <p className="mt-2">Session {data.session} · {c.total.toLocaleString()} source rows · {c.unknown_oi_age.toLocaleString()} included with undated OI · {Object.entries(c.vol_sources).map(([key,n])=>key+" "+n).join(" · ")}</p>
          <details><summary>Gross concentration by expiration</summary>{data.expiry_totals?.map(e=><p key={e.expiry}>{iso(e.expiry)} · {usd(e.gross)} · calls {usd(e.call)} · puts {usd(e.put)}</p>)}</details>
          {Object.entries(c.excluded).map(([key,n])=><p key={key}>{key} · {n} excluded</p>)}
          <p>First received {iso(data.received)} · publication {data.published ? iso(data.published) : "unreported"}{data.proof && " · evidence "+data.proof}</p>
          <p>Mapping uses {data.basis_method} and the spread to each option’s NQ delivery. Intraday estimates hold that spread and each strike’s IV fixed.
            {data.mark && " MNQ print received "+iso(data.mark.market_at)+"."}</p>
          <p>{data.model} · revision {data.id.slice(0,12)}{data.flip_range && " · flip scan "+data.flip_range.map(price).join(" to ")}</p>
          </>}
        </details></>}
      {!asOf && <NasdaqGexImport onSaved={()=>setRefresh(r=>r+1)} />}
    </>}
  </section>;
});
