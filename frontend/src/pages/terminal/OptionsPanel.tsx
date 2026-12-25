import { memo, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { OptionsIntelligence } from "../bot/OptionsIntelligence";
import { marketClock } from "../bot/heatmapClock";
import { age, usd, type QqqLine } from "../bot/qqqOverlay";
import type { Change, Layout } from "./layout";
import { count, direction, etDate, px, signed, useRead, type Desk } from "./market";
import { compareExpiries, filters, label, money, pct, resolveOptionSelection, strikeLine, type OptionView, type Series } from "./options";
import { Tool } from "./controls";

type Props = { desk: Desk; view: OptionView; select: (line: QqqLine) => void };
const compact = (n?: number | null) => n == null ? "—" : n.toLocaleString("en-US", {notation:"compact",maximumFractionDigits:2});
const ratio = (p: number | null, c: number | null) => p != null && c ? (p/c).toFixed(2)+"×" : "—";
const greek = (v?: number | null) => v == null ? "—" : v.toFixed(4);
function metric(name: string, value: ReactNode, title: string, color = "") {
  return <div className="tm-stat" title={title}><small>{name}</small><strong className={color}>{value}</strong></div>;
}
export function OptionControls({desk, layout, change}: {desk: Desk; layout: Layout; change: Change}) {
  const views = useRead(desk.options);
  const dates = [...new Set(views.flatMap(v => v.dates))].sort();
  if (!filters[layout.scope] && !dates.includes(layout.scope)) dates.unshift(layout.scope);
  return <div className="tm-filters">
    <select aria-label="Options source" value={layout.source} onChange={e => change({source:e.target.value as Layout["source"]})}>
      <option value="qqq">QQQ mapped</option><option value="nq">Native NQ</option><option value="compare">Compare</option>
    </select>
    <select aria-label="Options expiration" title="Automatic uses same-day or nearest QQQ, and all eligible native NQ expirations"
      value={layout.scope} onChange={e => change({scope:e.target.value})}>
      {Object.entries(filters).map(([k,title]) => <option key={k} value={k}>{title}</option>)}
      {dates.map(d => <option key={d}>{d}</option>)}
    </select>
  </div>;
}

function Selection({desk, selected}: {desk: Desk; selected: QqqLine}) {
  const {price} = useRead(desk.quote);
  return <div className="tm-selection" style={{borderLeftColor:selected.color}}>
    <strong>{selected.label} · {px(selected.price)}</strong>
    <b>{price == null ? "—" : signed(selected.price-price)+" pts"}</b>
    {selected.detail.map((line,i) => <span key={i}>{line}</span>)}
    <Tool icon="close" title="Clear selection" onClick={() => desk.selection.set(null)}/>
  </div>;
}
function Status({desk, view}: Pick<Props,"desk"|"view">) {
  const now = useRead(desk.now)/1000+(marketClock.synced ? 0 : view.clockOffset);
  const q = view.qqq?.snapshot, nq = view.nq;
  const peer = useRead(desk.options).find(other=>other.source!==view.source);
  const comparison = useMemo(()=>peer && compareExpiries(view,peer),[view,peer]);
  const elapsed = (stamp?:number|null)=>stamp && stamp <= now ? age(now-stamp) : "unknown";
  const quality = view.quality;
  const detail = q ? (q.expirations.length > 1 ? q.expirations.length+" expiries" : q.expirations[0])+
    " · $"+px(q.qqq)+" × "+q.ratio.toFixed(4) : nq?.coverage ? nq.coverage.included+"/"+nq.coverage.in_scope+" eligible · "+nq.basis_method : "";
  return <div className="tm-source">
    <strong>{view.source === "qqq" ? "QQQ → futures" : "Native NQ"}</strong>
    <span className={view.status === "Live" ? "tm-up" : "tm-warn"}>{view.status}</span>
    {nq?.trade_date && <span title="Option chain trading date">{view.name} · {nq.trade_date}</span>}
    {view.at && view.status !== "Unavailable" && <span title={etDate.format(view.at*1000)+" ET"}>
      {nq ? "Valued" : view.name+" ·"} {age(now-view.at)} ago</span>}
    {detail && <span title={q?.expirations.join(", ") ?? nq?.mode_detail}>{detail}</span>}
    {peer && <span className={comparison?.matches ? "" : "tm-warn"} title={[
      "Only shared dates enter this figure. Full totals below retain each source’s scope.",
      "Shared dates · "+(comparison?.dates.join(", ") || "—"),
      q ? "QQQ age "+elapsed(q.qqq_at)+" · futures "+elapsed(q.future_at)+" · oldest option "+elapsed(q.oldest)+" · OI age unknown" :
        "Mark age "+elapsed(nq?.mark?.market_at)+" · oldest OI "+elapsed(nq?.oi_oldest)+" · oldest IV "+elapsed(nq?.vol_oldest),
      "Modeled exposure · long calls, short puts · marks and pricing methods differ",
    ].join("\n")}>
      {!comparison ? "Comparison unavailable" : !comparison.dates.length ? "No shared expiries" :
        (comparison.matches ? "Same expiries" : "Different expiries")+" · "+comparison.dates.length+" shared · net "+money(comparison.net)}
    </span>}
    {quality && <span className={quality.proposed ? "" : "tm-warn"} title={[
      "Observation only. Committed reclaim eligibility is separate.",
      quality.near ? "Within 2% of spot · calls "+quality.near.C.used+"/"+quality.near.C.expected+
        " · puts "+quality.near.P.used+"/"+quality.near.P.expected : "Near-spot coverage unknown",
      quality.lost ? "Previous leader missing" : quality.ranked ? "Stable leaders" : "Ranks unconfirmed",
      "Mapping residual "+px(quality.residual)+" pts · change from frozen price "+px(quality.drift)+" pts · setup band 2–5 pts",
    ].join("\n")}>
      {quality.lost ? "Leader missing · " : ""}{quality.degraded && quality.expected ? "Degraded" : "Coverage"} {quality.expected ? quality.used+"/"+quality.expected : "unknown"}
      {quality.proposed ? " · shadow pass" : " · shadow hold"}
    </span>}
    {view.reason && <span className="tm-warn">{view.reason}</span>}
    {view.qqq && (view.qqq.storage_warning || view.qqq.observation_warning) && <span className="tm-warn">Recording interrupted</span>}
  </div>;
}

function ExposureStrip({desk,view,select}: Props) {
  const {price} = useRead(desk.quote);
  const reference = view.qqq?.snapshot?.future ?? view.nq?.reference;
  const near = reference == null ? 0 : view.strikes.findIndex(r => r.price <= reference);
  const start = Math.max(0, Math.min(view.strikes.length-51, near < 0 ? view.strikes.length-51 : near-25));
  const rows = view.strikes.slice(start,start+51).reverse();
  if (rows.length < 3) return null;
  const peak = Math.max(...rows.map(r => Math.abs(r.C-r.P)));
  const nearest = price == null ? null : rows.reduce((a,b) => Math.abs(a.price-price) < Math.abs(b.price-price) ? a : b);
  return <div className="tm-strip">
    <div className="tm-labels">Nearby net GEX · {label(view.source)} strikes</div>
    <div className="tm-histogram">{rows.map((r,i) => {
      const value = r.C-r.P;
      const line = view.lines.find(l => l.price === r.price);
      return <button key={r.price} className={r === nearest ? "nearest" : ""}
        title={r.strike+" → "+px(r.price)+" · Net "+usd(value)}
        aria-label={"Inspect "+label(view.source)+" "+r.strike} onPointerEnter={() => desk.hover.set(r.price)}
        onPointerLeave={() => desk.hover.set(null)} onClick={() => line ? select(line) : desk.selection.set(strikeLine(view,r))}>
        <i style={{[value >= 0 ? "bottom" : "top"]:"50%", height:(peak ? 49*Math.abs(value)/peak : 0)+"%",
          background:value >= 0 ? "var(--up)" : "var(--down)"}}/>
        {(i % 5 === 0 || rows.length < 8) && <span>{r.strike}</span>}
      </button>;
    })}</div>
  </div>;
}

function Overview({desk, view, select}: Props) {
  const selection = useRead(desk.selection);
  const {series, totals, lines} = view;
  if (!totals) return null;
  const q = view.qqq?.snapshot, model = q?.model_check;
  const call = series.filter(s => s.side === "C"), put = series.filter(s => s.side === "P");
  const oi = (rows: Series[]) => rows.length ? rows.reduce((sum,r) => sum+r.oi,0) : null;
  const volume = (rows: Series[]) => rows.some(r => r.volume != null) ? rows.reduce((sum,r) => sum+(r.volume ?? 0),0) : null;
  const cv = volume(call), pv = volume(put);
  const net = totals.C-totals.P;
  const unit = "Modeled USD change in delta notional per 1% "+label(view.source)+" move. Assumes long calls and short puts.";
  const zero = view.nq ? series.filter(r => r.expiry === view.nq?.session) : [];
  const sameDay = zero.length ? zero.reduce((s,r) => s+(r.side === "C" ? r.exposure : -r.exposure),0) : q?.zero?.net;
  const flips = lines.filter(l => l.id?.includes(":flip:"));
  return <div className="tm-summary">
    <div className="tm-metrics">
      {metric("Net GEX", usd(net), unit, direction(net))}
      {metric("Call GEX", usd(totals.C), unit)}
      {metric("Put GEX", usd(totals.P), "Unsigned put exposure. "+unit)}
      {metric("0DTE net", money(sameDay), "Expiring today within this selection. "+unit)}
      {metric("Regime", q?.regime ?? "—", "Research hypothesis from modeled gamma and concentration. Confidence · "+(q?.confidence ?? "unknown"))}
      {metric("Gamma flip", flips.length ? flips.map(l => <button key={l.id} onClick={() => select(l)}>{px(l.price)}</button>) : "—",
        "Modeled net gamma sign crossing on the chart price scale.", "tm-purple")}
      {metric("ATM IV", pct(model?.atm_iv), "Front expiration near-the-money paired implied volatility.")}
      {metric("25Δ skew", pct(model?.skew), "25-delta put IV minus call IV.")}
      {metric("1σ move", model?.move && q ? "±"+px(q.ratio*model.move) : "—", "Modeled one standard deviation to equity close, in futures points.")}
      {metric("Put/call OI", ratio(oi(put),oi(call)), "Daily open interest ratio on included contracts.")}
      {metric("Put/call vol", ratio(pv,cv), "Reported option volume ratio for included series with volume.")}
      {metric("Opt volume", cv != null || pv != null ? compact((cv ?? 0)+(pv ?? 0)) : "—", "Reported volume across included series. Missing rows excluded.")}
    </div>
    <div className="tm-breakdown">
      {(["C","P"] as const).map(side => <div key={side} className="tm-walls">
        <div className="tm-labels"><b>{side === "C" ? "Call walls" : "Put walls"}</b><span>Futures</span><span>GEX</span><span>Share</span></div>
        {lines.filter(l => l.id?.split(":")[1] === side).map((l,i) => {
          const s = q?.walls.find(w => w.side === side && w.rank === i+1);
          const strike = !s ? view.strikes.find(r => r.price === l.price) : undefined;
          const value = s?.exposure ?? strike?.[side];
          const share = value != null && totals[side] ? value/totals[side] : null;
          return <button key={l.id} aria-pressed={l.id === selection?.id} onPointerEnter={() => desk.hover.set(l.price)}
            onPointerLeave={() => desk.hover.set(null)} onClick={() => select(l)} title={l.detail.join(" · ")}>
            <i style={{width:pct(share), background:l.color}}/>
            <span><b className={side === "C" ? "tm-down" : "tm-up"}>#{i+1}</b> {s ? "$"+s.strike : l.id?.split(":")[2]}</span>
            <b>{px(l.price)}</b><span>{money(value)}</span><span>{pct(share)}</span>
          </button>;
        })}
      </div>)}
      <div className="tm-position">
        <div className="tm-labels">Modeled positioning · shares</div>
        {metric("Delta", compact(model?.delta_shares), "Estimated shares of directional exposure.")}
        {metric("Vanna / IV pt", compact(model?.vanna_shares), "Modeled delta change per one volatility point.")}
        {metric("Charm / day", compact(model?.charm_shares), "Modeled delta change per elapsed day.")}
        {metric("Snapshot Δ vol", compact(q?.flow?.contracts), "Change in cumulative volume. Premium and direction in Research are inferred from the last trade.")}
        {metric("Unusual", q?.flow?.unusual ?? "—", "Series with at least 100 contracts and twice daily open interest.")}
      </div>
    </div>
    {series.length ? <ExposureStrip desk={desk} view={view} select={select}/> :
      <p>Archived summary only · individual series and volume ratios require a fresh sweep.</p>}
    <p className="tm-muted">Estimated USD per 1% {label(view.source)} move · assumes long calls and short puts. OI and volume cover eligible rows. A dash means unavailable.</p>
  </div>;
}

function Research({view, desk}: Props) {
  const now = useRead(desk.now)/1000+(marketClock.synced ? 0 : view.clockOffset);
  if (view.qqq?.snapshot) return <OptionsIntelligence feed={view.qqq} data={view.qqq.snapshot} now={now}/>;
  const n = view.nq;
  if (!n?.coverage) return null;
  return <div className="tm-research"><p>{n.assumption} {n.unit} · {n.model} · {n.stage} · {n.trade_date}</p>
    <p>{n.basis_method} · {n.time_precision} · {n.mode_detail}</p>
    <p>OI age {n.oi_oldest ? age(now-n.oi_oldest) : "unknown"} · IV age {n.vol_oldest ? age(now-n.vol_oldest) : "unknown"} · {n.coverage.unknown_oi_age} rows without OI age</p>
    {Object.entries(n.coverage.excluded).map(([key,num]) => <p key={key}>{key} · {count(num)} excluded</p>)}
    {n.expiry_totals?.map(e => <p key={e.expiry}>{etDate.format(e.expiry*1000)} ET · Calls {usd(e.call)} · Puts {usd(e.put)} · Gross {usd(e.gross)}</p>)}
    <p>Native revisions supply IV, OI and modeled GEX. QQQ flow, skew, move and positioning models do not apply to this source.</p></div>;
}
function ChainTable({view,desk}: Props) {
  const [query,setQuery] = useState("");
  const [page,setPage] = useState(0);
  const data = useMemo(() => view.series.filter(r => String(r.strike).includes(query))
    .sort((a,b) => a.strike-b.strike || a.expiry.localeCompare(b.expiry)), [query,view.series]);
  const pages = Math.max(1, Math.ceil(data.length/100)), index = Math.min(page,pages-1);
  const columns = { Strike:"Original option strike", Mapped:"Futures chart price", Expiry:"Expiration date", Side:"Call or put",
    OI:"Daily open interest", Vol:"Reported daily volume", Bid:"Reported bid", Ask:"Reported ask", Last:"Reported last price",
    IV:"Implied volatility", Delta:"Option sensitivity to underlying", Gamma:"Delta change per unit of underlying",
    Theta:"Time sensitivity", Vega:"Volatility sensitivity", Rho:"Rate sensitivity", GEX:"USD exposure per 1% move", Source:"Series origin or delivery" };
  return <>
    <div className="tm-row"><input type="search" value={query} placeholder="Find strike" aria-label="Find strike"
      onChange={e => { setQuery(e.target.value); setPage(0); }}/>
      <span>{count(data.length)} eligible series</span><button disabled={!index} onClick={() => setPage(index-1)}>Previous</button>
      <span>{index+1} / {pages}</span><button disabled={index+1 >= pages} onClick={() => setPage(index+1)}>Next</button>
    </div>
    <table><thead><tr>{Object.entries(columns).map(([key, hint]) => <th title={hint} key={key}>{key}</th>)}</tr></thead>
      <tbody>{data.slice(index*100,index*100+100).map((s,i) => <tr key={i} onPointerEnter={() => desk.hover.set(s.price)}
        onPointerLeave={() => desk.hover.set(null)}>
        <td>{s.strike}</td><td>{px(s.price)}</td><td>{s.expiry}</td><td>{s.side}</td><td>{count(s.oi)}</td><td>{count(s.volume)}</td>
        <td>{px(s.bid)}</td><td>{px(s.ask)}</td><td>{px(s.last)}</td><td>{pct(s.iv)}</td>
        {[s.delta,s.gamma,s.theta,s.vega,s.rho].map((n,j) => <td key={j}>{greek(n)}</td>)}
        <td>{usd(s.exposure)}</td><td>{s.source ?? s.delivery}</td>
      </tr>)}</tbody></table>
  </>;
}
function Gex({desk,view,select}: Props) {
  const {price} = useRead(desk.quote);
  const selected = useRead(desk.selection);
  const [metric,setMetric] = useState<"gex"|"oi"|"volume">("gex");
  const [scroll, setScroll] = useState(0);
  const ref = useRef<HTMLDivElement>(null);
  const rows = useMemo(() => view.strikes.map(r => {
    const side = (s: "C" | "P") => metric === "gex" ? r[s] : r.rows.reduce((sum,row) => sum+(row.side === s ? row[metric] ?? 0 : 0),0);
    return {...r, call:side("C"), put:side("P")};
  }), [view,metric]);
  const peak = useMemo(() => rows.reduce((n,r) => Math.max(n,r.call,r.put),1),[rows]);
  const above = price == null ? -1 : rows.findIndex(r => r.price <= price);
  const mark = above === -1 ? rows.length : above;
  const height = 28;
  const center = () => { if (ref.current) ref.current.scrollTop = mark*height-ref.current.clientHeight/2; };
  const centered = useRef(false);
  useEffect(() => {
    if (!centered.current && price != null && rows.length && ref.current) {
      centered.current = true;
      ref.current.scrollTop = mark*height-ref.current.clientHeight/2;
    }
  }, [mark,price,rows.length]);
  const start = Math.max(0,Math.floor(scroll/height)-15);
  const format = metric === "gex" ? usd : count;
  return <div className="tm-column tm-gex">
    <div className="tm-row"><select aria-label="Strike metric" value={metric} onChange={e => setMetric(e.target.value as typeof metric)}>
      <option value="gex">Gamma · USD / 1%</option><option value="oi">Open interest</option>
      <option disabled={!rows.some(r => r.volume != null)} value="volume">Volume</option></select>
      <Tool title="Center current futures price" icon="center" onClick={center}>{px(price)}</Tool>
      <span className="tm-down">← Puts</span><span className="tm-up">Calls →</span>
    </div>
    {!rows.length ? <p>Strike detail needs a fresh chain.</p> : <>
      <div className="tm-strike tm-labels"><span>Strike</span><span>Futures</span><span>Puts</span><span></span><span>Calls</span>
        <span title="Call exposure less put exposure">{metric === "gex" ? "Net GEX" : "Total"}</span><span>OI</span><span>Volume</span></div>
      <div ref={ref} className="tm-scroll" onScroll={e => setScroll(e.currentTarget.scrollTop)}>
        <div style={{height:(rows.length+1)*height,position:"relative"}}>
          {price != null && <div className="tm-gex-mark" style={{top:mark*height}}>{desk.market.symbol?.split(".").at(-1)} · {px(price)}</div>}
          {rows.slice(start,start+200).map((r,i) => {
            const wall = view.lines.find(l => l.price === r.price && l.id?.includes(view.source+":"));
            const x = metric === "gex" ? r.call-r.put : r.call+r.put;
            const unknown = metric === "volume" && r.volume == null;
            return <button key={r.price} className="tm-strike" aria-pressed={selected?.price === r.price && selected.id?.startsWith(view.source+":")}
              style={{top:(start+i+(start+i >= mark ? 1 : 0))*height}} title={r.rows.map(s => s.expiry+" "+s.strike+s.side).join(" · ")}
              onPointerEnter={() => desk.hover.set(r.price)} onPointerLeave={() => desk.hover.set(null)}
              onClick={() => wall ? select(wall) : desk.selection.set(strikeLine(view,r))}>
              <span>{r.strike}</span><b>{px(r.price)}</b><span>{unknown ? "—" : format(r.put)}</span>
              <span className="tm-bars"><i style={{width:50*r.put/peak+"%"}}/><i style={{width:50*r.call/peak+"%"}}/></span>
              <span>{unknown ? "—" : format(r.call)}</span><b className={metric === "gex" ? direction(x) : ""}>{unknown ? "—" : format(x)}</b>
              <span>{count(r.oi)}</span><span>{count(r.volume)}</span>
            </button>;
          })}
        </div>
      </div></>}
  </div>;
}

const OptionsSource = memo(function OptionsSource(props: Props & {gex: boolean}) {
  const {desk, view, gex} = props;
  const [mode, set] = useState("Overview");
  const selected = useRead(desk.selection);
  const line = resolveOptionSelection(view,selected,desk.id);
  return <div className="tm-option-source tm-column">
    <div className="tm-source-head"><Status desk={desk} view={view}/>
      {!gex && view.totals && <div className="tm-segment">{["Overview","Chain","Research"].map(m => <button key={m}
        disabled={m === "Chain" && !view.series.length} aria-pressed={mode === m} onClick={() => set(m)}>{m}</button>)}</div>}
    </div>
    {line && <Selection desk={desk} selected={line}/>}
    {!view.totals && view.status === "Unavailable" && <div className="tm-empty tm-scroll">
      <strong>{label(view.source)} options unavailable for this delivery and expiration</strong>
      {view.nq?.coverage && Object.keys(view.nq.coverage.excluded).length > 0
        ? <span>{Object.entries(view.nq.coverage.excluded).map(([reason,n]) => reason+" · "+count(n)+" excluded").join(" / ")}</span>
        : <span>{view.source === "qqq" ? "Mapped levels need a synchronized QQQ sweep and futures quote." :
          "Native levels require an eligible NQ option revision with a matching delivery basis."}</span>}
    </div>}
    {view.totals && (gex ? <Gex {...props}/> : <div className="tm-scroll">
      {mode === "Overview" ? <Overview {...props}/> : mode === "Chain" ? <ChainTable {...props}/> : <Research {...props}/>}
    </div>)}
  </div>;
});

function SpyOptions({desk}: {desk: Desk}) {
  const {status, lines, spot, ratio} = useRead(desk.spy);
  const {price} = useRead(desk.quote);
  return <div className="tm-options"><div className="tm-option-source">
    <div className="tm-source-head"><div className="tm-source"><strong>SPY → MES</strong>
      <span className={lines.length ? "tm-up" : ""}>{status || "Layer off"}</span>
      <span>0DTE · Primary walls</span>
      {spot && ratio && <span>SPY midpoint ${px(spot)} × {ratio.toFixed(4)}</span>}
    </div></div>
    {lines.length ? <div className="tm-spy-walls">{lines.map(line => {
      const call = line.side === "C";
      return <div key={line.id} className="tm-metrics">
        {metric(call ? "SPY call wall" : "SPY put wall", "$"+line.strike, line.detail[0], call ? "tm-down" : "tm-up")}
        {metric("SPY Δ ($)", spot == null ? "—" : signed(line.strike-spot), "SPY strike minus SPY midpoint")}
        {metric("Est. MES", px(line.price), line.detail[1])}
        {metric("MES Δ (pts)", price == null ? "—" : signed(line.price-price), "Estimated wall minus last MES price")}
      </div>;
    })}</div> : <div className="tm-empty">{status ? "Waiting for fresh SPY walls and synchronized MES quotes." :
      "Enable SPY in the chart header to show same-day walls."}</div>}
  </div></div>;
}

export function Options({desk,select,gex}: {desk: Desk; select: Props["select"]; gex: boolean}) {
  const views = useRead(desk.options);
  useEffect(() => () => desk.hover.set(null), [desk,gex]);
  if (desk.mes) return <SpyOptions desk={desk}/>;
  return <div className="tm-options">{views.map(view => <OptionsSource key={view.source+view.scope} desk={desk} select={select} view={view} gex={gex}/>)}</div>;
}
