import type { MarketTradeBatch } from "../../lib/marketTradeTypes";
import type { ProjectXMarketDepthState } from "../../lib/types";

export const FOOTPRINT_CANDLES = 24;
const MAX_LEVELS = 8192;
const MAX_IDS = 20_000;

export interface FootprintVolume { sell: number; buy: number; unknown: number }
export interface FootprintCandle extends FootprintVolume {
  start: number;
  levels: Map<number, FootprintVolume>;
  limited: boolean;
}

/** One delivery and chart interval. Retain aggregates and recent delivery IDs only. */
export class FootprintBook {
  readonly candles = new Map<number, FootprintCandle>();
  readonly contract: string;
  readonly intervalMs: number;
  levelRevision = 0;
  revision = 0;
  state: ProjectXMarketDepthState["state"] = "reconnecting";
  private startedAt: number | null = null;
  private interruptedAt: number | null = null;
  private lastEvidence: number | null = null;
  private gaps: [number, number][] = [];
  private ids = new Set<string>();
  private evictedThrough = -Infinity;

  constructor(contract: string, intervalMs: number) {
    this.contract = contract;
    this.intervalMs = intervalMs;
  }

  bucket(at: number) {
    return Math.floor(at / this.intervalMs) * this.intervalMs;
  }

  setState(state: ProjectXMarketDepthState["state"], at: number, transportLoss = false) {
    if (state === "connected") {
      this.startedAt ??= at;
      if (this.interruptedAt !== null) {
        this.markGap(Math.min(this.interruptedAt, at), Math.max(this.interruptedAt, at - 1));
      }
      this.interruptedAt = null;
      this.lastEvidence = at;
    } else if (this.state === "connected") {
      this.interruptedAt = transportLoss ? Math.min(this.lastEvidence ?? at, at) : at;
    }
    this.state = state;
    this.revision++;
  }

  private markGap(from: number, to: number) {
    // Save bucket ranges so a late first print in an affected candle is also partial.
    let first = this.bucket(Math.min(from, to)), last = this.bucket(Math.max(from, to));
    if (last <= this.evictedThrough) return;
    this.gaps = this.gaps.filter(([lo, hi]) => {
      if (hi <= this.evictedThrough) return false;
      if (hi + this.intervalMs < first || lo - this.intervalMs > last) return true;
      first = Math.min(first, lo);
      last = Math.max(last, hi);
      return false;
    });
    this.gaps.push([first, last]);
    this.gaps.sort((a, b) => a[0] - b[0]);
    if (this.gaps.length > FOOTPRINT_CANDLES * 2) {
      const [oldest] = this.gaps.shift()!;
      this.gaps[0][0] = oldest;
    }
  }

  partial(candle: FootprintCandle) {
    return candle.limited || this.startedAt === null || candle.start < this.startedAt ||
      (this.interruptedAt !== null && candle.start + this.intervalMs > this.interruptedAt) ||
      this.gaps.some(([lo, hi]) => lo <= candle.start && candle.start <= hi);
  }

  add(batch: MarketTradeBatch, receivedAt: number) {
    if (batch.contract_id !== this.contract) return;
    if (batch.replay_start_ms !== undefined) {
      // Synchronous replacement from one retained snapshot. The rolling
      // delivery-ID cache is only for adjacent stream retransmissions.
      this.candles.clear();
      this.ids.clear();
      this.gaps = [];
      this.evictedThrough = -Infinity;
      this.interruptedAt = null;
      this.startedAt = this.lastEvidence = batch.replay_start_ms;
      this.state = "connected";
      this.levelRevision++;
    }
    const previousEvidence = this.lastEvidence ?? receivedAt;
    if (this.state !== "connected" && batch.trades.length) this.setState("connected", receivedAt);
    this.lastEvidence = receivedAt;
    if (batch.gap_from_ms !== undefined && batch.gap_to_ms !== undefined) {
      this.markGap(batch.gap_from_ms, batch.gap_to_ms);
    } else if (batch.dropped) {
      // Older servers send only a loss count. Include the batch's provider times.
      const times = batch.trades.map(trade => Date.parse(trade.timestamp)).filter(Number.isFinite);
      this.markGap(Math.min(previousEvidence, receivedAt, ...times), Math.max(receivedAt, ...times));
    }
    for (const trade of batch.trades) {
      const start = this.bucket(Date.parse(trade.timestamp));
      if (!Number.isFinite(start) || start <= this.evictedThrough || this.ids.has(trade.id)) continue;
      this.ids.add(trade.id);
      if (this.ids.size > MAX_IDS) this.ids.delete(this.ids.values().next().value!);
      const tick = trade.price * 4;
      if (!Number.isSafeInteger(tick) || tick <= 0 || !Number.isSafeInteger(trade.volume) || trade.volume <= 0) {
        this.markGap(start, start);
        continue;
      }
      let candle = this.candles.get(start);
      if (!candle) {
        if (this.candles.size >= FOOTPRINT_CANDLES) {
          const oldest = Math.min(...this.candles.keys());
          if (start < oldest) continue;
          this.candles.delete(oldest);
          this.evictedThrough = oldest;
        }
        candle = { start, sell: 0, buy: 0, unknown: 0, levels: new Map(), limited: false };
        this.candles.set(start, candle);
      }
      let level = candle.levels.get(tick);
      if (!level) {
        if (candle.levels.size >= MAX_LEVELS) { candle.limited = true; continue; }
        level = { sell: 0, buy: 0, unknown: 0 };
        candle.levels.set(tick, level);
        this.levelRevision++;
      }
      level[trade.side] += trade.volume;
      candle[trade.side] += trade.volume;
    }
    this.revision++;
  }
}
