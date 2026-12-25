import { useEffect } from "react";
import { requestJson } from "../../lib/api";
import type { Snapshot } from "../bot/NasdaqGexPanel";
import { chartLines, defaults, providers, usd, type Feed, type QqqLine } from "../bot/qqqOverlay";
import type { Layout } from "./layout";
import { count, etDate, etDay, px, type Desk } from "./market";

export type Source = "qqq" | "nq";
type Side = "C" | "P";
export interface Series {
  side: Side; strike: number; expiry: string; price: number; exposure: number; oi: number;
  volume?: number | null; quoted?: number; source?: string; delivery?: string;
  iv?: number | null; delta?: number | null; gamma?: number | null; theta?: number | null;
  vega?: number | null; rho?: number | null; bid?: number | null; ask?: number | null; last?: number | null;
}
type OverlayRow = [Side,number,number,string,number,number,string?];
interface Chain { dates?: string[]; series?: Series[]; overlay?: OverlayRow[]; publication?: string; unchanged?: boolean }

function projection(data: Chain): Series[] {
  return data.series ?? data.overlay?.map(([side,price,strike,expiry,oi,exposure,delivery]) =>
    ({side,price,strike,expiry,oi,exposure,delivery})) ?? [];
}
export interface Strike {
  price: number; strike: number; rows: Series[]; C: number; P: number; oi: number; volume: number | null;
}
interface OptionQuality {
  leaders:Record<string,{strike:number;price:number;at:number}>;
  near?:Feed["near_spot"]; used:number; expected:number; residual:number|null; drift:number;
  lost:boolean; ranked:boolean; degraded:boolean; proposed:boolean;
}
export interface OptionView {
  target?: string;
  quality?: OptionQuality;
  source: Source; status: string; reason?: string; name: string; dates: string[]; scope: string;
  clockOffset: number; at?: number; expires?: number; strikes: Strike[];
  lines: QqqLine[]; series: Series[]; totals?: Record<Side,number>;
  qqq?: Feed; nq?: Snapshot;
}
export const label = (source: Source) => source === "qqq" ? "QQQ" : "NQ";
export const pct = (v?: number | null) => v == null ? "—" : (v*100).toFixed(1)+"%";
export const money = (v?: number | null) => v == null ? "—" : usd(v);
export const filters: Record<string, string> = {
  auto: "Automatic", today: "0DTE", next: "Next expiration", week: "Next 7 days", all: "All expirations",
};
export const wallColor = { C: "#ff727e", P: "#37d9a0" };

/** Only the expiration dates are comparable. Retain each model's own marks and units. */
export function compareExpiries(view:OptionView, peer:OptionView) {
  const usable = (v:OptionView) => !v.qqq?.expired &&
    ["Live","Daily snapshot","Intraday estimate"].includes(v.status) && v.series.length;
  if (!usable(view) || !usable(peer) || !view.target || view.target !== peer.target || view.source === peer.source) return null;
  const dates = new Set(view.series.map(r=>r.expiry)), others = new Set(peer.series.map(r=>r.expiry));
  const shared = new Set([...dates].filter(day=>others.has(day)).sort());
  const net = view.series.reduce((sum,r)=>shared.has(r.expiry) ? sum+(r.side==="C"?r.exposure:-r.exposure) : sum,0);
  return {dates:[...shared],matches:shared.size===dates.size && shared.size===others.size,net:shared.size ? net : null};
}

export function groupStrikes(series: Series[]) {
  const groups = new Map<number, Strike>();
  for (const r of series) {
    let row = groups.get(r.price);
    if (!row) {
      row = { price: r.price, strike: r.strike, rows: [], C: 0, P: 0, oi: 0, volume: null };
      groups.set(r.price, row);
    }
    row[r.side] += r.exposure;
    row.oi += r.oi;
    row.rows.push(r);
    if (r.volume != null) row.volume = (row.volume ?? 0) + r.volume;
  }
  return [...groups.values()].sort((a,b) => b.price-a.price);
}
// Name the chain's day on every level that is not live. A narrow badge keeps the state, not the price.
function tag(view: OptionView, day: string, state = day) {
  view.lines = view.lines.map(l => ({ ...l, label: l.label+" · "+day,
    short: [l.label.replace(/^(QQQ|NQ) /, "")+" · "+state, state] }));
}
function empty(source: Source, scope: string): OptionView {
  return { source, status: "Connecting", name: label(source), scope, dates: [], strikes: [], series: [], lines: [], clockOffset: 0 };
}
function common(view: OptionView) {
  return { clockOffset: view.clockOffset, quoted: view.at!, source: view.name,
    muted: view.status !== "Live", freshness: view.status+" · ", secondary: false, dashed: false };
}
// A wall owns the prices closer to its mapped strike than to either neighbor.
// At the end of the ladder, stop at the last observed price.
function wallZone(view: OptionView, price: number) {
  const levels = view.strikes.length ? view.strikes : view.qqq?.snapshot?.walls ?? [];
  let lower = -Infinity, upper = Infinity;
  for (const level of levels) {
    if (level.price < price) lower = Math.max(lower, level.price);
    if (level.price > price) upper = Math.min(upper, level.price);
  }
  return {
    low: Number.isFinite(lower) ? (price+lower)/2 : price,
    high: Number.isFinite(upper) ? (price+upper)/2 : price,
  };
}
function wall(view: OptionView, side: Side, rank: number, strike: string, price: number,
  exposure: number, oi: number, strength: number, dates: string[], quoted?: number): QqqLine {
  const source = label(view.source);
  const zone = wallZone(view, price);
  const basis = view.strikes.length ? "strike midpoints" : "reported wall midpoints";
  return { ...common(view), id: view.source+":"+side+":"+strike, price, zone, color: wallColor[side],
    secondary: rank > 1, dashed: rank > 1, quoted: quoted ?? view.at!,
    label: source+(side === "C" ? " Call" : " Put")+" wall"+(rank > 1 ? " #"+rank : ""),
    width: 1 + Math.min(2, strength*4),
    detail: [zone.low < zone.high ? "Zone "+px(zone.low)+" – "+px(zone.high)+" · "+basis : "No neighboring strikes for a zone",
      source+" "+strike+" · Rank "+rank+" · "+usd(exposure)+" / 1%", "OI "+count(oi)+" · "+pct(strength)+" of side",
      dates.length <= 2 ? dates.join(" · ") : dates[0]+" – "+dates.at(-1)+" ("+dates.length+" expirations)"] };
}
export function qqqView(feed: Feed & Chain, scope: string, start: number): OptionView {
  const data = feed.snapshot;
  const view = { ...empty("qqq", scope), qqq: feed, status: feed.status[0].toUpperCase()+feed.status.slice(1),
    clockOffset: feed.server_time-start, at: data?.available, expires: feed.expires, reason: feed.reason,
    dates: feed.dates ?? data?.expirations ?? [] };
  if (!data || feed.status === "unavailable") return view;
  view.name = providers(data);
  view.series = projection(feed);
  view.strikes = groupStrikes(view.series);
  view.totals = data.totals;
  view.lines = data.walls.map(w => wall(view, w.side, w.rank, "$"+px(w.strike), w.price, w.exposure, w.oi,
    w.strength ?? w.exposure / data.totals[w.side], w.expirations, w.quoted));
  // Reuse the Bot chart's exact smoothed basis, tick rounding and modeled move.
  const other = chartLines(data, { ...defaults, calls: false, puts: false, clusters: true, move: true }, feed.status, view.clockOffset);
  for (const line of other) {
    const band = line.label.includes("σ");
    const type = band ? "move" : line.label.includes("FLIP") ? "flip" : "cluster";
    view.lines.push({ ...line, freshness: view.status+" · ", band, id: "qqq:"+type+":"+line.price,
      label: "QQQ "+(type === "flip" ? "Gamma flip" : band ? line.label.replace("CLOSED  ", "") : "GEX cluster") });
  }
  if (feed.status === "closed" && view.at) tag(view, "CLOSED "+etDay.format(view.at*1000), "CLOSED");
  return view;
}
export function nativeView(data: Snapshot & Chain, scope: string, start: number): OptionView {
  const rows = projection(data);
  const status = !data.source || !rows.length ? "Unavailable" :
    data.mode === "live" ? "Live" : data.mode === "intraday" ? "Intraday estimate" : "Daily snapshot";
  const view: OptionView = { ...empty("nq", scope), nq: data, status, name: data.source ?? "NQ", reason: data.reason,
    at: data.valued_at || undefined, expires: data.as_of+65, dates: data.dates ?? [], clockOffset: data.as_of-start };
  if (status === "Unavailable") {
    view.reason ??= "No eligible native NQ rows for this filter and delivery.";
    return view;
  }
  view.series = rows;
  view.strikes = groupStrikes(view.series);
  view.totals = { C: 0, P: 0 };
  const reference = data.reference ?? 0;
  for (const side of ["C","P"] as const) {
    const total = view.strikes.reduce((sum,r) => sum+r[side], 0);
    view.totals[side] = total;
    const ranked = view.strikes.filter(r => r[side] > 0).sort((a,b) => b[side]-a[side] ||
      Math.abs(a.price-reference)-Math.abs(b.price-reference) || a.price-b.price);
    ranked.slice(0,5).forEach((r,i) => {
      const rows = r.rows.filter(s => s.side === side && s.exposure > 0);
      const strikes = [...new Set(rows.map(v => v.delivery+" "+v.strike))].join(", ");
      view.lines.push(wall(view, side, i+1, strikes, r.price, r[side],
        rows.reduce((sum,v) => sum+v.oi, 0), r[side]/total, [...new Set(rows.map(v => v.expiry))].sort()));
    });
  }
  for (const p of data.flips) view.lines.push({ ...common(view), id: "nq:flip:"+p, label: "NQ Gamma flip", color: "#be94ff",
    price: p, dashed: true, detail: ["Modeled net zero · long calls, short puts", data.basis_method] });
  for (const level of data.major) view.lines.push({ ...common(view), id: "nq:cluster:"+level.price,
    label: "NQ Gross #"+level.rank, price: level.price, color: "#edb961", dashed: true, secondary: true,
    detail: ["Gross exposure "+usd(level.gross), "Call "+usd(level.call)+" · Put "+usd(level.put), data.basis_method] });
  if (status !== "Live" && data.trade_date) tag(view, etDay.format(Date.parse(data.trade_date+"T12:00:00Z")));
  return view;
}

export function useOptions(desk: Desk, source: Layout["source"], scope: string, detail: boolean) {
  useEffect(() => {
    if (desk.mes) return;
    const sources: Source[] = source === "compare" ? ["qqq", "nq"] : [source];
    const prior = desk.options.get();
    if (sources.length !== prior.length || sources.some((s,i) => prior[i]?.source !== s || prior[i]?.scope !== scope)) {
      desk.options.set(sources.map(s => empty(s, scope)));
      desk.selection.set(null);
    }
    const dispose = sources.map(s => {
      let active = true, pending: AbortController | undefined, known: string | undefined;
      const send = (view: OptionView) => {
        if (active) publishOptions(desk,view);
      };
      async function read() {
        if (pending || document.hidden) return;
        const start = Date.now()/1000;
        pending = new AbortController();
        const timer = window.setTimeout(() => pending?.abort(), 10000);
        try {
          const current = desk.options.get().find(v => v.source === s);
          if (!current) known = undefined;
          const args = { query: { contract: desk.id, source: s, scope,
            detail:detail && !document.fullscreenElement, known }, signal: pending.signal };
          const path = "/api/market-data/nasdaq-gex/terminal";
          const data = await requestJson<(Feed | Snapshot) & Chain>(path, args);
          if (!active) return;
          if (data.unchanged) {
            if (!known || data.publication !== known || !current) throw new Error("Unknown publication");
            // Native eligibility was rechecked against the current mark and expiry clock.
            if (s === "nq") desk.options.set(desk.options.get().map(v =>
              v === current ? {...v,expires:(data as Snapshot).as_of+65} : v));
            return;
          }
          const view = s === "qqq" ? qqqView(data as Feed & Chain,scope,start)
            : nativeView(data as Snapshot & Chain,scope,start);
          known = data.publication;
          send(view);
        } catch {
          known = undefined;
          send({ ...empty(s,scope), status: "Unavailable", reason: "Chain disconnected. Retrying automatically." });
        } finally { window.clearTimeout(timer); pending = undefined; }
      }
      void read();
      const poll = window.setInterval(read, s === "qqq" ? 6000 : 30000);
      const age = window.setInterval(() => {
        const v = desk.options.get().find(row => row.source === s);
        if (!v?.expires || ["Closed","Stale","Unavailable"].includes(v.status) || Date.now()/1000+v.clockOffset < v.expires) return;
        known = undefined;
        send({ ...v, status: "Stale", lines: v.lines.map(l => ({ ...l, muted: true, freshness: "Stale · " })) });
      }, 1000);
      document.addEventListener("visibilitychange", read);
      document.addEventListener("fullscreenchange", read);
      return () => {
        active = false;
        pending?.abort();
        window.clearInterval(age);
        window.clearInterval(poll);
        document.removeEventListener("visibilitychange", read);
        document.removeEventListener("fullscreenchange", read);
      };
    });
    return () => dispose.forEach(fn => fn());
  }, [desk, source, scope, detail]);
}

function strikeId(view: OptionView, row: Strike) {
  const members = row.rows.map(r => JSON.stringify([r.delivery,r.expiry,r.side,r.strike])).sort();
  return view.source+":strike:"+JSON.stringify([view.target,view.qqq?.snapshot?.contract,view.scope,members]);
}

export function strikeLine(view: OptionView, row: Strike): QqqLine {
  return { ...common(view), id:strikeId(view,row), price:row.price, label:label(view.source)+" strike",
    color:"#72b4fc", dashed:true, detail:[row.strike+" · Net "+usd(row.C-row.P),
      "OI "+count(row.oi)+" · Vol "+count(row.volume)] };
}

export function resolveOptionSelection(view:OptionView, selection:QqqLine|null, delivery:string) {
  if (!selection?.id?.startsWith(view.source+":") || view.target !== delivery || view.qqq?.expired ||
      ["Stale","Unavailable","Connecting"].includes(view.status)) return null;
  if (!selection.id.startsWith(view.source+":strike:")) {
    return view.lines.find(l=>l.id === selection.id && l.optionKey === selection.optionKey) ?? null;
  }
  if (view.source === "qqq" && view.status !== "Live") return null;
  const match = view.strikes.find(row=>strikeId(view,row) === selection.id);
  return match ? strikeLine(view,match) : null;
}

/** Display-only comparison. A setup's first price stays fixed for its 30s lifetime. */
export function optionQuality(view:OptionView, previous?:OptionView):OptionQuality|undefined {
  const data = view.qqq?.snapshot;
  if (!data) return undefined;
  const same = previous?.target === view.target && previous?.scope === view.scope &&
    previous?.qqq?.snapshot?.contract === data.contract &&
    previous?.qqq?.snapshot?.expirations?.join() === data.expirations?.join() && previous?.status === "Live";
  const synchronized = Math.abs(data.qqq_at-data.future_at) <= 1.5;
  const residual = synchronized ? Math.abs(data.future-data.qqq*data.ratio) : null;
  const near = view.qqq?.near_spot;
  const used = (data.coverage?.used_C ?? 0)+(data.coverage?.used_P ?? 0);
  const expected = (data.coverage?.C ?? 0)+(data.coverage?.P ?? 0);
  const degraded = !near || !expected || (["C","P"] as const).some(s=> !near[s]?.expected ||
    near[s].used < near[s].expected || near[s].used < 2) || !!data.coverage?.invalid;
  const leaders: Record<string,{strike:number;price:number;at:number}> = {};
  let lost = false, stable = !!same, drift = 0;
  for (const side of ["C","P"] as const) {
    const leader = data.walls?.find(w=>w.side === side && w.rank === 1);
    const old = same ? previous?.quality?.leaders[side] : undefined;
    if (old && !view.series.some(r=>r.side===side && r.strike===old.strike && r.exposure>0)) lost = true;
    if (!leader) { stable=false; continue; }
    if (!old || old.strike !== leader.strike || data.available-old.at < 0 || data.available-old.at > 30) {
      leaders[side] = {strike:leader.strike,price:leader.price,at:data.available};
      stable = false;
    } else {
      leaders[side] = old;
      drift = Math.max(drift,Math.abs(leader.price-old.price));
    }
  }
  const distinct = same && data.available > (previous?.at ?? Infinity);
  const ranked = stable && (distinct || !!previous?.quality?.ranked);
  const proposed = view.status === "Live" && !view.qqq?.expired && !degraded && !lost && ranked &&
    residual !== null && residual+drift < 2;
  return {leaders,used,expected,near,residual,drift,lost,ranked,degraded,proposed};
}

export function publishOptions(desk:Desk, incoming:OptionView) {
  const target = desk.id;
  const view = {...incoming,target};
  const series = view.qqq?.snapshot?.contract;
  const nqDelivery = /^CON\.F\.US\.[EM]?NQ\.([HMUZ]\d{2})$/;
  if (view.qqq?.snapshot && (!series || !nqDelivery.test(series) ||
      series.match(nqDelivery)?.[1] !== target.match(nqDelivery)?.[1])) {
    view.status = "Unavailable";
    view.strikes = []; view.series = []; view.lines = []; view.totals = undefined;
    view.reason = "Option delivery changed";
  }
  // Bind wall selection to the expiration set as well as its strike.
  view.lines = view.lines.map(line => {
    if (!line.id || !/^(qqq|nq):[CP]:/.test(line.id)) return line;
    const side = line.id.split(":")[1];
    const members = view.series.filter(r=>r.price===line.price && r.side===side).map(r=>[r.delivery,r.expiry,r.strike]).sort();
    return {...line,optionKey:JSON.stringify([target,series,view.scope,view.qqq?.snapshot?.expirations,members])};
  });
  const selected = desk.selection.get();
  view.quality = optionQuality(view,desk.options.get().find(v=>v.source===view.source));
  desk.hover.set(null);
  desk.options.set(desk.options.get().map(v => v.source === view.source ? view : v));
  if (selected?.id?.startsWith(view.source+":")) {
    desk.selection.set(resolveOptionSelection(view,selected,target));
  }
}

function sourceEnabled(l: QqqLine, layout: Layout) {
  if (l.id?.startsWith("spy:")) return layout.flags.spy;
  if (l.id?.startsWith("ndx:")) return layout.flags.ndx;
  return layout.flags.qqq || !/^qqq:[CP]:/.test(l.id ?? "");
}

export function showLine(l: QqqLine, layout: Layout) {
  const k = l.id?.split(":")[1], f = layout.flags;
  if (!sourceEnabled(l, layout)) return false;
  if (k === "C" || k === "P") return (k === "C" ? f.calls : f.puts) && (!l.secondary || f.secondary);
  if (k === "flip") return f.flip;
  if (k === "move") return f.move;
  if (k === "cluster") return f.clusters;
  if (k === "book") return f.liquidity;
  if (k === "vwap") return f.vwapLabel;
  return !!f[k as keyof typeof f];
}

export function useLevels(desk: Desk, layout: Layout) {
  useEffect(() => {
    function compute() {
      // Expired walls stay in the Options panel as a closed record, not on the chart.
      const lines = desk.options.get().flatMap(view => view.qqq?.expired ? [] : view.lines).concat(desk.spy.get().lines,desk.context.get().lines).filter(l => {
        if (!sourceEnabled(l, layout)) return false;
        if (/^(spy|ndx|mnq):/.test(l.id ?? "")) return showLine(l, layout);
        const rank = l.label.match(/wall #(\d+)/);
        if (rank) return Number(rank[1]) <= layout.count || desk.selection.get()?.id === l.id;
        return !l.band && !l.id?.includes(":cluster:") || showLine(l, layout);
      });
      const session = desk.session.get();
      const add = (id: string, name: string, price: number, color: string, stamp: number, detail: string, source = "ProjectX · 5m") => {
        lines.push({ id: "market:"+id+":"+name, label: name, price, color, detail: [detail], quoted: stamp/1000,
          source, muted: false, clockOffset: 0, freshness: "as of ", badgeOnly: id === "vwap", dashed: true, secondary: true });
      };
      if (session) {
        const stamp = session.stamp;
        const delayed = desk.sessionError.get() || session.partial;
        const quality = delayed ? " · Partial" : "";
        if (stamp && session.vwap != null) add("vwap", "5m VWAP"+quality, session.vwap, "#e2af59", stamp, "5m typical price · 18:00 ET reset");
        for (const [id, name, range, at, hint] of [
          ["session", "Session"+quality, session.range, stamp, "Since 18:00 ET"],
          ["previous", "Previous"+(session.priorPartial ? " · Partial" : ""), session.previous, session.priorStamp, "Prior recorded session"],
          ["opening", "OR"+(session.openingForming ? " · Forming" : quality), session.opening, stamp, "09:30–09:45 ET"],
          ["overnight", "Overnight"+quality, session.overnight, stamp, "18:00–09:30 ET"],
        ] as const) {
          if (!range || !at || ((id === "opening" || id === "overnight") && !layout.flags[id])) continue;
          for (const side of ["high","low"] as const)
            add(id, name+" "+side, range[side], "#90b4c6", at, hint+" · "+etDate.format(at)+" ET");
        }
      }
      const b = desk.depth.get().book;
      if (b) for (const side of ["bids","asks"] as const) {
        const biggest = b[side].slice().sort((a,b) => b[1]-a[1])[0];
        if (biggest) add("book", side === "bids" ? "Bid peak" : "Ask peak", biggest[0], "#5caaff", b.timestampMs,
          count(biggest[1])+" resting contracts · largest received "+side.slice(0,-1), "ProjectX · DOM");
      }
      if (layout.flags.profile) {
        const p = desk.tape.distribution.get();
        if (p) for (const [name, price] of [["POC",p.poc.price],["VAH",p.high],["VAL",p.low]] as const)
          add("profile", name, price, "#edb961", desk.tape.rows.at(-1)?.at ?? desk.tape.since, "70% value area · observed prints only", "ProjectX · tape");
      }
      desk.lines.set(lines.sort((a,b) => b.price-a.price));
    }
    compute();
    const stops = [desk.options, desk.spy, desk.context, desk.selection, desk.session, desk.sessionError, desk.depth, desk.tape.distribution].map(s => s.subscribe(compute));
    return () => stops.forEach(stop => stop());
  }, [desk, layout]);
}
