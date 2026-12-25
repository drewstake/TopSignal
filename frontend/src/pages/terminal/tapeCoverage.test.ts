// @vitest-environment jsdom
import { afterEach, expect, it, vi } from "vitest";
import { FootprintBook } from "../bot/footprint";
import { HeatmapTradeBuffer } from "../bot/heatmapTrades";
import { remainingGaps } from "../bot/heatmapHistory";
import { occupancySize } from "../bot/liquidityHeatmapCanvas";
import { flowStats, TradeTape } from "./market";

const id = "CON.F.US.MNQ.H27";
const now = Date.parse("2026-12-21T15:10:00Z");
afterEach(() => { vi.useRealTimers(); });

function attach(tape: TradeTape, book: FootprintBook) {
  return tape.footprint(id, {
    onTrades: batch => book.add(batch,Date.now()),
    onState: state => book.setState(state.state,state.observed_at_ms ?? Date.now()),
  });
}

it.each([19999,20000,20001,60000,62001])("replaces the same footprint at %i unique prints", n => {
  vi.useFakeTimers().setSystemTime(now-180000);
  const tape = new TradeTape(id);
  const book = new FootprintBook(id,60000);
  tape.status({contract_id:id,state:"connected"});
  const stop = attach(tape,book);
  vi.setSystemTime(now);
  const trades = Array.from({length:n},(_,i)=>({
    id:String(i), timestamp:new Date(now-i%3*60000).toISOString(),price:100+i%5/4,
    side:(["buy","sell","unknown"] as const)[Math.floor(i/3)%3],volume:1,
  }));
  for (let i=0; i<n; i+=256) tape.add({contract_id:id,trades:trades.slice(i,i+256),dropped:0});
  stop();
  const retained = n === 62001 ? 60000 : n;
  expect(new Set(tape.rows.map(r=>r.id)).size).toBe(retained);
  const expected = new Map<string,number>();
  for (const r of trades.slice(-retained)) {
    const k = [Date.parse(r.timestamp),r.price*4,r.side].join("/");
    expected.set(k,(expected.get(k) ?? 0)+1);
  }
  for (let i=0; i<3; i++) {
    book.setState("disconnected",now);
    attach(tape,book)();
    let total = 0;
    const actual = new Map<string,number>();
    for (const c of book.candles.values()) {
      total += c.buy+c.sell+c.unknown;
      for (const [tick,v] of c.levels) for (const side of ["buy","sell","unknown"] as const) {
        if (v[side]) actual.set([c.start,tick,side].join("/"),v[side]);
      }
    }
    expect(total).toBe(retained);
    expect(actual).toEqual(expected);
  }
});

it("keeps reconnect coverage and separates missing prints from unknown side", () => {
  vi.useFakeTimers().setSystemTime(now-60000);
  const tape = new TradeTape(id);
  tape.status({contract_id:id,state:"connected"});
  tape.status({contract_id:id,state:"disconnected",observed_at_ms:now-1000});
  tape.status({contract_id:id,state:"connected",observed_at_ms:now});
  vi.setSystemTime(now);
  tape.add({contract_id:id,dropped:0,trades:(["buy","sell","unknown"] as const).map((side,i)=>({
    side,volume:[1000,900,200][i],id:String(i),price:100,timestamp:new Date(now-(i===0 ? 1000 : 0)).toISOString()
  }))});
  const book = new FootprintBook(id,60000);
  attach(tape,book)();
  expect(book.partial(book.candles.get(now-60000)!)).toBe(true);
  expect(book.partial(book.candles.get(now)!)).toBe(false);
  expect(flowStats(tape.rows,now,1)).toMatchObject({delta:100,lower:-100,upper:300});
  expect(tape.missing(now-60000,now)).toBe(true);
  expect(tape.missing(now,now+1)).toBe(false);
});

it("preserves a zero-count missing interval and subtracts only repaired spans", () => {
  const buffer = new HeatmapTradeBuffer(id,.25);
  buffer.add({contract_id:id,trades:[],dropped:0,gap_from_ms:10,gap_to_ms:100},100);
  const [gap] = buffer.view(100).gaps;
  expect(gap).toMatchObject({start:10,end:100});
  expect(remainingGaps({...gap,end:100},[[0,25],[40,50],[70,80]])).toMatchObject([
    {start:25,end:40},{start:50,end:70},{start:80,end:100},
  ]);
  expect(occupancySize(100,1,10)).toBe(10);
  expect(occupancySize(100,10,10)).toBe(100);
  expect(occupancySize(100,1,0)).toBe(-1);
});
