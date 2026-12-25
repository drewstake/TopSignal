// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { act, renderHook } from "@testing-library/react";
import * as api from "../../lib/api";
import type { ProjectXMarketCandle } from "../../lib/types";
import type { Snapshot } from "../bot/NasdaqGexPanel";
import type { Feed } from "../bot/qqqOverlay";
import { OrderBookStore } from "../bot/orderBook";
import { grid, loadLayouts, overview, panels, updatePair } from "./layout";
import { createDesk, flowStats, depthFrame, observeDepth, profile, summarize, TradeTape, useMarket } from "./market";
import { groupStrikes, nativeView, qqqView, showLine, useLevels, useOptions, type Series } from "./options";
import { spyReader, useSpy } from "./spy";

const id = "CON.F.US.MNQ.H27";
const mes = "CON.F.US.MES.H27";
const now = Date.parse("2026-12-16T15:01:00Z");
function bar(timestamp: string, price: number): ProjectXMarketCandle {
  return { id:null, contract_id:id, symbol:"MNQ", live:false, unit:"minute", unit_number:5, timestamp,
    open:price,high:price+1,low:price-1,close:price,volume:5,is_partial:false,fetched_at:null };
}
afterEach(() => { vi.useRealTimers(); localStorage.clear(); });
describe("Terminal market context", () => {
  const book = {contractId:mes, generation:1, captureId:"mes", timestampMs:now,
    bids:[[7299.75,1] as [number,number]], asks:[[7300.25,3] as [number,number]]};
  const fresh = {status:"live" as const, contract:mes, server_time:now/1000, available:now/1000-1,
    expires:now/1000+.8, call:730, put:730, spot:730, spot_at:now/1000};
  it("never projects SPY onto Nasdaq, including an overlapping call and put", () => {
    vi.useFakeTimers().setSystemTime(now);
    const signal = {direction:"reject" as const, side:"both" as const, strike:730};
    for (const contract of [id, "CON.F.US.ENQ.H27"]) {
      const read = spyReader(contract);
      expect(read({...fresh, contract, signal}, book, now/1000)).toMatchObject({lines:[],signal});
      expect(read({...fresh, contract}, null, now/1000)).toMatchObject({lines:[], status:"Live"});
      expect(read(fresh, book, now/1000).status).toBe("Unavailable");
    }
  });
  it("drops selected SPY levels on expiry without waiting for another response", async () => {
    vi.useFakeTimers().setSystemTime(now);
    const desk = createDesk({contract_id:mes, symbol:"MES", timeframe_unit:"minute",
      timeframe_unit_number:5, lookback_bars:300}, "viewer");
    desk.depth.set({...desk.depth.get(),book});
    const request = vi.spyOn(api, "requestJson").mockResolvedValueOnce(fresh);
    const hook = renderHook(() => { useSpy(desk, true); useLevels(desk, overview); });
    try {
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });
      const walls = () => desk.lines.get().filter(l => l.id?.startsWith("spy:"));
      expect(walls()).toHaveLength(2);
      desk.selection.set(walls()[0]);
      act(() => { vi.advanceTimersByTime(900); });
      expect(walls()).toEqual([]);
      expect(desk.lines.get().map(l => l.label)).toEqual(["Ask peak","Bid peak"]);
      expect(desk.selection.get()).toBeNull();
      expect(request).toHaveBeenCalledTimes(1);
    } finally {
      hook.unmount();
      request.mockRestore();
    }
  });
  it("keeps coincident SPY sides and filters wall sources independently of QQQ scope", () => {
    vi.useFakeTimers().setSystemTime(now);
    const start = now/1000;
    const read = spyReader(mes);
    const lines = read(fresh, book, start).lines;
    expect(lines.map(l => l.label)).toEqual(["SPY Call $730", "SPY Put $730"]);
    expect(lines.every(l => l.dashed && !l.secondary && l.price === 7300)).toBe(true);
    const qqq = {...lines[0], id:"qqq:C:$655"};
    const visible = (flags: Partial<typeof overview.flags>) => [...lines, qqq].map(l =>
      showLine(l, {...overview, flags:{...overview.flags, ...flags}}));
    expect(visible({spy:false})).toEqual([false,false,true]);
    expect(visible({qqq:false})).toEqual([true,true,false]);
    expect(visible({calls:false})).toEqual([false,true,false]);
    expect(read(fresh, {...book,contractId:id}, start).lines).toEqual([]);
    expect(read(fresh, {...book,timestampMs:now-1600}, start).lines).toEqual([]);
    expect(read(fresh, {...book,asks:[[7301,2]]}, start).lines).toEqual([]);
    expect(read(fresh, null, start).lines).toEqual([]);
    expect(read({...fresh,status:"closed"}, book, start).lines).toEqual([]);
    vi.advanceTimersByTime(5000);
    expect(read(fresh, book, start).lines).toEqual([]);
    localStorage.setItem("old", JSON.stringify({current:{flags:{puts:false}}}));
    expect(loadLayouts("old").current.flags).toMatchObject({spy:true, qqq:true, puts:false});
  });
  it("separates sessions, overnight and 09:30–09:45 ET, retaining coverage limits", () => {
    const result = summarize([bar("2026-12-15T21:55:00Z", 220),bar("2026-12-15T23:00:00Z", 190),
      bar("2026-12-16T14:30:00Z",195),bar("2026-12-16T14:40:00Z",202),bar("2026-12-16T14:45:00Z",209)],now);
    expect(result.open).toBe(190);
    expect(result.range).toEqual({high:210,low:189});
    expect(result.previous?.high).toBe(221);
    expect(result.overnight?.high).toBe(191);
    expect(result.opening).toEqual({high:203,low:194});
    expect(result.partial).toBe(true);
    expect(result.priorPartial).toBe(true);
    expect(result.volume).toBe(20);
    expect(result.vwap).toBe(199);
    expect(summarize([bar("2026-12-16T14:30:00Z",190)],now).open).toBeNull();
    expect(summarize([],now).volume).toBeNull();
  });
  it.each([
    ["Christmas", "2026-12-27T23:01:00Z", "2026-12-23T23:00:00Z", "2026-12-24T18:10:00Z"],
    ["New Year's Day", "2027-01-03T23:01:00Z", "2026-12-30T23:00:00Z", "2026-12-31T21:55:00Z"],
    ["a normal weekend", "2026-12-20T23:01:00Z", "2026-12-17T23:00:00Z", "2026-12-18T21:55:00Z"],
  ])("finds the last session that traded after %s", async (closure, at, first, last) => {
    vi.useFakeTimers().setSystemTime(Date.parse(at));
    vi.stubGlobal("fetch", () => new Promise(() => {}));
    const history = [bar(first, 300), bar(last, 200), bar(at.replace(":01:", ":00:"), 250)];
    const read = vi.spyOn(api.botsApi, "getCandles").mockImplementation(async q =>
      history.filter(r => Date.parse(r.timestamp) >= Date.parse(q.start!) && Date.parse(r.timestamp) <= Date.parse(q.end!)));
    const desk = createDesk({contract_id:id, symbol:"MNQ", timeframe_unit:"minute",
      timeframe_unit_number:5, lookback_bars:300}, "viewer");
    const hook = renderHook(() => { useMarket(desk); useLevels(desk, overview); });
    try {
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });
      expect(desk.session.get()).toMatchObject({previous:{high:301,low:199}, range:{high:251,low:249},
        priorStamp:Date.parse(last)});
      expect(desk.lines.get().filter(l => l.id?.startsWith("market:previous:")).map(l => l.price)).toEqual([301,199]);
      const requests = read.mock.calls.length;
      expect(requests).toBe(closure === "a normal weekend" ? 1 : 2);
      // Later refreshes read only the tail.
      await act(async () => { await vi.advanceTimersByTimeAsync(20000); });
      expect(read.mock.calls.slice(requests).map(([q]) => q.limit)).toEqual([5]);
      expect(desk.session.get()?.previous).toEqual({high:301,low:199});
    } finally {
      hook.unmount();
      read.mockRestore();
      vi.unstubAllGlobals();
    }
  });
  it("keeps the 5m VWAP badge without changing other session guides", () => {
    const desk = createDesk({contract_id:id, symbol:"MNQ", timeframe_unit:"minute",
      timeframe_unit_number:5, lookback_bars:300}, "viewer");
    desk.session.set(summarize([bar("2026-12-16T14:30:00Z",190)], now));
    const hook = renderHook(() => useLevels(desk,overview));
    const lines = desk.lines.get();
    expect(lines.filter(l => l.badgeOnly).map(l => l.price)).toEqual([190]);
    expect(lines.find(l => l.id?.startsWith("market:vwap:"))?.badgeOnly).toBe(true);
    expect(lines.some(l => l.id?.startsWith("market:session:") && l.dashed && !l.badgeOnly)).toBe(true);
    hook.unmount();
  });
  it("labels rebuilding, one-sided, crossed, old, shallow and ambiguous depth", () => {
    vi.useFakeTimers().setSystemTime(now);
    const store = new OrderBookStore(id);
    store.setConnectionState({contract_id:id,state:"connected"});
    const timestamp = new Date(now).toISOString();
    const bids = Array.from({length:10}, (_, i) => ({price:100-i,size:5}));
    const asks = Array.from({length:10}, (_, i) => ({price:101+i,size:4}));
    const full = {contract_id:id, timestamp, bbo_observed_at:timestamp, sequence:1, bids, asks};
    function status(patch: Partial<typeof full> & {ordering_ambiguous?: boolean}) {
      store.applySnapshot({...full,...patch});
      return observeDepth(store,null).status;
    }
    expect(status({bids:[],asks:[]})).toBe("Rebuilding");
    expect(status({asks:[]})).toBe("One-sided");
    expect(status({asks:bids})).toContain("Crossed");
    expect(status({asks:asks.slice(0,1),bids:bids.slice(0,2)})).toBe("Incomplete");
    expect(status({bbo_observed_at:new Date(now-31000).toISOString()})).toBe("Stale BBO");
    expect(status({ordering_ambiguous:true})).toBe("Ambiguous");
    expect(status({})).toBe("Observed");
  });
  it("does not interpret reconnect snapshots as new liquidity or serve stale books", () => {
    vi.useFakeTimers().setSystemTime(now);
    const store = new OrderBookStore(id);
    store.setConnectionState({contract_id:id,state:"connected"});
    const snapshot = {contract_id:id, timestamp:new Date(now).toISOString(),sequence:1,asks:[],bids:[{price:100,size:5}]};
    store.applySnapshot(snapshot);
    const a = observeDepth(store,null);
    expect(a.book?.bids).toEqual([[100,5]]);
    expect(depthFrame(store,a)).toBe(a);
    store.applyUpdate({...snapshot,sequence:2,side:"bid",price:100,size:2});
    const changed = depthFrame(store,a);
    expect(changed.changes.get("bids100")).toBe(-3);
    const quiet = depthFrame(store,changed);
    expect(quiet.changes.size).toBe(0);
    expect(quiet.book).toBe(changed.book);
    expect(depthFrame(store,quiet)).toBe(quiet);
    store.applySnapshot({...snapshot,reset:true,bids:[{price:100,size:50}]});
    expect(observeDepth(store,a.book).changes.size).toBe(0);
    vi.advanceTimersByTime(2100);
    expect(observeDepth(store,null)).toMatchObject({book:null,status:"Stale"});
    expect(depthFrame(store,quiet)).toMatchObject({book:null,status:"Stale"});
  });
  it("fans out one bounded tape, separates unknowns and does not duplicate IDs", () => {
    vi.useFakeTimers().setSystemTime(now);
    const tape = new TradeTape(id);
    const one = vi.fn(), two = vi.fn();
    const stop = tape.subscribe(id,{onTrades:one,onState:vi.fn()});
    tape.subscribe(id,{onTrades:two,onState:vi.fn()});
    const trade = {timestamp:new Date(now).toISOString(),price:100,volume:3,id:"1",side:"buy" as const};
    tape.status({contract_id:id,state:"connected"});
    tape.add({contract_id:"other",trades:[trade],dropped:0});
    tape.add({contract_id:id,trades:[trade,trade,{...trade,id:"2",side:"sell",volume:2}],dropped:1});
    stop();
    tape.add({contract_id:id,trades:[{...trade,id:"3",side:"unknown"}],dropped:0});
    expect(one).toHaveBeenCalledOnce();
    expect(two).toHaveBeenCalledTimes(2);
    expect(tape.rows).toHaveLength(3);
    expect(tape.dropped).toBe(1);
    expect(flowStats(tape.rows,now,1)).toMatchObject({buy:3,sell:2,unknown:3,delta:1});
    expect(flowStats(tape.rows,now+61000,1).buy).toBe(0);
    tape.updateProfile();
    expect(tape.distribution.get()?.total).toBe(8);
    tape.status({contract_id:id,state:"disconnected"});
    expect(tape.interrupted).toBe(true);
    vi.setSystemTime(Date.parse("2026-12-16T23:01:00Z"));
    tape.paint();
    tape.updateProfile();
    expect(tape.distribution.get()).toBeNull();
  });
  it("expands the 70% value area from the busiest level toward larger neighbors", () => {
    const bins = [10,20,40,25,5].map((volume,i) => ({price:i+1,volume,buy:volume,sell:0}));
    expect(profile(bins)).toMatchObject({poc:{price:3},total:100,low:2,high:4,covered:85});
    expect(profile([])).toBeNull();
  });
});
describe("Terminal model and layout isolation", () => {
  it("bounds native zones by the mapped ladder, including unranked strikes and duplicate expirations", () => {
    const base = {delivery:"NQH27",expiry:"2026-12-16",oi:10};
    const series: Series[] = [
      {...base,side:"C",price:20003,strike:20000,exposure:200},
      {...base,side:"C",price:20003,strike:20000,exposure:20,expiry:"2026-12-17"},
      {...base,side:"P",price:20003,strike:20000,exposure:120},
      {...base,side:"C",price:20013,strike:20010,exposure:0},
      {...base,side:"P",price:19978,strike:19975,exposure:10},
    ];
    const result = nativeView({source:"Test",mode:"daily",major:[],flips:[],series} as unknown as Snapshot,"all",now);
    expect(result.lines.map(l => l.zone)).toEqual([
      {low:19990.5,high:20008}, {low:19990.5,high:20008}, {low:19978,high:19990.5},
    ]);
    expect(result.lines[0].detail[0]).toContain("19,990.50 – 20,008.00");
    const single = nativeView({source:"Test",mode:"daily",major:[],flips:[],series:series.slice(0,1)} as unknown as Snapshot,"all",now);
    expect(single.lines[0].zone).toEqual({low:20003,high:20003});
    expect(single.lines[0].detail[0]).toContain("No neighboring strikes");
  });
  it("uses the filtered QQQ chain before ranked walls and identifies summary-only bounds", () => {
    const base = {side:"C" as const,oi:10,expiry:"2026-12-17",exposure:30};
    const feed = {status:"closed",server_time:now,snapshot:{coverage:{},totals:{C:60},walls:
      [26000,26040,26120].map((price,i) => ({...base,rank:i+1,expirations:[base.expiry],strike:625+i,price}))}} as unknown as Feed;
    const series = [26030,26040,26060].map((price,i) => ({...base,strike:626+i/4,price}));
    const full = qqqView({...feed,series},"today",now).lines[1];
    expect(full).toMatchObject({price:26040,zone:{low:26035,high:26050},secondary:true,muted:true});
    const summary = qqqView(feed,"today",now).lines[1];
    expect(summary.zone).toEqual({low:26020,high:26080});
    expect(summary.detail[0]).toContain("reported wall midpoints");
  });
  it("labels closed walls with their chain date and keeps expired ones off the chart", () => {
    const at = Date.parse("2026-12-24T18:14:00Z")/1000;
    const base = {side:"C" as const,oi:10,exposure:30,expirations:["2026-12-28"]};
    const feed = {status:"closed",server_time:at+86400,snapshot:{available:at,coverage:{},totals:{C:60},qqq:630,ratio:41.5,
      flip:{price:26100,strike:629},expirations:["2026-12-28"],walls:
        [26000,26040].map((price,i) => ({...base,rank:i+1,strike:625+i,price}))}} as unknown as Feed;
    const desk = createDesk({contract_id:id, symbol:"MNQ", timeframe_unit:"minute",
      timeframe_unit_number:5, lookback_bars:300}, "viewer");
    const hook = renderHook(() => useLevels(desk, overview));
    const closed = qqqView(feed,"next",at);
    desk.options.set([closed]);
    expect(closed.lines.map(l => l.label)).toEqual(["QQQ Call wall · CLOSED Dec 24",
      "QQQ Call wall #2 · CLOSED Dec 24","QQQ Gamma flip · CLOSED Dec 24"]);
    expect(closed.lines.map(l => l.short)).toEqual([["Call wall · CLOSED","CLOSED"],
      ["Call wall #2 · CLOSED","CLOSED"],["Gamma flip · CLOSED","CLOSED"]]);
    expect(desk.lines.get().map(l => l.price)).toEqual([26100,26040,26000]);
    // The panel keeps the record, the chart does not.
    const expired = qqqView({...feed,expired:true},"today",at);
    desk.options.set([expired]);
    expect(expired.lines).toHaveLength(3);
    expect(desk.lines.get()).toEqual([]);
    expect(qqqView({...feed,status:"live"},"today",at).lines[0].label).toBe("QQQ Call wall");
    hook.unmount();
  });
  it("names the chain day on native levels until quotes are live", () => {
    const series: Series[] = [{side:"C",strike:20300,delivery:"NQH27",expiry:"2026-12-29",price:20303,oi:10,exposure:100}];
    const read = (mode: string) => nativeView({source:"Test",mode,trade_date:"2026-12-23",major:[],flips:[20250],series} as unknown as Snapshot,"all",now);
    expect(read("intraday").lines.map(l => l.label)).toEqual(["NQ Call wall · Dec 23","NQ Gamma flip · Dec 23"]);
    expect(read("live").lines.map(l => l.label)).toEqual(["NQ Call wall","NQ Gamma flip"]);
  });
  it("ranks native sides independently on mapped prices, preserving unknown volume", () => {
    const base = {strike:20300,delivery:"NQH27",expiry:"2026-12-16",price:20303,oi:10};
    const series: Series[] = [{...base,side:"C",exposure:100},{...base,side:"C",exposure:10,expiry:"2026-12-17"},
      {...base,side:"P",exposure:30},{...base,side:"P",price:20403,strike:20400,exposure:150}];
    expect(groupStrikes(series)[1]).toMatchObject({C:110,P:30,oi:30,volume:null});
    const result = nativeView({source:"Test",mode:"daily",reference:20300,major:[],flips:[],series} as unknown as Snapshot,"all",now);
    expect(result.status).toBe("Daily snapshot");
    expect(result.totals).toEqual({C:110,P:180});
    expect(result.lines.map(l => l.price)).toEqual([20303,20403,20303]);
    expect(result.lines.map(l => showLine(l,overview))).toEqual([true,true,false]);
    expect(result.lines[0].muted).toBe(true);
  });
  it("validates saved layouts and leaves at least one pane accessible", () => {
    localStorage.setItem("a",JSON.stringify({current:{width:500,order:["bad"],hidden:panels,source:"combined",frame:"15m"}}));
    const a = loadLayouts("a").current;
    expect(a.width).toBe(85);
    expect(a.order).toEqual(panels);
    expect(a.source).toBe("qqq");
    expect(grid(a).visible.filter(Boolean)).toHaveLength(1);
    expect(loadLayouts("b").current.frame).toBe("5m");
    expect(grid({...overview,max:"Chart"}).visible).toEqual([true,false,false,false]);
  });
});

describe("Terminal layouts across monitor changes", () => {
  it("links timeframe changes from either chart and restores independent walls without changing the single layout", () => {
    localStorage.setItem("workspace", JSON.stringify({instrument:mes, current:{frame:"15m"}}));
    const original = loadLayouts("workspace");
    expect(original.paired).toBe(false);
    const one = updatePair({...original,paired:true}, "mes", {frame:"1m",flags:{...overview.flags,spy:false}});
    expect(one.mnq.frame).toBe("1m");
    expect(one.mnq.flags.spy).toBe(true);
    const two = updatePair(one, "mnq", {frame:"1h", flags:{...overview.flags,qqq:false}});
    expect(two.mes.frame).toBe("1h");
    localStorage.setItem("workspace", JSON.stringify(two));
    const restored = loadLayouts("workspace");
    expect(restored).toMatchObject({instrument:mes,paired:true, current:original.current,
      mnq:{frame:"1h", flags:{spy:true,qqq:false}}, mes:{frame:"1h", flags:{spy:false,qqq:true}}});
    expect(loadLayouts("other").paired).toBe(false);
  });
  it("restores the reordered panes and only the dividers for visible neighbors", () => {
    localStorage.setItem("desk", JSON.stringify({ current: {
      order: ["Analytics", "Order book", "Chart", "Key levels"],
      hidden: ["Order book"], width: 68, height: 64, split: 60,
    } }));
    const layout = loadLayouts("desk").current;
    expect(layout.order).toEqual(["Analytics", "Order book", "Chart", "Key levels"]);
    const restored = grid(layout);
    expect(restored).toMatchObject({
      visible: [true, false, true, true], across: true, down: true, side: false,
    });
    expect(restored.style.gridTemplateRows).toBe("0fr 0 64fr 7px 36fr");
    expect(restored.style.gridTemplateColumns).toBe("minmax(0,68fr) 7px minmax(min(310px,42%),32fr)");
    expect(grid({ ...layout, max: "Chart" })).toMatchObject({
      visible: [false, false, true, false], across: false, down: false, side: false,
      style: { gridTemplateColumns: "0 0 1fr", gridTemplateRows: "0fr 0 100fr 0 0fr" },
    });
    expect(grid(layout)).toEqual(restored);
  });

  it("bounds saved divider sizes and rejects a maximized pane that is hidden", () => {
    localStorage.setItem("desk", JSON.stringify({
      current: { hidden: ["Chart"], max: "Chart", width: -20, height: 120, split: -5 },
      saved: [{ width: 98, height: 8, split: 110 }],
    }));
    const { current, saved } = loadLayouts("desk");
    expect(current).toMatchObject({ width: 35, height: 84, split: 20, max: null });
    expect(saved[0]).toMatchObject({ width: 85, height: 32, split: 80 });
    expect(grid(current)).toMatchObject({
      visible: [false, true, true, true], across: false, down: true, side: true,
    });
    expect(loadLayouts("other").current).toEqual(overview);
  });
});


it("keeps compact native overlays until a detail panel requests the current chain", async () => {
  vi.useFakeTimers().setSystemTime(now);
  const desk = createDesk({contract_id:id, symbol:"MNQ", timeframe_unit:"minute",
      timeframe_unit_number:5, lookback_bars:300}, "viewer");
  const data = {source:"NQ",as_of:now/1000,valued_at:now/1000,reference:100,flips:[],major:[],mode:"daily"};
  const row = {side:"C",price:100,strike:100,expiry:"2026-12-18",oi:4,exposure:5000,delivery:"NQH27"};
  const request = vi.spyOn(api,"requestJson")
    .mockResolvedValueOnce({...data,publication:"compact",overlay:[Object.values(row)]})
    .mockResolvedValueOnce({unchanged:true,publication:"compact",as_of:now/1000+30})
    .mockResolvedValueOnce({...data,publication:"full",series:[{...row,iv:.25}]})
    .mockRejectedValueOnce(new Error("offline"));
  const hook = renderHook(({detail})=>useOptions(desk,"nq","auto",detail),{initialProps:{detail:false}});
  const view = ()=>desk.options.get()[0];
  try {
    await act(async()=>{await vi.advanceTimersByTimeAsync(0);});
    expect(request.mock.calls[0][1]?.query).toMatchObject({detail:false});
    const lines = view().lines;
    expect(lines).toHaveLength(1);
    await act(async()=>{await vi.advanceTimersByTimeAsync(30000);});
    expect(request.mock.calls[1][1]?.query).toMatchObject({known:"compact"});
    expect(view().lines).toBe(lines);
    hook.rerender({detail:true});
    await act(async()=>{await vi.advanceTimersByTimeAsync(0);});
    expect(request.mock.calls[2][1]?.query).toMatchObject({detail:true,known:undefined});
    expect(view().series[0].iv).toBe(.25);
    expect(view().lines[0].optionKey).toBe(lines[0].optionKey);
    await act(async()=>{await vi.advanceTimersByTimeAsync(30000);});
    expect(view().status).toBe("Unavailable");
    expect(view().lines).toEqual([]);
  } finally {
    hook.unmount();
    request.mockRestore();
  }
});
