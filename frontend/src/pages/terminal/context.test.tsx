// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as api from "../../lib/api";
import { ContextPanel } from "./ContextPanel";
import { contextView, useContextFeed, type ContextFeed, type Model } from "./context";
import { loadLayouts, overview } from "./layout";
import { createDesk } from "./market";
import { useLevels } from "./options";

const id = "CON.F.US.MNQ.H27", now = Date.parse("2026-12-16T15:01:00Z")/1000;
const layout = {...overview, tab:"Context" as const, flags:{...overview.flags,ndx:true,sweeps:true}};
const makeDesk = (contract_id = id) => createDesk({contract_id, symbol:"MNQ", timeframe_unit:"minute",
  timeframe_unit_number:5, lookback_bars:300}, "viewer");
const ndx:Model = {
  status:"live",quoted:now-2,expires:now+27,contracts:118,spot:26020,spot_source:"parity",
  basis:37,basis_expires:now+1, walls:[{strike:26000,price:26037,overlap:["NQ"],side:"P",exposure:14000,oi:380,gamma_oi:110}],
  flip:{strike:26005,price:26042,overlap:[]},
};
const moment = {at:now-8,up:6,down:2,covered:8,qqq:3,spx:null,vix:null,flow:12000};
const feed:ContextFeed = {
  status:"active",server_time:now,at:now-.1,contract:id,
  options:{NDX:ndx,SPX:{...ndx,walls:[{...ndx.walls![0],price:7800}]},
    VIX:{status:"closed",iv:.72},comparison:{spx:"diverges",spy:null,vix:"confirms"}},
  participation:{session:"evening",covered:8,total:8,up:6,down:2,flat:0,momentum:4,mnq_momentum:-2,
    stocks:[],divergent:6,above_vwap:7,vwap_count:8,qqq:null,
    event:{kind:"reclaim",at:now-8,break_at:now-12,level:26047,extreme:26046,side:"low",held:7,observed:8,
      divergent:true,qqq_held:true,absorption:false,before:null,during:moment,after:null}},
};
beforeEach(() => { vi.useFakeTimers().setSystemTime(now*1000); });
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.useRealTimers(); localStorage.clear(); });

describe("Terminal market context",() => {
  it("requires exact delivery and a live basis, with overlap confined to optional hover detail",() => {
    const read = (data:ContextFeed,contract=id) => contextView(data,contract,now,true);
    const view = read(feed);
    expect(view.lines.map(l => l.price)).toEqual([26037,26042,26047]);
    expect(view.lines[0].label).toBe("NDX est. Put");
    expect(view.lines[0].source).toBe("Webull options");
    expect(view.lines[0].detail.join(" ")).toContain("parity estimate");
    expect(view.lines[0].detail.join(" ")).toContain("Within 5 pts of NQ");
    const plain = contextView(feed,id,now,false).lines[0];
    expect(plain.label).toBe("NDX est. Put");
    expect(plain.color).toBe(view.lines[0].color);
    expect(plain.detail.join(" ")).not.toContain("Within 5 pts");
    expect(view.options?.VIX?.iv).toBeUndefined();
    expect(view.options?.comparison?.vix).toBeNull();
    expect(view.options?.comparison?.spx).toBe("diverges");
    for (const contract of ["CON.F.US.MNQ.M27","CON.F.US.MES.H27"]) expect(read(feed,contract).lines).toEqual([]);
    const nq = "CON.F.US.ENQ.H27";
    expect(read({...feed,contract:nq},nq).lines.map(l => l.price)).toEqual([26037,26042]);
    for (const model of [{...ndx,basis:null},{...ndx,basis_expires:now},{...ndx,expires:now},
      {...ndx,quoted:now-31},{...ndx,quoted:now+1},{...ndx,status:"closed" as const}]) {
      expect(read({...feed, options:{NDX:model}}).lines.map(l => l.price)).toEqual([26047]);
    }
    expect(read({...feed,at:now-10}).participation).toBeUndefined();
    expect(read({...feed,status:"stale"}).lines).toEqual([]);
    expect(contextView(feed,id,now-9,true).status).toBe("Stale");
  });

  it("distinguishes option sources from cash and expires the index separately from a held MNQ basis",() => {
    const cash:Model = {...ndx,sources:{public:80,webull:38},spot_source:"cash",spot_at:now-3,
      basis_at:now-3,basis_expires:now+3,net:40000,net_gamma_oi:370,
      expirations:[{day:"2026-12-16",dte:0,calls:380,puts:590,net:40000,gamma_oi:370}]};
    const read = () => contextView({...feed,options:{...feed.options,NDX:cash,SPX:cash}},id,now,true);
    const view = read();
    expect(view.lines[0]).toMatchObject({source:"Public + Webull options",label:"NDX Put"});
    expect(view.lines[0].detail.join(" ")).toContain("Public NDX cash paired with MNQ · 10:00:57 ET");
    expect(view.expires).toBe(now+1);
    const single = (webull:number) => contextView({...feed,options:{NDX:{...cash,sources:{public:118-webull,webull}}}},id,now,true);
    expect(single(0).lines[0].source).toBe("Public options");
    expect(single(118).lines[0].source).toBe("Webull options");
    expect(single(118).lines[0].detail.join(" ")).toContain("Public NDX cash");
    const desk = makeDesk();
    desk.context.set(view);
    const {getByRole,getByText,queryByText} = render(<ContextPanel desk={desk} layout={layout} change={vi.fn()}/>);
    fireEvent.click(getByRole("button",{name:"Positioning"}));
    expect(getByText("Public 80 · Webull 38")).toBeTruthy();
    expect(getByText("Public cash 26,020.00 · 10:00:57 ET")).toBeTruthy();
    vi.advanceTimersByTime(1001);
    const held = read();
    expect(held.options?.NDX).toMatchObject({spot:null,net:null,basis:37,flip:null,walls:[{price:26037,exposure:null}],
      expirations:[{net:null,gamma_oi:370}]});
    expect(held.options?.comparison?.spx).toBeNull();
    expect(held.lines.map(l => l.price)).toEqual([26037,26047]);
    act(() => desk.context.set(held));
    expect(queryByText(/Public cash 26,020/)).toBeNull();
    expect(getByText(/MNQ .*Public cash 10:00:57 ET/)).toBeTruthy();
    vi.advanceTimersByTime(2000);
    expect(read().lines.map(l => l.price)).toEqual([26047]);
    expect(read().options?.NDX?.walls?.[0]).toMatchObject({price:null,exposure:null});
  });

  it("separates cash, option IV, matched NDX changes and incomplete equity samples",() => {
    const desk = makeDesk();
    const data:ContextFeed = {...feed, vix_cash:{at:now-3,price:17.25},
      participation:{...feed.participation!,event:{...feed.participation!.event!,observed:6,divergent:null}},
      options:{...feed.options,VIX:{...ndx,iv:.61,iv_change:null},NDX:{...ndx,spot_at:now-3,
        net:1_754_000_000,matched:{version:1,contracts:10,prior_at:now-60,expirations:["2026-12-16"],
          net:50000,change:0,gamma_oi:1,previous_gamma_oi:1}}}};
    const current = () => contextView(data,id,now,true);
    desk.context.set(current());
    expect(current().options?.comparison?.vix).toBeNull();
    const {container,getByRole} = render(<ContextPanel desk={desk} layout={layout} change={vi.fn()}/>);
    expect(container.textContent).toContain("Cash VIX 17.25");
    expect(container.textContent).toContain("Option IV 61.0%");
    expect(container.textContent).toContain("Unavailable · 6/8 valid");
    expect(container.textContent).not.toMatch(/◆|confirms|Breadth divergence/);
    fireEvent.click(getByRole("button",{name:"Positioning"}));
    expect(container.textContent).toContain("10 matched");
    expect(container.textContent).toContain("Modeled GEX");
    expect(container.textContent).not.toContain("1.75B");
    vi.advanceTimersByTime(1001);
    expect(current().vixCash).toBeUndefined();
    expect(current().options?.VIX?.iv).toBe(.61);
    expect(current().options?.NDX?.matched?.net).toBeNull();
  });

  it("shows only native VIX gamma by expiry and keeps Webull prints distinct",() => {
    const desk = makeDesk();
    const VIX:Model = {...ndx,sources:{public:118,webull:0},iv:.61,
      expirations:[{day:"2026-12-16",dte:0,calls:812,puts:830,net:null,gamma_oi:-1642},
        {day:"2026-12-23",dte:7,calls:16,puts:null,net:null,gamma_oi:null}]};
    desk.context.set(contextView({...feed,options:{VIX}},id,now,true));
    const {getByRole,getByText,container} = render(<ContextPanel desk={desk} layout={layout} change={vi.fn()}/>);
    fireEvent.click(getByText("γ proxy by expiry"));
    expect(getByText("γ proxy / pt").title).toContain("Matched calls minus puts");
    expect(getByRole("table").textContent).toContain("-1,642");
    expect(getByRole("table").textContent).toMatch(/16——$/);
    expect(getByRole("table").parentElement!.textContent).not.toMatch(/Net GEX|\$|26,037|MNQ|Flip|parity/);
    fireEvent.click(getByRole("button",{name:"Flow"}));
    expect(container.textContent).toContain("Webull trade prints");
  });

  it("drops selected lines at basis expiry and stale snapshots even with a stalled poll",async () => {
    const desk = makeDesk();
    const request = vi.spyOn(api,"requestJson").mockResolvedValueOnce(feed).mockReturnValue(new Promise(() => {}));
    renderHook(() => { useContextFeed(desk,layout); useLevels(desk,layout); });
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(desk.lines.get()).toHaveLength(3);
    desk.selection.set(desk.lines.get().find(l => l.id?.startsWith("ndx:"))!);
    act(() => { vi.advanceTimersByTime(1050); });
    expect(desk.selection.get()).toBeNull();
    expect(desk.lines.get().map(l => l.price)).toEqual([26047]);
    expect(desk.context.get().options?.NDX?.walls?.[0].price).toBeNull();
    act(() => { vi.advanceTimersByTime(7000); });
    expect(desk.context.get().status).toBe("Stale");
    expect(desk.lines.get()).toEqual([]);
    expect(request).toHaveBeenCalledTimes(2);
  });

  it("expires quote models and sampled trades independently, suppressing overflow and old comparisons",() => {
    const flow = {at:now-59,calls:15000,puts:0,buy:0,sell:0,unknown:15000,large:0,repeated:0,
      near_wall:null,contracts:1,by_strike:[],by_expiry:[]};
    const snapshot:ContextFeed = {...feed,options:{
      SPX:{...ndx,expires:now+.25,flow},SPY:{...ndx,flow_overflow:true,flow},NDX:ndx,
      comparison:{spx:"confirms",spy:"diverges",vix:null},
    }};
    const read = () => contextView(snapshot,id,now,true);
    expect(read().options?.SPY?.flow).toBeNull();
    expect(read().options?.SPX?.status).toEqual("live");
    expect(read().expires).toBe(now+.25);
    vi.advanceTimersByTime(300);
    expect(read().options?.SPX).toMatchObject({status:"stale",flow});
    expect(read().options?.comparison).toMatchObject({spx:null,spy:"diverges"});
    expect(read().lines.some(l => l.id?.startsWith("ndx:"))).toBe(true);
    vi.advanceTimersByTime(900);
    expect(read().options?.SPX?.flow).toBeNull();
    expect(read().lines.map(l => l.price)).toEqual([26047]);
  });

  it("avoids polling hidden layers or MES and keeps existing layouts opt-in",() => {
    const request = vi.spyOn(api,"requestJson");
    const desk = makeDesk(), mes = makeDesk("CON.F.US.MES.H27");
    renderHook(() => { useContextFeed(desk,overview); useContextFeed(mes,layout); });
    act(() => { vi.advanceTimersByTime(5000); });
    expect(request).not.toHaveBeenCalled();
    localStorage.setItem("old",JSON.stringify({current:{flags:{qqq:false}}}));
    const stored = loadLayouts("old");
    expect(stored.current.flags).toMatchObject({ndx:false,qqq:false,sweeps:false});
    expect(stored.current.context).toEqual(overview.context);
    localStorage.setItem("custom",JSON.stringify({current:{...layout,context:{stocks:false}}}));
    expect(loadLayouts("custom").current).toMatchObject({tab:"Context",flags:{ndx:true},context:{stocks:false,event:true}});
  });

  it("shows each connection independently while retaining recorder and endpoint health",() => {
    const desk = makeDesk();
    const health = {stream:"degraded",storage:"recording",premium:false,heartbeat:now-1,
      dropped:0,gaps:0,saved:20,endpoints:{snapshots:{status:"ok",rpm:251,target:270,limit:300,errors:0,throttles:0,retry:0}}};
    desk.context.set(contextView({...feed,health},id,now,true));
    const {getByRole,getByText,queryByRole} = render(<ContextPanel desk={desk} layout={layout} change={vi.fn()}/>);
    fireEvent.click(getByRole("button",{name:"Health"}));
    expect(queryByRole("table",{name:"Webull connections"})).toBeNull();
    expect(queryByRole("table",{name:"Public index coverage"})).toBeNull();
    expect(getByText("Heartbeat · 10:00:59 ET")).toBeTruthy();
    const connections = {
      qqq:{state:"subscribed",heartbeat:now-12,quote:now-2,tick:now-1,dropped:0,
        latency:{quote:{last_ms:102,max_ms:5025,count:42,late:2},tick:{last_ms:163,max_ms:3900,count:94,late:3}}},
      basket:{state:"connecting"},
    };
    act(() => desk.context.set(contextView({...feed,health:{...health,connections}},id,now,true)));
    const cells = (name:string) => [...getByRole("row",{name:new RegExp("^"+name)}).querySelectorAll("td")].map(c => c.textContent);
    expect(cells("QQQ")).toEqual(["QQQ · WebSocket","subscribed","10:00:48","10:00:58","102 ms","10:00:59","163 ms","5,025 ms","5","0"]);
    expect(cells("SPY")).toEqual(["SPY + basket · HTTP","connecting","N/A","—","—","—","—","—","—","N/A"]);
    const basket = {state:"polling",quote:now-1,tick:now-2,
      latency:{quote:{last_ms:220,max_ms:900,count:67,late:0},tick:{last_ms:711,max_ms:2600,count:81,late:0}}};
    act(() => desk.context.set(contextView({...feed,health:{...health,premium:true,stream:"subscribed",
      connections:{...connections,basket}}},id,now,true)));
    expect(getByText("Webull · Dedicated QQQ stream")).toBeTruthy();
    expect(cells("SPY")).toEqual(["SPY + basket · HTTP","polling","N/A","10:00:59","220 ms","10:00:58","711 ms","2,600 ms","0","N/A"]);
    expect(getByText("2,600 ms").title).toContain("Snapshots · 67 messages");
    expect(getByText("5,025 ms").title).toContain("42 messages, 2 late");
    expect(getByText("20 saved · — failed")).toBeTruthy();
    expect(getByRole("table",{name:"Webull endpoints"}).textContent).toContain("snapshots");
    const public_index = {state:"backoff",requests:48,errors:2,throttles:1,yielded:4,dropped:0,
      cash:{NDX:now-2},chains:{NDX:{listed:18,visited:14,at:now-4,rows:92},SPX:{listed:12,visited:1,at:now-1,rows:0}}};
    const snapshot = {...feed,health:{...health,connections,public_index}};
    act(() => desk.context.set(contextView(snapshot,id,now,true)));
    expect(getByText("4 yielded · 0 dropped")).toBeTruthy();
    expect(cells("NDX")).toEqual(["NDX","10:00:58","14 / 18","10:00:56","92"]);
    expect(cells("SPX")).toEqual(["SPX","—","1 / 12","10:00:59","0"]);
    expect(cells("VIX")).toEqual(["VIX","—","—","—","—"]);
    expect(cells("QQQ")[1]).toBe("subscribed");
    act(() => desk.context.set(contextView({...snapshot,status:"stale"},id,now,true)));
    expect(getByText(/Last reported health/)).toBeTruthy();
  });

  it("distinguishes sampled events from trading advice and removes data on failure",() => {
    const desk = makeDesk();
    desk.context.set(contextView(feed,id,now,true));
    const {getByRole,container} = render(<ContextPanel desk={desk} layout={layout} change={vi.fn()}/>);
    expect(container.textContent).toContain("7/8 held");
    expect(container.textContent).toContain("Options closed");
    expect(container.textContent).not.toContain("72.0%");
    fireEvent.click(getByRole("button",{name:"Sweeps"}));
    expect(container.textContent).toContain("26,047.00");
    expect(container.textContent).toContain("Breadth divergence");
    expect(container.textContent).toContain("+15s");
    act(() => desk.context.set(contextView({...feed,status:"unavailable"},id,now,true)));
    expect(container.textContent).not.toContain("26,047.00");
    expect(container.textContent).toContain("No fresh context");
  });
});
