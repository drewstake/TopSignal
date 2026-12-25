import { intervalSecondsFor, isFuturesSessionOpen } from "../bot/botCandleGaps";
import { BOT_CHART_TIMEFRAMES, type BotChartTimeframeId } from "../bot/botChartData";
import { sessionStartMs } from "../bot/heatmapHistory";
import { profile, type TradeTape } from "./market";

export type Decision = {
  account: number; contract: string; server_time: number;
  position: {at:number; quantity:number; average:number|null; pnl:number; other:number; basis?:string} | null;
  room: {at:number; scope:string; limit:number; remaining:number; stopped:boolean} | null;
};
export function currentDecision(data: Decision | undefined, account: number | null, contract: string, now: number) {
  const fresh = (at: number) => now >= at*1000 && now-at*1000 < 5000;
  if (!data || data.account !== account || data.contract !== contract || !fresh(data.server_time)
      || !data.position || !fresh(data.position.at)) return null;
  return { ...data.position, room:data.room && fresh(data.room.at) ? data.room : null };
}

export function countdown(now: number, frame: BotChartTimeframeId, symbol: string) {
  if (!isFuturesSessionOpen(now,symbol)) return "Closed";
  const bar = BOT_CHART_TIMEFRAMES.find(t => t.id === frame)!;
  const step = intervalSecondsFor(bar.unit,bar.unitNumber)*1000;
  let end = Math.min((Math.floor(now/step)+1)*step,sessionStartMs(now)+23*3600000);
  // A long bucket can end early on a short session.
  if (!isFuturesSessionOpen(end-1,symbol)) {
    let lo = Math.floor(now/60000), hi = Math.ceil(end/60000);
    while (hi-lo > 1) {
      const mid = Math.floor((lo+hi)/2);
      if (isFuturesSessionOpen(mid*60000,symbol)) lo = mid;
      else hi = mid;
    }
    end = hi*60000;
  }
  const seconds = Math.ceil((end-now)/1000);
  return [Math.floor(seconds/3600),Math.floor(seconds/60)%60,seconds%60].slice(seconds >= 3600 ? 0 : 1)
    .map(n => String(n).padStart(2,"0")).join(":");
}

export type History = {
  contract:string; start:number; regular:number; end:number; cut:number; anchor:number;
  day:[number,number][]; overnight:[number,number][]; partial:boolean[]; weighted:number; volume:number;
};

export function references(tape:TradeTape, now:number, offset:number, history?:History) {
  const start = sessionStartMs(now), anchor = start+offset*60000;
  const h = history?.contract === tape.contract && history.start === start && history.anchor === anchor
    && history.cut >= start && history.cut <= now && history.cut%60000 === 0 ? history : undefined;
  const cut = h?.cut ?? start;
  const regular = h?.regular ?? start+930*60000, end = h?.end ?? start+1320*60000;
  const close = start+1380*60000;
  const bins = [new Map(h?.overnight), new Map(h?.day)];
  let volume = h?.volume ?? 0, weighted = h?.weighted ?? 0;
  // Rebuild the tail on each handoff. A late print with time < cut belongs
  // exclusively to history, even if it arrived after the fetch completed.
  for (const row of tape.rows) {
    if (row.at < cut || row.at > now || row.at >= close) continue;
    if (row.at < end) {
      const bin = bins[Number(row.at >= regular)];
      bin.set(row.price, (bin.get(row.price) ?? 0)+row.volume);
    }
    if (row.at >= anchor) {
      volume += row.volume;
      weighted += row.volume*row.price;
    }
  }
  const missing = (i:number, a:number, b:number) => {
    const from = Math.max(a,cut), to = Math.min(b-1,now);
    return Boolean(h?.partial[i]) || (from <= to && (tape.missing(from,to) || tape.connection !== "connected"));
  };
  return {
    profiles:bins.map((bin,i) => ({
      name:i ? "Regular" : "Overnight", partial:missing(i,i ? regular : start,i ? end : regular),
      profile:profile([...bin].map(([price,size]) => ({price,volume:size,buy:0,sell:0}))),
    })),
    cut, vwap:volume ? weighted/volume : null, volume, partial:missing(2,anchor,close),
  };
}

export class Crossing {
  private last?: { at:number; price:number };
  reset() { this.last = undefined; }
  observe(level:number, at:number, price:number, now:number) {
    const previous = this.last;
    if (!Number.isFinite(at) || at > now || now-at > 2000 || (previous && at < previous.at)) return false;
    this.last = {at,price};
    return !!previous && at-previous.at <= 5000
      && ((previous.price < level && price >= level) || (previous.price > level && price <= level));
  }
}
