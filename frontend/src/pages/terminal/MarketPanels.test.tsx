// @vitest-environment jsdom
import { act, cleanup, render } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { Snapshot } from "../bot/NasdaqGexPanel";
import { KeyLevels } from "./MarketPanels";
import { Options } from "./OptionsPanel";
import { createDesk } from "./market";
import { nativeView } from "./options";

const market = {
  contract_id: "CON.F.US.MNQ.H27", symbol: "MNQ", timeframe_unit: "minute" as const,
  timeframe_unit_number: 5, lookback_bars: 300,
};
afterEach(cleanup);

it("centers on the first price even when the levels arrived earlier, then respects manual scrolling", () => {
  const desk = createDesk(market, "test");
  desk.lines.set(Array.from({ length: 20 }, (_, i) => ({
    id: String(i), label: "Wall", price: 110-i, color: "red", detail: [],
    secondary: false, dashed: false, muted: false, quoted: 1, clockOffset: 0,
  })));
  const {container} = render(<KeyLevels desk={desk} select={vi.fn()}/>);
  const mid = container.querySelector<HTMLElement>(".tm-mid")!;
  const scroller = mid.parentElement!;
  Object.defineProperty(scroller, "clientHeight", { value: 140 });
  Object.defineProperties(mid, {
    clientHeight: { value: 28 },
    offsetTop: { get: () => Array.from(scroller.children).indexOf(mid)*28 },
  });
  act(() => desk.quote.set({price: 105, move: 0}));
  expect(scroller.scrollTop).toBe(6*28 - 56);
  scroller.scrollTop = 32;
  act(() => desk.quote.set({price: 104, move: -1}));
  expect(scroller.scrollTop).toBe(32);
});

it("explains why a native revision with a recent valuation has no eligible data", () => {
  const desk = createDesk(market, "test");
  const snapshot = {
    source: "Dated source", trade_date: "2026-12-11", mode: "daily", valued_at: 200, as_of: 201,
    coverage: {included: 0, in_scope: 42, excluded: {"stale delivery basis": 42}},
  } as unknown as Snapshot;
  desk.options.set([nativeView(snapshot, "auto", 201)]);
  const {container} = render(<Options desk={desk} select={vi.fn()} gex={false}/>);
  expect(container.textContent).toContain("2026-12-11");
  expect(container.textContent).toContain("stale delivery basis");
  expect(container.textContent).toContain("42 excluded");
});
