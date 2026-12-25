import { age, price, usd, type Feed, type QqqSnapshot } from "./qqqOverlay";

type Maybe = number|null|undefined;
const compact = (n: Maybe) => n == null ? "—" : n.toLocaleString("en-US", {notation: "compact", maximumFractionDigits: 2});
const money = (n: Maybe) => n == null ? "—" : usd(n);
const pct = (n: Maybe) => n == null ? "—" : (100*n).toFixed(1)+"%";
const signed = (n: number) => (n > 0 ? "+" : "")+n.toFixed(2);
const change = (n: Maybe) => n == null ? "—" : (n > 0 ? "+" : "")+pct(n);
function migration({shift, change: delta}: {shift: number; change: Maybe}) {
  return <>{change(delta)} {shift !== 0 && <span className="text-app-muted">· strike {signed(shift)}</span>}</>;
}

export function OptionsIntelligence({data, feed, now}: {data: QqqSnapshot; feed: Feed; now: number}) {
  const {model_check: model, attribution, flow, trends, zero} = data;
  const webull = feed.webull;
  if (data.analysis_unavailable) return <p className="mt-2">Extended analytics unavailable for this sweep.</p>;
  if (!model) return <p className="mt-2">This publication predates the options study.</p>;
  const front = data.expirations[0];
  const check = <>Equity close · {model.checked.toLocaleString()} series · {pct(model.coverage)} of gross
    {" "}· Gamma error {pct(model.gamma_error)} · Delta MAE {model.delta_mae?.toFixed(4) ?? "—"}</>;
  return <div className="mt-2 space-y-2 border-t border-app-border pt-2 tabular-nums">
    <div className="flex flex-wrap items-center gap-x-5 gap-y-1">
      <strong className="capitalize text-app-text">{data.regime} · {data.confidence} confidence</strong>
      <span>Net GEX <b className="text-app-text">{usd(data.net)}</b> / 1%</span>
      <span>0DTE {money(zero?.net)} · {pct(zero?.share)} of gross</span>
      <span>Oldest input {data.oldest ? age(now-data.oldest) : "—"}</span>
    </div>
    <div className="grid gap-3 lg:grid-cols-2">
      <div className="space-y-1.5">
        {data.walls.filter(w => w.rank === 1).map(w => <p key={w.side}>
          <b className={w.side === "C" ? "text-[#ff858b]" : "text-[#51d5ab]"}>{w.side === "C" ? "Call" : "Put"} {price(w.price)}</b>
          {" "}· QQQ ${w.strike} · {usd(w.exposure)} · {pct(w.strength)} of side · {w.expirations.length === 1 ? w.expirations[0] : w.expirations.length+" expiries"}
        </p>)}
        {trends?.length ? <div className="overflow-x-auto"><table className="w-full whitespace-nowrap text-left">
          <thead><tr><th>Window</th><th>Call</th><th>Put</th><th>Net Δ</th><th>Flip Δ</th></tr></thead>
          <tbody>{trends.map(t => <tr key={t.minutes} className="text-app-text" title={t.seconds+" seconds apart"}>
            <td>{t.minutes}m</td><td>{migration(t.C)}</td><td>{migration(t.P)}</td><td>{usd(t.net)}</td>
            <td>{t.flip_shift == null ? "—" : signed(t.flip_shift)}</td></tr>)}</tbody>
        </table></div> : <p>Waiting for a comparable 1, 5 or 15 minute observation.</p>}
        <p>Wall changes compare the same strike. Shifts use QQQ dollars.</p>
        {attribution && <p>Net change over {attribution.seconds}s · Price {usd(attribution.price)} · IV {usd(attribution.volatility)}
          {" "}· Time {usd(attribution.time)} · Reported OI {usd(attribution.reported_oi)} · Unexplained {usd(attribution.residual)}</p>}
        {!!data.clusters?.length && <p>Gross clusters · {data.clusters.map(z => price(z.price)+" ("+pct(z.share)+")").join(" · ")}</p>}
      </div>
      <div className="space-y-1.5">
        <p className="text-app-text">{front} · ATM IV {pct(model.atm_iv)} · 25Δ put − call {pct(model.skew)}
          {" "}· 1σ move {model.move == null ? "—" : "±"+price(model.move*data.ratio)+" pts"}</p>
        <p>Modeled shares · Delta {compact(model.delta_shares)} · Vanna {compact(model.vanna_shares)} / IV point · Charm {compact(model.charm_shares)} / day</p>
        {model.options_close ? <details>
          <summary className="cursor-pointer text-app-text">Independent check · {check}</summary>
          <p>Options close (+15 min) · Gamma error {pct(model.options_close.gamma_error)}
            {" "}· Delta MAE {model.options_close.delta_mae?.toFixed(4) ?? "—"}</p>
          <p>Both checks use the same contracts and IV. Only the equity close check affects confidence.</p>
        </details> : <p>Independent check · {check}</p>}
        <p>{data.partition === "front" ? "0DTE chain" : data.received_expirations+"/"+data.available_expirations+" chains received"} · {data.repairs ?? 0} repaired · {data.duration.toFixed(1)}s sweep
          {feed.attempts ? " · "+feed.complete+"/"+feed.attempts+" full sweeps complete since start" : ""}
          {!!feed.archive_failures && <span className="text-app-warning"> · Archive failures since start {feed.archive_failures}</span>}</p>
        <p>Long calls and short puts assumed. Confidence measures input quality. Regimes are research hypotheses.</p>
      </div>
    </div>
    {flow && <details>
      <summary className="cursor-pointer text-app-text">Snapshot estimate {flow.seconds == null ? "· awaiting next sample" : "· "+flow.seconds+"s"}
        {" "}· {compact(flow.contracts)} contracts · {money(flow.premium)} inferred premium · {flow.unusual} unusual series</summary>
      <p className="my-1">The last reported price and side estimate apply to the entire volume change. Individual executions can differ.</p>
      <p className="my-1">Estimated buy / sell {compact(flow.buys)} / {compact(flow.sells)} · Priced {compact(flow.priced)} · Classified {compact(flow.signed)}
        {" "}· Gross gamma {money(flow.gamma)} · Signed gamma {money(flow.signed_gamma)} · {flow.compared} comparisons · {flow.resets} resets</p>
      {trends?.map(t => t.classified ? <p key={t.minutes}>{t.minutes}m · Estimated net buying {compact(t.signed_contracts)} of {compact(t.classified)} classified · Signed gamma {money(t.signed_gamma)}</p> : null)}
      <div className="overflow-x-auto"><table className="w-full whitespace-nowrap text-right">
        <thead><tr><th className="text-left">Most active</th><th>Volume</th><th>Daily OI</th><th>Vol / OI</th>
          <th>New</th><th>Pressure</th><th>Premium</th><th>Gamma</th></tr></thead>
        <tbody>{flow.leaders.map(r => <tr key={r.side+r.strike+r.expiry}>
          <td className="text-left text-app-text">{r.expiry} · ${r.strike}{r.side} {r.unusual && <span className="text-app-warning">High</span>}</td>
          <td>{r.volume.toLocaleString()}</td><td>{r.oi.toLocaleString()}</td><td>{r.ratio == null ? "—" : r.ratio.toFixed(2)+"×"}</td>
          <td>{r.change ?? "—"}</td><td>{r.pressure ?? "—"}</td><td>{money(r.premium)}</td><td>{money(r.gamma)}</td></tr>)}</tbody>
      </table></div>
      <p>High means at least 100 contracts and 2× daily OI. Estimates apply a new last trade to the interval volume.
        Only prints at a recent bid or ask get a side. Opening trades and intraday positions are unknown. A dash means unavailable.</p>
    </details>}
    {webull && <details><summary className="cursor-pointer">Webull comparison · {webull.status}{webull.at ? " · "+age(now-webull.at)+" ago" : ""}</summary>
      <p>Levels prefer fresh Webull quotes and use Public for gaps. The comparison checks up to 20 nearby contracts at the nearest expiry.</p>
      {data.public_front_ms != null && <p>Public nearest chain · {data.public_front_ms} ms this sweep</p>}
      {webull.attempts > 0 && <p>Since start · {webull.responses ?? "—"}/{webull.attempts} {webull.cached ? "samples with Webull data" : "valid Webull responses"} · {webull.matches} synchronized</p>}
      {webull.at != null && <>
        <p>Last sample · {webull.returned ?? "—"}/{webull.requested} returned · Fresh within 15s · {webull.public_fresh ?? "—"} Public / {webull.fresh ?? "—"} Webull</p>
        {webull.cached ? <p>Matched against Webull snapshots available at valuation.</p> :
          <p>Request time · Public chain {webull.public_ms ?? "—"} ms / Webull sample {webull.latency_ms ?? "—"} ms</p>}
        <p>Matched quote ages ({webull.matched}/{webull.requested}) · Public {webull.public_age?.toFixed(1) ?? "—"}s / Webull {webull.age?.toFixed(1) ?? "—"}s</p>
        <p>Median gaps · Mid {webull.mid_gap?.toFixed(3) ?? "—"} ({webull.mid_pairs}) · Gamma {webull.gamma_gap?.toFixed(5) ?? "—"} ({webull.gamma_pairs})
          {" "}· OI agreement {pct(webull.oi_match)} ({webull.oi_pairs ?? "—"})</p>
      </>}
    </details>}
  </div>;
}
