// @vitest-environment jsdom
import { afterEach, expect, it, vi } from "vitest";
import type { RestingLevel, RestingUpdate } from "../../lib/api";
import { drawDepth, projectDepth } from "../bot/restingDepth";
import { loadLayouts, updatePair } from "./layout";
import { RestingProfile } from "./resting";

const id = "CON.F.US.MNQ.H27", at = Date.parse("2026-12-22T16:00:00Z");
function initial(): RestingUpdate {
  return {contract_id:id, reset:true, timestamp_ms:at, start_ms:at-100000,
    bids:[[100,5,at,true],[99,16,at-10000,false]], asks:[[101,4,at,true],[102,22,at-15000,false]]};
}
afterEach(() => localStorage.clear());

it("requires the matching delivery baseline and reconciles changes on both sides", () => {
  const p = new RestingProfile(id);
  p.receive({...initial(),reset:false});
  p.receive({...initial(),contract_id:"CON.F.US.MNQ.M27"});
  expect(p.view()).toBeUndefined();
  p.receive(initial());
  p.receive({...initial(),reset:false, start_ms:at-100, bids:[[100,2,at,true]]});
  expect(p.view()?.bids).toEqual(initial().bids);
  p.receive({...initial(),reset:false,bids:[[100,0,0,false],[99,8,at,true],[98,42,at,false]],
    asks:[[102,0,0,false],[101.25,5,at,true]]});
  expect(p.view()).toEqual({timestampMs:at,bids:[[99,8,at,true],[98,42,at,false]],
    asks:[[101,4,at,true],[101.25,5,at,true]]});
  p.receive({...initial(),bids:[],asks:[],timestamp_ms:0});
  expect(p.view()).toEqual({timestampMs:0,bids:[],asks:[]});
});

it("fades and insets cached bars even on hover and excludes them from the scale when hidden", () => {
  const p = new RestingProfile(id);
  p.receive(initial());
  const book = p.view()!;
  const y = (price:number) => 200-price;
  const all = projectDepth({...book,cachedOpacity:.55},y,250);
  const cached = all.bars[1];
  expect(cached).toMatchObject({side:"Bid",price:99,size:16,updatedMs:at-10000,cached:true});
  expect(all.bars[0]).toMatchObject({side:"Bid",price:100,size:5,updatedMs:at,cached:false});
  const paint: [string,number,number][] = [];
  const ctx = {fillStyle:"", globalAlpha:0, save:vi.fn(),restore:vi.fn(),
    fillRect(x:number,_y:number,w:number) {paint.push([this.fillStyle,this.globalAlpha,x+w]);}};
  drawDepth(ctx as unknown as CanvasRenderingContext2D,all,{positive:"green",negative:"red"},300,70,4,cached);
  expect(paint[1]).toEqual(["green",.55,296]);
  expect(paint[0][2]).toBe(300);
  expect(paint[3][0]).toBe("red");
  expect(paint[3][1]).toBeCloseTo(.55*.90);
  expect(all.peak).toBe(22);
  const live = projectDepth({...book,cachedOpacity:0},y,250);
  expect(live.bars.map(b=>b.price)).toEqual([100,101]);
  expect(live.peak).toBe(5);
  const compressed = projectDepth({...book,cachedOpacity:.7},()=>1,2);
  expect(compressed.bars).toHaveLength(1);
  expect(compressed.bars[0].price).toBe(100);
  expect(compressed.peak).toBe(5);
});

it("only projects visible ticks in a large cached session", () => {
  const bids: RestingLevel[] = Array.from({length:16000}, (_,i)=>[5000-i*.25,10,at,i<100]);
  const coordinate = vi.fn((price:number) => (2010-price)*10);
  const visible = projectDepth({timestampMs:at,bids,asks:[],cachedOpacity:.6}, coordinate,100,y=>2010-y/10);
  expect(coordinate.mock.calls.length).toBeLessThanOrEqual(41);
  expect(visible.bars).toHaveLength(40);
  expect(visible.bars.every(b=>b.cached)).toBe(true);
});

it("retains separate cache preferences through timeframe changes and upgrades older layouts", () => {
  localStorage.setItem("work",JSON.stringify({mnq:{cachedDepth:false,cachedOpacity:100},mes:{cachedOpacity:1}}));
  const state = updatePair(loadLayouts("work"),"mes",{frame:"1m"});
  localStorage.setItem("work",JSON.stringify(state));
  const result = loadLayouts("work");
  expect(result.current).toMatchObject({cachedDepth:true,cachedOpacity:55});
  expect(result.mnq).toMatchObject({cachedDepth:false,cachedOpacity:75,frame:"1m"});
  expect(result.mes).toMatchObject({cachedDepth:true,cachedOpacity:15,frame:"1m"});
});
