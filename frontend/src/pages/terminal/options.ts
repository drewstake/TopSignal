import { useEffect } from "react";
import { requestJson } from "../../lib/api";
import type { Snapshot } from "../bot/NasdaqGexPanel";
import { chartLines, defaults, providers, usd, type Feed, type QqqLine } from "../bot/qqqOverlay";
import type { Layout } from "./layout";
import { count, etDate, px, type Desk } from "./market";

export type Source = "qqq" | "nq";
type Side = "C" | "P";
export interface Series {
  side: Side; strike: number; expiry: string; price: number; exposure: number; oi: number;
  volume?: number | null; quoted?: number; source?: string; delivery?: string;
  iv?: number | null; delta?: number | null; gamma?: number | null; theta?: number | null;
  vega?: number | null; rho?: number | null; bid?: number | null; ask?: number | null; last?: number | null;
}
interface Chain { dates?: string[]; series?: Series[] }
export interface Strike {
  price: number; strike: number; rows: Series[]; C: number; P: number; oi: number; volume: number | null;
}
export interface OptionView {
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
  view.series = feed.series ?? [];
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
      label: "QQQ "+(type === "flip" ? "Gamma flip" : band ? line.label : "GEX cluster") });
  }
  return view;
}
export function nativeView(data: Snapshot & Chain, scope: string, start: number): OptionView {
  const status = !data.source || !data.series?.length ? "Unavailable" :
    data.mode === "live" ? "Live" : data.mode === "intraday" ? "Intraday estimate" : "Daily snapshot";
  const view: OptionView = { ...empty("nq", scope), nq: data, status, name: data.source ?? "NQ", reason: data.reason,
    at: data.valued_at || undefined, expires: data.as_of+65, dates: data.dates ?? [], clockOffset: data.as_of-start };
  if (status === "Unavailable") {
    view.reason ??= "No eligible native NQ rows for this filter and delivery.";
    return view;
  }
  view.series = data.series!;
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
  return view;
}

export function useOptions(desk: Desk, source: Layout["source"], scope: string) {
  useEffect(() => {
    const sources: Source[] = source === "compare" ? ["qqq", "nq"] : [source];
    desk.options.set(sources.map(s => empty(s, scope)));
    desk.selection.set(null);
    const dispose = sources.map(s => {
      let active = true, pending: AbortController | undefined;
      const send = (view: OptionView) => {
        if (active) desk.options.set(desk.options.get().map(v => v.source === s ? view : v));
      };
      async function read() {
        if (pending || document.hidden) return;
        const start = Date.now()/1000;
        pending = new AbortController();
        const timer = window.setTimeout(() => pending?.abort(), 10000);
        try {
          const args = { query: { contract: desk.id, source: s, scope }, signal: pending.signal };
          const path = "/api/market-data/nasdaq-gex/terminal";
          const view = s === "qqq" ? qqqView(await requestJson<Feed & Chain>(path, args), scope, start)
            : nativeView(await requestJson<Snapshot & Chain>(path, args), scope, start);
          if (view.qqq?.snapshot && view.qqq.snapshot.contract.split(".").at(-1) !== desk.id.split(".").at(-1)) throw Error();
          send(view);
        } catch {
          send({ ...empty(s,scope), status: "Unavailable", reason: "Chain disconnected. Retrying automatically." });
        } finally { window.clearTimeout(timer); pending = undefined; }
      }
      void read();
      const poll = window.setInterval(read, s === "qqq" ? 6000 : 30000);
      const age = window.setInterval(() => {
        const v = desk.options.get().find(row => row.source === s);
        if (!v?.expires || ["Closed","Stale","Unavailable"].includes(v.status) || Date.now()/1000+v.clockOffset < v.expires) return;
        send({ ...v, status: "Stale", lines: v.lines.map(l => ({ ...l, muted: true, freshness: "Stale · " })) });
      }, 1000);
      document.addEventListener("visibilitychange", read);
      return () => { active = false; pending?.abort(); window.clearInterval(age); window.clearInterval(poll); document.removeEventListener("visibilitychange", read); };
    });
    return () => dispose.forEach(fn => fn());
  }, [desk, source, scope]);
}

interface SpyFeed {
  status: "live" | "closed" | "unavailable"; server_time: number;
  contract?: string; available?: number; expires?: number; ratio?: number;
  walls?: {side: Side; strike: number; price: number}[];
}

export function spyLines(feed: SpyFeed, contract: string, start: number): QqqLine[] {
  const { available, expires, walls, ratio, server_time: now } = feed;
  const clockOffset = now-start;
  if (feed.status !== "live" || feed.contract !== contract.replace(/\.[EM]?NQ\./, ".MNQ.") ||
      !available || !expires || !ratio || !(available <= now && Date.now()/1000+clockOffset < expires) ||
      walls?.length !== 2 || walls[0].side !== "C" || walls[1].side !== "P" ||
      walls.some(w => !(w.strike > 0 && w.price > 0))) return [];
  return walls.map(({side, strike, price}) => ({
    id: "spy:"+side+":"+strike, label: "SPY "+(side === "C" ? "Call" : "Put")+" $"+strike,
    price, color: wallColor[side], secondary: false, dashed: true, muted: false,
    quoted: available, clockOffset, source: "Public · Webull · MNQ", freshness: "Published ",
    detail: ["SPY 0DTE "+(side === "C" ? "call" : "put")+" wall · $"+strike,
      "Estimated futures price · SPY × "+ratio.toFixed(4), "Cross-index comparison only"],
  }));
}

export function useSpy(desk: Desk, enabled: boolean) {
  useEffect(() => {
    let active = true, pending: AbortController | undefined, expiry: number | undefined;
    function publish(status: string, lines: QqqLine[] = []) {
      window.clearTimeout(expiry);
      const id = desk.selection.get()?.id;
      if (id?.startsWith("spy:") && !lines.some(l => l.id === id)) desk.selection.set(null);
      desk.spy.set({status, lines});
    }
    async function read() {
      if (pending || document.hidden) return;
      const start = Date.now()/1000;
      pending = new AbortController();
      const timeout = window.setTimeout(() => pending?.abort(), 5000);
      try {
        const feed = await requestJson<SpyFeed>("/api/market-data/nasdaq-gex/terminal/spy",
          {query: {contract: desk.id}, signal: pending.signal});
        if (!active) return;
        const lines = spyLines(feed, desk.id, start);
        if (!lines.length) return publish(feed.status === "closed" ? "Closed" : "Unavailable");
        publish("Live", lines);
        expiry = window.setTimeout(() => publish("Stale"), (feed.expires! - lines[0].clockOffset)*1000-Date.now());
      } catch {
        if (active) publish("Unavailable");
      } finally { window.clearTimeout(timeout); pending = undefined; }
    }
    publish(enabled ? "Connecting" : "");
    if (!enabled) return;
    void read();
    const poll = window.setInterval(read, 3000);
    document.addEventListener("visibilitychange", read);
    return () => {
      active = false;
      pending?.abort();
      window.clearTimeout(expiry);
      window.clearInterval(poll);
      document.removeEventListener("visibilitychange", read);
    };
  }, [desk, enabled]);
}

function sourceEnabled(l: QqqLine, layout: Layout) {
  if (l.id?.startsWith("spy:")) return layout.flags.spy;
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
  return !!f[k as keyof typeof f];
}

export function useLevels(desk: Desk, layout: Layout) {
  useEffect(() => {
    function compute() {
      const lines = desk.options.get().flatMap(view => view.lines).concat(desk.spy.get().lines).filter(l => {
        if (!sourceEnabled(l, layout)) return false;
        if (l.id?.startsWith("spy:")) return showLine(l, layout);
        const rank = l.label.match(/wall #(\d+)/);
        if (rank) return Number(rank[1]) <= layout.count || desk.selection.get()?.id === l.id;
        return !l.band && !l.id?.includes(":cluster:") || showLine(l, layout);
      });
      const session = desk.session.get();
      const add = (id: string, name: string, price: number, color: string, stamp: number, detail: string, source = "ProjectX · 5m") => {
        lines.push({ id: "market:"+id+":"+name, label: name, price, color, detail: [detail], quoted: stamp/1000,
          source, muted: false, clockOffset: 0, freshness: "as of ", dashed: true, secondary: true });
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
    const stops = [desk.options, desk.spy, desk.selection, desk.session, desk.sessionError, desk.depth, desk.tape.distribution].map(s => s.subscribe(compute));
    return () => stops.forEach(stop => stop());
  }, [desk, layout]);
}
