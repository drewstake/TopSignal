import type { ProjectXMarketCandle } from "../../lib/types";
import { isFuturesSessionOpen } from "../bot/botCandleGaps";

const interval = 300000;
export type ReturnSample = {contract:string; end:number; fetched:number; percent:number};

export function closedReturn(rows:ProjectXMarketCandle[],contract:string,now:number): ReturnSample | null {
  const end = Math.floor(now/interval)*interval;
  const values = rows.filter(r=>r.contract_id===contract && r.unit==="minute" && r.unit_number===5
    && [end-2*interval,end-interval].includes(Date.parse(r.timestamp))).sort((a,b)=>Date.parse(a.timestamp)-Date.parse(b.timestamp));
  if (values.length !== 2 || values.some((r,i)=>{
    const at = end-(2-i)*interval;
    const fetched = Date.parse(r.fetched_at ?? "");
    return Date.parse(r.timestamp)!==at || r.live || r.source!=="provider" || r.is_partial || r.observation?.gap
      || !isFuturesSessionOpen(at,contract) || !isFuturesSessionOpen(at+interval-1,contract)
      || !Number.isFinite(r.close) || r.close<=0 || !(r.volume>0)
      || !Number.isFinite(fetched) || fetched<end || fetched>now+1000 || now-fetched>45000;
  })) return null;
  return {contract,end,fetched:Math.min(...values.map(r=>Date.parse(r.fetched_at!))),
    percent:100*(values[1].close/values[0].close-1)};
}

export function synchronized(mnq:ReturnSample|null, mes:ReturnSample|null, now:number) {
  if (!mnq || !mes || !/^CON\.F\.US\.MNQ\.[HMUZ]\d{2}$/.test(mnq.contract)
      || mes.contract!==mnq.contract.replace(".MNQ.",".MES.") || mnq.end!==mes.end
      || mnq.end!==Math.floor(now/interval)*interval || !isFuturesSessionOpen(now,mnq.contract)
      || [mnq,mes].some(r=>r.fetched>now+1000 || now-r.fetched>45000)) return null;
  return {end:mnq.end,mnq:mnq.percent,mes:mes.percent};
}
