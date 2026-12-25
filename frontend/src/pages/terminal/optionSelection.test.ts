// @vitest-environment jsdom
import {expect, it} from "vitest";
import {createDesk} from "./market";
import {compareExpiries,groupStrikes,publishOptions,resolveOptionSelection,strikeLine,type OptionView,type Series} from "./options";
import type { Feed } from "../bot/qqqOverlay";

const delivery = "CON.F.US.MNQ.H27";
function publication(price=100): OptionView {
  const row:Series = {price,side:"C",strike:600,expiry:"2026-12-21",oi:10,exposure:100};
  return {source:"qqq",name:"QQQ",scope:"today",at:1000,status:"Live",clockOffset:0,dates:[row.expiry],
    strikes:groupStrikes([row]),lines:[],series:[row],qqq:{snapshot:{contract:delivery}} as Feed};
}
it("re-resolves a non-wall strike on the latest publication and retires it permanently on loss",()=>{
  const desk = createDesk({contract_id:delivery,symbol:"MNQ",lookback_bars:300,timeframe_unit:"minute",timeframe_unit_number:5},"viewer");
  desk.options.set([publication()]);
  publishOptions(desk,publication());
  const first = desk.options.get()[0];
  desk.selection.set(strikeLine(first,first.strikes[0]));
  publishOptions(desk,publication(108));
  const view = desk.options.get()[0], selected = desk.selection.get();
  expect(selected?.price).toBe(108);
  expect(resolveOptionSelection(view,selected,delivery)?.price).toBe(108);
  expect(resolveOptionSelection(view,selected,"CON.F.US.MNQ.M27")).toBeNull();
  for (const patch of [
    {scope:"next"},{series:[],strikes:[]},{status:"Stale"},{status:"Unavailable"},{status:"Closed"},
    {strikes:groupStrikes([{...view.series[0],expiry:"2026-12-22"}])},
    {qqq:{...view.qqq!,expired:true}},
    {qqq:{...view.qqq!,snapshot:{...view.qqq!.snapshot!,contract:"CON.F.US.MES.H27"}}},
    {qqq:{...view.qqq!,snapshot:{...view.qqq!.snapshot!,contract:"CON.F.US.MNQ.M27"}}},
  ]) {
    desk.selection.set(selected);
    publishOptions(desk,{...publication(),...patch});
    expect(desk.selection.get()).toBeNull();
    publishOptions(desk,publication(110));
    expect(desk.selection.get()).toBeNull();
  }
});

it("compares only common expiry dates and keeps a broader native total out of the shared net",()=>{
  const q = {...publication(),target:delivery};
  const native:OptionView = {...q,source:"nq",qqq:undefined,status:"Daily snapshot"};
  const later:Series = {...q.series[0],expiry:"2026-12-28",side:"P",exposure:1000};
  expect(compareExpiries(q,native)).toMatchObject({matches:true,net:100});
  native.series=[...q.series,later];
  expect(compareExpiries(native,q)).toEqual({dates:["2026-12-21"],matches:false,net:100});
  expect(compareExpiries(q,{...native,series:[later]})?.net).toBeNull();
  expect(compareExpiries(q,{...native,status:"Stale"})).toBeNull();
  expect(compareExpiries(q,{...native,target:"CON.F.US.MNQ.M27"})).toBeNull();
});

it("withholds a lost leading call, thin coverage and drift beyond the two-point recovery",()=>{
  const desk=createDesk({contract_id:delivery,symbol:"MNQ",lookback_bars:300,timeframe_unit:"minute",timeframe_unit_number:5},"viewer");
  desk.options.set([publication()]);
  function sample(at:number, price:number, thin=false) {
    const view=publication(price);
    const full = (["C","P"] as const).flatMap(side=>[600,601].map(strike=>({...view.series[0],strike,side})));
    view.series = thin ? full.filter(r=>r.strike===601) : full;
    view.at=at;
    const used=thin ? 1 : 2;
    view.qqq!.near_spot={C:{expected:thin ? 81:2,used},P:{expected:thin ? 81:2,used}};
    Object.assign(view.qqq!.snapshot!,{available:at,qqq_at:at-1,future_at:at-1,future:24000,qqq:600,ratio:40,
      coverage:{C:thin?81:2,P:thin?81:2,used_C:used,used_P:used},expirations:["2026-12-21"],
      walls:["C","P"].map(side=>({side,rank:1,strike:thin?601:600,price}))});
    publishOptions(desk,view);
    return desk.options.get()[0].quality;
  }
  expect(sample(1,100)?.proposed).toBe(false);
  expect(sample(5,101)?.proposed).toBe(true);
  expect(sample(9,102)).toMatchObject({drift:2,proposed:false});
  expect(sample(13,100,true)).toMatchObject({lost:true,degraded:true,used:2,expected:162,proposed:false});
  expect(sample(17,100,true)).toMatchObject({ranked:true,degraded:true,proposed:false});
  expect(sample(21,100)?.proposed).toBe(false);
  expect(sample(21,100)?.proposed).toBe(false);
  expect(sample(25,100)?.proposed).toBe(true);
  expect(sample(55,100)?.proposed).toBe(false);
});
