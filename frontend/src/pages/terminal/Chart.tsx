import { memo, useCallback, useEffect, useState } from "react";
import type { MouseEventParams, Time } from "lightweight-charts";
import { BotSignalChart, type ChartWorkspace } from "../bot/BotSignalChart";
import { readBotChartThemeColors } from "../bot/botChartTheme";
import { returnToLive, type QqqLine } from "../bot/qqqOverlay";
import { APP_THEME_CHANGED_EVENT } from "../../lib/theme";
import { NumberField, Popup, Tool } from "./controls";
import { layers, type Change, type Layer, type Layout } from "./layout";
import { px, signed, useRead, type Desk } from "./market";
import { resolveOptionSelection, showLine } from "./options";

type Handles = Parameters<ChartWorkspace["connect"]>;
type Select = (line: QqqLine) => void;

function CacheLegend({desk}: {desk: Desk}) {
  const {resting, status} = useRead(desk.depth);
  const now = useRead(desk.now);
  let oldest = Infinity;
  if (resting) for (const side of [resting.bids, resting.asks]) {
    for (const [, , stamp, live] of side) if (!live) oldest = Math.min(oldest, stamp);
  }
  if (!Number.isFinite(oldest)) return null;
  const age = Math.max(0, Math.ceil((now-oldest)/1000));
  return <span className="tm-depth-key" title={"Oldest cached observation " + new Date(oldest).toISOString()}>
    {status} · <span>Faded depth · Cached</span> up to {age >= 120 ? Math.ceil(age/60)+"m" : age+"s"}
  </span>;
}

function ChartWarning({desk, layout}: {desk: Desk; layout: Layout}) {
  const { warning } = useRead(desk.quote);
  const price = useRead(desk.hover);
  const views = useRead(desk.options);
  const spy = useRead(desk.spy);
  const context = useRead(desk.context);
  const ndx = context.options?.NDX;
  const note = views.filter(v => v.status !== "Live").map(v => v.source.toUpperCase()+" · "+v.status).join("   ");
  return <div className="tm-chart-note">
    {layout.flags.resting && layout.cachedDepth && <CacheLegend desk={desk}/>}
    {warning && <span className="tm-warn" title={warning}>{warning.includes("Stale")
      ? warning.includes("fallback") ? "Stale candles · cached" : "Stale candles" : "Check candle coverage"}</span>}
    {note && <span>{note}</span>}
    {desk.mes && spy.status && spy.status !== "Live" && <span>SPY · {spy.status}</span>}
    {!desk.mes && (layout.flags.ndx || layout.flags.sweeps) && (context.status !== "Active" ?
      <span>Context · {context.status}</span> : layout.flags.ndx && ndx?.basis == null &&
      <span>NDX · {ndx?.status === "live" ? "No basis" : ndx?.status ?? "Waiting"}</span>)}
    {price != null && <strong>↕ {px(price)}</strong>}
  </div>;
}

function Settings({layout: l, change, desk}: {layout: Layout; change: Change; desk: Desk}) {
  const {mes, paired} = desk;
  return <Popup title="Layers & appearance" icon="layers" caption="Layers">
    <div className="tm-checks">{(Object.keys(layers) as Layer[]).map(k =>
      (paired && k === "profile") || (k === "sweeps" && !desk.id.includes(".MNQ.")) ||
      (mes && ["qqq","ndx","overlaps","secondary","flip","clusters","move","weighted"].includes(k)) ? null : <label key={k}>
      <input type="checkbox" checked={l.flags[k]} onChange={() => change({flags: {...l.flags, [k]: !l.flags[k]}})}/>
      {k === "spy" && !mes ? "SPY confirmation" : layers[k]}</label>)}</div>
    <div className="tm-row">
      {!mes && <label>Walls per side<select value={l.count} onChange={e => change({ count: Number(e.target.value) })}>
        {[1,2,3,4,5].map(n => <option key={n}>{n}</option>)}</select></label>}
      <NumberField label="Fast" value={l.fast} max={500} set={fast => change({fast})}/>
      <NumberField label="Slow" value={l.slow} max={500} set={slow => change({slow})}/>
    </div>
    <div className="tm-row tm-cache-settings">
      <label><input type="checkbox" checked={l.cachedDepth} onChange={() => change({cachedDepth:!l.cachedDepth})}/>
        Cached liquidity</label>
      <label>Opacity<input type="range" aria-label="Cached liquidity opacity" min={15} max={75} step={1}
        disabled={!l.cachedDepth} value={l.cachedOpacity} onChange={e => change({cachedOpacity:Number(e.target.value)})}/>
        {l.cachedOpacity}%</label>
    </div>
    <p>Depth shows bids in green and asks in red. Faded, inset bars show the last size seen before a level left live coverage.
      Orders may have changed or been canceled. Hover for size, status and time. The cache resets at 18:00 ET.
      Liquidity levels mark the largest live bid and ask.</p>
    {!mes && <p>NDX lines use a synchronized futures basis. “Est.” marks an index estimate from same-day options. ◆ marks a QQQ or NQ level within five points. These are modeled levels.</p>}
    <p>{mes ? "Dashed SPY lines show the primary 0DTE walls at estimated MES prices." :
      "SPY confirmation shows the latest reclaim or rejection on SPY itself for up to 10 seconds. Wall zones extend halfway to neighboring strikes."} Hover for details. VWAP estimates use volume-weighted typical prices. The line uses loaded chart bars at the selected timeframe. The 5m session label resets at 18:00 ET. Hover the header for regular hours.{!paired && " Volume profile uses observed trades since connection."}</p>
  </Popup>;
}

function Measure({handles, frame}: {handles: Handles | null; frame: string}) {
  const [active,set] = useState(false);
  const [text, write] = useState("");
  useEffect(() => {
    if (!handles || !active) return;
    const [chart, series, overlay] = handles;
    let start: {p: number; t: number} | null = null;
    let line: ReturnType<typeof series.createPriceLine> | null = null;
    let done = false;
    const select = overlay.onSelect;
    overlay.setSelect();
    function handle(event: MouseEventParams<Time>, click: boolean) {
      if (event.paneIndex || !event.point || typeof event.time !== "number") return;
      const raw = series.coordinateToPrice(event.point.y);
      if (raw == null) return;
      const p = Math.round(raw*4)/4, t = event.time;
      if (!start || done) {
        if (!click) return;
        if (line) series.removePriceLine(line);
        line = series.createPriceLine({ price:p, color:"#e4b364", lineWidth:1, title:"Start" });
        start = {p,t};
        done = false;
        write("Choose end");
      } else {
        const mins = Math.abs(t-start.t)/60;
        write(signed(p-start.p)+" pts · "+signed(100*(p-start.p)/start.p)+"% · "+Math.floor(mins/60)+"h "+mins%60+"m");
        done = click;
      }
    }
    const click = (e: MouseEventParams<Time>) => handle(e,true);
    const move = (e: MouseEventParams<Time>) => handle(e,false);
    const escape = (e: KeyboardEvent) => { if (e.key === "Escape") set(false); };
    chart.subscribeClick(click);
    chart.subscribeCrosshairMove(move);
    window.addEventListener("keydown", escape);
    return () => {
      overlay.setSelect(select);
      chart.unsubscribeClick(click);
      chart.unsubscribeCrosshairMove(move);
      window.removeEventListener("keydown", escape);
      if (line) series.removePriceLine(line);
    };
  }, [active, handles, frame]);
  return <>
    <Tool icon="measure" title="Measure price and elapsed time · click two candles" aria-pressed={active}
      onClick={() => { set(!active); write(""); }}/>
    {active && <output>{text || "Choose start"}</output>}
  </>;
}

function reveal([, series]: Handles, price: number) {
  const scale = series.priceScale(), range = scale.getVisibleRange();
  if (!range || (price > range.from && price < range.to)) return;
  const min = Math.min(range.from, price), max = Math.max(range.to, price);
  const pad = Math.max((max-min)*.08, 1);
  scale.setAutoScale(false);
  scale.setVisibleRange({ from: min-pad, to: max+pad });
}

function DepthToggle({desk, layout, change}: {desk: Desk; layout: Layout; change: Change}) {
  const {book, status} = useRead(desk.depth);
  const enabled = layout.flags.resting;
  return <Tool icon="book" title="Resting orders" aria-pressed={enabled}
    onClick={() => change({flags:{...layout.flags, resting:!enabled}})}>
    Depth{enabled && !book && <span className="tm-warn"> · {status}</span>}
  </Tool>;
}

function ChartTools({handles, layout, change, desk}: {handles: Handles | null; layout: Layout; change: Change; desk: Desk}) {
  const live = useCallback(() => {
    if (!handles) return;
    desk.selection.set(null);
    handles[1].priceScale().setAutoScale(true);
    returnToLive(handles[0].timeScale(), layout.flags.resting);
  }, [handles,desk,layout.flags.resting]);
  useEffect(() => {
    const key = (e: KeyboardEvent) => {
      if (e.key.toLowerCase() === "l" && !e.ctrlKey && !e.metaKey && !e.altKey &&
        !(e.target as HTMLElement)?.closest("input,select,textarea,dialog")) live();
    };
    window.addEventListener("keydown", key);
    return () => window.removeEventListener("keydown", key);
  }, [live]);
  return <div className="tm-tool-row">
    <Measure handles={handles} frame={layout.frame}/>
    <DepthToggle desk={desk} layout={layout} change={change}/>
    <Settings layout={layout} change={change} desk={desk}/>
    <Tool icon="live" title="Return to live · L" onClick={live}>Live</Tool>
  </div>;
}

export const Chart = memo(function Chart({desk, layout, change, select}: {
  desk: Desk; layout: Layout; change: Change; select: Select;
}) {
  const [handles, setHandles] = useState<Handles | null>(null);
  const connect = useCallback<ChartWorkspace["connect"]>((chart, series, overlay) => {
    overlay.setSelect(select);
    setHandles([chart, series, overlay]);
    return () => { overlay.setSelect(); };
  }, [select]);
  useEffect(() => {
    if (!handles) return;
    const [chart, series, overlay] = handles;
    let colors = readBotChartThemeColors();
    const depth = () => {
      const {book, resting} = desk.depth.get();
      const valid = layout.flags.resting && book?.contractId === desk.id && book.bids[0]?.[0] < book.asks[0]?.[0];
      const display = resting ? {...resting, cachedOpacity:layout.cachedDepth ? layout.cachedOpacity/100 : 0} : book;
      overlay.setDepth(valid ? display : null, desk.market.tick_size ?? .25, colors);
    };
    const paint = () => {
      chart.applyOptions({ grid: { vertLines: { visible: layout.flags.grid }, horzLines: { visible: layout.flags.grid } } });
      series.applyOptions({ upColor: layout.flags.hollow ? "transparent" : colors.positive });
      depth();
    };
    paint();
    const theme = () => { colors = readBotChartThemeColors(); paint(); };
    const stop = layout.flags.resting && desk.depth.subscribe(depth);
    window.addEventListener(APP_THEME_CHANGED_EVENT, theme);
    return () => {
      if (stop) stop();
      window.removeEventListener(APP_THEME_CHANGED_EVENT, theme);
    };
  }, [desk, handles, layout.flags, layout.cachedDepth, layout.cachedOpacity]);
  useEffect(() => {
    if (!handles) return;
    const overlay = handles[2];
    const update = () => {
      const hover = desk.hover.get();
      const selection = desk.selection.get();
      const lines = desk.lines.get();
      const option = desk.options.get().find(v=>selection?.id?.startsWith(v.source+":"));
      const selected = option ? resolveOptionSelection(option,selection,desk.id) :
        selection && lines.find(l => l.id === selection.id);
      const list = lines.filter(l => showLine(l,layout) && l !== selected).map(l => layout.flags.weighted ? l : { ...l, width: undefined });
      list.sort((a,b) => Number(a.secondary)-Number(b.secondary));
      if (selected && (!selected.badgeOnly || showLine(selected, layout))) list.unshift({ ...selected, selected: true });
      if (hover != null) list.unshift({ id:"hover", price:hover, color:"#83c9ff", selected:true, label:"↕",
        secondary:false, dashed:true, muted:false, clockOffset:0, detail:[], quoted:Date.now()/1000 });
      overlay.update(list);
    };
    const profile = () => {
      const p = desk.tape.distribution.get();
      overlay.setProfile(layout.flags.profile && p ? p.rows.map(r => ({price:r.price, fraction:r.volume/p.poc.volume, poc:r === p.poc})) : []);
      update();
    };
    const price = () => overlay.setReference(desk.quote.get().price);
    price();
    profile();
    let lastSelection = desk.selection.get()?.id;
    const stops = [desk.lines.subscribe(update), desk.hover.subscribe(update), desk.quote.subscribe(price),
      desk.tape.distribution.subscribe(profile), desk.selection.subscribe(() => {
        const line = desk.selection.get();
        const source = desk.options.get().find(v=>line?.id?.startsWith(v.source+":"));
        const resolved = source ? resolveOptionSelection(source,line,desk.id) : line;
        if (resolved && (!source || resolved.id !== lastSelection)) reveal(handles, resolved.price);
        lastSelection = resolved?.id;
        update();
      })];
    return () => stops.forEach(stop => stop());
  }, [desk,layout,handles]);
  const {volume,vwap,averages,ema,resting} = layout.flags;
  return <div className={resting ? "tm-chart tm-resting" : "tm-chart"}>
    <BotSignalChart bot={null} activity={null} lastEvaluation={null} refreshToken={0} authenticatedCacheScope={desk.owner}
      market={desk.market} workspace={{ connect, quote: desk.publish, frame: layout.frame, changeFrame: frame => change({frame}),
        volume, vwap, averages, ema, resting, fast:layout.fast, slow:layout.slow,
        toolbar: <ChartTools handles={handles} desk={desk} layout={layout} change={change}/> }}/>
    <ChartWarning desk={desk} layout={layout}/>
  </div>;
});
