import { expect, it } from "vitest";
import { sessionCoverage } from "./market";
import { ServerClock } from "../bot/heatmapClock";
import { isFuturesSessionOpen } from "../bot/botCandleGaps";

it.each([-10000,-2000,-250,250,2000,10000])("aligns a %i ms skew and bounds uncertainty", skew=>{
  const time=Date.parse("2026-12-21T14:30:00Z");
  const clock=new ServerClock(()=>time+skew);
  clock.observe(time,time+skew-40,time+skew+40);
  expect(clock.now()).toBe(time);
  expect(clock.uncertaintyMs).toBe(40);
});

it.each([1,5,15])("counts expected closes for %im sessions and historical exceptions", minutes=>{
  const step=minutes*60000;
  const start=Date.parse("2025-01-08T23:00:00Z");
  const close=Date.parse("2025-01-09T14:30:00Z");
  const rows=Array.from({length:(close-start)/step},(_,index)=>({
    id:null,contract_id:"CON.F.US.MNQ.H25",symbol:"MNQ",unit:"minute" as const,unit_number:minutes,
    timestamp:new Date(start+index*step).toISOString(),live:false,open:100,high:101,low:99,close:100,
    volume:10,is_partial:false,fetched_at:null,
  }));
  expect(sessionCoverage(rows,start,close+step,minutes)).toMatchObject({missing:0,complete:true});
  expect(sessionCoverage(rows.slice(0,-1),start,close+step,minutes)).toMatchObject({missing:1,complete:false});
  const early = Date.parse("2024-07-03T17:15:00Z");
  expect(isFuturesSessionOpen(early-step,"MNQ")).toBe(true);
  expect(isFuturesSessionOpen(early,"MNQ")).toBe(false);
  expect(isFuturesSessionOpen(Date.parse("2024-03-29T12:00:00Z"),"MNQ")).toBe(false);
  expect(isFuturesSessionOpen(Date.parse("2026-04-03T12:00:00Z"),"MNQ")).toBe(true);
  expect(isFuturesSessionOpen(Date.parse("2026-12-24T18:15:00Z"),"MNQ")).toBe(false);
});
