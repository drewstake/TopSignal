import type { BotChartThemeColors } from "./botChartTheme";

type Level = [price: number, size: number, updatedMs?: number, live?: boolean];
export interface RestingBook {
  bids: Level[]; asks: Level[]; timestampMs: number; cachedOpacity?: number;
}
export type DepthColors = Pick<BotChartThemeColors, "positive" | "negative">;
export interface DepthBar {
  price: number; size: number; side: "Bid" | "Ask"; y: number;
  updatedMs?: number; cached: boolean;
}

// Both the received depth and the cached extension are ordered from the touch outwards.
export function depthIndex(rows: Level[], price: number, direction: number) {
  let lo = 0, hi = rows.length;
  while (lo < hi) {
    const mid = (lo+hi) >>> 1;
    if ((rows[mid][0]-price)*direction < 0) lo = mid+1;
    else hi = mid;
  }
  return lo;
}

// Use one scale across both sides. Prefer live levels at compressed pixels,
// then the largest actual size so the hover never reports an invented sum.
export function projectDepth(book: RestingBook, coordinate: (price: number) => number | null, height: number,
  priceAt?: (y: number) => number | null) {
  const pixels = new Map<number, DepthBar>();
  const top = priceAt?.(0), bottom = priceAt?.(height);
  const low = top != null && bottom != null ? Math.min(top,bottom) : -Infinity;
  const high = top != null && bottom != null ? Math.max(top,bottom) : Infinity;
  for (const side of ["Bid", "Ask"] as const) {
    const bid = side === "Bid", rows = bid ? book.bids : book.asks;
    for (let i = depthIndex(rows, bid ? high : low, bid ? -1 : 1); i < rows.length; i++) {
      const [price, size, updatedMs, live] = rows[i];
      const cached = live === false;
      if (price < low || price > high || (cached && !book.cachedOpacity)) break;
      const y = coordinate(price);
      if (y == null || !Number.isFinite(y) || y < 0 || y >= height) continue;
      const row = Math.floor(y);
      const old = pixels.get(row);
      if (!old || (old.cached !== cached ? old.cached : size > old.size)) {
        pixels.set(row, {price, size, side, y, updatedMs, cached});
      }
    }
  }
  const bars = [...pixels.values()];
  const peak = bars.reduce((max,bar) => Math.max(max,bar.size), 0);
  return {bars, peak, opacity: book.cachedOpacity ?? 0};
}

export function drawDepth(ctx: CanvasRenderingContext2D, depth: ReturnType<typeof projectDepth>,
  colors: DepthColors, right: number, span: number, tickHeight: number, hover?: DepthBar) {
  const thickness = Math.max(1, Math.min(6, Math.floor(tickHeight * .84)));
  ctx.save();
  for (const bar of depth.bars) {
    const fraction = bar.size / depth.peak;
    const length = Math.max(1, Math.round(span * fraction));
    ctx.globalAlpha = (bar === hover ? 1 : .46 + .44 * fraction) * (bar.cached ? depth.opacity : 1);
    ctx.fillStyle = bar.side === "Bid" ? colors.positive : colors.negative;
    ctx.fillRect(right-length-(bar.cached ? 4 : 0), Math.floor(bar.y - (thickness-1)/2), length, thickness);
  }
  ctx.restore();
}
