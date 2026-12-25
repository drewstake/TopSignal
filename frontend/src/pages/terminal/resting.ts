import { streamProjectXMarketDepth, type RestingLevel, type RestingUpdate } from "../../lib/api";
import { depthIndex } from "../bot/restingDepth";
import type { MarketDepthStreamFactory } from "../bot/orderBookPanelStream";

function apply(rows: RestingLevel[], delta: RestingLevel[], direction: number) {
  for (const row of delta) {
    const i = depthIndex(rows, row[0], direction);
    if (rows[i]?.[0] === row[0]) {
      if (row[1]) rows[i] = row;
      else rows.splice(i,1);
    } else if (row[1]) rows.splice(i,0,row);
  }
  if (rows.length > 16384) rows.length = 16384;
}

// Keep the separate display projection out of the ladder, heatmap and signals.
// Only changed ticks cross the wire after the initial sorted baseline.
export class RestingProfile {
  private current?: RestingUpdate;
  private projected?: {timestampMs:number; bids:RestingLevel[]; asks:RestingLevel[]};
  readonly contract: string;
  constructor(contract: string) { this.contract = contract; }

  receive = (data: RestingUpdate) => {
    if (data.contract_id !== this.contract) return;
    if (data.reset) {
      this.current = data;
      this.projected = undefined;
    } else if (this.current?.start_ms === data.start_ms) {
      apply(this.current.bids, data.bids, -1);
      apply(this.current.asks, data.asks, 1);
      this.current.timestamp_ms = data.timestamp_ms;
      this.projected = undefined;
    }
  };

  view() {
    const data = this.current;
    if (!data) return undefined;
    return this.projected ??= {timestampMs:data.timestamp_ms, bids:data.bids, asks:data.asks};
  }

  stream: MarketDepthStreamFactory = (query, callbacks) => {
    this.current = undefined;
    return streamProjectXMarketDepth(query, {
      ...callbacks, onResting:this.receive,
      onState: state => {
        if (state.state !== "connected") this.current = undefined;
        callbacks.onState(state);
      },
    });
  };
}
