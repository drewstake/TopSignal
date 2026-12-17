// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ProjectXMarketCandle } from "../../lib/types";
import type { Snapshot } from "../bot/NasdaqGexPanel";
import { OrderBookStore } from "../bot/orderBook";
import { grid, loadLayouts, overview, panels } from "./layout";
import { flowStats, observeDepth, profile, summarize, TradeTape } from "./market";
import { groupStrikes, nativeView, showLine, type Series } from "./options";

const id = "CON.F.US.MNQ.H27";
const now = Date.parse("2026-12-16T15:01:00Z");
function bar(timestamp: string, price: number): ProjectXMarketCandle {
  return { id:null, contract_id:id, symbol:"MNQ", live:false, unit:"minute", unit_number:5, timestamp,
    open:price,high:price+1,low:price-1,close:price,volume:5,is_partial:false,fetched_at:null };
}
afterEach(() => { vi.useRealTimers(); localStorage.clear(); });
describe("Terminal market context", () => {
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
  it("does not interpret reconnect snapshots as new liquidity or serve stale books", () => {
    vi.useFakeTimers().setSystemTime(now);
    const store = new OrderBookStore(id);
    store.setConnectionState({contract_id:id,state:"connected"});
    const snapshot = {contract_id:id, timestamp:new Date(now).toISOString(),sequence:1,asks:[],bids:[{price:100,size:5}]};
    store.applySnapshot(snapshot);
    const a = observeDepth(store,null);
    expect(a.book?.bids).toEqual([[100,5]]);
    store.applyUpdate({...snapshot,sequence:2,side:"bid",price:100,size:2});
    expect(observeDepth(store,a.book).changes.get("bids100")).toBe(-3);
    store.applySnapshot({...snapshot,reset:true,bids:[{price:100,size:50}]});
    expect(observeDepth(store,a.book).changes.size).toBe(0);
    vi.advanceTimersByTime(2100);
    expect(observeDepth(store,null)).toMatchObject({book:null,status:"Stale"});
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
