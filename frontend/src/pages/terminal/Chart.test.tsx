// @vitest-environment jsdom
import { useEffect } from "react";
import { act, cleanup, fireEvent, render } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { IPrimitivePaneRenderer, SeriesAttachedParameter, UTCTimestamp } from "lightweight-charts";
import type { ChartWorkspace } from "../bot/BotSignalChart";
import { QqqOverlay } from "../bot/qqqOverlay";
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
    timeScale: () => ({ scrollToPosition: scroll, width: () => 1200, options: () => ({barSpacing: 10}) }) },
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

it("projects walls, 5m VWAP and the live price from the newest candle and limits hit testing to that space", () => {
  let current = 300 as UTCTimestamp;
  const overlay = new QqqOverlay(() => current);
  const timeToCoordinate = vi.fn((): number | null => 600);
  const chart = {timeScale: () => ({timeToCoordinate}), subscribeCrosshairMove: vi.fn(), subscribeClick: vi.fn()};
  const live = {id:"terminal-live",price:175,color:"white",lineWidth:2,axisLabelVisible:true,title:"Live"};
  const series = {priceToCoordinate: (p: number) => 300-p, priceLines: () => [{options: () => live}]};
  overlay.attached({chart, series, requestUpdate: vi.fn()} as unknown as SeriesAttachedParameter);
  const select = vi.fn();
  overlay.setSelect(select);
  const wall = {label:"QQQ Put wall",price:100,zone:{low:70,high:120},color:"green",
    secondary:false,dashed:false,muted:false,clockOffset:0,quoted:0,detail:[]};
  const vwap = {...wall,label:"5m VWAP",price:150,zone:undefined,dashed:true};
  overlay.update([wall,vwap]);
  const ctx = {
    beginPath: vi.fn(), moveTo: vi.fn(), lineTo: vi.fn(), setLineDash: vi.fn(), stroke: vi.fn(),
    fillRect: vi.fn(), strokeRect: vi.fn(), fill: vi.fn(), roundRect: vi.fn(),
    measureText: () => ({width: 120}), fillText: vi.fn(),
  };
  const target = {
    useMediaCoordinateSpace: (draw: (args: unknown) => void) => draw({context: ctx, mediaSize: {width:800,height:300}}),
  } as unknown as Parameters<IPrimitivePaneRenderer["draw"]>[0];
  const draw = () => overlay.paneViews().forEach(view => view.renderer()?.draw(target));
  draw();
  expect(timeToCoordinate).toHaveBeenCalledWith(current);
  expect(ctx.fillRect).toHaveBeenCalledExactlyOnceWith(600,180,200,50);
  expect(ctx.strokeRect).toHaveBeenCalledExactlyOnceWith(600,180,200,50);
  expect(ctx.moveTo.mock.calls.slice(0,2)).toEqual([[600,150],[600,125]]);
  expect(ctx.lineTo.mock.calls.slice(0,2)).toEqual([[800,150],[800,125]]);
  const pick = (x: number,y: number) => chart.subscribeClick.mock.calls[0][0]({point:{x,y},paneIndex:0});
  pick(599,200);
  pick(200,150);
  expect(select).not.toHaveBeenCalled();
  pick(610,224);
  expect(select).toHaveBeenCalledExactlyOnceWith(wall);
  pick(610,150);
  expect(select).toHaveBeenLastCalledWith(vwap);

  current = 600 as UTCTimestamp;
  timeToCoordinate.mockReturnValue(740);
  ctx.fillText.mockClear();
  draw();
  expect(timeToCoordinate).toHaveBeenLastCalledWith(current);
  expect(ctx.fillRect).toHaveBeenLastCalledWith(740,180,60,50);
  expect(ctx.fillText).not.toHaveBeenCalled();
  for (const x of [810, null]) {
    timeToCoordinate.mockReturnValue(x);
    ctx.moveTo.mockClear();
    ctx.fillRect.mockClear();
    select.mockClear();
    draw();
    pick(751,200);
    expect(ctx.moveTo).not.toHaveBeenCalled();
    expect(ctx.fillRect).not.toHaveBeenCalled();
    expect(select).not.toHaveBeenCalled();
  }
});
