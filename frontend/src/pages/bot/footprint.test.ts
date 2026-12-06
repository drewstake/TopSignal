import { expect, it } from "vitest";
import type { MarketTradePrint } from "../../lib/marketTradeTypes";
import { FootprintBook, FOOTPRINT_CANDLES } from "./footprint";
import { BOT_CHART_TIMEFRAMES, buildLiveCandleFromPriceUpdate } from "./botChartData";
import { intervalSecondsFor } from "./botCandleGaps";

const contract = "CON.F.US.MNQ.Z26";
const minute = 60_000;
const open = Date.parse("2026-11-03T15:00:00Z");
const trade = (id: string, offset: number, side: MarketTradePrint["side"], volume: number, price = 20000): MarketTradePrint =>
  ({ id, timestamp: new Date(open + offset).toISOString(), price, side, volume });
const batch = (...trades: MarketTradePrint[]) => ({ contract_id: contract, dropped: 0, trades });

it("adds contracts at exact ticks, includes identical executions, and assigns late and boundary prints by provider time", () => {
  const book = new FootprintBook(contract, minute);
  book.setState("connected", open);
  book.add(batch(trade("a", 1, "buy", 3), trade("b", 1, "buy", 2), trade("c", 1, "sell", 4),
    trade("d", minute, "sell", 9), trade("e", 2, "unknown", 7)), open + minute + 3);
  expect(book.candles.get(open)!.levels.get(80000)).toEqual({ sell: 4, buy: 5, unknown: 7 });
  expect(book.candles.get(open + minute)).toMatchObject({ sell: 9, buy: 0, unknown: 0 });
  const equal = trade("f", 1, "buy", 3);
  book.add(batch(equal, { ...equal, id: "g" }, equal, trade("h", 3, "sell", 2, 20000.25)), open + minute + 4);
  expect(book.candles.get(open)!.levels.get(80000)?.buy).toBe(11);
  expect(book.candles.get(open)!.levels.get(80001)?.sell).toBe(2);
  expect(book.partial(book.candles.get(open)!)).toBe(false);
});

it("marks mid-candle starts, affected provider buckets on queue loss, and interruptions across a boundary", () => {
  const book = new FootprintBook(contract, minute);
  book.setState("connected", open + 500);
  const addMinute = (n: number) => book.add(batch(trade(String(n), n * minute, "buy", 1)), open + n * minute + 501);
  [0, 1, 2, 3].forEach(addMinute);
  book.add({ ...batch(), dropped: 4, gap_from_ms: open + minute + 50, gap_to_ms: open + 2 * minute }, open + 3 * minute);
  book.setState("disconnected", open + 4 * minute + 12);
  book.setState("reconnecting", open + 5 * minute);
  book.setState("connected", open + 5 * minute + 30);
  [4, 5, 6].forEach(addMinute); // Late first observation in a previously unseen interrupted candle.
  expect(Array.from(book.candles.values(), c => book.partial(c))).toEqual([true, true, true, false, true, true, false]);
  book.setState("disconnected", open + 6 * minute + 700);
  book.setState("connected", open + 6 * minute + 700);
  expect(book.partial(book.candles.get(open + 6 * minute)!)).toBe(true);
});

it("bounds retained candles, ignores other deliveries and flags invalid MNQ sizes and ticks", () => {
  const book = new FootprintBook(contract, minute);
  book.setState("connected", open);
  book.add({ ...batch(trade("other", 0, "buy", 100)), contract_id: "CON.F.US.MNQ.H27" }, open);
  expect(book.candles.size).toBe(0);
  for (let i = 0; i <= FOOTPRINT_CANDLES; i++) {
    book.add(batch(trade(String(i), minute * i, "unknown", 2)), open + minute * i);
  }
  book.add(batch(trade("old", 7, "buy", 5)), open + minute * FOOTPRINT_CANDLES);
  book.add(batch(trade("bad tick", minute, "sell", 9, 20000.1), trade("fraction", minute, "buy", 1.5)), open + minute * FOOTPRINT_CANDLES);
  expect(book.candles.size).toBe(FOOTPRINT_CANDLES);
  expect(book.candles.has(open)).toBe(false);
  const first = book.candles.get(open + minute)!;
  expect(first).toMatchObject({ sell: 0, buy: 0, unknown: 2 });
  expect(book.partial(first)).toBe(true);
});

it.each(BOT_CHART_TIMEFRAMES)("uses the same $label boundaries as the live candle series", timeframe => {
  const config = { contract_id: contract, symbol: "MNQ", timeframe_unit: timeframe.unit,
    timeframe_unit_number: timeframe.unitNumber, lookback_bars: 10 };
  const seconds = intervalSecondsFor(timeframe.unit, timeframe.unitNumber);
  const book = new FootprintBook(contract, seconds * 1000);
  const boundary = book.bucket(open);
  for (const at of [boundary - 1, boundary, boundary + 1]) {
    const timestamp = new Date(at).toISOString();
    const candle = buildLiveCandleFromPriceUpdate({ config, closedCandles: [], currentLiveCandle: null,
      price: { contract_id: contract, symbol: "MNQ", timestamp, price: 20000 }, fetchedAt: new Date(at) });
    expect(new Date(book.bucket(at)).toISOString()).toBe(candle?.timestamp);
  }
});
