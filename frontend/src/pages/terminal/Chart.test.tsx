// @vitest-environment jsdom
import { useEffect } from "react";
import { act, cleanup, fireEvent, render } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { IPrimitivePaneRenderer, SeriesAttachedParameter, UTCTimestamp } from "lightweight-charts";
import type { ChartWorkspace } from "../bot/BotSignalChart";
import { QqqOverlay } from "../bot/qqqOverlay";
import { projectDepth } from "../bot/restingDepth";
import { Chart } from "./Chart";
import { loadLayouts, overview } from "./layout";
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
const drawVwap = vi.fn();
const line = {};
const handles = [
  { applyOptions: vi.fn(), subscribeClick: click, unsubscribeClick: unclick,
    subscribeCrosshairMove: move, unsubscribeCrosshairMove: unmove,
    timeScale: () => ({ scrollToPosition: scroll, width: () => 1200, options: () => ({barSpacing: 10}) }) },
  { applyOptions: vi.fn(), coordinateToPrice: (y: number) => y, createPriceLine: () => line,
    removePriceLine: removeLine, priceScale: () => ({ setAutoScale: autoScale }) },
  { setSelect: vi.fn(), update: vi.fn(), setProfile: vi.fn(), setReference: vi.fn(), setDepth: vi.fn() },
] as unknown as Parameters<ChartWorkspace["connect"]>;

vi.mock("../bot/BotSignalChart", () => ({
  BotSignalChart({ workspace }: { workspace: ChartWorkspace }) {
    const { connect } = workspace;
    drawVwap(workspace.vwap);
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
  expect(scroll).toHaveBeenCalledExactlyOnceWith(26, true);
  expect(autoScale).toHaveBeenCalledExactlyOnceWith(true);
  unmount();
  fireEvent.keyDown(document.body, { key: "l" });
  expect(scroll).toHaveBeenCalledTimes(1);
});

it("hides even a selected 5m VWAP label independently of the line and Key levels", () => {
  const desk = createDesk({contract_id:"CON.F.US.MNQ.H27",symbol:"MNQ",timeframe_unit:"minute",
    timeframe_unit_number:1,lookback_bars:300}, "preview");
  const badge = {id:"market:vwap:5m VWAP",label:"5m VWAP",price:125,badgeOnly:true,
    color:"gold",secondary:true,dashed:true,muted:false,clockOffset:0,quoted:0,detail:[]};
  desk.lines.set([badge]);
  desk.selection.set(badge);
  const change = vi.fn(), select = vi.fn();
  const view = (layout:typeof overview) => <Chart desk={desk} layout={layout} change={change} select={select}/>;
  const {getByLabelText,rerender} = render(view(overview));
  const update = vi.mocked(handles[2].update);
  expect(update.mock.lastCall?.[0]).toEqual([{...badge,selected:true}]);
  fireEvent.click(getByLabelText("5m VWAP label"));
  const hidden = {...overview,...change.mock.lastCall![0]};
  rerender(view(hidden));
  expect(update.mock.lastCall?.[0]).toEqual([]);
  expect(drawVwap).toHaveBeenLastCalledWith(true);
  expect(desk.lines.get()).toEqual([badge]);
  const key = "preview.vwap";
  localStorage.setItem(key,JSON.stringify({current:hidden,mnq:{flags:{vwap:false}},mes:{flags:{vwap:false,vwapLabel:true}}}));
  const restored = loadLayouts(key);
  localStorage.removeItem(key);
  expect(restored.current.flags).toMatchObject({vwap:true,vwapLabel:false});
  expect(restored.mnq.flags).toMatchObject({vwap:false,vwapLabel:false});
  expect(restored.mes.flags).toMatchObject({vwap:false,vwapLabel:true});
  act(() => desk.selection.set(null));
  expect(update.mock.lastCall?.[0]).toEqual([]);
  rerender(view(restored.mes));
  expect(drawVwap).toHaveBeenLastCalledWith(false);
  expect(update.mock.lastCall?.[0]).toEqual([badge]);
});

it("uses the current contract's full book, clears on a gap, and remembers the Depth toggle", () => {
  const desk = createDesk({contract_id:"CON.F.US.MES.H27", symbol:"MES", tick_size:.25,
    timeframe_unit:"minute", timeframe_unit_number:1, lookback_bars:300}, "preview", true);
  const change = vi.fn(), select = vi.fn();
  const {getByRole, rerender, unmount} = render(<Chart desk={desk} layout={overview} change={change} select={select}/>);
  const depth = getByRole("button", {name:"Resting orders"});
  expect(depth.getAttribute("aria-pressed")).toBe("true");
  const receive = (contractId: string) => desk.depth.set({...desk.depth.get(),status:"Live",book:{
    contractId, generation:1, captureId:"test", timestampMs:Date.now(),
    bids:Array.from({length:40}, (_, i) => [7300-i/4, i+1]), asks:[[7300.25,2]],
  }});
  const publish = vi.mocked(handles[2].setDepth);
  act(() => receive("CON.F.US.MNQ.H27"));
  expect(publish.mock.lastCall?.[0]).toBeNull();
  act(() => receive(desk.id));
  expect(publish.mock.lastCall?.[0]?.bids).toHaveLength(40);
  act(() => desk.depth.set({...desk.depth.get(), book:null, status:"Stale"}));
  expect(depth.textContent).toContain("Stale");
  expect(publish.mock.lastCall?.[0]).toBeNull();
  act(() => receive(desk.id));
  fireEvent.click(depth);
  const off = {...overview, ...change.mock.lastCall![0]};
  expect(off.flags.resting).toBe(false);
  const key = "preview.depth";
  localStorage.setItem(key, JSON.stringify({mnq:{flags:{liquidity:false}}, mes:off}));
  const saved = loadLayouts(key);
  localStorage.removeItem(key);
  expect(saved.mnq.flags.resting).toBe(true);
  expect(saved.mes.flags.resting).toBe(false);
  rerender(<Chart desk={desk} layout={saved.mes} change={change} select={select}/>);
  expect(publish.mock.lastCall?.[0]).toBeNull();
  fireEvent.keyDown(document.body,{key:"l"});
  expect(scroll).toHaveBeenCalledExactlyOnceWith(18,true);
  publish.mockClear();
  act(() => receive(desk.id));
  expect(publish).not.toHaveBeenCalled();
  rerender(<Chart desk={desk} layout={overview} change={change} select={select}/>);
  expect(publish.mock.lastCall?.[0]).toBe(desk.depth.get().book);
  unmount();
  publish.mockClear();
  act(() => receive(desk.id));
  expect(publish).not.toHaveBeenCalled();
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

it("keeps the largest actual level inside each compressed pixel and ignores offscreen sizes", () => {
  const result = projectDepth({timestampMs:Date.now(),bids:[[100,3],[99.75,17],[99.5,5],[2,5000]],
    asks:[[101,9],[102,2],[200,900]]}, price => 110-price, 50);
  expect(result.peak).toBe(17);
  expect(result.bars.map(bar => [bar.price,bar.size])).toEqual([[99.75,17],[101,9],[102,2]]);
});

it("anchors the two sides to the price scale, inspects exact sizes and hides invalid or historical depth", () => {
  const overlay = new QqqOverlay(() => 300 as UTCTimestamp);
  const timeToCoordinate = vi.fn((): number | null => 600);
  const chart = {timeScale: () => ({timeToCoordinate}), subscribeCrosshairMove:vi.fn(), subscribeClick:vi.fn()};
  let zoom = 40;
  const series = {priceToCoordinate:(p:number) => 150+(100-p)*zoom, priceLines:() => []};
  const requestUpdate = vi.fn(), select = vi.fn();
  overlay.attached({chart,series,requestUpdate} as unknown as SeriesAttachedParameter);
  overlay.setSelect(select);
  overlay.update([{price:100,label:"Wall",color:"blue",secondary:false,dashed:false,muted:false,
    quoted:0,clockOffset:0,detail:[]}]);
  const rects: [string,number,number,number,number][] = [];
  const ctx = {fillStyle:"", save:vi.fn(), restore:vi.fn(), beginPath:vi.fn(), moveTo:vi.fn(), lineTo:vi.fn(),
    stroke:vi.fn(), setLineDash:vi.fn(), roundRect:vi.fn(), fill:vi.fn(), fillText:vi.fn(), measureText:()=>({width:70}),
    fillRect(x:number,y:number,w:number,h:number) { rects.push([this.fillStyle,x,y,w,h]); }};
  const target = {
    useMediaCoordinateSpace:(draw:(args:unknown)=>void)=>draw({context:ctx,mediaSize:{width:900,height:300}}),
  } as unknown as Parameters<IPrimitivePaneRenderer["draw"]>[0];
  function draw() {
    rects.length = 0;
    ctx.fillText.mockClear();
    overlay.paneViews().forEach(view => view.renderer()?.draw(target));
  }
  const colors = {positive:"green", negative:"red"};
  const book = {timestampMs:Date.now(),bids:[[100,20] as [number,number]],asks:[[100.25,4] as [number,number]]};
  overlay.setDepth(book, .25, colors);
  draw();
  expect(rects).toEqual([["green",795,147,105,6],["red",879,137,21,6]]);
  const point = {point:{x:888,y:150},paneIndex:0};
  chart.subscribeCrosshairMove.mock.calls[0][0](point);
  draw();
  expect(ctx.fillText.mock.calls.at(-1)?.[0]).toBe("Bid  100.00  ·  20 contracts");
  chart.subscribeClick.mock.calls[0][0](point);
  expect(select).not.toHaveBeenCalled();
  chart.subscribeClick.mock.calls[0][0]({point:{x:650,y:150},paneIndex:0});
  expect(select).toHaveBeenCalledTimes(1);
  zoom = 80;
  chart.subscribeCrosshairMove.mock.calls[0][0]({point:point.point,paneIndex:1});
  draw();
  expect(rects[1][2]).toBe(127);
  expect(ctx.fillText.mock.calls.some(([text])=>text.includes("contracts"))).toBe(false);
  for (const x of [null,-10,888,920]) {
    timeToCoordinate.mockReturnValue(x);
    draw();
    expect(rects).toEqual([]);
  }
  timeToCoordinate.mockReturnValue(600);
  for (const invalid of [{...book, timestampMs:Date.now()-2100}, {...book,bids:book.asks}, {...book,asks:[]}, null]) {
    overlay.setDepth(invalid,.25,colors);
    draw();
    expect(rects).toEqual([]);
  }
});

it.each([99,401])("keeps resting depth and the short gamma guide when live price %i is off-screen", price => {
  const overlay = new QqqOverlay(() => 300 as UTCTimestamp);
  const chart = {timeScale: () => ({timeToCoordinate: () => 600}), subscribeCrosshairMove:vi.fn()};
  const series = {priceToCoordinate:(p:number) => 400-p,
    priceLines:() => [{options:() => ({id:"terminal-live",price,axisLabelVisible:true})}]};
  overlay.attached({chart,series,requestUpdate:vi.fn()} as unknown as SeriesAttachedParameter);
  overlay.update([{label:"Gamma flip",price:250,color:"purple",secondary:false,dashed:true,
    muted:false,clockOffset:0,quoted:0,detail:[]}]);
  overlay.setDepth({timestampMs:Date.now(),bids:[[230,20]],asks:[[270,4]]},.25,{positive:"green",negative:"red"});
  const ctx = {beginPath:vi.fn(), moveTo:vi.fn(), lineTo:vi.fn(), stroke:vi.fn(), setLineDash:vi.fn(),
    save:vi.fn(), restore:vi.fn(), fillRect:vi.fn()};
  const target = {
    useMediaCoordinateSpace:(draw:(args:unknown)=>void)=>draw({context:ctx,mediaSize:{width:900,height:300}}),
  } as unknown as Parameters<IPrimitivePaneRenderer["draw"]>[0];
  overlay.paneViews()[0].renderer()?.draw(target);
  expect(ctx.moveTo).toHaveBeenCalledExactlyOnceWith(600,150);
  expect(ctx.lineTo).toHaveBeenCalledExactlyOnceWith(790,150);
  expect(ctx.setLineDash).toHaveBeenCalledExactlyOnceWith([6,5]);
  expect(ctx.fillRect.mock.calls).toEqual([[795,170,105,1],[879,130,21,1]]);
});

it("keeps the closed state on a narrow badge instead of dropping to a bare price", () => {
  const overlay = new QqqOverlay(() => 300 as UTCTimestamp);
  const chart = {timeScale: () => ({timeToCoordinate: () => 600}), subscribeCrosshairMove: vi.fn(), subscribeClick: vi.fn()};
  overlay.attached({chart, series: {priceToCoordinate: (p: number) => 300-p, priceLines: () => []},
    requestUpdate: vi.fn()} as unknown as SeriesAttachedParameter);
  const ctx = {
    beginPath: vi.fn(), moveTo: vi.fn(), lineTo: vi.fn(), setLineDash: vi.fn(), stroke: vi.fn(), fill: vi.fn(),
    fillRect: vi.fn(), strokeRect: vi.fn(), roundRect: vi.fn(), save: vi.fn(), restore: vi.fn(),
    measureText: (text: string) => ({width: text.length*scale}), fillText: vi.fn(),
  };
  let scale = 7;
  const target = {
    useMediaCoordinateSpace: (draw: (args: unknown) => void) => draw({context: ctx, mediaSize: {width:800,height:300}}),
  } as unknown as Parameters<IPrimitivePaneRenderer["draw"]>[0];
  const line = {label:"QQQ Put wall · CLOSED Dec 24",short:["Put wall · CLOSED","CLOSED"],price:100,color:"green",
    secondary:false,dashed:false,muted:true,clockOffset:0,quoted:0,detail:[]};
  const text = (row: Parameters<typeof overlay.update>[0][number]) => {
    ctx.fillText.mockClear();
    overlay.update([row]);
    overlay.paneViews().forEach(view => view.renderer()?.draw(target));
    return ctx.fillText.mock.calls.map(([value]) => value);
  };
  expect(text(line)).toEqual(["Put wall · CLOSED"]);
  scale = 12;
  expect(text(line)).toEqual(["CLOSED"]);
  expect(text({...line,label:"QQQ Put wall #2",short:undefined})).toEqual(["100.00"]);
});

it("starts walls at mid-chart and the price guide at the latest candle, even after panning", () => {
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
  const vwap = {...wall,label:"5m VWAP",price:150,zone:undefined,dashed:true,badgeOnly:true};
  overlay.update([wall,vwap]);
  const ctx = {
    beginPath: vi.fn(), moveTo: vi.fn(), lineTo: vi.fn(), setLineDash: vi.fn(), stroke: vi.fn(),
    fillRect: vi.fn(), strokeRect: vi.fn(), fill: vi.fn(), roundRect: vi.fn(), save:vi.fn(), restore:vi.fn(),
    measureText: () => ({width: 120}), fillText: vi.fn(),
  };
  const target = {
    useMediaCoordinateSpace: (draw: (args: unknown) => void) => draw({context: ctx, mediaSize: {width:800,height:300}}),
  } as unknown as Parameters<IPrimitivePaneRenderer["draw"]>[0];
  const draw = () => overlay.paneViews().forEach(view => view.renderer()?.draw(target));
  draw();
  expect(timeToCoordinate).toHaveBeenCalledWith(current);
  expect(ctx.fillRect).toHaveBeenCalledExactlyOnceWith(400,180,400,50);
  expect(ctx.strokeRect).toHaveBeenCalledExactlyOnceWith(400,180,400,50);
  expect(ctx.moveTo.mock.calls[0]).toEqual([600,125]);
  expect(ctx.lineTo.mock.calls[0]).toEqual([800,125]);
  expect(ctx.setLineDash.mock.calls).toEqual([[[]],[[4,4]]]);
  expect(ctx.roundRect).toHaveBeenCalledWith(612,141,136,18,4);
  expect(ctx.fillText.mock.calls.some(([text]) => text.includes("5m VWAP"))).toBe(true);
  const pick = (x: number,y: number) => chart.subscribeClick.mock.calls[0][0]({point:{x,y},paneIndex:0});
  pick(599,200);
  pick(200,150);
  pick(610,150);
  pick(765,150);
  expect(select).not.toHaveBeenCalled();
  pick(610,224);
  expect(select).toHaveBeenCalledExactlyOnceWith(wall);
  pick(710,150);
  expect(select).toHaveBeenLastCalledWith(vwap);

  const call = {...wall,label:"QQQ Call wall",color:"red",price:240,zone:{low:220,high:250}};
  overlay.update([call,wall]);
  overlay.setDepth({timestampMs:Date.now(),bids:[[100,20]],asks:[[101,4]]},.25,{positive:"green",negative:"red"});
  ctx.fillRect.mockClear();
  ctx.lineTo.mockClear();
  draw();
  expect(ctx.fillRect.mock.calls.slice(0,2)).toEqual([[400,180,400,50],[400,50,400,30]]);
  expect(ctx.lineTo.mock.calls[0]).toEqual([800,125]);
  expect(ctx.fillRect.mock.calls[2]).toEqual([730,200,70,1]);
  select.mockClear();
  pick(780,200);
  expect(select).not.toHaveBeenCalled();
  overlay.setDepth(null,.25,{positive:"green",negative:"red"});
  overlay.update([wall,vwap]);

  current = 600 as UTCTimestamp;
  timeToCoordinate.mockReturnValue(740);
  ctx.fillText.mockClear();
  draw();
  expect(timeToCoordinate).toHaveBeenLastCalledWith(current);
  expect(ctx.fillRect).toHaveBeenLastCalledWith(400,180,400,50);
  expect(ctx.moveTo).toHaveBeenLastCalledWith(740,125);
  expect(ctx.fillText).not.toHaveBeenCalled();
  timeToCoordinate.mockReturnValue(320);
  draw();
  expect(ctx.fillRect).toHaveBeenLastCalledWith(400,180,400,50);
  expect(ctx.moveTo).toHaveBeenCalledWith(320,125);
  pick(370,200);
  expect(select).not.toHaveBeenCalled();
  pick(420,200);
  expect(select).toHaveBeenCalledExactlyOnceWith(wall);
  expect(ctx.roundRect).toHaveBeenCalledWith(332,141,136,18,4);
  // On a short pane, gamma can sit just below VWAP and live price just above.
  // Keep VWAP on its price instead of pushing it across the live line.
  overlay.update([{...vwap,label:"Gamma flip",price:142,badgeOnly:false},{...vwap,price:159}]);
  ctx.roundRect.mockClear();
  draw();
  expect(ctx.roundRect.mock.calls[0]).toEqual([332,132,136,18,4]);
  expect(ctx.roundRect.mock.calls[1][1]).toBeGreaterThanOrEqual(154);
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
