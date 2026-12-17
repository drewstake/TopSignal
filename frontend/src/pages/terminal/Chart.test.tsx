// @vitest-environment jsdom
import { useEffect } from "react";
import { act, cleanup, fireEvent, render } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { ChartWorkspace } from "../bot/BotSignalChart";
import { Chart } from "./Chart";
import { overview } from "./layout";
import { createDesk } from "./market";

type Cursor = (event: { time: number; point: { x: number; y: number } }) => void;

// Exercise the production toolbar with a disposable chart, without market
// subscriptions, canvas simulation or an authenticated API.
const click = vi.fn<(handler: Cursor) => void>();
const move = vi.fn<(handler: Cursor) => void>();
const unclick = vi.fn();
const unmove = vi.fn();
const removeLine = vi.fn();
const scroll = vi.fn();
const autoScale = vi.fn();
const line = {};
const handles = [
  { applyOptions: vi.fn(), subscribeClick: click, unsubscribeClick: unclick,
    subscribeCrosshairMove: move, unsubscribeCrosshairMove: unmove,
    timeScale: () => ({ scrollToPosition: scroll }) },
  { applyOptions: vi.fn(), coordinateToPrice: (y: number) => y, createPriceLine: () => line,
    removePriceLine: removeLine, priceScale: () => ({ setAutoScale: autoScale }) },
  { setSelect: vi.fn(), update: vi.fn(), setProfile: vi.fn(), setReference: vi.fn() },
] as unknown as Parameters<ChartWorkspace["connect"]>;

vi.mock("../bot/BotSignalChart", () => ({
  BotSignalChart({ workspace }: { workspace: ChartWorkspace }) {
    const { connect } = workspace;
    useEffect(() => connect(...handles), [connect]);
    return workspace.toolbar;
  },
}));

function mount() {
  const desk = createDesk({ contract_id: "CON.F.US.MNQ.H27", symbol: "MNQ",
    timeframe_unit: "minute", timeframe_unit_number: 5, lookback_bars: 300 }, "preview");
  const view = render(<Chart desk={desk} layout={overview} change={vi.fn()} select={vi.fn()} />);
  return { desk, ...view };
}
afterEach(() => { cleanup(); vi.clearAllMocks(); });

it("measures two chart points and removes exactly its own line and listeners on Escape", () => {
  const { getByRole, getByText, queryByRole } = mount();
  fireEvent.click(getByRole("button", { name: /Measure price/ }));
  expect(getByText("Choose start")).toBeTruthy();
  const start = click.mock.calls[0][0];
  const hover = move.mock.calls[0][0];
  act(() => start({ time: 300, point: { x: 20, y: 100.02 } }));
  expect(getByText("Choose end")).toBeTruthy();
  act(() => hover({ time: 600, point: { x: 30, y: 101.26 } }));
  expect(getByText("+1.25 pts · +1.25% · 0h 5m")).toBeTruthy();
  act(() => start({ time: 4200, point: { x: 60, y: 99.5 } }));
  act(() => hover({ time: 4500, point: { x: 70, y: 110 } }));
  expect(getByText("-0.50 pts · -0.50% · 1h 5m")).toBeTruthy();
  fireEvent.keyDown(window, { key: "Escape" });
  expect(queryByRole("status")).toBeNull();
  expect(removeLine).toHaveBeenCalledExactlyOnceWith(line);
  expect(unclick).toHaveBeenCalledExactlyOnceWith(start);
  expect(unmove).toHaveBeenCalledExactlyOnceWith(hover);
});

it("shows stale data until recovery and ignores the live shortcut in an input or after navigation", () => {
  const { desk, getByText, queryByText, container, unmount } = mount();
  act(() => desk.quote.set({ price: 100, move: 0, warning: "Stale market data" }));
  expect(getByText("Stale candles")).toBeTruthy();
  act(() => desk.quote.set({ price: 101, move: 1 }));
  expect(queryByText("Stale candles")).toBeNull();
  fireEvent.keyDown(container.querySelector("input")!, { key: "l" });
  expect(scroll).not.toHaveBeenCalled();
  fireEvent.keyDown(document.body, { key: "l" });
  expect(scroll).toHaveBeenCalledExactlyOnceWith(20, true);
  expect(autoScale).toHaveBeenCalledExactlyOnceWith(true);
  unmount();
  fireEvent.keyDown(document.body, { key: "l" });
  expect(scroll).toHaveBeenCalledTimes(1);
});

it("ignores volume-pane clicks and cleans up an unfinished measurement on navigation", () => {
  const { getByRole, getByText, unmount } = mount();
  fireEvent.click(getByRole("button", { name: /Measure price/ }));
  const select = click.mock.calls[0][0];
  const hover = move.mock.calls[0][0];
  const volume = { paneIndex: 1, time: 300, point: { x: 20, y: 40 } };
  act(() => select(volume));
  act(() => hover({ time: 600, point: { x: 25, y: 100 } }));
  expect(getByText("Choose start")).toBeTruthy();
  act(() => select({ time: 900, point: { x: 30, y: 100 } }));
  expect(getByText("Choose end")).toBeTruthy();
  expect(removeLine).not.toHaveBeenCalled();
  unmount();
  expect(removeLine).toHaveBeenCalledExactlyOnceWith(line);
  expect(unclick).toHaveBeenCalledExactlyOnceWith(select);
  expect(unmove).toHaveBeenCalledExactlyOnceWith(hover);
});
