// @vitest-environment jsdom
import { afterEach, expect, it, vi } from "vitest";
import { TradeTape } from "./market";
import { countdown, Crossing, currentDecision, references } from "./sessionReferences";

const contract = "CON.F.US.MNQ.H27";
const start = Date.parse("2026-12-22T23:00:00Z");
const regular = start+930*60000;
const cut = regular+60000;
afterEach(()=>{ vi.useRealTimers(); });

it("keeps a late response from another account or delivery out and expires each observation",()=>{
  const at = cut/1000;
  const data = {account:1,contract,server_time:at,position:{at,quantity:-2,pnl:8,average:100,other:0},
    room:{at:at-4,limit:500,remaining:400,scope:"Account",stopped:false}};
  expect(currentDecision(data,1,contract,cut)?.room?.remaining).toBe(400);
  expect(currentDecision(data,2,contract,cut)).toBeNull();
  expect(currentDecision(data,1,"CON.F.US.MNQ.M27",cut)).toBeNull();
  expect(currentDecision(data,1,contract,cut+1000)?.room).toBeNull();
  expect(currentDecision(data,1,contract,cut+5000)).toBeNull();
  expect(currentDecision(data,1,contract,cut-5)).toBeNull();
});

it("includes the cut once across a moving handoff and flags only uncovered windows",()=>{
  vi.useFakeTimers().setSystemTime(cut-5000);
  const tape = new TradeTape(contract);
  tape.status({contract_id:contract,state:"connected",observed_at_ms:cut-5000});
  const now = cut+60002;
  vi.setSystemTime(now);
  tape.add({contract_id:contract,dropped:0,trades:[cut-1,cut,cut+60000].map((at,i)=>({
    id:"print"+i, timestamp:new Date(at).toISOString(),price:100+i,volume:5,side:"buy",
  }))});
  const history = {contract,start,regular,end:start+1320*60000,cut,anchor:regular,
    day:[[100,5] as [number,number]],overnight:[[99,2] as [number,number]],partial:[true,false,false],weighted:500,volume:5};
  const a = references(tape,now,930,history);
  expect(a.profiles.map(p=>p.profile?.total)).toEqual([2,15]);
  expect(a.profiles.map(p=>p.partial)).toEqual([true,false]);
  expect(a.vwap).toBe(101);
  const b = references(tape,now,930,{...history,cut:cut+60000,day:[[100,5],[101,5]],weighted:1005,volume:10});
  expect(b.vwap).toBe(a.vwap);
  expect(b.volume).toBe(15);
  expect(b.profiles).toEqual(a.profiles);
  tape.add({contract_id:contract,dropped:1,trades:[],gap_from_ms:cut+1,gap_to_ms:cut+2});
  expect(references(tape,now,930,history).partial).toBe(true);
  expect(references(tape,now,930,{...history,contract:"other"}).partial).toBe(true);
  expect(references(tape,now,931).volume).toBe(10);
});

it("alerts on a crossing, never across a gap, a stale print or a late arrival",()=>{
  const alert = new Crossing();
  expect(alert.observe(100,0,99,0)).toBe(false);
  expect(alert.observe(100,1,101,3500)).toBe(false);
  alert.reset();
  expect(alert.observe(100,5000,101,5001)).toBe(false);
  expect(alert.observe(100,4999,99,5001)).toBe(false);
  expect(alert.observe(100,5050,100,5050)).toBe(true);
  expect(alert.observe(100,5060,99,5060)).toBe(false);
});

it("uses the chart interval, session close and scheduled holiday",()=>{
  expect(countdown(regular+1000,"5m",contract)).toBe("04:59");
  expect(countdown(regular+1000,"1m",contract)).toBe("00:59");
  expect(countdown(Date.parse("2026-12-23T21:59:55Z"),"4h",contract)).toBe("00:05");
  expect(countdown(Date.parse("2026-12-25T15:00:00Z"),"5m",contract)).toBe("Closed");
});
