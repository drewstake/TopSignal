import { memo, useEffect, useLayoutEffect, useRef, type RefObject } from "react";
import { isFuturesSessionOpen } from "../bot/botCandleGaps";
import type { QqqLine } from "../bot/qqqOverlay";
import { Tool } from "./controls";
import type { Change, Layout } from "./layout";
import { count, direction, etClock, etDate, px, signed, useRead, type Desk } from "./market";

function Clock({desk}: {desk: Desk}) {
  const now = useRead(desk.now);
  const uncertainty = useRead(desk.session)?.uncertaintyMs;
  const time = etClock.format(now);
  const session = !isFuturesSessionOpen(now, desk.market.symbol) ? "Closed" :
    time >= "09:30" && time < "16:00" ? "US regular" : "Overnight";
  return <div className="tm-stat" title={uncertainty == null ? "Local clock · server offset unknown" : "Market clock ±"+Math.ceil(uncertainty)+" ms"}>
    <small>{session}{uncertainty == null || uncertainty > 1000 ? " · ~" : ""}</small><strong>{time} ET</strong></div>;
}
export function Quote({desk}: {desk: Desk}) {
  const { price, status, move } = useRead(desk.quote);
  const open = useRead(desk.session)?.open;
  const delta = open && price != null ? price-open : null;
  return <>
    <div className="tm-stat" title={status?.detail}>
      <small><i className={"tm-dot "+(status?.connection === "live" ? "tm-up" : "tm-warn")}/>{status?.label ?? "Connecting"}</small>
      <strong className="tm-price"><span key={price} className={move > 0 ? "tm-tick-up" : move < 0 ? "tm-tick-down" : ""}>{px(price)}</span></strong>
    </div>
    <div className="tm-stat" title="From the 18:00 ET session open"><small>Change</small>
      <strong className={direction(delta ?? 0)}>{delta != null && open ? signed(delta)+" ("+signed(delta/open*100)+"%)" : "—"}</strong></div>
  </>;
}
export function Spread({desk}: {desk: Desk}) {
  const { book, status } = useRead(desk.depth);
  const bid = book?.bids[0]?.[0], ask = book?.asks[0]?.[0];
  return <><div className="tm-stat" title={"Depth · "+status}><small>Bid / Ask</small>
    <strong><span className="tm-up">{px(bid)}</span> / <span className="tm-down">{px(ask)}</span></strong></div>
    <div className="tm-stat"><small>Spread</small><strong>{px(ask != null && bid != null ? ask-bid : null)}</strong></div></>;
}
export const Header = memo(function Header({desk}: {desk: Desk}) {
  const s = useRead(desk.session);
  const failed = useRead(desk.sessionError);
  const stamp = "5m bars · "+(s?.stamp ? etDate.format(s.stamp)+" ET" : "No current bars");
  const suffix = failed ? " · Stale" : s?.partial ? " · Partial" : "";
  return <>
    <Quote desk={desk}/><Spread desk={desk}/>
    <div className="tm-stat" title={stamp}><small>High / Low{suffix}</small><strong>{px(s?.range?.high)} / {px(s?.range?.low)}</strong></div>
    <div className="tm-stat" title={stamp}><small>Vol{suffix}</small><strong>{count(s?.volume)}</strong></div>
    <div className="tm-stat" title={stamp+" · Typical-price estimate from 18:00 ET · 09:30–16:00 ET estimate "+px(s?.regularVwap)+
      " · Missing buckets "+(s?.coverage.missing ?? "unknown")+" · "+(s?.coverage.calendar ?? "")}>
      <small>5m VWAP{suffix}</small><strong>{px(s?.vwap)}</strong></div>
    <Clock desk={desk}/>
  </>;
});
function center(target: RefObject<HTMLDivElement | null>) {
  const el = target.current;
  if (el?.parentElement) el.parentElement.scrollTop = el.offsetTop-(el.parentElement.clientHeight-el.clientHeight)/2;
}
function useCenter(target: RefObject<HTMLDivElement | null>, enabled: boolean, key: string) {
  useLayoutEffect(() => {
    if (!enabled || !target.current?.parentElement) return;
    center(target);
    if (typeof ResizeObserver === "undefined") return;
    const watcher = new ResizeObserver(() => center(target));
    watcher.observe(target.current.parentElement);
    return () => watcher.disconnect();
  }, [enabled, target, key]);
}
export function OrderBook({desk, layout, change}: {desk: Desk; layout: Layout; change: Change}) {
  const { book, status, changes, removed } = useRead(desk.depth);
  const middle = useRef<HTMLDivElement>(null);
  const limit = layout.depth === "all" ? undefined : Number(layout.depth);
  const bids = book?.bids.slice(0,limit) ?? [], asks = book?.asks.slice(0,limit) ?? [];
  const max = [...bids,...asks].reduce((peak,r) => Math.max(peak,r[1]),1);
  const side = (rows: [number,number][], key: "asks" | "bids") => {
    let total = 0;
    const levels = rows.map(([p,q],i) => {
      total += q;
      const delta = changes.get(key+p) ?? 0;
      return <div className={"tm-ladder-row "+(i ? "" : "best")} key={p}
        onPointerEnter={() => desk.hover.set(p)} onPointerLeave={() => desk.hover.set(null)}
        title={q+" resting · "+total+" contracts through "+px(p)}>
        <i style={{width: (q/max*100)+"%"}}/>
        <strong>{px(p)}</strong><b className={q >= max*.75 ? "heavy" : ""}>{count(q)}</b>
        <span>{count(total)}</span><span className={direction(delta)}>{delta ? (delta > 0 ? "+" : "")+delta : "·"}</span>
      </div>;
    });
    return { total, levels: key === "asks" ? levels.reverse() : levels };
  };
  const bid = side(bids,"bids"), ask = side(asks,"asks");
  const total = bid.total+ask.total;
  const imbalance = total && (status === "Observed" || status === "Incomplete") ? (bid.total-ask.total)/total*100 : null;
  const added = [...changes.values()].reduce((n,v) => n+Math.max(0,v),0);
  const pulled = [...changes.values()].reduce((n,v) => n-Math.min(0,v),removed);
  useCenter(middle, layout.center, asks.length+"-"+bids.length);
  useEffect(() => () => desk.hover.set(null), [desk]);
  return <div className="tm-column">
    <div className="tm-book-bar">
      <span className={status === "Observed" ? "tm-up" : "tm-warn"} title={desk.store.getMetaSnapshot().message ?? "Provider depth has no certified completion boundary"}>{status}</span>
      <span className="tm-deltas" title="Net size added and removed by price across all received levels since the previous 200 ms sample">
        <span className="tm-up">+{book ? added : "—"}</span> <span className="tm-down">−{book ? pulled : "—"}</span></span>
      <select value={layout.depth} aria-label="Book depth per side" onChange={e => change({depth:e.target.value})}>
        {["10","20","50","all"].map(d => <option key={d} value={d}>{d === "all" ? "All" : d}</option>)}</select>
      <button title="Auto-center spread" aria-pressed={layout.center} onClick={() => change({center:!layout.center})}>Auto</button>
      <Tool title="Recenter book" icon="center" onClick={() => center(middle)}/>
    </div>
    <div className="tm-ladder-row tm-labels"><span>Price</span><span>Size</span><span>Σ Size</span><span>Δ</span></div>
    <div className="tm-scroll tm-book" onWheel={() => { if (layout.center) change({center:false}); }}
      onTouchStart={() => { if (layout.center) change({center:false}); }} onPointerLeave={() => desk.hover.set(null)}>
      {total ? <>
        <div className="asks">{ask.levels}</div>
        <div ref={middle} className="tm-spread"><span>Spread</span><b>{asks.length && bids.length ? px(asks[0][0]-bids[0][0]) : "—"}</b>
          <span>{bids.length} × {asks.length} levels</span></div>
        <div className="bids">{bid.levels}</div>
      </> : <div className="tm-empty">{status === "Stale" ? "Waiting for fresh depth" : "No resting depth · "+status}</div>}
    </div>
    <div className="tm-balance" title="Displayed resting bids minus asks, divided by combined size">
      <div><b className="tm-up">Bid {total ? count(bid.total) : "—"}</b>
        <span>Imb {bids.length}×{asks.length} <b className={direction(imbalance ?? 0)}>{imbalance == null ? "—" : (imbalance > 0 ? "+" : "")+imbalance.toFixed(1)+"%"}</b></span>
        <b className="tm-down">Ask {total ? count(ask.total) : "—"}</b></div>
      {!!total && <div className="tm-track"><i style={{width:100*bid.total/total+"%"}}/></div>}
    </div>
  </div>;
}

export function KeyLevels({desk, select}: {desk: Desk; select: (line: QqqLine) => void}) {
  const lines = useRead(desk.lines);
  const {price, status} = useRead(desk.quote);
  const selected = useRead(desk.selection);
  const mid = useRef<HTMLDivElement>(null);
  const scroller = useRef<HTMLDivElement>(null);
  const focus = selected?.id;
  // Before the first quote, every level is rendered above the price divider.
  useCenter(mid, !focus && price != null, String(lines.length));
  useEffect(() => {
    if (focus) scroller.current?.querySelector('[aria-pressed="true"]')?.scrollIntoView({block:"nearest"});
  }, [focus]);
  useEffect(() => () => desk.hover.set(null), [desk]);
  const row = (l: QqqLine) => {
    const distance = price == null ? null : l.price-price;
    return <button key={l.id} aria-pressed={focus === l.id} className={"tm-level "+(distance != null && Math.abs(distance) <= 5 ? "near" : "")}
      onPointerEnter={() => desk.hover.set(l.badgeOnly ? null : l.price)} onPointerLeave={() => desk.hover.set(null)}
      title={[l.label,...l.detail,l.source,l.freshness].join(" · ")} onClick={() => select(l)}>
      <span><i style={{background:l.color}}/>{l.label}{l.muted && !l.label.includes("CLOSED") && <small> · {l.freshness?.split(" ·")[0]}</small>}</span>
      <b>{px(l.price)}</b><span className={direction(distance ?? 0)}>{distance == null ? "—" : signed(distance)}</span>
    </button>;
  };
  return <div className="tm-column">
    <div className="tm-level tm-labels"><span>Level</span><span>Price</span><span>Δ pts</span></div>
    <div className="tm-scroll" ref={scroller}>
      {lines.filter(l => price == null || l.price >= price).map(row)}
      <div ref={mid} className="tm-level tm-mid"><span>{status?.pricePrefix ?? "Last"} price</span><b>{px(price)}</b><span>—</span></div>
      {price != null && lines.filter(l => l.price < price).map(row)}
      {!lines.length && <div className="tm-empty">Awaiting levels</div>}
    </div>
  </div>;
}
