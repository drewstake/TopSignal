import type {
  ProjectXMarketDepthConnectionState,
  ProjectXMarketDepthSnapshot,
  ProjectXMarketDepthState,
  ProjectXMarketDepthUpdate,
} from "../../lib/types";

export type OrderBookSide = "ask" | "bid";
export type OrderBookLevelCount = 1 | 10 | 20 | 50 | "all";
export type OrderBookConnectionState = ProjectXMarketDepthConnectionState | "loading";
export type OrderBookUpdateResult = "applied" | "ignored" | "gap";

export interface OrderBookLevelView {
  price: number;
  size: number;
  depthPercent: number;
  isBest: boolean;
}

export interface OrderBookMetaSnapshot {
  contractId: string | null;
  connection: OrderBookConnectionState;
  message: string | null;
  hasSnapshot: boolean;
  hasDepth: boolean;
}

export interface OrderBookSpreadSnapshot {
  bestAsk: number | null;
  bestBid: number | null;
  spread: number | null;
}

export interface OrderBookDepthSnapshot {
  bidCount: number;
  askCount: number;
  visibleBidCount: number;
  visibleAskCount: number;
}

export interface OrderBookTotalsSnapshot {
  bidSize: number;
  askSize: number;
}

export interface OrderBookViewSnapshot {
  asks: OrderBookLevelView[];
  bids: OrderBookLevelView[];
  meta: OrderBookMetaSnapshot;
  spread: OrderBookSpreadSnapshot;
  sequence: number | null;
}

type StoreListener = () => void;

export function normalizeOrderBookContractId(contractId: string | null | undefined): string | null {
  const normalized = contractId?.trim().toUpperCase() ?? "";
  return normalized || null;
}

/**
 * A fine-grained external store. Rows subscribe to individual visible slots,
 * while status and spread subscribe independently. A depth delta therefore
 * does not rerender the panel shell or unchanged rows.
 */
interface ReceivedBook {
  contractId: string;
  timestampMs: number;
  captureId: string;
  generation: number;
  revision?: number;
  bids: Array<[number, number]>;
  asks: Array<[number, number]>;
}

export class OrderBookStore {
  private revision = 0;
  private contractId: string | null;
  private bids = new Map<number, number>();
  private asks = new Map<number, number>();
  private sequence: number | null = null;
  private lastTimestampMs: number | null = null;
  private bboMs: number | null = null;
  private ambiguous = false;
  private awaitingSnapshot = true;
  private generation = 0;
  // Observation-only continuity marker. Includes snapshot coalescing and brief
  // disconnects that can occur entirely between heatmap samples.
  private heatmapEpoch = 0;
  private readonly captureId = `live-${crypto.randomUUID()}`;
  private visibleLevelCount: OrderBookLevelCount;
  private askSlots: Array<OrderBookLevelView | null> = [];
  private bidSlots: Array<OrderBookLevelView | null> = [];
  private meta: OrderBookMetaSnapshot;
  private depth: OrderBookDepthSnapshot = { bidCount: 0, askCount: 0, visibleBidCount: 0, visibleAskCount: 0 };
  private spread: OrderBookSpreadSnapshot = { bestAsk: null, bestBid: null, spread: null };
  private totals: OrderBookTotalsSnapshot = { bidSize: 0, askSize: 0 };
  private readonly metaListeners = new Set<StoreListener>();
  private readonly depthListeners = new Set<StoreListener>();
  private readonly spreadListeners = new Set<StoreListener>();
  private readonly totalsListeners = new Set<StoreListener>();
  private readonly slotListeners = new Map<string, Set<StoreListener>>();
  private readonly presentationIntervalMs: number;
  private presentationTimer: ReturnType<typeof setTimeout> | null = null;

  constructor(contractId?: string | null, visibleLevelCount: OrderBookLevelCount = 20, presentationIntervalMs = 0) {
    this.presentationIntervalMs = presentationIntervalMs;
    this.contractId = normalizeOrderBookContractId(contractId);
    this.visibleLevelCount = visibleLevelCount;
    this.meta = {
      contractId: this.contractId,
      connection: this.contractId ? "loading" : "unavailable",
      message: this.contractId ? null : "Select a saved bot to view market depth.",
      hasSnapshot: false,
      hasDepth: false,
    };
  }

  getMetaSnapshot = (): OrderBookMetaSnapshot => this.meta;

  getSpreadSnapshot = (): OrderBookSpreadSnapshot => this.spread;

  getDepthSnapshot = (): OrderBookDepthSnapshot => this.depth;

  getTotalsSnapshot = (): OrderBookTotalsSnapshot => this.totals;

  cancelPendingPresentation = (): void => {
    if (this.presentationTimer !== null) clearTimeout(this.presentationTimer);
    this.presentationTimer = null;
  };

  /** Apply every provider event immediately; only batch ladder calculations and React notifications. */
  private schedulePresentation(): void {
    if (!this.presentationIntervalMs) { this.recomputeVisibleBook(); return; }
    if (this.presentationTimer !== null) return;
    this.presentationTimer = setTimeout(() => {
      this.presentationTimer = null;
      this.recomputeVisibleBook();
    }, this.presentationIntervalMs);
  }

  quality(now = Date.now(), sorted?: ReceivedBook) {
    if (this.awaitingSnapshot || !(this.bids.size || this.asks.size)) return "Rebuilding";
    if (!this.bids.size || !this.asks.size) return "One-sided";
    const bid = sorted?.bids[0]?.[0] ?? Math.max(...this.bids.keys());
    const ask = sorted?.asks[0]?.[0] ?? Math.min(...this.asks.keys());
    if (bid >= ask) return "Crossed / locked";
    if (this.bboMs !== null && (now - this.bboMs > 2000 || this.bboMs > now + 1000)) return "Stale BBO";
    if (this.ambiguous) return "Ambiguous";
    if (this.bboMs === null || Math.min(this.bids.size, this.asks.size) < 10) return "Incomplete";
    return "Observed";
  }

  /** Full received book, independent of the ladder's display filter. Never retimestamp stale data. */
  getLiquiditySnapshot(now = Date.now(), previous?: ReceivedBook | null): ReceivedBook | null {
    if (this.awaitingSnapshot || this.meta.connection !== "connected" || !this.contractId ||
        this.lastTimestampMs === null || now - this.lastTimestampMs > 2000 || this.lastTimestampMs > now + 1000) return null;
    if (previous?.captureId === this.captureId && previous.revision === this.revision) return previous;
    return {
      contractId: this.contractId, timestampMs: this.lastTimestampMs, revision: this.revision,
      captureId: this.captureId, generation: this.generation,
      bids: [...this.bids].sort((a, b) => b[0] - a[0]),
      asks: [...this.asks].sort((a, b) => a[0] - b[0]),
    };
  }

  /** Read-only, bounded view; never changes the ladder filter or subscription. */
  getHeatmapObservation(now: number, levelLimit: number) {
    const fresh = this.lastTimestampMs !== null && now - this.lastTimestampMs <= 2000 && this.lastTimestampMs <= now + 1000;
    const ready = !this.awaitingSnapshot && this.meta.connection === "connected" && fresh;
    const nearest = (levels: Map<number, number>, direction: number): Array<[number, number]> => {
      // Bound temporary memory as well as retained frames, even for a large book.
      const result: Array<[number, number]> = [];
      for (const [price, size] of levels) {
        const index = result.findIndex(([other]) => direction * (price - other) < 0);
        if (index >= 0) result.splice(index, 0, [price, size]);
        else if (result.length < levelLimit) result.push([price, size]);
        if (result.length > levelLimit) result.pop();
      }
      return result;
    };
    return {
      contractId: this.contractId, epoch: this.heatmapEpoch, connection: this.meta.connection,
      timestampMs: this.lastTimestampMs, awaitingSnapshot: this.awaitingSnapshot, fresh,
      sequenceKnown: this.sequence !== null,
      bids: ready ? nearest(this.bids, -1) : [], asks: ready ? nearest(this.asks, 1) : [],
      truncated: this.bids.size > levelLimit || this.asks.size > levelLimit,
    };
  }

  getAskSlotSnapshot = (index: number): OrderBookLevelView | null => this.askSlots[index] ?? null;

  getBidSlotSnapshot = (index: number): OrderBookLevelView | null => this.bidSlots[index] ?? null;

  subscribeMeta = (listener: StoreListener): (() => void) => subscribe(this.metaListeners, listener);

  subscribeSpread = (listener: StoreListener): (() => void) => subscribe(this.spreadListeners, listener);

  subscribeDepth = (listener: StoreListener): (() => void) => subscribe(this.depthListeners, listener);

  subscribeTotals = (listener: StoreListener): (() => void) => subscribe(this.totalsListeners, listener);

  subscribeAskSlot = (index: number, listener: StoreListener): (() => void) =>
    this.subscribeSlot("ask", index, listener);

  subscribeBidSlot = (index: number, listener: StoreListener): (() => void) =>
    this.subscribeSlot("bid", index, listener);

  selectContract(contractId: string | null | undefined): boolean {
    const normalized = normalizeOrderBookContractId(contractId);
    if (normalized === this.contractId) {
      return false;
    }
    this.contractId = normalized;
    this.heatmapEpoch += 1;
    this.bids.clear();
    this.asks.clear();
    this.sequence = null;
    this.lastTimestampMs = null;
    this.awaitingSnapshot = true;
    this.replaceMeta({
      contractId: normalized,
      connection: normalized ? "loading" : "unavailable",
      message: normalized ? null : "Select a saved bot to view market depth.",
      hasSnapshot: false,
      hasDepth: false,
    });
    this.recomputeVisibleBook();
    return true;
  }

  setVisibleLevelCount(levelCount: OrderBookLevelCount): void {
    if (levelCount === this.visibleLevelCount) {
      return;
    }
    this.visibleLevelCount = levelCount;
    this.recomputeVisibleBook();
  }

  setConnectionState(state: ProjectXMarketDepthState): boolean {
    if (!this.matchesContract(state.contract_id)) {
      return false;
    }
    if (state.state !== "connected" && state.state !== this.meta.connection) this.heatmapEpoch += 1;
    if (state.state === "disconnected" || state.state === "reconnecting") {
      // Incremental events are unsafe until the reconnect's authoritative
      // snapshot has re-established the book.
      this.awaitingSnapshot = true;
      this.cancelPendingPresentation();
    }
    if (state.state === "market_closed") {
      this.bids.clear();
      this.asks.clear();
      this.sequence = null;
      this.lastTimestampMs = null;
      this.awaitingSnapshot = true;
      this.recomputeVisibleBook();
    }
    this.replaceMeta({
      ...this.meta,
      connection: state.state,
      message: state.message?.trim() || null,
      ...(state.state === "market_closed" ? { hasSnapshot: false, hasDepth: false } : {}),
    });
    return true;
  }

  applySnapshot(snapshot: ProjectXMarketDepthSnapshot): boolean {
    if (
      this.meta.connection === "market_closed" ||
      !this.matchesContract(snapshot.contract_id) ||
      !Array.isArray(snapshot.bids) ||
      !Array.isArray(snapshot.asks) ||
      (snapshot.sequence !== null && (!Number.isSafeInteger(snapshot.sequence) || snapshot.sequence < 0))
    ) {
      return false;
    }
    const snapshotTimestampMs = parseTimestampMs(snapshot.timestamp);
    if (this.awaitingSnapshot || snapshot.reset ||
        (snapshot.sequence !== null && this.sequence !== null && snapshot.sequence !== this.sequence + 1 && snapshot.sequence !== this.sequence) ||
        (snapshotTimestampMs !== null && this.lastTimestampMs !== null && snapshotTimestampMs < this.lastTimestampMs)) {
      this.heatmapEpoch += 1;
    }
    const resetPresentation = this.awaitingSnapshot || snapshot.reset;
    if (this.awaitingSnapshot || snapshot.reset || (snapshot.sequence !== null && this.sequence !== null && snapshot.sequence < this.sequence)) {
      this.generation += 1;
    }

    const nextBids = levelsToMap(snapshot.bids);
    const nextAsks = levelsToMap(snapshot.asks);
    this.revision++;
    this.bids = nextBids;
    this.asks = nextAsks;
    this.sequence = snapshot.sequence;
    this.lastTimestampMs = snapshotTimestampMs;
    this.bboMs = parseTimestampMs(snapshot.bbo_observed_at ?? null);
    this.ambiguous = !!snapshot.ordering_ambiguous;
    this.awaitingSnapshot = false;
    this.replaceMeta({
      ...this.meta,
      hasSnapshot: true,
      hasDepth: nextBids.size > 0 || nextAsks.size > 0,
    });
    if (resetPresentation) this.recomputeVisibleBook();
    else this.schedulePresentation();
    return true;
  }

  applyUpdate(update: ProjectXMarketDepthUpdate): boolean {
    return this.applyUpdateResult(update) === "applied";
  }

  applyUpdateResult(update: ProjectXMarketDepthUpdate): OrderBookUpdateResult {
    if (
      !this.matchesContract(update.contract_id) ||
      this.awaitingSnapshot ||
      (update.side !== "bid" && update.side !== "ask") ||
      !Number.isFinite(update.price) ||
      !Number.isFinite(update.size) ||
      update.size < 0 ||
      (update.sequence !== null && (!Number.isSafeInteger(update.sequence) || update.sequence < 0))
    ) {
      return "ignored";
    }
    if (update.sequence !== null && this.sequence !== null && update.sequence <= this.sequence) {
      return "ignored";
    }
    if (update.sequence !== null && this.sequence !== null && update.sequence !== this.sequence + 1) {
      this.heatmapEpoch += 1;
      this.awaitingSnapshot = true;
      this.cancelPendingPresentation();
      this.replaceMeta({
        ...this.meta,
        connection: "reconnecting",
        message: `Market depth sequence gap (${this.sequence} to ${update.sequence}); waiting for a fresh snapshot.`,
      });
      return "gap";
    }
    const timestampMs = parseTimestampMs(update.timestamp);
    if (
      update.sequence === null &&
      timestampMs !== null &&
      this.lastTimestampMs !== null &&
      timestampMs < this.lastTimestampMs
    ) {
      return "ignored";
    }

    this.revision++;
    const levels = update.side === "bid" ? this.bids : this.asks;
    const previousSize = levels.get(update.price);
    if (update.size === 0) {
      levels.delete(update.price);
    } else {
      levels.set(update.price, update.size);
    }
    // Missing sequence metadata breaks the continuity chain. Do not compare a
    // later sequenced event against a value that may predate unseen deltas.
    this.sequence = update.sequence;
    this.bboMs = parseTimestampMs(update.bbo_observed_at ?? null);
    this.ambiguous = !!update.ordering_ambiguous;
    if (timestampMs !== null && (this.lastTimestampMs === null || timestampMs > this.lastTimestampMs)) {
      this.lastTimestampMs = timestampMs;
    }

    const changed = update.size === 0 ? previousSize !== undefined : previousSize !== update.size;
    if (changed) {
      this.replaceMeta({ ...this.meta, hasDepth: this.bids.size > 0 || this.asks.size > 0 });
      this.schedulePresentation();
    }
    return "applied";
  }

  getViewSnapshot(): OrderBookViewSnapshot {
    return {
      asks: this.askSlots.filter(isOrderBookLevel),
      bids: this.bidSlots.filter(isOrderBookLevel),
      meta: this.meta,
      spread: this.spread,
      sequence: this.sequence,
    };
  }

  private matchesContract(contractId: unknown): boolean {
    return (
      this.contractId !== null &&
      typeof contractId === "string" &&
      normalizeOrderBookContractId(contractId) === this.contractId
    );
  }

  private subscribeSlot(side: OrderBookSide, index: number, listener: StoreListener): () => void {
    const key = slotKey(side, index);
    let listeners = this.slotListeners.get(key);
    if (!listeners) {
      listeners = new Set();
      this.slotListeners.set(key, listeners);
    }
    listeners.add(listener);
    return () => {
      listeners?.delete(listener);
      if (listeners?.size === 0) {
        this.slotListeners.delete(key);
      }
    };
  }

  private replaceMeta(next: OrderBookMetaSnapshot): void {
    if (metaSnapshotsEqual(this.meta, next)) {
      return;
    }
    this.meta = next;
    notify(this.metaListeners);
  }

  private recomputeVisibleBook(): void {
    this.cancelPendingPresentation();
    const limit = this.visibleLevelCount === "all" ? undefined : this.visibleLevelCount;
    const asks = [...this.asks.entries()]
      .sort(([leftPrice], [rightPrice]) => leftPrice - rightPrice)
      .slice(0, limit);
    const bids = [...this.bids.entries()]
      .sort(([leftPrice], [rightPrice]) => rightPrice - leftPrice)
      .slice(0, limit);
    const maximumSize = asks.concat(bids).reduce((maximum, [, size]) => Math.max(maximum, size), 0);

    const nextAskSlots = createSlots(asks, maximumSize);
    const nextBidSlots = createSlots(bids, maximumSize);
    this.replaceSlots("ask", this.askSlots, nextAskSlots);
    this.replaceSlots("bid", this.bidSlots, nextBidSlots);

    const nextTotals = {
      bidSize: bids.reduce((sum, [, size]) => sum + size, 0),
      askSize: asks.reduce((sum, [, size]) => sum + size, 0),
    };
    if (this.totals.bidSize !== nextTotals.bidSize || this.totals.askSize !== nextTotals.askSize) {
      this.totals = nextTotals;
      notify(this.totalsListeners);
    }

    const bestAsk = asks[0]?.[0] ?? null;
    const bestBid = bids[0]?.[0] ?? null;
    const nextSpread = {
      bestAsk,
      bestBid,
      spread: bestAsk !== null && bestBid !== null ? bestAsk - bestBid : null,
    };
    if (!spreadSnapshotsEqual(this.spread, nextSpread)) {
      this.spread = nextSpread;
      notify(this.spreadListeners);
    }

    const nextDepth = {
      bidCount: this.bids.size,
      askCount: this.asks.size,
      visibleBidCount: bids.length,
      visibleAskCount: asks.length,
    };
    if (this.depth.bidCount !== nextDepth.bidCount || this.depth.askCount !== nextDepth.askCount ||
        this.depth.visibleBidCount !== nextDepth.visibleBidCount || this.depth.visibleAskCount !== nextDepth.visibleAskCount) {
      this.depth = nextDepth;
      notify(this.depthListeners);
    }
  }

  private replaceSlots(
    side: OrderBookSide,
    current: Array<OrderBookLevelView | null>,
    next: Array<OrderBookLevelView | null>,
  ): void {
    const slotCount = Math.max(current.length, next.length);
    for (let index = 0; index < slotCount; index += 1) {
      const currentLevel = current[index] ?? null;
      const nextLevel = next[index] ?? null;
      if (levelSnapshotsEqual(currentLevel, nextLevel)) {
        continue;
      }
      current[index] = nextLevel;
      notify(this.slotListeners.get(slotKey(side, index)));
    }
    current.length = next.length;
  }
}

function levelsToMap(levels: ProjectXMarketDepthSnapshot["bids"]): Map<number, number> {
  const result = new Map<number, number>();
  for (const level of levels) {
    if (
      level === null ||
      typeof level !== "object" ||
      !Number.isFinite(level.price) ||
      !Number.isFinite(level.size) ||
      level.size < 0
    ) {
      continue;
    }
    if (level.size === 0) {
      result.delete(level.price);
    } else {
      result.set(level.price, level.size);
    }
  }
  return result;
}

function createSlots(entries: Array<[number, number]>, maximumSize: number): Array<OrderBookLevelView | null> {
  return entries.map(([price, size], index) => ({
    price,
    size,
    depthPercent: maximumSize > 0 ? (size / maximumSize) * 100 : 0,
    isBest: index === 0,
  }));
}

function parseTimestampMs(timestamp: string | null): number | null {
  if (!timestamp) {
    return null;
  }
  const parsed = Date.parse(timestamp);
  return Number.isFinite(parsed) ? parsed : null;
}

function isOrderBookLevel(value: OrderBookLevelView | null): value is OrderBookLevelView {
  return value !== null;
}

function subscribe(listeners: Set<StoreListener>, listener: StoreListener): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

function notify(listeners: Set<StoreListener> | undefined): void {
  if (!listeners) {
    return;
  }
  for (const listener of [...listeners]) {
    listener();
  }
}

function slotKey(side: OrderBookSide, index: number): string {
  return `${side}:${index}`;
}

function levelSnapshotsEqual(left: OrderBookLevelView | null, right: OrderBookLevelView | null): boolean {
  return (
    left === right ||
    (left !== null &&
      right !== null &&
      left.price === right.price &&
      left.size === right.size &&
      left.depthPercent === right.depthPercent &&
      left.isBest === right.isBest)
  );
}

function metaSnapshotsEqual(left: OrderBookMetaSnapshot, right: OrderBookMetaSnapshot): boolean {
  return (
    left.contractId === right.contractId &&
    left.connection === right.connection &&
    left.message === right.message &&
    left.hasSnapshot === right.hasSnapshot &&
    left.hasDepth === right.hasDepth
  );
}

function spreadSnapshotsEqual(left: OrderBookSpreadSnapshot, right: OrderBookSpreadSnapshot): boolean {
  return left.bestAsk === right.bestAsk && left.bestBid === right.bestBid && left.spread === right.spread;
}
