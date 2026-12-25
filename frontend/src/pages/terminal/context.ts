import { useEffect } from "react";
import { requestJson } from "../../lib/api";
import type { QqqLine } from "../bot/qqqOverlay";
import type { Layout } from "./layout";
import { count, etClock, px, signed, type Desk } from "./market";

type Confirmation = "confirms" | "diverges" | null;
type Side = "C" | "P";
export interface Stock {
  symbol:string; at:number; price:number; momentum:number|null; relative:number|null;
  divergent:boolean|null; above_vwap:boolean|null; vwap_source?:string|null; high:boolean|null; low:boolean|null;
  buy:number|null; sell:number|null; volume:number|null; volume_ratio:number|null;
}
interface Moment {
  at:number; up:number; down:number; covered:number; qqq:number|null;
  spx:Confirmation; vix:Confirmation; flow:number|null;
}
export interface Sweep {
  alignment?:string; range_end?:number; mnq_at?:number; mnq_age?:number; samples?:Record<string,number>;
  at:number; break_at:number; kind:"break"|"reclaim"; side:"high"|"low"; level:number; extreme:number;
  held:number; observed:number; qqq_held:boolean|null; divergent:boolean|null; absorption:boolean|null;
  before:Moment|null; during:Moment; after:Moment|null;
}
export interface Participation {
  at?:number; market?:string|null; mnq_age?:number|null;
  session:string; up:number; down:number; flat:number; covered:number; total:number;
  momentum:number|null; mnq_momentum:number|null; above_vwap:number; vwap_count:number; divergent:number;
  stocks:Stock[]; qqq:Stock|null; event:Sweep|null;
}

interface MappedLevel { strike:number; price:number|null; overlap:("NQ"|"QQQ")[] }
export interface Wall extends MappedLevel {
  side:Side; exposure:number|null; gamma_oi:number; oi:number;
}
interface OptionFlow {
  at:number; calls:number; puts:number; buy:number; sell:number; unknown:number;
  large:number; repeated:number; near_wall:number|null; contracts:number;
  by_strike:{strike:number; premium:number}[]; by_expiry:{day:string; premium:number}[];
}
export interface Model {
  matched?:{version:number; contracts:number; prior_at:number; expirations:string[];
    gamma_oi:number; previous_gamma_oi:number; net:number|null; change:number|null};
  status:"live"|"stale"|"closed"|"unavailable"; quoted?:number|null; contracts?:number;
  sources?:{public:number; webull:number};
  spot?:number|null; spot_source?:"cash"|"parity"|null; spot_at?:number|null;
  basis?:number|null; basis_at?:number|null;
  expires?:number|null; basis_expires?:number|null;
  walls?:Wall[]; flip?:MappedLevel|null; net?:number|null; net_change?:number|null;
  oi_peaks?:{side:Side; strike:number; oi:number}[];
  reaction?:{side:Side; strike:number; direction:"reclaim"|"reject"; at:number}|null;
  migration?:Record<Side,number>|null; iv?:number|null; iv_change?:number|null;
  concentrations?:{strike:number; gamma_oi:number; exposure:number|null}[];
  net_gamma_oi?:number|null; gamma_oi_change?:number|null; paired?:number;
  expirations?:{day:string; dte:number; calls:number|null; puts:number|null; net:number|null; gamma_oi?:number|null}[];
  unusual?:{code:string; volume:number; oi:number}[];
  flow?:OptionFlow|null; flow_overflow?:boolean;
}
export const symbols = ["NDX","QQQ","SPX","SPY","VIX"] as const;
type Symbol = typeof symbols[number];
export type Models = Partial<Record<Symbol,Model>> & {
  comparison?:{spx:Confirmation; spy:Confirmation; vix:Confirmation};
};
interface Latency {
  count:number; late:number; last_ms:number|null; max_ms:number|null;
}
export interface ConnectionHealth {
  state:string; since?:number; heartbeat?:number|null; quote?:number; tick?:number;
  dropped?:number|null; failures?:number; rejected?:number;
  latency?:{quote?:Latency; tick?:Latency};
}
export interface Health {
  stream:string; storage:string; dropped:number; gaps:number; saved:number; premium:boolean;
  heartbeat?:number; failed?:number; omitted?:number; absent?:string[]; cuts?:number; rejected?:number;
  connections?:{qqq:ConnectionHealth; basket:ConnectionHealth};
  public_index?:{
    state:string; requests:number; errors:number; throttles:number; yielded:number; dropped:number;
    cash:Record<string,number>;
    chains:Record<string,{listed:number; visited:number; at:number; rows:number}>;
  };
  workers?:Record<string,string>;
  endpoints:Record<string,{rpm:number; target:number; limit:number; errors:number; throttles:number; retry:number; status:string; last_ok?:number}>;
}
export interface ContextFeed {
  vix_cash?:{price:number; at:number};
  status:"active"|"unavailable"|"stale"; server_time:number; at?:number; contract?:string;
  participation?:Participation; options?:Models; health?:Health;
}
export interface ContextView {
  vixCash?:ContextFeed["vix_cash"];
  status:string; lines:QqqLine[]; health?:Health; at?:number; expires?:number;
  participation?:Participation; options?:Models;
}

export function eventName(e:Sweep) {
  return (e.side === "low" ? "Low" : "High")+(e.kind === "break" ? " break" : " reclaim");
}
export function held(e:Sweep) {
  return e.divergent == null ? "Unavailable · "+e.observed+"/8 valid" : e.held+"/"+e.observed+" held";
}
export function qqqHeld(e:Sweep) {
  return e.qqq_held == null ? "QQQ unavailable" : e.qqq_held ? "QQQ held" : "QQQ broke";
}

function ndxLines(model:Model, clockOffset:number, overlaps:boolean):QqqLine[] {
  const lines:QqqLine[] = [];
  if (model.status !== "live" || !model.quoted || model.basis == null || !Number.isFinite(model.basis)) return lines;
  const estimate = model.spot_source === "parity";
  const providers = model.sources?.public ? (model.sources.webull ? "Public + Webull" : "Public") : "Webull";
  const reference = estimate ? "Same-day options parity estimate" :
    model.spot_source === "cash" ? "Public NDX cash" : "Index quote";
  function add(level:MappedLevel, side:Side|"flip", detail:string) {
    const {strike, price} = level;
    if (price == null || !Number.isFinite(price) || price <= 0 || !(strike > 0)) return;
    const overlap = overlaps && level.overlap?.join(" + ");
    const type = side === "C" ? "Call" : side === "P" ? "Put" : "Flip";
    lines.push({
      id:"ndx:"+side+":"+strike, price, quoted:model.quoted!, clockOffset,
      label:(estimate ? "NDX est. " : "NDX ")+type,
      color:side === "C" ? "#ff9997" : side === "P" ? "#62dac6" : "#be94ff",
      source:providers+" options", freshness:"Latest quote ", dashed:true, secondary:false, muted:false,
      detail:["NDX "+px(strike)+" · MNQ basis "+signed(model.basis!)+" pts",
        reference+" paired with MNQ"+(model.basis_at ? " · "+etClock.format(model.basis_at*1000)+" ET" : ""),
        detail+" · rotating sample", ...(overlap ? ["Within 5 pts of "+overlap+" · uncalibrated"] : [])],
    });
  }
  for (const wall of model.walls ?? []) add(wall,wall.side,"Modeled wall · daily OI "+count(wall.oi));
  if (model.flip) add(model.flip,"flip","Estimated zero GEX · long calls, short puts assumed");
  return lines;
}

// Anchor to request start so latency can only shorten validity. Expire each
// display independently, including when subsequent requests stall.
export function contextView(feed:ContextFeed, contract:string, start:number, overlaps:boolean):ContextView {
  const {at,health,server_time:server} = feed;
  const stale = {status:"Stale",lines:[],health,at};
  if (feed.status === "stale") return stale;
  if (feed.status !== "active" || feed.contract !== contract || !at || !Number.isFinite(server) ||
      !/^CON\.F\.US\.[EM]?NQ\.[HMUZ]\d{2}$/.test(contract) || at > server)
    return {status:"Unavailable",lines:[],health};
  const clockOffset = server-start;
  const now = Date.now()/1000+clockOffset;
  let deadline = at+8;
  if (!(now < deadline)) return stale;
  const options:Models = {};
  const cash = feed.vix_cash;
  const vixCash = cash && cash.price > 0 && cash.at <= server && cash.at+4 > now ? cash : undefined;
  if (vixCash) deadline = Math.min(deadline,vixCash.at+4);
  const participation = feed.participation && {...feed.participation};
  const lines:QqqLine[] = [];
  for (const symbol of symbols) {
    const model = feed.options?.[symbol];
    if (!model) continue;
    const expires = Math.min((model.quoted ?? 0)+30,model.expires ?? 0);
    const active = model.status === "live" && model.quoted && model.quoted <= server && expires > now;
    const flow = model.status !== "closed" && !model.flow_overflow && model.flow &&
      model.flow.at <= server && model.flow.at+60 > now ? model.flow : null;
    if (flow) deadline = Math.min(deadline,flow.at+60);
    if (active) {
      deadline = Math.min(deadline,expires);
      const live = {...model,flow};
      // Index quotes can age out before the chain or a verified MNQ basis.
      if ((symbol === "NDX" || symbol === "SPX") && model.spot != null && model.spot_at !== undefined) {
        if (model.spot_at && model.spot_at <= server && model.spot_at+4 > now) {
          deadline = Math.min(deadline,model.spot_at+4);
        } else {
          live.spot = live.net = live.net_change = live.flip = null;
          if (live.matched) live.matched = {...live.matched,net:null,change:null};
          live.walls = model.walls?.map(w => ({...w,exposure:null}));
          live.expirations = model.expirations?.map(x => ({...x,net:null}));
          live.concentrations = model.concentrations?.map(c => ({...c,exposure:null}));
        }
      }
      if (symbol === "NDX") {
        if (model.basis_expires && model.basis_expires > now) {
          deadline = Math.min(deadline,model.basis_expires);
          lines.push(...ndxLines(live,clockOffset,overlaps));
        } else {
          live.basis = null;
          live.walls = live.walls?.map(w => ({...w,price:null,overlap:[]}));
          if (live.flip) live.flip = {...live.flip,price:null,overlap:[]};
        }
      }
      options[symbol] = live;
    } else {
      options[symbol] = {status:model.status === "live" ? "stale" : model.status,flow,flow_overflow:model.flow_overflow};
    }
  }
  const comparison = feed.options?.comparison;
  if (comparison) options.comparison = {
    spx:options.SPX?.status === "live" && options.SPX.spot != null ? comparison.spx : null,
    spy:options.SPY?.status === "live" ? comparison.spy : null,
    vix:options.VIX?.status === "live" && options.VIX.iv_change != null ? comparison.vix : null,
  };
  const event = participation?.event;
  if (participation && event) {
    if (event.at > server || !(event.at+60 > now) || !(event.level > 0)) participation.event = null;
    else {
      deadline = Math.min(deadline,event.at+60);
      // The event is measured on MNQ. Never transpose its price onto another instrument.
      if (contract.startsWith("CON.F.US.MNQ.")) lines.push({
        id:"mnq:sweeps:"+event.at, price:event.level, quoted:event.at, clockOffset,
        label:eventName(event), color:event.divergent ? "#efbf69" : "#72b4fc", source:"ProjectX · Webull",
        freshness:"Event age ", dashed:true, secondary:false, muted:false,
        detail:[etClock.format(event.at*1000)+" ET · sampled MNQ vs prior 5m", held(event)+" · "+qqqHeld(event),
          ...(event.divergent ? ["Breadth diverged at the break"] : [])],
      });
    }
  }
  return {status:"Active", lines, health, at, expires:deadline-clockOffset, participation, options, vixCash};
}

export function useContextFeed(desk:Desk, layout:Layout) {
  const {ndx, sweeps, overlaps} = layout.flags;
  const panel = !desk.paired && layout.tab === "Context" && !layout.hidden.includes("Analytics") &&
    (!layout.max || layout.max === "Analytics");
  const enabled = !desk.mes && (ndx || (sweeps && desk.id.includes(".MNQ.")) || panel);
  useEffect(() => {
    let active = true, pending:AbortController|undefined, expiry:number|undefined;
    function publish(next:ContextView, source?:{feed:ContextFeed; start:number}) {
      window.clearTimeout(expiry);
      const id = desk.selection.get()?.id;
      if ((id?.startsWith("ndx:") || id?.startsWith("mnq:sweeps:")) && !next.lines.some(l => l.id === id))
        desk.selection.set(null);
      const hover = desk.hover.get();
      if (hover != null && desk.context.get().lines.some(l => l.price === hover) && !next.lines.some(l => l.price === hover))
        desk.hover.set(null);
      desk.context.set(next);
      if (next.expires && source) expiry = window.setTimeout(() =>
        publish(contextView(source.feed,desk.id,source.start,overlaps),source),
        Math.ceil(next.expires*1000-Date.now()));
    }
    async function read() {
      if (pending || document.hidden) return;
      const start = Date.now()/1000;
      pending = new AbortController();
      const timeout = window.setTimeout(() => pending?.abort(),5000);
      try {
        const feed = await requestJson<ContextFeed>("/api/market-data/nasdaq-gex/terminal/context",
          {query:{contract:desk.id},signal:pending.signal});
        if (active && !document.hidden) publish(contextView(feed,desk.id,start,overlaps),{feed,start});
      } catch {
        if (active) publish({status:"Disconnected",lines:[]});
      } finally { window.clearTimeout(timeout); pending = undefined; }
    }
    function visibility() {
      if (document.hidden) {
        pending?.abort();
        publish({status:"Paused",lines:[]});
      } else void read();
    }
    publish({status:"Connecting",lines:[]});
    if (!enabled) return;
    void read();
    const poll = window.setInterval(read,2000);
    document.addEventListener("visibilitychange",visibility);
    return () => {
      active = false;
      pending?.abort();
      window.clearTimeout(expiry);
      window.clearInterval(poll);
      document.removeEventListener("visibilitychange",visibility);
    };
  },[desk,enabled,overlaps]);
}
