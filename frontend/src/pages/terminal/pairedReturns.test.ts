import { expect, it } from "vitest";
import { closedReturn, synchronized } from "./pairedReturns";
import type { ProjectXMarketCandle } from "../../lib/types";

it("only compares fresh adjacent closed buckets from aligned deliveries",()=>{
  const now = Date.parse("2026-12-23T16:00:10Z");
  function bars(symbol:string): ProjectXMarketCandle[] {
    return [100,101].map((close,i)=>({
      id:i,contract_id:"CON.F.US."+symbol+".H27",symbol,live:false,source:"provider",unit:"minute",unit_number:5,
      timestamp:new Date(now-10000-(2-i)*300000).toISOString(),open:100,high:101,low:99,close,volume:30,
      is_partial:false,fetched_at:new Date(now).toISOString(),
    }));
  }
  const a = bars("MNQ"), b = bars("MES");
  const m = closedReturn(a,a[0].contract_id,now)!;
  const e = closedReturn(b,b[0].contract_id,now)!;
  expect(synchronized(m,e,now)?.mnq).toBeCloseTo(1);
  expect(synchronized(m,{...e,end:e.end-300000},now)).toBeNull();
  expect(synchronized(m,{...e,contract:"CON.F.US.MES.M27"},now)).toBeNull();
  expect(synchronized(m,e,now+46000)).toBeNull();
  expect(closedReturn([a[0]],m.contract,now)).toBeNull();
  for (const patch of [{source:"cache_fallback" as const},{source:"cache" as const},{is_partial:true},
    {timestamp:a[0].timestamp},{live:true},{volume:0},{contract_id:"CON.F.US.MNQ.M27"}]) {
    expect(closedReturn([a[0],{...a[1],...patch}],m.contract,now)).toBeNull();
  }
});
