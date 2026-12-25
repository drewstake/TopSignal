import { useEffect, useState } from "react";
import { FootprintPanel } from "../bot/FootprintPanel";
import { SessionOrderFlowPanel } from "../bot/SessionOrderFlowPanel";
import { LiquidityHeatmapPanel } from "../bot/LiquidityHeatmapPanel";
import { marketClock } from "../bot/heatmapClock";
import { useStreamVisibility } from "../bot/useStreamVisibility";
import { isFuturesSessionOpen } from "../bot/botCandleGaps";
import { NumberField } from "./controls";
import { count, direction, etClock, flowStats, px, useRead, type Desk } from "./market";
import type { Layout, Change, Tab } from "./layout";
import { pct } from "./options";

type Props = { desk: Desk; layout: Layout; change: Change; account: number | null };
function Status({desk}: {desk: Desk}) {
  const {tape} = desk;
  useRead(tape.tick);
  const now = useRead(desk.now);
  const latest = tape.rows.at(-1);
  const age = latest ? Math.round((now-latest.at)/1000) : null;
  const state = !isFuturesSessionOpen(now,desk.market.symbol) ? "Closed" :
    tape.connection !== "connected" ? tape.connection : age == null ? "Awaiting prints" : age > 15 ? "Last print "+age+"s ago" : "Live";
  return <span title="Observed ProjectX deliveries since connection. Missing intervals are not backfilled.">
    <b className={state === "Live" ? "tm-up" : "tm-warn"}>{state}</b> · Since {etClock.format(tape.since)} ET
    {(tape.interrupted || tape.dropped > 0 || tape.limited) && <b className="tm-warn"> · Partial · {count(tape.dropped)} dropped{tape.limited && " · profile capped"}</b>}
  </span>;
}

function Tape({desk, layout, change, large = false}: Props & {large?: boolean}) {
  const {tape} = desk;
  useRead(tape.tick);
  const min = large ? Math.max(10,layout.minSize) : layout.minSize;
  const limit = large ? 25 : 250;
  const now = useRead(desk.now);
  const from = large ? now-layout.minutes*60000 : 0;
  const rows = [];
  for (let i=tape.rows.length-1; i>=0 && rows.length<limit; i--) {
    const row = tape.rows[i];
    if (row.at >= from && row.volume >= min) rows.push(row);
  }
  return <div className="tm-column">
    <div className="tm-row">
      {large ? <strong>Large prints · ≥ {min}</strong> : <>
        <NumberField label="Min size" value={min} max={10000} set={minSize => change({minSize})}/>
        <Status desk={desk}/>
      </>}
    </div>
    <div className="tm-scroll"><table className="tm-tape"><thead><tr><th>Time · ET</th><th>Price</th><th>Size</th>
      <th title="ProjectX reported type. Aggressor not independently verified.">Side · est.</th></tr></thead>
      <tbody>{rows.map(r => <tr key={r.id} onPointerEnter={() => desk.hover.set(r.price)}
        onPointerLeave={() => desk.hover.set(null)} className={r.side === "buy" ? "tm-up" : r.side === "sell" ? "tm-down" : ""}>
        <td>{etClock.format(r.at)}.{String(r.at%1000).padStart(3,"0")}</td>
        <td>{px(r.price)}</td><td><b>{count(r.volume)}</b></td><td>{r.side}</td></tr>)}</tbody>
    </table>{!rows.length && <div className="tm-empty">No matching executions</div>}</div>
  </div>;
}
function Flow(props: Props) {
  const {desk,layout,change,account} = props;
  const [recorded,set] = useState(false);
  const now = useRead(desk.now);
  const {tape} = desk;
  const {points,buy,sell,unknown,delta,lower,upper} = flowStats(tape.rows, now, layout.minutes);
  const partial = tape.missing(now-layout.minutes*60000, now) || tape.connection !== "connected";
  const peak = Math.max(1,...points.map(r => Math.max(r.buy,r.sell)));
  const amplitude = Math.max(1,...points.map(r => Math.abs(r.cvd)));
  return <div className="tm-column">
    <div className="tm-row"><button aria-pressed={!recorded} onClick={() => set(false)}>Live window</button>
      <button aria-pressed={recorded} onClick={() => set(true)}>Session archive</button>
      {!recorded && <>{[1,5,15,30].map(m => <button key={m} aria-pressed={layout.minutes === m}
        onClick={() => change({minutes:m})}>{m}m</button>)}<Status desk={desk}/>{partial && <span className="tm-warn">Partial window</span>}</>}
    </div>
    {recorded ? <div className="tm-scroll tm-recorded"><SessionOrderFlowPanel accountId={account} contractId={desk.id} enabled scope={desk.owner}/></div> :
      <div className="tm-flow"><div className="tm-column">
        <div className="tm-row"><strong title="Cumulative reported buys minus sells over the selected window" className={direction(delta)}>CVD {buy+sell ? count(delta) : "—"}</strong>
          <span className="tm-up">Buy {count(buy)}</span><span className="tm-down">Sell {count(sell)}</span>
          <span>Unknown {count(unknown)}</span><span>Buy share {pct(buy+sell ? buy/(buy+sell) : null)}</span></div>
        {buy+sell ? <svg viewBox="0 0 600 150" preserveAspectRatio="none" role="img" aria-label="Buy and sell volume with cumulative delta">
          <path d="M0 75H600" stroke="currentColor" opacity=".4"/>
          {points.map((r,i) => <g key={i}>
            <title>{etClock.format(now-(60-i)*layout.minutes*1000)+" ET · "+r.buy+" bought · "+r.sell+" sold · CVD "+r.cvd}</title>
            <rect x={i*10} y={75-70*r.buy/peak} width="8" height={70*r.buy/peak} fill="var(--up)" opacity=".5"/>
            <rect x={i*10} y="75" width="8" height={70*r.sell/peak} fill="var(--down)" opacity=".5"/>
          </g>)}
          <polyline points={points.map((p,i) => (i*10+4)+","+(75-p.cvd*70/amplitude)).join(" ")} stroke="currentColor"
            strokeWidth="2" vectorEffect="non-scaling-stroke" fill="none"/>
        </svg> : <div className="tm-empty">No classified trades in window</div>}
        <p>Observed delta range {count(lower)} to {count(upper)} including unknown sides.
          {partial && <strong className="tm-warn"> Missing prints · total delta unbounded.</strong>}
          {" "}Bars show {layout.minutes}s volume · line shows CVD (±{count(amplitude)}).</p>
      </div><Tape {...props} large/></div>}
  </div>;
}
function Profile({desk}: {desk: Desk}) {
  const p = useRead(desk.tape.distribution);
  return <div className="tm-column"><div className="tm-row"><Status desk={desk}/>
    {p && <><strong title="Most traded price in the observed distribution">POC {px(p.poc.price)}</strong>
      <span title="Expand from POC toward the larger neighboring volume until at least 70% is covered">
        Value area {px(p.low)} – {px(p.high)} · {pct(p.covered/p.total)}</span><span>{count(p.total)} contracts</span></>}</div>
    <div className="tm-scroll">{p ? [...p.rows].reverse().map(r => <div className="tm-bin" key={r.price}
      onPointerEnter={() => desk.hover.set(r.price)} onPointerLeave={() => desk.hover.set(null)}
      title={"Buy "+r.buy+" · Sell "+r.sell+" · Unknown "+(r.volume-r.buy-r.sell)}>
      <b>{px(r.price)}</b><span>{r.price === p.poc.price ? "POC" : r.price === p.low ? "VAL" : r.price === p.high ? "VAH" : ""}</span>
      <div style={{width: pct(r.volume/p.poc.volume), opacity:r.price >= p.low && r.price <= p.high ? 1 : .5}}>
        <i style={{width:pct(r.buy/r.volume)}}/><i style={{width:pct(r.sell/r.volume)}}/></div>
      <span>{count(r.volume)}</span></div>) : <div className="tm-empty">Waiting for observed executions</div>}</div>
  </div>;
}
function Footprint({desk}: {desk: Desk}) {
  const now = useRead(desk.now);
  const streams = useStreamVisibility();
  const [minutes,set] = useState(1);
  return <div className="tm-scroll">
    <div className="tm-row">{[1,5,15].map(m => <button key={m} aria-pressed={m === minutes} onClick={() => set(m)}>{m}m</button>)}
      <Status desk={desk}/></div>
    <FootprintPanel key={minutes} contract={desk.id} label={minutes+"m"} intervalMs={minutes*60000} active streamsEnabled={streams}
      marketOpen={isFuturesSessionOpen(now,desk.market.symbol)} tradeStream={desk.tape.footprint}/>
  </div>;
}
export function MarketAnalytics({tab,...props}: Props & {tab: Tab}) {
  const {desk,account} = props;
  useEffect(() => () => desk.hover.set(null), [desk,tab]);
  if (tab === "Footprint") return <Footprint desk={desk}/>;
  if (tab === "Heatmap") return <div className="tm-scroll"><LiquidityHeatmapPanel clock={marketClock} store={desk.store} contractId={desk.id}
    tradeStream={desk.tape.subscribe} symbol={desk.market.symbol} accountId={account} tickSize={desk.market.tick_size}
    settingsKey={"topsignal.terminal.heatmap."+desk.owner}/></div>;
  if (tab === "Order Flow") return <Flow {...props}/>;
  if (tab === "Volume Profile") return <Profile desk={desk}/>;
  return <Tape {...props}/>;
}
