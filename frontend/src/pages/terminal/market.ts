import { useEffect, useSyncExternalStore } from "react";
import { botsApi, streamProjectXMarketTrades, type MarketTradesStreamCallbacks } from "../../lib/api";
import type { MarketTradeBatch, MarketTradePrint } from "../../lib/marketTradeTypes";
import type { ProjectXMarketCandle, ProjectXMarketDepthState } from "../../lib/types";
import { buildVwapData, type BotChartMarket } from "../bot/botChartData";
import { marketClock, marketNow } from "../bot/heatmapClock";
import { EQUITY_CALENDAR_VERSION, isFuturesSessionOpen } from "../bot/botCandleGaps";
import { sessionStartMs } from "../bot/heatmapHistory";
import { OrderBookStore } from "../bot/orderBook";
import type { PriceFeedStatus } from "../bot/priceFeedStatus";
import { useOrderBookStream } from "../bot/useOrderBookStream";
import { useStreamVisibility } from "../bot/useStreamVisibility";
import { price, type QqqLine } from "../bot/qqqOverlay";
import type { OptionView } from "./options";
import type { SpyView } from "./spy";
import type { ContextView } from "./context";
import { RestingProfile } from "./resting";
import { closedReturn, type ReturnSample } from "./pairedReturns";

export function atom<T>(initial: T) {
  let value = initial;
  const subscribers = new Set<() => void>();
  return {
    get: () => value,
    set(next: T) {
      if (Object.is(value, next)) return;
      value = next;
      subscribers.forEach(fn => fn());
    },
    subscribe(fn: () => void) { subscribers.add(fn); return () => { subscribers.delete(fn); }; },
  };
}
export function useRead<T>(store: ReturnType<typeof atom<T>>): T {
  return useSyncExternalStore(store.subscribe, store.get);
}
export const px = (n?: number | null) => n == null || !Number.isFinite(n) ? "—" : price(n);
export const signed = (n: number) => (n > 0 ? "+" : "") + n.toFixed(2);
export const count = (n?: number | null) => n == null ? "—" : n.toLocaleString("en-US");
export const etClock = new Intl.DateTimeFormat("en-US", { timeZone: "America/New_York", hourCycle: "h23", hour: "2-digit", minute: "2-digit", second: "2-digit" });
export const etDate = new Intl.DateTimeFormat("en-US", { timeZone: "America/New_York", month: "short", day: "numeric", hourCycle: "h23", hour: "2-digit", minute: "2-digit" });
export const etDay = new Intl.DateTimeFormat("en-US", { timeZone: "America/New_York", month: "short", day: "numeric" });
export const direction = (value: number) => value > 0 ? "tm-up" : value < 0 ? "tm-down" : "";

const barMs = 300_000;
export function sessionCoverage(rows: ProjectXMarketCandle[], start:number, now:number, minutes:number) {
  const step = minutes*60000;
  const available = new Map(rows.map(row=>[Date.parse(row.timestamp),row]));
  let expected=0, missing=0, stale=0;
  for (let time=start; time<=now && time<start+23*3600000; time+=step) {
    if (!isFuturesSessionOpen(time,"MNQ")) continue;
    expected++;
    const row=available.get(time);
    if (!row || row.unit !== "minute" || row.unit_number !== minutes) { missing++; continue; }
    if (row.is_partial) {
      const age=now-Date.parse(row.fetched_at ?? "");
      if (time+step<=now || !Number.isFinite(age) || age>=20000 || age < -2000 || row.source==="cache_fallback") stale++;
    }
  }
  return {calendar:EQUITY_CALENDAR_VERSION,expected,missing,stale,complete:expected>0 && missing===0 && stale===0};
}

export function summarize(rows: ProjectXMarketCandle[], now: number) {
  const start = sessionStartMs(now);
  const current = rows.filter(r => Date.parse(r.timestamp) >= start && Date.parse(r.timestamp) <= now);
  const last = current.at(-1);
  const previous = rows.filter(r => Date.parse(r.timestamp) < start);
  const priorStart = previous.length ? sessionStartMs(Date.parse(previous.at(-1)!.timestamp)) : start;
  const prior = previous.filter(r => Date.parse(r.timestamp) >= priorStart);
  const range = (bars: ProjectXMarketCandle[]) => bars.length ? {
    high: Math.max(...bars.map(c => c.high)), low: Math.min(...bars.map(c => c.low)),
  } : null;
  const regular = start + 15.5 * 3600_000; // No Sunday morning DST transition inside a trading session.
  const overnight = current.filter(c => Date.parse(c.timestamp) < regular);
  const opening = current.filter(c => Date.parse(c.timestamp) >= regular && Date.parse(c.timestamp) < regular + 3*barMs);
  const completeStart = current.length && Date.parse(current[0].timestamp) === start;
  const coverage = sessionCoverage(current,start,now,5);
  const regularBars = current.filter(c => Date.parse(c.timestamp) >= regular && Date.parse(c.timestamp) < regular+6.5*3600_000);
  const uncertain = marketClock.uncertaintyMs;
  return {
    start, range: range(current), previous: range(prior), overnight: range(overnight), opening: range(opening),
    openingForming: now < regular + 3*barMs, open: completeStart ? current[0].open : null,
    volume: last ? current.reduce((sum, c) => sum+c.volume, 0) : null,
    vwap: buildVwapData(current).at(-1)?.value ?? null,
    stamp: last ? Date.parse(last.fetched_at ?? last.timestamp) : null,
    coverage, uncertaintyMs:uncertain,
    regularVwap: buildVwapData(regularBars,{sessionStartTime:"09:30"}).at(-1)?.value ?? null,
    partial: !completeStart || !coverage.complete || (uncertain !== null && uncertain > 1000),
    priorPartial: !sessionCoverage(prior,priorStart,start-1,5).complete,
    priorStamp: prior.length ? Date.parse(prior.at(-1)!.timestamp) : null,
  };
}

type Print = MarketTradePrint & { at: number };
export type Bin = { price: number; volume: number; buy: number; sell: number };
export function profile(bins: Bin[]) {
  const rows = bins.slice().sort((a,b) => a.price-b.price);
  const total = rows.reduce((v, r) => v+r.volume, 0);
  if (!total) return null;
  const peak = rows.reduce((i,r,j) => r.volume > rows[i].volume ? j : i, 0);
  let lo = peak, hi = peak, covered = rows[peak].volume;
  while (covered < total*.7 && (lo > 0 || hi+1 < rows.length)) {
    if ((rows[lo-1]?.volume ?? -1) >= (rows[hi+1]?.volume ?? -1)) covered += rows[--lo].volume;
    else covered += rows[++hi].volume;
  }
  return { rows, total, poc: rows[peak], low: rows[lo].price, high: rows[hi].price, covered };
}

export function flowStats(rows: Print[], now: number, minutes: number) {
  const start = now - minutes*60_000;
  const points = Array.from({length: 60}, () => ({ buy: 0, sell: 0, unknown: 0, cvd: 0 }));
  let buy = 0, sell = 0, unknown = 0;
  for (const r of rows) {
    if (r.at < start || r.at > now) continue;
    points[Math.min(59, Math.floor((r.at-start)/(minutes*1000)))][r.side] += r.volume;
    if (r.side === "buy") buy += r.volume;
    else if (r.side === "sell") sell += r.volume;
    else unknown += r.volume;
  }
  let delta = 0;
  for (const point of points) point.cvd = delta += point.buy-point.sell;
  return { points, buy, sell, unknown, delta, lower:delta-unknown, upper:delta+unknown };
}

export class TradeTape {
  private listeners = new Set<MarketTradesStreamCallbacks>();
  private ids = new Set<string>();
  private bins = new Map<number, Bin>();
  private state: ProjectXMarketDepthState | null = null;
  private gaps: [number,number][] = [];
  private pausedAt: number | null = null;
  private evictedThrough = -Infinity;
  private lastEvidence = marketNow();
  private pending = false;
  private profileChanged = false;
  private start = sessionStartMs(marketNow());
  private end = this.start + 24*3600_000;
  rows: Print[] = [];
  dropped = 0;
  interrupted = false;
  limited = false;
  since = marketNow();
  tick = atom(0);
  distribution = atom<ReturnType<typeof profile>>(null);
  contract: string;
  constructor(contract: string) { this.contract = contract; }

  subscribe = (contract: string, callbacks: MarketTradesStreamCallbacks) => {
    if (contract !== this.contract) return () => {};
    this.listeners.add(callbacks);
    if (this.state) callbacks.onState(this.state);
    return () => { this.listeners.delete(callbacks); };
  };
  footprint = (contract: string, callbacks: MarketTradesStreamCallbacks) => {
    if (contract !== this.contract) return () => {};
    // No event-loop turn between the boundary, retained evidence and live subscription.
    const start = Math.max(this.since, this.evictedThrough+1);
    callbacks.onTrades({contract_id:contract,trades:[],dropped:0,replay_start_ms:start});
    for (const [from,to] of this.gaps) {
      callbacks.onTrades({contract_id:contract,trades:[],dropped:0,gap_from_ms:from,gap_to_ms:to});
    }
    for (let i=0; i<this.rows.length; i+=256) {
      callbacks.onTrades({contract_id:contract,trades:this.rows.slice(i,i+256),dropped:0});
    }
    return this.subscribe(contract,callbacks);
  };
  private gap(from: number, to: number) {
    this.interrupted = true;
    this.gaps.push([Math.min(from,to),Math.max(from,to)]);
    if (this.gaps.length > 128) {
      const [lo,hi] = this.gaps.shift()!;
      this.gaps[0] = [Math.min(lo,this.gaps[0][0]),Math.max(hi,this.gaps[0][1])];
    }
  }
  missing(start:number, end:number) {
    return start < this.since || start <= this.evictedThrough || (this.pausedAt !== null && this.pausedAt <= end)
      || this.gaps.some(([lo,hi]) => lo <= end && hi >= start);
  }
  status = (state: ProjectXMarketDepthState) => {
    if (state.contract_id !== this.contract) return;
    const at = state.observed_at_ms ?? marketNow();
    if (state.state !== "connected" && this.state?.state === "connected") {
      this.pausedAt = state.observed_at_ms ?? Math.min(this.lastEvidence,at);
      this.interrupted = true;
    } else if (state.state === "connected") {
      if (this.pausedAt !== null) this.gap(this.pausedAt, Math.max(this.pausedAt,at-1));
      else if (!this.state || this.state.state !== "connected") this.since = Math.max(this.since, at);
      this.pausedAt = null;
      this.lastEvidence = at;
    }
    this.state = state;
    this.pending = true;
    this.listeners.forEach(listener => listener.onState(state));
  };
  get connection() { return this.state?.state ?? "connecting"; }
  private roll(now: number) {
    if (now < this.end) return;
    const start = sessionStartMs(now);
    if (start === this.start) return;
    this.start = start;
    this.end = start + 24*3600_000;
    this.bins.clear();
    this.rows = [];
    this.ids.clear();
    this.dropped = 0;
    this.gaps = [];
    this.evictedThrough = -Infinity;
    this.pausedAt = this.connection === "connected" ? null : now;
    this.lastEvidence = now;
    this.interrupted = this.limited = false;
    this.since = now;
    this.pending = this.profileChanged = true;
  }
  add = (batch: MarketTradeBatch) => {
    if (batch.contract_id !== this.contract) return;
    const now = marketNow();
    this.roll(now);
    this.dropped += batch.dropped;
    let from = batch.gap_from_ms, to = batch.gap_to_ms;
    if (batch.dropped && (from == null || to == null)) {
      from = this.lastEvidence;
      to = now;
    }
    const accepted: MarketTradePrint[] = [];
    let dropped = batch.dropped;
    for (const trade of batch.trades) {
      if (this.ids.has(trade.id)) continue;
      const at = Date.parse(trade.timestamp);
      if (!Number.isFinite(at) || at < this.start || at > now + 5000 || !Number.isSafeInteger(trade.price*4)
          || trade.price <= 0 || !Number.isSafeInteger(trade.volume) || trade.volume <= 0) {
        const lostAt = Number.isFinite(at) && at >= this.start && at <= now+5000 ? at : now;
        from = Math.min(from ?? lostAt,lostAt);
        to = Math.max(to ?? lostAt,lostAt);
        this.dropped++;
        dropped++;
        continue;
      }
      accepted.push(trade);
      this.ids.add(trade.id);
      this.rows.push({ ...trade, at });
      const entry = this.bins.get(trade.price);
      if (!entry && this.bins.size >= 16000) { this.limited = true; continue; }
      const bin = entry ?? { price: trade.price, buy: 0, sell: 0, volume: 0 };
      bin.volume += trade.volume;
      if (trade.side !== "unknown") bin[trade.side] += trade.volume;
      this.bins.set(trade.price, bin);
      this.profileChanged = true;
    }
    if (this.rows.length > 62000) {
      for (const r of this.rows.splice(0, this.rows.length-60000)) {
        this.ids.delete(r.id);
        this.evictedThrough = Math.max(r.at,this.evictedThrough);
      }
    }
    if (from !== undefined && to !== undefined) this.gap(from,to);
    this.lastEvidence = now;
    this.pending = true;
    this.listeners.forEach(listener => listener.onTrades({ ...batch, trades: accepted, dropped, gap_from_ms:from, gap_to_ms:to }));
  };
  paint = () => {
    this.roll(marketNow());
    if (this.pending) { this.pending = false; this.tick.set(this.tick.get()+1); }
  };
  updateProfile = () => {
    if (!this.profileChanged) return;
    this.profileChanged = false;
    this.distribution.set(profile([...this.bins.values()].map(r => ({ ...r }))));
  };
}

type Book = NonNullable<ReturnType<OrderBookStore["getLiquiditySnapshot"]>>;
export interface Depth {
  book: Book | null; status: string; changes: Map<string, number>; removed: number;
  resting?: ReturnType<RestingProfile["view"]>;
}
export function observeDepth(store: OrderBookStore, last: Book | null): Depth {
  const now = marketNow();
  const book = store.getLiquiditySnapshot(now,last);
  const meta = store.getMetaSnapshot();
  const changes = new Map<string, number>();
  let removed = 0;
  if (book && last && book !== last && book.generation === last.generation) {
    for (const side of ["asks","bids"] as const) {
      const before = new Map(last[side]);
      for (const [p,q] of book[side]) {
        const d = q - (before.get(p) ?? 0);
        if (d) changes.set(side+p, d);
        before.delete(p);
      }
      for (const size of before.values()) removed += size;
    }
  }
  const status = book ? store.quality(now, book) : meta.connection === "connected" ? meta.hasSnapshot && meta.hasDepth ? "Stale" : "Rebuilding" :
    meta.connection === "market_closed" ? "Closed" : meta.connection;
  return { book, status, changes, removed };
}

export function depthFrame(store: OrderBookStore, previous: Depth, resting?: RestingProfile): Depth {
  const next = observeDepth(store,previous.book);
  if (next.book) next.resting = resting?.view();
  // Clear a one-frame delta once. Staleness and resting updates remain
  // independent of any new price-level event.
  if (next.book === previous.book && next.status === previous.status &&
      next.resting === previous.resting && !previous.changes.size && !previous.removed) {
    return previous;
  }
  return next;
}

export function createDesk(market: BotChartMarket, owner: string, paired = false) {
  const id = market.contract_id;
  const quote = atom<{ price: number | null; status?: PriceFeedStatus; warning?: string; move: number }>({ price: null, move: 0 });
  return {
    market, owner, id, paired, mes: id.startsWith("CON.F.US.MES."), quote, tape: new TradeTape(id), store: new OrderBookStore(id, 10, 250),
    publish(price: number | null, status: PriceFeedStatus, warning?: string) {
      const last = quote.get().price;
      quote.set({ price, status, warning, move: price != null && last != null ? price-last : 0 });
    },
    resting: new RestingProfile(id),
    depth: atom<Depth>({ book: null, status: "Connecting", changes: new Map(), removed: 0 }),
    session: atom<ReturnType<typeof summarize> | null>(null),
    sessionError: atom(false), now: atom(marketNow()),
    lastReturn: atom<ReturnSample|null>(null),
    hover: atom<number | null>(null), selection: atom<QqqLine | null>(null),
    options: atom<OptionView[]>([]),
    context: atom<ContextView>({status:"Connecting", lines:[]}),
    spy: atom<SpyView>({status: "", lines: []}),
    lines: atom<QqqLine[]>([]),
  };
}
export type Desk = ReturnType<typeof createDesk>;

export function useMarket(desk: Desk) {
  const { id, store, tape } = desk;
  const withTape = !desk.paired;
  const enabled = useStreamVisibility();
  useOrderBookStream(id, store, desk.resting.stream);
  useEffect(() => {
    if (!enabled) return;
    let active = true;
    // The two-chart workspace needs only price and depth per contract. Leave
    // browser connections available for candle and option reads.
    const stop = withTape && streamProjectXMarketTrades(id, {
      onState: s => { if (active) tape.status(s); }, onTrades: batch => { if (active) tape.add(batch); },
    });
    const paint = window.setInterval(() => {
      if (withTape) tape.paint();
      desk.depth.set(depthFrame(store,desk.depth.get(),desk.resting));
    }, 200);
    const clock = window.setInterval(() => { desk.now.set(marketNow()); if (withTape) tape.updateProfile(); }, 1000);
    return () => {
      active = false;
      if (stop) {
        stop();
        tape.status({ contract_id: id, state: "disconnected" });
      }
      desk.depth.set({ book: null, status: "Paused", changes: new Map(), removed: 0 });
      window.clearInterval(paint);
      window.clearInterval(clock);
    };
  }, [desk, enabled, id, store, tape, withTape]);
  useEffect(() => {
    // One fixed 5m context, independent of viewport, pan and timeframe. Refresh just the tail.
    const bars = new Map<number, ProjectXMarketCandle>();
    let pending: AbortController | undefined, active = true;
    async function read() {
      if (document.hidden || pending) return;
      pending = new AbortController();
      const timeout = window.setTimeout(() => pending?.abort(), 30000);
      const now = marketNow();
      const start = sessionStartMs(now);
      const initial = !bars.size || desk.session.get()?.start !== start || desk.sessionError.get() ||
        (isFuturesSessionOpen(now, desk.market.symbol) && now-Math.max(...bars.keys()) > 4*barMs);
      try {
        const { signal } = pending;
        const load = (from: number) => botsApi.getCandles({
          contractId: id, symbol: desk.market.symbol ?? undefined, live: false, unit: "minute", unitNumber: 5, includePartialBar: true,
          start: new Date(from).toISOString(), end: new Date(now).toISOString(), limit: initial ? 700 : 5,
        }, { signal });
        const prior = sessionStartMs(start-3600_000);
        let rows = await load(initial ? prior : now-4*barMs);
        // A full market holiday leaves that session empty. Step back to the one before it.
        if (initial && !rows.some(r => Date.parse(r.timestamp) < start)) rows = await load(sessionStartMs(prior-3600_000));
        if (!active) return;
        if (pending.signal.aborted) { desk.sessionError.set(true); desk.lastReturn.set(null); return; }
        if (desk.paired) desk.lastReturn.set(closedReturn(rows,id,marketNow()));
        // Drop only sessions outside the bounded context window.
        const oldest = sessionStartMs(prior-3600_000);
        for (const time of bars.keys()) if (time < oldest) bars.delete(time);
        let accepted = 0;
        for (const r of rows) {
          if (r.contract_id === id && r.unit === "minute" && r.unit_number === 5 &&
            [r.open,r.high,r.low,r.close,r.volume,Date.parse(r.timestamp)].every(Number.isFinite) && r.volume >= 0)
          {
            const time = Date.parse(r.timestamp);
            if (time < oldest || time > now || (r.is_partial && bars.get(time)?.is_partial === false)) continue;
            if (r.source !== "cache_fallback") accepted++;
            bars.set(time,r);
          }
        }
        desk.session.set(summarize([...bars.entries()].sort(([a],[b]) => a-b).map(([,r]) => r), now));
        desk.sessionError.set(!accepted && isFuturesSessionOpen(now, desk.market.symbol));
      } catch { if (active) { desk.sessionError.set(true); desk.lastReturn.set(null); } }
      finally { window.clearTimeout(timeout); pending = undefined; }
    }
    void read();
    const timer = window.setInterval(read, 20000);
    document.addEventListener("visibilitychange", read);
    return () => { active = false; pending?.abort(); window.clearInterval(timer); document.removeEventListener("visibilitychange", read); };
  }, [id, desk]);
}
