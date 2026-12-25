import { useCallback, useEffect, useMemo, useRef, useState, type CSSProperties, type PointerEvent, type ReactNode } from "react";
import { useOutletContext } from "react-router-dom";
import type { AppShellOutletContext } from "../../app/AppShell";
import { DecisionStrip } from "./DecisionStrip";
import { synchronized } from "./pairedReturns";
import { useDemoMode } from "../../lib/demoMode";
import { localSessionSync } from "../../lib/localAuth";
import type { ProjectXContract } from "../../lib/types";
import { useProjectXChartConnection } from "../bot/useProjectXChartConnection";
import type { BotChartMarket } from "../bot/botChartData";
import type { QqqLine } from "../bot/qqqOverlay";
import { Chart } from "./Chart";
import { Glyph, Popup, Tool } from "./controls";
import { MarketAnalytics } from "./Flow";
import { Header, KeyLevels, OrderBook, Quote, Spread } from "./MarketPanels";
import { Options, OptionControls } from "./OptionsPanel";
import { clamp, grid, loadLayouts, overview, panels, presets, tabs, updatePair, type Change, type Layout, type Panel } from "./layout";
import { createDesk, px, useMarket, useRead, type Desk } from "./market";
import { showLine, useLevels, useOptions } from "./options";
import { useSpy } from "./spy";
import { useContextFeed } from "./context";
import { ContextPanel } from "./ContextPanel";
import "./terminal.css";

function Divider({label, at, min, max, apply, area, vertical, top}: {
  label: string; at: number; min: number; max: number; apply: (n: number) => void; area: string; vertical?: boolean; top?: number;
}) {
  function move(event: PointerEvent<HTMLDivElement>) {
    const target = event.currentTarget;
    if (!target.hasPointerCapture(event.pointerId)) return;
    const rect = target.parentElement!.getBoundingClientRect();
    const fraction = vertical ? (event.clientX-rect.left)/rect.width : (event.clientY-rect.top)/rect.height*100/(top ?? 100);
    apply(clamp(Math.round(fraction*100), min, max));
  }
  return <div role="separator" aria-label={label} tabIndex={0} aria-valuenow={at} aria-valuemin={min} aria-valuemax={max}
    aria-orientation={vertical ? "vertical" : "horizontal"} style={{gridArea:area}} className="tm-divider"
    onPointerDown={e => e.currentTarget.setPointerCapture(e.pointerId)} onPointerMove={move} onKeyDown={e => {
      const delta = e.key === (vertical ? "ArrowRight" : "ArrowDown") ? 2 : e.key === (vertical ? "ArrowLeft" : "ArrowUp") ? -2 : 0;
      if (delta) { e.preventDefault(); apply(clamp(at+delta,min,max)); }
    }}/>;
}
type Saved = ReturnType<typeof loadLayouts>;
function WorkspaceControls({layout, saved, change, save, remove}: {
  layout: Layout; saved: Layout[]; change: Change; save: (name: string) => void; remove: (name: string) => void;
}) {
  return <div className="tm-workspace-tools">
    <Popup icon="layout" title="Workspace layouts" caption={layout.name}>
      <div className="tm-layouts">{[...presets,...saved].map(p => <div key={p.name}>
        <button aria-pressed={p.name === layout.name} onClick={e => {change(p); e.currentTarget.closest("dialog")?.close();}}>{p.name}</button>
        {saved.includes(p) && <Tool icon="close" title={"Delete "+p.name} onClick={() => remove(p.name)}/>}
      </div>)}</div>
      <form className="tm-row" onSubmit={e => {
        e.preventDefault();
        const input = e.currentTarget.elements.namedItem("name") as HTMLInputElement;
        const name = input.value.trim();
        if (!name || presets.some(p => p.name === name)) { input.setCustomValidity("Choose a new name."); input.reportValidity(); return; }
        if (saved.length >= 20 && !saved.some(p => p.name === name)) { input.setCustomValidity("Remove a saved layout first."); input.reportValidity(); return; }
        save(name);
        input.value = "";
        e.currentTarget.closest("dialog")?.close();
      }}>
        <input name="name" placeholder="Layout name" aria-label="Layout name" required maxLength={40} onInput={e => e.currentTarget.setCustomValidity("")}/>
        <button type="submit"><Glyph name="save"/> Save layout</button>
      </form>
      <p>Changes save automatically on this device. Save under the same name to update a custom layout. Drag a panel grip onto another header to swap.</p>
    </Popup>
    <Tool icon="reset" title="Reset layout" onClick={() => change(overview)}/>
    <Popup icon="keys" title="Keyboard shortcuts">
      <p>L returns to live · M maximizes the chart · Esc restores the workspace · 1–8 switch analytics tabs.</p>
      <p>Focus the chart to use ← and → to inspect bars, Home to fit history, End for the latest bar and F to fit the price scale. Focus a divider and use the arrow keys to resize.</p>
    </Popup>
  </div>;
}
function Pane({panel, title, children, layout, change, area, header, visible}: {
  panel: Panel; title: string; children: ReactNode; layout: Layout; change: Change; area: string; header?: ReactNode; visible: boolean;
}) {
  const [over, set] = useState(false);
  const pane = useRef<HTMLElement>(null);
  const [full, setFull] = useState(false);
  useEffect(() => {
    const sync = () => setFull(document.fullscreenElement === pane.current);
    document.addEventListener("fullscreenchange",sync);
    return () => document.removeEventListener("fullscreenchange",sync);
  }, []);
  const max = layout.max === panel;
  const toggle = () => change({max:max ? null : panel});
  const swap = (from: Panel) => {
    if (panels.includes(from)) change({order:layout.order.map(p => p === panel ? from : p === from ? panel : p)});
  };
  const rest = panels.filter(p => p !== panel && !layout.hidden.includes(p));
  return <section ref={pane} className="tm-pane" aria-label={title} hidden={!visible} style={{ gridArea:area }} data-over={over || undefined}>
    <header className="tm-pane-head" onDoubleClick={e => { if (!(e.target as HTMLElement).closest("button,select,input")) toggle(); }}
      onDragOver={e => {e.preventDefault(); set(true);}} onDragLeave={() => set(false)}
      onDrop={e => {e.preventDefault(); set(false); swap(e.dataTransfer.getData("text/plain") as Panel);}}>
      <span className="tm-grip" title="Drag to another panel header to swap" draggable
        onDragStart={e => { e.dataTransfer.setData("text/plain",panel); e.dataTransfer.effectAllowed = "move"; }}><Glyph name="grip"/></span>
      {panel !== "Analytics" && <h2><Glyph name={panel === "Chart" ? "chart" : panel === "Order book" ? "book" : "levels"}/>{title}</h2>}
      {header}
      <div className="tm-pane-actions">
        {!full && rest.length > 0 && <Tool title={"Collapse "+title} icon="hide" onClick={() => change({hidden:[...layout.hidden,panel],max:null})}/>}
        {!full && <Tool icon={max ? "restore" : "maximize"} title={(max ? "Restore " : "Maximize ")+title} onClick={toggle}/>}
        {panel === "Chart" && document.fullscreenEnabled && <Tool icon="screen" title={full ? "Exit fullscreen" : "Fullscreen chart"}
          onClick={() => { if (full) void document.exitFullscreen(); else void pane.current?.requestFullscreen().catch(toggle); }}/>}
      </div>
    </header>
    <div className="tm-body">{children}</div>
  </section>;
}

function SpyToggle({desk, enabled, toggle}: {desk: Desk; enabled: boolean; toggle: () => void}) {
  const {signal, status} = useRead(desk.spy);
  const reclaim = signal?.direction === "reclaim";
  const side = signal?.side === "both" ? "Call + put" : signal?.side === "C" ? "Call" : "Put";
  const text = signal ? side+" $"+signal.strike+(reclaim ? " reclaimed" : " rejected")
    : status === "Live" ? "No recent reaction" : status;
  return <button aria-label={desk.mes ? "SPY walls" : "SPY observations"} aria-pressed={enabled} onClick={toggle}
    title={desk.mes ? "SPY 0DTE walls · estimated MES prices" :
      "Uncalibrated · "+text+" · SPY 0DTE · 5¢ return after a touch in the last 10 seconds"}>
    SPY{!desk.mes && enabled && <span> · {status}</span>}
  </button>;
}

function WallPrices({desk, layout, select}: {desk: Desk; layout: Layout; select: (line: QqqLine) => void}) {
  const lines = useRead(desk.lines);
  const current = useRead(desk.selection);
  const source = desk.mes ? "spy" : "qqq";
  return <div className="tm-wall-prices">{(["C","P"] as const).map(side => {
    const line = lines.find(l => !l.secondary && l.id?.startsWith(source+":"+side+":") && showLine(l,layout));
    if (!line) return null;
    return <button key={side} disabled={line.muted} aria-pressed={line.id === current?.id}
      title={[line.label, ...line.detail, "Click to show level"].join(" · ")} onClick={() => select(line)}>
      <span className={side === "C" ? "tm-down" : "tm-up"}>{side === "C" ? "Call" : "Put"}</span>
      <b>{px(line.price)}</b>{line.muted && <small> · {line.freshness?.split(" ·")[0]}</small>}
    </button>;
  })}</div>;
}

function PairReturns({desks}:{desks:Desk[]}) {
  const pair = synchronized(useRead(desks[0].lastReturn),useRead(desks[1].lastReturn),useRead(desks[0].now));
  return <span title="Last completed five minutes · same delivery month · press L to return to live">
    {pair ? "5m · MNQ "+pair.mnq.toFixed(3)+"% · MES "+pair.mes.toFixed(3)+"%" : "5m returns unavailable"}
  </span>;
}

function PairSide({contract, desk, layout, change}: {
  contract: ProjectXContract; desk: Desk; layout: Layout; change: Change;
}) {
  useMarket(desk);
  useOptions(desk, "qqq", "auto", false);
  useContextFeed(desk,layout);
  useSpy(desk, layout.flags.spy);
  useLevels(desk, layout);
  const select = useCallback((line: QqqLine) => {
    if (line.id !== "hover") desk.selection.set({...line});
  }, [desk]);
  useEffect(() => {
    function clear(event: KeyboardEvent) {
      if (event.key === "Escape") desk.selection.set(null);
    }
    window.addEventListener("keydown", clear);
    return () => window.removeEventListener("keydown", clear);
  }, [desk]);
  return <section className="tm-pane tm-pair-side" aria-label={desk.mes ? "MES chart" : "MNQ chart"}>
    <header className="tm-pair-quote">
      <div className="tm-stat"><small>{desk.mes ? "S&P 500" : "Nasdaq-100"}</small><strong>{contract.name}</strong></div>
      <Quote desk={desk}/><Spread desk={desk}/>
    </header>
    <DecisionStrip desk={desk} frame={layout.frame}/>
    <div className="tm-quick tm-pair-walls">
      {!desk.mes && <button aria-pressed={layout.flags.qqq} aria-label="QQQ walls"
        onClick={() => change({flags:{...layout.flags,qqq:!layout.flags.qqq}})}>QQQ</button>}
      <SpyToggle desk={desk} enabled={layout.flags.spy} toggle={() => change({flags:{...layout.flags,spy:!layout.flags.spy}})}/>
      <WallPrices desk={desk} layout={layout} select={select}/>
    </div>
    <Chart desk={desk} layout={layout} change={change} select={select}/>
  </section>;
}

function Workspace({market, owner, state, update, contracts, canPair}: {
  canPair: boolean;
  market: BotChartMarket; owner: string; state: Saved; update: (fn: (s: Saved) => Saved) => void; contracts: ProjectXContract[];
}) {
  const { selectedAccountId: account } = useOutletContext<AppShellOutletContext>();
  const desk = useMemo(() => createDesk(market, owner),[market,owner]);
  const layout = state.current, tab = desk.mes && (layout.tab === "GEX" || layout.tab === "Context") ? "Options" : layout.tab;
  const change = useCallback<Change>(patch => update(s => ({...s,current:{...s.current,...patch}})), [update]);
  const select = useCallback((line: QqqLine) => {
    if (line.id === "hover") return;
    const option = !line.id?.startsWith("market:") && !line.id?.startsWith("spy:");
    const context = line.id?.startsWith("ndx:") || line.id?.startsWith("mnq:sweeps:");
    desk.selection.set({...line});
    update(s => ({...s,current:{ ...s.current, max:null,
      hidden:s.current.hidden.filter(p => p !== "Chart" && (!option || p !== "Analytics")),
      ...(context ? {tab:"Context"} : option && s.current.tab !== "GEX" && {tab:"Options"}) }}));
  }, [desk,update]);
  useMarket(desk);
  const g = grid(layout);
  const detail = g.visible[layout.order.indexOf("Analytics")] && (tab === "Options" || tab === "GEX");
  useOptions(desk, layout.source, layout.scope, detail);
  useContextFeed(desk,layout);
  useSpy(desk, layout.flags.spy);
  useLevels(desk,layout);
  useEffect(() => {
    const key = (event: KeyboardEvent) => {
      if (event.metaKey || event.ctrlKey || event.altKey || event.repeat ||
        (event.target as HTMLElement)?.closest("input,textarea,select,dialog,[contenteditable=true]")) return;
      if (event.key === "Escape") { desk.selection.set(null); change({max:null}); }
      if (event.key.toLowerCase() === "m") change({max:layout.max === "Chart" ? null : "Chart", hidden:layout.hidden.filter(p => p !== "Chart")});
      if (/^[1-8]$/.test(event.key)) change({tab:tabs[Number(event.key)-1],max:null,hidden:layout.hidden.filter(p => p !== "Analytics")});
    };
    window.addEventListener("keydown", key);
    return () => window.removeEventListener("keydown", key);
  }, [change,desk,layout.hidden,layout.max]);
  const props = {desk,layout,change,account};
  const names: Record<Panel,string> = {Chart:"Chart", "Order book":layout.flow ? "Time & Sales" : "Order book",
    "Key levels":layout.flow ? "Footprint" : "Key levels", Analytics:"Analytics"};
  const tools = <div className="tm-quick">
    <Tool icon="pair" title={canPair ? "MNQ + MES" : "MNQ + MES requires both active contracts"}
      disabled={!canPair} onClick={() => update(s => ({...s,paired:true}))}>MNQ + MES</Tool>
    {!desk.mes && layout.source !== "nq" && <button aria-pressed={layout.flags.qqq} aria-label="QQQ walls"
      title="QQQ walls · selected expiration scope" onClick={() => change({flags:{...layout.flags,qqq:!layout.flags.qqq}})}>QQQ</button>}
    <SpyToggle desk={desk} enabled={layout.flags.spy} toggle={() => change({flags:{...layout.flags,spy:!layout.flags.spy}})}/>
    {(["calls","puts","flip","liquidity"] as const).map((key,i) => desk.mes && key === "flip" ? null :
    <button key={key} aria-pressed={layout.flags[key]} onClick={() => change({flags:{...layout.flags,[key]:!layout.flags[key]}})}>
      <i style={{background:["#ff727e","#37d9a0","#be94ff","#5caaff"][i]}}/>{["Calls","Puts","Flip","Liquidity"][i]}</button>)}</div>;
  const analytics = <><div className="tm-tabs" role="tablist" aria-label="Analytics views">
    {tabs.map((name,i) => desk.mes && (name === "GEX" || name === "Context") ? null : <button role="tab" key={name} title={name+" · "+(i+1)} aria-selected={tab === name}
      onClick={() => change({tab:name})}>{name}</button>)}</div>
    {!desk.mes && (tab === "Options" || tab === "GEX") && <OptionControls {...props}/>}</>;
  return <div className="tm" aria-label="Terminal">
    <div className="tm-header">
      <div className="tm-symbol">
        <small>ProjectX</small>
        <select aria-label="Active contract" value={desk.id} onChange={e => {
          const instrument = e.target.value;
          update(s => ({...s,instrument}));
        }}>
          {contracts.map(c => <option key={c.id} value={c.id}>{c.name}{c.active_contract ? "" : " · inactive"}</option>)}
        </select>
      </div>
      <div className="tm-quote"><Header desk={desk}/></div>
      <WorkspaceControls layout={layout} saved={state.saved} change={change}
        save={name => update(s => ({...s,current:{...s.current,name},saved:[...s.saved.filter(l => l.name !== name),{...s.current,name}]}))}
        remove={name => update(s => ({...s,saved:s.saved.filter(l => l.name !== name)}))}/>
    </div>
    <DecisionStrip desk={desk} frame={layout.frame}/>
    {layout.hidden.length > 0 && <div className="tm-collapsed">{layout.hidden.map(p => <button key={p}
      onClick={() => change({hidden:layout.hidden.filter(other => other !== p),max:null})}>＋ Show {names[p]}</button>)}</div>}
    <div className="tm-grid" style={g.style as CSSProperties}>
      {panels.map(panel => {
        const index = layout.order.indexOf(panel);
        const visible = g.visible[index];
        return <Pane key={panel} panel={panel} title={names[panel]} area={g.areas[index]} layout={layout} change={change}
          header={panel === "Chart" ? tools : panel === "Analytics" ? analytics : null} visible={visible}>
          {panel === "Chart" ? <Chart {...props} select={select}/> : !visible ? null :
            panel === "Order book" ? layout.flow ? <MarketAnalytics {...props} tab="Time & Sales"/> : <OrderBook {...props}/> :
            panel === "Key levels" ? layout.flow ? <MarketAnalytics {...props} tab="Footprint"/> : <KeyLevels {...props} select={select}/> :
            tab === "Context" ? <ContextPanel {...props}/> :
            tab === "Options" || tab === "GEX" ? <Options desk={desk} select={select} gex={tab === "GEX"}/> : <MarketAnalytics {...props} tab={tab}/>}
        </Pane>;
      })}
      {g.across && <Divider label="Chart width" vertical at={layout.width} min={35} max={85} apply={width => change({width})} area="1 / 2 / 4 / 3"/>}
      {g.down && <Divider label="Analytics height" at={layout.height} min={32} max={84} apply={height => change({height})} area="4 / 1 / 5 / 4"/>}
      {g.side && <Divider label="Book height" at={layout.split} min={20} max={80} top={g.down ? layout.height : 100}
        apply={split => change({split})} area="2 / 3 / 3 / 4"/>}
    </div>
  </div>;
}

function Preferences({connection, contracts}: {connection: {scope:string;market:BotChartMarket}; contracts: ProjectXContract[]}) {
  // Local sessions use opaque tokens which rotate across sign-ins.
  const [owner] = useState(() => localSessionSync()?.user.id ?? connection.scope);
  const key = "topsignal.terminal.v1."+owner;
  const [state,update] = useState(() => loadLayouts(key));
  const fallback = connection.market;
  const active = (symbol: string) => contracts.find(c => c.active_contract && c.id.startsWith("CON.F.US."+symbol+"."));
  const mnq = active("MNQ"), mes = active("MES");
  const desks = useMemo(() => state.paired && mnq && mes ? [mnq,mes].map(contract =>
    createDesk({...fallback,contract_id:contract.id,symbol:contract.symbol_id ?? contract.name,
      tick_size:contract.tick_size}, owner, true)) : [], [mnq,mes,state.paired,fallback,owner]);
  const selected = contracts.find(c => c.id === state.instrument) ?? contracts.find(c => c.id === fallback.contract_id);
  const market = useMemo(() => selected ? { ...fallback, contract_id:selected.id, symbol:selected.symbol_id ?? selected.name, tick_size:selected.tick_size } : fallback, [fallback,selected]);
  const failed = useRef<HTMLSpanElement>(null);
  useEffect(() => {
    try { localStorage.setItem(key,JSON.stringify(state)); }
    catch { if (failed.current) failed.current.hidden = false; }
  }, [key,state]);
  const changeMnq = useCallback<Change>(patch => update(s => updatePair(s, "mnq", patch)), []);
  const changeMes = useCallback<Change>(patch => update(s => updatePair(s, "mes", patch)), []);
  return <><span ref={failed} hidden>Browser storage unavailable. Changes are temporary.</span>
    {state.paired && mnq && mes ? <div className="tm" aria-label="Terminal">
      <header className="tm-header tm-pair-header">
        <Glyph name="pair"/><strong>MNQ + MES</strong><span>Linked timeframe · {state.mnq.frame}</span>
        <PairReturns desks={desks}/>
        <Tool icon="chart" title="Single chart" onClick={() => update(s => ({...s,paired:false}))}>Single chart</Tool>
      </header>
      <div className="tm-pair">
        <PairSide key={mnq.id} contract={mnq} desk={desks[0]} layout={state.mnq} change={changeMnq}/>
        <PairSide key={mes.id} contract={mes} desk={desks[1]} layout={state.mes} change={changeMes}/>
      </div>
    </div> : <Workspace key={market.contract_id} market={market} contracts={contracts} canPair={!!mnq && !!mes}
      owner={owner} state={state} update={update}/>}</>;
}
function Connect() {
  const [retry,setRetry] = useState(0);
  const {connection, deliveries, error} = useProjectXChartConnection(true,retry,true);
  useEffect(() => {
    if (!error) return;
    const timer = window.setTimeout(() => setRetry(v => v+1), 30000);
    return () => window.clearTimeout(timer);
  }, [error,retry]);
  if (!connection) return <div role="status" className="tm tm-empty">{error || "Connecting to ProjectX…"}
    {error && <button onClick={() => setRetry(v => v+1)}>Retry connection</button>}</div>;
  return <Preferences key={connection.scope} connection={connection} contracts={deliveries}/>;
}
export default function TerminalPage() {
  const demo = useDemoMode();
  return demo.enabled ? <div className="tm tm-empty">Terminal is disconnected in Demo Mode. Turn off Demo Mode to use ProjectX.</div> : <Connect/>;
}
