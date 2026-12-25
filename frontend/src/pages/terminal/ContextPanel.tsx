import { useState, type ReactNode } from "react";
import { eventName, held, qqqHeld, symbols, type ContextView, type Health, type Model,
  type Models, type Participation, type ConnectionHealth, type Sweep } from "./context";
import { Popup } from "./controls";
import { contextSections, type Change, type ContextSection, type Layout } from "./layout";
import { count, direction, etClock, px, signed, useRead, type Desk } from "./market";
import { money, pct } from "./options";

const clock = (at?:number|null) => at ? etClock.format(at*1000) : "—";
const age = (s?:number|null) => s == null ? "—" : s.toFixed(1)+"s";
const movement = (comparison?:string|null) =>
  comparison === "confirms" ? "same direction" : comparison === "diverges" ? "opposite" : "—";
const bp = (value?:number|null) => value == null ? "—" : signed(value)+" bp";
const points = (value?:number|null) => value == null ? "—" : signed(value*100)+" pp";
const basis = (model?:Model) => model?.basis == null ? "No MNQ basis" : "MNQ "+signed(model.basis)+" pts";
const spot = (model:Model) => model.spot_source === "parity" ? "Parity est." : model.spot_source === "cash" ? "Public cash" : "Index";
const ivHint = "Median implied volatility of fresh option quotes. Change is the median one-minute difference on matched contracts, in percentage points.";
const comparisonHint = "One-minute direction versus MNQ. SPX may use a same-expiry options parity estimate. VIX uses inverse matched option IV.";
const gammaHint = "Modeled USD delta notional per 1% move. Assumes long calls and short puts. Daily open interest does not reveal dealer positions.";
const perPointHint = "Signed gamma × OI × 100, per point. Uses matched call and put contracts and requires no index price.";
const vixHint = "VIX gamma proxy per point by expiry. Matched calls minus puts, weighted by gamma × open interest × 100.";
const sourcesHint = "Fresh contracts by source. Each contract counts once across both feeds.";
const units = (value?:number|null) => value == null ? "—" : count(Math.round(value));
const flowHint = "Gross option premium from Webull trade prints sampled over 60 seconds. Trades can be spread legs. Calls and puts alone do not identify sentiment.";
const eventHint = "Sampled MNQ midpoint beyond the prior five-minute range. A reclaim returns at least one tick inside within 30 seconds. Equity ranges end at the preceding MNQ mark. Missing samples leave breadth unavailable.";
const sweepHint = "A majority held their own high or low with full coverage. No prediction of a reversal.";
const vwapHint = "Provider VWAP when available, otherwise the past minute of sampled executions with volume and turnover.";

const headings = Object.keys(contextSections) as ContextSection[];
const indices = ["NDX","SPX","VIX"];
const pages = ["Overview","Stocks","Sweeps","Positioning","Flow","Health"] as const;
type Page = typeof pages[number];
type Root = typeof symbols[number];
type Props = {desk:Desk; layout:Layout; change:Change};
function Controls({desk,layout,change}:Props) {
  const {flags,context} = layout;
  return <Popup icon="layers" title="Context visibility" caption="Customize">
    <p>Summary indicators</p>
    <div className="tm-checks">{headings.map(key => <label key={key}>
      <input type="checkbox" checked={context[key]} onChange={() => change({context:{...context,[key]:!context[key]}})}/>
      {contextSections[key]}</label>)}</div>
    <p>Chart overlays</p>
    <div className="tm-checks">
      {(["ndx","overlaps","sweeps"] as const).map((key,i) => key === "sweeps" && !desk.id.includes(".MNQ.") ? null :
        <label key={key}><input type="checkbox" checked={flags[key]} onChange={() => change({flags:{...flags,[key]:!flags[key]}})}/>
          {["NDX gamma","Nearby levels on hover","MNQ sweep markers"][i]}</label>)}
    </div>
    <p>NDX uses the matching MNQ delivery. Nearby QQQ or NQ estimates within five points can coincide by chance. Enable hover details to inspect them.</p>
    <p>These controls change this workspace only. Research recording runs on the host.</p>
  </Popup>;
}

function Breadth({p}:{p?:Participation}) {
  if (!p?.covered) return <span>{p?.session === "closed" ? "Equities closed" : "Waiting for a full minute"}</span>;
  return <>
    <strong><b className="tm-up">{p.up} up</b> · <b className="tm-down">{p.down} down</b> · {p.flat} flat</strong>
    <div className="tm-breadth" role="img" aria-label={p.covered+" of "+p.total+" covered, "+p.flat+" flat"}>
      <i style={{width:p.up/p.total*100+"%"}}/><i style={{width:p.flat/p.total*100+"%"}}/>
      <i style={{width:p.down/p.total*100+"%"}}/>
    </div>
    <span>{p.covered}/{p.total} tracked · {bp(p.momentum)}</span>
    <span>{p.mnq_momentum == null ? "No MNQ comparison" : "MNQ age "+age(p.mnq_age)+" · "+p.divergent+" opposite"}</span>
    <span>{p.vwap_count ? p.above_vwap+"/"+p.vwap_count+" above VWAP" : "VWAP unavailable"}</span>
  </>;
}

function EventSummary({event:e}:{event?:Sweep|null}) {
  return e ? <>
    <strong>{eventName(e)}</strong>
    <span>{px(e.level)} · {clock(e.at)}</span>
    <span>{held(e)} · {qqqHeld(e)}</span>
    {e.divergent && <b className="tm-warn" title={sweepHint}>Breadth divergence</b>}
    {e.absorption && <b className="tm-warn">Possible absorption</b>}
  </> : <span>No event in the last minute</span>;
}

function GammaSummary({model:m}:{model?:Model}) {
  if (m?.status !== "live") return <span>Options {m?.status ?? "unavailable"}</span>;
  const mapped = m.basis != null;
  const scale = mapped ? (m.spot_source === "cash" ? "Public cash" : "MNQ scale") : "Index strikes";
  return <>
    <strong>{m.spot_source === "parity" && mapped ? "Est. · " : ""}{basis(m)}</strong>
    {m.walls?.map(w => <span key={w.side}>
      {w.side === "C" ? "Call" : "Put"} · {px(mapped ? w.price : w.strike)}
    </span>)}
    <span>Flip · {px(mapped ? m.flip?.price : m.flip?.strike)}</span>
    <span>{scale} · {clock(mapped ? m.basis_at ?? m.quoted : m.quoted)}</span>
    <span>{m.matched ? count(m.matched.contracts)+" matched · 1m" : "Rotating sample"}</span>
  </>;
}

function reaction(model?:Model) {
  const r = model?.reaction;
  return r ? (r.side === "C" ? "Call" : "Put")+" "+r.strike+" "+(r.direction === "reclaim" ? "reclaimed" : "rejected") : null;
}
function Summary({view,layout,open}:{view:ContextView; layout:Layout; open:(page:Page, symbol?:Root)=>void}) {
  const {participation:p,options:o} = view;
  const vix = o?.VIX;
  const flow = symbols.flatMap(s => o?.[s]?.flow ? [o[s]!.flow!] : []);
  const overflow = symbols.some(s => o?.[s]?.flow_overflow);
  function block(key:ContextSection, page:Page, hint:string, content:ReactNode, symbol?:Root) {
    return layout.context[key] && <button className="tm-context-block" onClick={() => open(page,symbol)} title={hint}>
      <span className="tm-labels">{contextSections[key]}</span>
      {content}
    </button>;
  }
  return <><div className="tm-context-summary">
    {block("stocks","Stocks","Equal-weighted 60-second returns. Green is up, red is down, gray is flat. Missing stocks leave a blank segment.",<Breadth p={p}/>)}
    {block("event","Sweeps",eventHint,<EventSummary event={p?.event}/>)}
    {block("gamma","Positioning",gammaHint+" Walls use the rotating sample. Parity estimates use same-day options.",<GammaSummary model={o?.NDX}/>,"NDX")}
    {block("confirmation","Positioning",comparisonHint,<>
      {(["SPX","SPY"] as const).map(s => <span key={s}>
        <strong>{s}{o?.[s]?.spot_source === "parity" && o[s]?.spot != null && " est."} · {o?.[s]?.status === "live" ? movement(o.comparison?.[s === "SPX" ? "spx" : "spy"]) : o?.[s]?.status ?? "unavailable"}</strong>
      </span>)}
      <span>1m return vs MNQ</span>
    </>,"SPX")}
    {block("volatility","Positioning",ivHint+" "+comparisonHint+" "+vixHint,<>
      <span>Cash VIX {px(view.vixCash?.price)}{view.vixCash && " · "+clock(view.vixCash.at)}</span>
      {vix?.status === "live" ? <>
      <strong>Option IV {pct(vix.iv)}</strong>
      <span>Δ {points(vix.iv_change)} · 1m</span>
      <span>Inverse IV · {movement(o?.comparison?.vix)}</span>
      <span>{vix.expirations?.some(x => x.gamma_oi != null) ? "γ proxy by expiry" : "Options IV only"}</span>
    </> : <span>Options {vix?.status ?? "unavailable"}</span>}</>,"VIX")}
    {block("premium","Flow",flowHint,flow.length ? <>
      <strong>{money(flow.reduce((sum,f) => sum+f.calls+f.puts,0))} · 1m</strong>
      <span>Calls · {money(flow.reduce((sum,f) => sum+f.calls,0))}</span>
      <span>Puts · {money(flow.reduce((sum,f) => sum+f.puts,0))}</span>
      <span>{flow.length} of {symbols.length} chains active{overflow && " · gap"}</span>
    </> : <span>{overflow ? "Flow gap" : "No recent prints"}</span>)}
    {!headings.some(k => layout.context[k]) && <p>Choose summary indicators in Customize.</p>}
  </div>
    {layout.context.stocks && p && (p.stocks.length > 0 || p.qqq) &&
      <div className="tm-context-tickers">
        <span className="tm-labels">1m return</span>
        {[...p.stocks,...(p.qqq ? [p.qqq] : [])].map(s => <button key={s.symbol} onClick={() => open("Stocks")}
          title={clock(s.at)+" ET · "+px(s.price)+" · "+bp(s.relative)+" vs MNQ"+(s.divergent ? " · Diverges" : "")}>
          <b>{s.symbol}</b><span className={direction(s.momentum ?? 0)}>{bp(s.momentum)}</span>
        </button>)}
      </div>}
  </>;
}

function Stocks({p}:{p?:Participation}) {
  if (!p?.stocks.length && !p?.qqq) return <div className="tm-empty">{p?.session === "closed" ? "Equity session closed" : "Waiting for fresh equities"}</div>;
  return <>
    <div className="tm-row">
      <strong>{p.market ?? "MNQ"} · {bp(p.mnq_momentum)} · sample age {age(p.mnq_age)}</strong><span>{p.covered}/{p.total} stocks tracked · Equal weight {bp(p.momentum)}</span>
      <span>QQQ shown separately · Sampled trades over 15s</span>
    </div>
    <table><thead><tr>
      <th>Stock</th><th>ET</th><th title="Age on the recorder sample">Age</th><th>Price</th><th title="One-minute return in basis points">1m</th>
      <th title="One-minute return minus MNQ in basis points">vs MNQ</th><th title="Moves opposite MNQ over one minute">Diverges</th>
      <th title="Beyond the previous five-minute range">5m range</th><th title={vwapHint}>VWAP</th>
      <th>Volume</th><th title="Observed 15-second volume divided by the prior minute's average 15-second volume">Spike</th>
      <th>Buy est.</th><th>Sell est.</th>
    </tr></thead>
      <tbody>{[...p.stocks,...(p.qqq ? [p.qqq] : [])].map(s => <tr key={s.symbol}>
        <td><b>{s.symbol}</b></td><td>{clock(s.at)}</td><td>{age(p.at && p.at-s.at)}</td><td>{px(s.price)}</td><td className={direction(s.momentum ?? 0)}>{bp(s.momentum)}</td>
        <td>{bp(s.relative)}</td><td className={s.divergent ? "tm-warn" : ""}>{s.divergent == null ? "—" : s.divergent ? "Yes" : "No"}</td>
        <td>{s.high ? "New high" : s.low ? "New low" : s.low == null ? "—" : "Inside"}</td>
        <td title={s.vwap_source === "sampled_60s" ? "Sampled · 60s" : vwapHint}>{s.above_vwap == null ? "—" : s.above_vwap ? "Above" : "At / below"}</td>
        <td>{count(s.volume)}</td><td>{s.volume_ratio == null ? "—" : s.volume_ratio.toFixed(1)+"×"}</td>
        <td>{count(s.buy)}</td><td>{count(s.sell)}</td>
      </tr>)}</tbody></table>
  </>;
}

function EventReview({event:e}:{event?:Sweep|null}) {
  if (!e) return <div className="tm-empty">No sampled MNQ break or reclaim in the last minute.<p>{eventHint}</p></div>;
  return <>
    <div className="tm-row" title={eventHint}>
      <strong>MNQ · {eventName(e)} · {px(e.level)}</strong><span>Extreme {px(e.extreme)}</span>
      <span>{held(e)} · {qqqHeld(e)}</span>
      <span title={sweepHint} className={e.divergent ? "tm-warn" : ""}>{e.divergent == null ? "Incomplete breadth" : e.divergent ? "Breadth divergence" : "No breadth divergence"}</span>
      {e.absorption && <span title="QQQ volume more than twice its recent baseline with classified pressure toward the break at reclaim." className="tm-warn">Possible absorption</span>}
    </div>
    <table><thead><tr><th>Window</th><th>ET</th><th>Covered</th><th>Up</th><th>Down</th><th>QQQ 1m</th>
      <th title={comparisonHint}>SPX vs MNQ</th><th title={comparisonHint}>Inverse VIX IV vs MNQ</th><th title={flowHint}>Print premium · 1m</th></tr></thead>
      <tbody>{[e.before,e.during,e.after].map((s,i) => <tr key={i}>
        <td>{["−15s to break",e.kind === "break" ? "Break" : "Reclaim","+15s"][i]}</td>
        <td>{clock(s?.at)}</td><td>{count(s?.covered)}</td><td>{count(s?.up)}</td><td>{count(s?.down)}</td>
        <td>{bp(s?.qqq)}</td><td>{movement(s?.spx)}</td><td>{movement(s?.vix)}</td><td>{money(s?.flow)}</td>
      </tr>)}</tbody></table>
    <p>MNQ sample {clock(e.mnq_at)} ET · age at receipt {age(e.mnq_age)} · prior range ends {clock(e.range_end)} ET ·
      Valid stocks {Object.keys(e.samples ?? {}).filter(s=>s!=="QQQ").join(", ") || "—"}</p>
    <p>Range break received at {clock(e.break_at)} ET. Samples can miss fast moves. A dash means pending or unavailable.</p>
  </>;
}

function Positioning({models,symbol,choose}:{models?:Models; symbol:Root; choose:(next:Root)=>void}) {
  const m = models?.[symbol];
  const live = m?.status === "live";
  const index = indices.includes(symbol);
  return <>
    <div className="tm-row">
      <div className="tm-segment">{symbols.map(s => <button key={s} aria-pressed={symbol === s} onClick={() => choose(s)}>{s}</button>)}</div>
      {!live ? <span>{symbol} options {m?.status ?? "unavailable"}</span> : <>
        <span>{count(m.contracts)} series{m.paired != null && " · "+count(m.paired)+" paired"} · latest {clock(m.quoted)} ET</span>
        {index && m.sources && <span title={sourcesHint}>Public {count(m.sources.public)} · Webull {count(m.sources.webull)}</span>}
        {m.spot != null && symbol !== "VIX" && <span>{index ? spot(m) : "Spot"} {px(m.spot)}
          {index && m.spot_at ? " · "+clock(m.spot_at)+" ET" : ""}</span>}
        {symbol === "NDX" && <span>{basis(m)}{m.basis != null && m.spot == null && " · "+spot(m)+" "+clock(m.basis_at)+" ET"}</span>}
        <span title={ivHint}>IV {pct(m.iv)} · Δ {points(m.iv_change)}</span>
        {reaction(m) && <span title={reaction(m)+" · "+clock(m.reaction?.at)+" ET · predictive value unknown"}>Uncalibrated touch</span>}
      </>}
    </div>
    {live && <>
      {symbol !== "VIX" && <div className="tm-row">
        {symbol === "NDX" ? <MatchedPositioning model={m}/> : m.net == null ? <>
          <strong title={perPointHint}>Net γ / pt {units(m.net_gamma_oi)}</strong>
          <span title="One-minute change for matched contracts">Δ {units(m.gamma_oi_change)} · 1m</span>
        </> : <>
          <strong title={gammaHint}>Modeled net GEX {money(m.net)}</strong>
          <span title="One-minute change for matched contracts">Δ {money(m.net_change)} · 1m</span>
        </>}
        {m.walls?.map(w => <span key={w.side} title={"Absolute gamma × OI × 100 · "+count(w.gamma_oi)+" per point · "+money(w.exposure)+" / 1%"}>
          {w.side === "C" ? "Call" : "Put"} {px(w.strike)}
          {w.price != null && symbol === "NDX" && " → "+px(w.price)}
          {m.migration?.[w.side] != null && " · Δ "+signed(m.migration[w.side])}
        </span>)}
        <span>Flip {px(m.flip?.strike)}{m.flip?.price != null && symbol === "NDX" && " → "+px(m.flip.price)}</span>
      </div>}
      <div className="tm-row">
        <span>Peak OI · {m.oi_peaks?.map(o => o.strike+o.side+" ("+count(o.oi)+")").join(" · ") || "—"}</span>
        {!!m.concentrations?.length && <span title={perPointHint}>Concentrations · {m.concentrations.map(c => c.strike+" ("+units(c.gamma_oi)+")").join(" · ")}</span>}
      </div>
      <table><thead><tr><th>Expiry</th><th>DTE</th><th>Call OI</th><th>Put OI</th>
        {symbol === "VIX" ? <th title={vixHint}>γ proxy / pt</th> :
          <><th title={perPointHint}>Net γ / pt</th><th title={gammaHint}>Net GEX</th></>}</tr></thead>
        <tbody>{m.expirations?.map(x => <tr key={x.day}>
          <td>{x.day}</td><td>{x.dte}</td><td>{count(x.calls)}</td><td>{count(x.puts)}</td>
          <td>{units(x.gamma_oi)}</td>{symbol !== "VIX" && <td>{money(x.net)}</td>}
        </tr>)}</tbody></table>
      <p>{symbol === "VIX" ? vixHint+" Index and futures prices are excluded." : gammaHint+" Wall shifts compare strikes one minute apart."}
        {symbol === "NDX" && " Arrows use the matching MNQ delivery. Levels and expiry rows cover the rotating sample. The one-minute change uses only shared contracts, valued at the current index price."}
        {symbol !== "VIX" && m.spot_source === "parity" && (m.spot != null || m.basis != null) && " Index estimated from same-expiry options parity."}</p>
    </>}
  </>;
}

function MatchedPositioning({model}:{model:Model}) {
  const sample = model.matched;
  if (!sample || sample.version !== 1) return <strong>Matched NDX change unavailable</strong>;
  return <>
    <strong title={sample.expirations.join(", ")+" · from "+clock(sample.prior_at)+" ET"}>
      {count(sample.contracts)} matched · {sample.expirations.length} {sample.expirations.length===1 ? "expiry" : "expiries"}
    </strong>
    {sample.net == null ?
      <span title={perPointHint}>Modeled γ / pt {units(sample.gamma_oi)} · Δ {units(sample.gamma_oi-sample.previous_gamma_oi)} · 1m</span> :
      <span title={gammaHint}>Modeled GEX {money(sample.net)} · Δ {money(sample.change)} · 1m</span>}
  </>;
}

function Flow({models}:{models?:Models}) {
  return <>
    <table><thead><tr><th>Chain</th><th>Last · ET</th><th>Volume</th><th>Calls</th><th>Puts</th>
      <th title="Estimated from synchronized quotes">Buy est.</th><th>Sell est.</th><th>Unknown</th>
      <th title="Transactions with at least $100,000 in premium">Large</th>
      <th title="Distinct contracts with repeated large prints">Repeated</th><th title="Premium within 0.1% of a wall known at execution">Near wall</th></tr></thead>
      <tbody>{symbols.map(s => {
        const f = models?.[s]?.flow;
        return <tr key={s}><td><b>{s}</b>{models?.[s]?.flow_overflow && <span className="tm-warn"> · gap</span>}</td><td>{clock(f?.at)}</td><td>{count(f?.contracts)}</td><td>{money(f?.calls)}</td>
          <td>{money(f?.puts)}</td><td>{money(f?.buy)}</td><td>{money(f?.sell)}</td><td>{money(f?.unknown)}</td>
          <td>{count(f?.large)}</td><td>{count(f?.repeated)}</td><td>{money(f?.near_wall)}</td></tr>;
      })}</tbody></table>
    <p>{flowHint} Missing quotes and ambiguous prints remain unclassified.</p>
    {symbols.map(s => {
      const m = models?.[s], f = m?.flow;
      if (!f && !m?.unusual?.length) return null;
      return <div key={s} className="tm-row">
        <strong>{s}</strong>
        {f && <><span>Top strikes · {f.by_strike.slice(0,5).map(r => r.strike+" "+money(r.premium)).join(" · ")}</span>
          <span>By expiry · {f.by_expiry.map(r => r.day+" "+money(r.premium)).join(" · ")}</span></>}
        {!!m?.unusual?.length && <span title="Session volume at least 100 contracts and twice daily open interest">Unusual volume / OI · {m.unusual.map(r => r.code+" "+count(r.volume)+"/"+count(r.oi)).join(" · ")}</span>}
      </div>;
    })}
  </>;
}

const lag = (ms?:number|null) => ms == null ? "—" : count(ms)+" ms";
function Connection({name,feed,http=false}:{name:string; feed:ConnectionHealth; http?:boolean}) {
  const {quote,tick} = feed.latency ?? {};
  const peaks = [quote?.max_ms,tick?.max_ms].filter(n => n != null);
  const late = quote && tick ? quote.late+tick.late : null;
  const details = (http ? "Snapshots" : "Quotes")+" · "+count(quote?.count)+" messages, "+count(quote?.late)+" late, peak "+lag(quote?.max_ms)
    +"\nTrades · "+count(tick?.count)+" messages, "+count(tick?.late)+" late, peak "+lag(tick?.max_ms);
  const unavailable = <span title="HTTP polling has no stream heartbeat or drop counter. See endpoint errors below.">N/A</span>;
  return <tr>
    <td><b>{name}</b> · {http ? "HTTP" : "WebSocket"}</td>
    <td className={feed.state === (http ? "polling" : "subscribed") ? "tm-up" : "tm-warn"}
      title={"Since "+clock(feed.since)+" ET · "+count(feed.failures)+" failures · "+count(feed.rejected)+" rejected"}>{feed.state}</td>
    <td>{http ? unavailable : clock(feed.heartbeat)}</td>
    <td>{clock(feed.quote)}</td><td className={(quote?.last_ms ?? 0)>3000 ? "tm-warn" : ""}>{lag(quote?.last_ms)}</td>
    <td>{clock(feed.tick)}</td><td className={(tick?.last_ms ?? 0)>3000 ? "tm-warn" : ""}>{lag(tick?.last_ms)}</td>
    <td title={details}>{peaks.length ? lag(Math.max(...peaks)) : "—"}</td>
    <td title={details} className={late ? "tm-warn" : ""}>{count(late)}</td>
    <td className={!http && feed.dropped ? "tm-warn" : ""}>{http ? unavailable : count(feed.dropped)}</td>
  </tr>;
}

function PublicIndex({feed}:{feed:NonNullable<Health["public_index"]>}) {
  return <>
    <div className="tm-row">
      <strong>Public · {feed.state}</strong>
      <span>{count(feed.requests)} requests · {count(feed.errors)} errors · {count(feed.throttles)} throttles</span>
      <span title="Index polling yields to the primary ETF collectors">{count(feed.yielded)} yielded · {count(feed.dropped)} dropped</span>
    </div>
    <table aria-label="Public index coverage"><thead><tr>
      <th>Index</th><th title="Provider timestamp of the last cash quote">Cash · ET</th>
      <th title="Distinct expirations fetched this session out of those listed. Fresh series counts appear in Positioning.">Visited / listed</th>
      <th title="Host receipt of the latest chain">Last chain · ET</th>
      <th title="Accepted contracts in that response">Latest rows</th>
    </tr></thead><tbody>
      {indices.map(symbol => {
        const chain = feed.chains?.[symbol];
        return <tr key={symbol}>
          <td><b>{symbol}</b></td><td>{clock(feed.cash?.[symbol])}</td>
          <td>{chain ? count(chain.visited)+" / "+count(chain.listed) : "—"}</td>
          <td>{clock(chain?.at)}</td><td>{count(chain?.rows)}</td>
        </tr>;
      })}
    </tbody></table>
  </>;
}

function Provider({health:h,active}:{health?:Health; active:boolean}) {
  if (!h) return <div className="tm-empty">No provider telemetry</div>;
  return <>
    {!active && <div className="tm-row"><strong className="tm-warn">Last reported health · context unavailable</strong></div>}
    <div className="tm-row"><strong>Webull{h.connections && h.premium && " · Dedicated QQQ stream"}</strong>
      <span>Stream · {h.stream}</span>{!h.connections && <span>Heartbeat · {clock(h.heartbeat)} ET</span>}
      <span>Recorder · {h.storage}</span><span>{count(h.saved)} saved · {count(h.failed)} failed</span>
      <span>{count(h.gaps)} gaps · {count(h.dropped)} dropped · {count(h.rejected)} rejected</span>
      {!!h.absent?.length && <span className="tm-warn">Missing · {h.absent.join(", ")}</span>}</div>
    <div className="tm-row">{Object.entries(h.workers ?? {}).map(([k,s]) =>
      <span key={k} className={s === "ok" ? "" : "tm-warn"}>{k} · {s}</span>)}
      <span>{count(h.cuts)} capped trade responses · {count(h.omitted)} missing series</span></div>
    {h.connections && <table aria-label="Webull connections"><thead><tr>
      <th>Connection</th><th>Status</th><th>Heartbeat · ET</th>
      <th title="Host receipt of last QQQ quote or basket snapshot">Price · ET</th>
      <th title="Latest quote or snapshot delay from Webull timestamp to host receipt">Price lag</th>
      <th title="Host receipt of last trade">Trade · ET</th><th title="Latest trade delay from Webull timestamp to host receipt">Trade lag</th>
      <th title="Longest price or trade delay since connection">Peak lag</th>
      <th title="Prices and trades delayed more than three seconds since connection">Over 3s</th>
      <th title="Drops reported by the latest Webull heartbeat">Drops</th>
    </tr></thead><tbody>
      <Connection name="QQQ" feed={h.connections.qqq}/>
      <Connection name="SPY + basket" feed={h.connections.basket} http/>
    </tbody></table>}
    <table aria-label="Webull endpoints"><thead><tr><th>Endpoint</th><th>Status</th><th>Last OK · ET</th><th>Requests / min</th>
      <th title="Local pacing target in requests per minute">Target</th><th title="Route ceiling shared across primary and context requests">Limit</th>
      <th>Errors</th><th>Throttles</th><th>Retry · s</th></tr></thead>
      <tbody>{Object.entries(h.endpoints).map(([name,e]) => <tr key={name}><td>{name.replaceAll("_"," ")}</td><td>{e.status}</td>
        <td>{clock(e.last_ok)}</td><td>{count(e.rpm)}</td><td>{count(e.target)}</td><td>{count(e.limit)}</td><td>{count(e.errors)}</td><td>{count(e.throttles)}</td><td>{count(e.retry)}</td>
      </tr>)}</tbody></table>
    {h.public_index && <PublicIndex feed={h.public_index}/>}
  </>;
}

export function ContextPanel(props:Props) {
  const view = useRead(props.desk.context);
  const [page,open] = useState<Page>("Overview");
  const [symbol,choose] = useState<Root>("NDX");
  const {health:h, participation:p, options:o, status, at} = view;
  const active = status === "Active";
  return <div className="tm-column tm-context">
    <div className="tm-row">
      <div className="tm-segment">{pages.map(name => <button key={name} aria-pressed={name === page} onClick={() => open(name)}>{name}</button>)}</div>
      <button title="View provider and recorder health" onClick={() => open("Health")}>
        <i className={"tm-dot "+(active && h?.storage === "recording" && h.stream === "subscribed" ? "tm-up" : "tm-warn")}/>
        Webull · {active ? h?.stream ?? "active" : status}
        {active && h?.public_index && <>
          <i className={"tm-dot "+(h.public_index.state === "polling" ? "tm-up" : "tm-warn")}/>
          Public · {h.public_index.state}
        </>}
      </button>
      {at && <span>As of {clock(at)} ET</span>}
      {active && p && <span>Equities · {p.session}</span>}
      {h && h.storage !== "recording" && <span className="tm-warn">Recorder · {h.storage}</span>}
      <Controls {...props}/>
    </div>
    <div className="tm-scroll" key={page}>
      {page === "Health" ? <Provider health={h} active={active}/> : !active ? <div className="tm-empty">
        {status === "Connecting" ? "Connecting to the recorder…" : "No fresh context for this delivery. Retrying automatically."}
      </div> : page === "Overview" ? <Summary view={view} layout={props.layout} open={(next,s) => { if (s) choose(s); open(next); }}/> :
        page === "Stocks" ? <Stocks p={p}/> : page === "Sweeps" ? <EventReview event={p?.event}/> :
        page === "Positioning" ? <Positioning models={o} symbol={symbol} choose={choose}/> : <Flow models={o}/>}
    </div>
  </div>;
}
