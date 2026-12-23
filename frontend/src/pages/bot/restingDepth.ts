import type { BotChartThemeColors } from "./botChartTheme";
import type { OrderBookStore } from "./orderBook";

type Book = NonNullable<ReturnType<OrderBookStore["getLiquiditySnapshot"]>>;
export type RestingBook = Pick<Book, "asks" | "bids" | "timestampMs">;
export type DepthColors = Pick<BotChartThemeColors, "positive" | "negative">;
export interface DepthBar {
  price: number; size: number; side: "Bid" | "Ask"; y: number;
}

// Use one scale across both sides. When several ticks share a pixel, keep
// the largest real level there so the hover never reports an invented sum.
export function projectDepth(book: RestingBook, coordinate: (price: number) => number | null, height: number) {
  const pixels = new Map<number, DepthBar>();
  let peak = 0;
  for (const side of ["Bid", "Ask"] as const) {
    for (const [price, size] of side === "Bid" ? book.bids : book.asks) {
      const y = coordinate(price);
      if (y == null || !Number.isFinite(y) || y < 0 || y >= height) continue;
      const row = Math.floor(y);
      if (size > (pixels.get(row)?.size ?? 0)) {
        pixels.set(row, {price, size, side, y});
        peak = Math.max(peak, size);
      }
    }
  }
  return {bars: [...pixels.values()], peak};
}

export function drawDepth(ctx: CanvasRenderingContext2D, depth: ReturnType<typeof projectDepth>,
  colors: DepthColors, right: number, span: number, tickHeight: number, hover?: DepthBar) {
  const thickness = Math.max(1, Math.min(6, Math.floor(tickHeight * .84)));
  ctx.save();
  for (const bar of depth.bars) {
    const fraction = bar.size / depth.peak;
    const length = Math.max(1, Math.round(span * fraction));
    ctx.globalAlpha = bar === hover ? 1 : .46 + .44 * fraction;
    ctx.fillStyle = bar.side === "Bid" ? colors.positive : colors.negative;
    ctx.fillRect(right-length, Math.floor(bar.y - (thickness-1)/2), length, thickness);
  }
  ctx.restore();
}
