import { useEffect } from "react";
import { requestJson } from "../../lib/api";
import type { QqqLine } from "../bot/qqqOverlay";
import type { Depth, Desk } from "./market";
import { wallColor } from "./options";

type Signal = { direction: "reclaim" | "reject"; side: "C" | "P" | "both"; strike: number };
interface SpyFeed {
  status: "live" | "closed" | "waiting" | "unavailable"; server_time: number;
  contract?: string; expires?: number; signal?: Signal;
  spot?: number; spot_at?: number; available?: number; call?: number; put?: number;
}
export interface SpyView {
  status: string; lines: (QqqLine & {strike: number; side: "C" | "P"})[];
  signal?: Signal; spot?: number; ratio?: number;
  expires?: number; generation?: number;
}
const empty = (status: string): SpyView => ({ status, lines: [] });

// Keep only paired quotes from this MES delivery and this book connection.
export function spyReader(contract: string) {
  let generation: number | undefined;
  let pairs: { at: number; ratio: number }[] = [];
  return (feed: SpyFeed, book: Depth["book"], start: number): SpyView => {
    const { server_time: server, spot, spot_at: at, available, call, put } = feed;
    if (feed.status === "closed") return empty("Closed");
    if (feed.status === "waiting") return empty("Waiting");
    if (feed.status !== "live" || feed.contract !== contract || !feed.expires) return empty("Unavailable");
    const clockOffset = server-start;
    const expires = feed.expires-clockOffset;
    const now = Date.now()/1000;
    if (!(now < expires)) return empty("Stale");
    if (!contract.startsWith("CON.F.US.MES.")) {
      return {status:"Live", lines:[], signal:feed.signal, expires};
    }
    if (!spot || !at || !available || !call || !put || available > server || at > server ||
        !(spot > 0 && call > 0 && put > 0) || server-at > 3) return empty("Unavailable");
    if (!book || book.contractId !== contract) return empty("Waiting for MES");
    const bid = book.bids[0]?.[0], ask = book.asks[0]?.[0];
    const tick = book.timestampMs/1000;
    if (!(bid > 0 && ask > bid && ask-bid <= 1 && Math.abs(tick-at) <= 1.5 &&
        tick <= now+clockOffset+.5 && now+clockOffset-tick < 2)) return empty("Waiting for MES");
    const raw = (bid+ask)/2/spot;
    if (!(raw > 8 && raw < 12)) return empty("Unavailable");
    if (generation !== book.generation) pairs = [];
    generation = book.generation;
    pairs = pairs.filter(p => at-p.at < 15 && at > p.at).slice(-10);
    pairs.push({at, ratio:raw});
    const ratios = pairs.map(p => p.ratio).sort((a,b) => a-b);
    const mid = Math.floor(ratios.length/2);
    const ratio = (ratios[mid]+ratios[ratios.length-1-mid])/2;
    if (Math.abs(raw-ratio)*spot > 5) return empty("Unstable MES basis");
    const lines = (["C","P"] as const).map(side => {
      const strike = side === "C" ? call : put;
      return {
        side, strike, id: "spy:"+side+":"+strike, label: "SPY "+(side === "C" ? "Call" : "Put")+" $"+strike,
        price: Math.round(strike*ratio*4)/4, color: wallColor[side], secondary: false, dashed: true, muted: false,
        quoted: available, clockOffset, source: "Public · Webull · MES", freshness: "Published ",
        detail: ["SPY 0DTE "+(side === "C" ? "call" : "put")+" wall · $"+strike,
          "Estimated MES price · SPY × "+ratio.toFixed(4)],
      };
    });
    return {status:"Live", spot, ratio, lines, generation, expires: Math.min(expires, tick+2-clockOffset)};
  };
}

export function useSpy(desk: Desk, enabled: boolean) {
  useEffect(() => {
    const view = spyReader(desk.id);
    let active = true, pending: AbortController | undefined, expiry: number | undefined;
    function publish(next: SpyView) {
      window.clearTimeout(expiry);
      const id = desk.selection.get()?.id;
      if (id?.startsWith("spy:") && !next.lines.some(l => l.id === id)) desk.selection.set(null);
      desk.spy.set(next);
      if (next.expires) expiry = window.setTimeout(() => publish(empty("Stale")), next.expires*1000-Date.now());
    }
    async function read() {
      if (pending || document.hidden) return;
      const start = Date.now()/1000;
      pending = new AbortController();
      const timeout = window.setTimeout(() => pending?.abort(), 5000);
      try {
        const feed = await requestJson<SpyFeed>("/api/market-data/nasdaq-gex/terminal/spy",
          {query: {contract: desk.id}, signal: pending.signal});
        if (active) publish(view(feed, desk.depth.get().book, start));
      } catch {
        if (active) publish(empty("Unavailable"));
      } finally { window.clearTimeout(timeout); pending = undefined; }
    }
    publish(empty(enabled ? "Connecting" : ""));
    if (!enabled) return;
    const stop = desk.mes && desk.depth.subscribe(() => {
      const current = desk.spy.get(), book = desk.depth.get().book;
      if (current.lines.length && (!book || book.generation !== current.generation)) publish(empty("Waiting for MES"));
    });
    void read();
    const poll = window.setInterval(read, 1000);
    document.addEventListener("visibilitychange", read);
    return () => {
      active = false;
      if (stop) stop();
      pending?.abort();
      window.clearTimeout(expiry);
      window.clearInterval(poll);
      document.removeEventListener("visibilitychange", read);
    };
  }, [desk, enabled]);
}
