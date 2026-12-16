// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { ProgressRecorderStatus, TradeProgressChart, TradeProgressReview, type ProgressSample, type ProgressTimeline } from "./TradeProgress";
import { chartSegments } from "./tradeProgressModel";
import { FillOptions } from "./TradeGexReview";
import type { AccountTrade } from "../../lib/types";
import { requestJson } from "../../lib/api";

vi.mock("../../lib/api", () => ({ requestJson: vi.fn() }));
afterEach(() => { cleanup(); vi.resetAllMocks(); });

const sample = (ts: number, changes: Partial<ProgressSample> = {}): ProgressSample => ({ ts, kind: "periodic", points: 3,
  unrealized_dollars: 12, quantity: 2, average_entry: 100, mark: 103, mark_timestamp: ts,
  issue: null, source: "live_observation", ...changes });
const timeline = (samples: ProgressSample[]): ProgressTimeline => ({ source: "live_observation", coverage: "partial", next_cursor: null,
  position: { id: "p1", contract: "CON.F.US.MNQ.Z26", opened: 10, first_observed: 10, ended: 60,
    reasons: ["market_disconnected"], best: sample(15,{ kind:"best", points:9 }), worst: sample(35,{ kind:"worst", points:-2 }) }, samples, fills: [], fills_truncated: false });

describe("trade progress", () => {
  it("looks up only the selected broker fill at microsecond resolution and keeps stale results out", async () => {
    const contract="CON.F.US.MNQ.Z26";
    const second=Date.parse("2026-12-08T14:50:40Z")/1000;
    const fills=[
      {trade_id:"a", order_id:"A", side:"BUY", quantity:2, price:26003, ts:second+.130961, realized_dollars:null},
      {trade_id:"b", order_id:"B", side:"SELL", quantity:2, price:26005, ts:second+43.830216, realized_dollars:0},
    ];
    const entry={contract, expiration:"2026-12-08", walls:[], available:second-1, net:1000, flip:null};
    vi.mocked(requestJson).mockResolvedValueOnce({snapshot:{...entry,available:second+41, net:8000,
      regime:"balanced",confidence:"high",walls:[{side:"C",price:26007}]}})
      .mockResolvedValueOnce({snapshot:{...entry,available:second+.130962}});
    render(<FillOptions contract={contract} fills={fills} entry={entry} truncated/>);
    expect(requestJson).not.toHaveBeenCalled();
    fireEvent.click(screen.getByText(/QQQ at broker fills · 2 shown · history truncated/));
    const select=await screen.findByRole("combobox");
    expect(screen.getByRole("option",{name:/Closing SELL/})).toBeTruthy();
    expect(await screen.findByText(/change since entry \$7K/)).toBeTruthy();
    expect(screen.getByText(/2.00 pts from fill/)).toBeTruthy();
    expect(requestJson).toHaveBeenCalledWith(expect.stringContaining("/qqq/at"),
      expect.objectContaining({query:{contract,as_of:"2026-12-08T14:51:23.830216Z"}}));
    fireEvent.change(select,{target:{value:"0"}});
    expect(await screen.findByText(/No fresh QQQ publication at this fill/)).toBeTruthy();
    expect(screen.queryByText(/change since entry/)).toBeNull();
    expect(requestJson).toHaveBeenLastCalledWith(expect.stringContaining("/qqq/at"),
      expect.objectContaining({query:{contract,as_of:"2026-12-08T14:50:40.130961Z"}}));
  });
  it("aborts hidden history reads and handles unavailable fill context without an entry", async () => {
    const fill={trade_id:"a",order_id:"1",side:"BUY",quantity:1,price:100,ts:1797435501};
    vi.mocked(requestJson).mockImplementationOnce(()=>new Promise(()=>{}))
      .mockRejectedValueOnce(new Error("temporarily offline"));
    render(<FillOptions contract="CON.F.US.ENQ.H27" fills={[fill]}/>);
    const toggle=screen.getByText(/QQQ at broker fills/);
    fireEvent.click(toggle);
    expect(await screen.findByText(/Reading QQQ history/)).toBeTruthy();
    const signal=vi.mocked(requestJson).mock.calls[0][1]?.signal;
    fireEvent.click(toggle);
    await waitFor(()=>expect(signal?.aborted).toBe(true));
    fireEvent.click(toggle);
    expect(await screen.findByText(/Options history unavailable for this fill/)).toBeTruthy();
  });
  it("loads GEX and market context at the first broker fill with strictly observed revisions by default", async () => {
    HTMLDialogElement.prototype.showModal=function(){this.open=true;};
    const at="2026-12-08T14:50:40.130961+00:00", contract="CON.F.US.MNQ.Z26";
    vi.mocked(requestJson).mockImplementation(async path=>{
      if (path.endsWith("/progress")) return {entry_basis:{at,price:26813},matches:[],status:{enrolled:true}};
      if (path.endsWith("/qqq/at")) return {snapshot:{available:Date.parse(at)/1000-2, expiration:"2026-12-08",
        net:15000, regime:"pinning", walls:[{side:"C", price:26814}]}};
      if (path.endsWith("/entry-tape")) return {coverage:"partial",bid:26812,ask:26813,bid_size:10,ask_size:7,volume:24,delta:-2,unknown_volume:0};
      return {mode:"unavailable",source:null,major:[],flips:[],reason:"No NQ option chain with verified availability at this time."};
    });
    render(<TradeProgressReview trade={{id:1,account_id:1,contract_id:contract,entry_time:"2026-12-08T14:51:40Z"} as AccountTrade} onClose={()=>{}}/>);
    expect(await screen.findByText(/No NQ option chain/)).toBeTruthy();
    expect(screen.getByText(/print volume 24/)).toBeTruthy();
    expect(screen.getByText(/pinning · published 2.0s before entry/)).toBeTruthy();
    expect(requestJson).toHaveBeenCalledWith(expect.stringContaining("/qqq/at"),
      expect.objectContaining({query:{as_of:at,contract}}));
    expect(requestJson).toHaveBeenCalledWith(expect.stringContaining("/nasdaq-gex/levels"),
      expect.objectContaining({query:expect.objectContaining({as_of:at,contract,reconstruct:false})}));
    fireEvent.click(screen.getByLabelText("Include verified reconstructions"));
    await waitFor(()=>expect(requestJson).toHaveBeenCalledWith(expect.stringContaining("/nasdaq-gex/levels"),
      expect.objectContaining({query:expect.objectContaining({as_of:at,reconstruct:true})})));
  });
  it("aborts old status and enrollment requests and rejects their results after an account switch", async () => {
    const requests: { path: string; signal?: AbortSignal; resolve: (value: unknown) => void }[] = [];
    vi.mocked(requestJson).mockImplementation((path, options) => new Promise(resolve => {
      requests.push({ path, signal: options?.signal, resolve: resolve as (value: unknown) => void });
    }));
    const view = render(<ProgressRecorderStatus account={1} />);
    await act(async () => requests[0].resolve({ enrolled: false, healthy: false, heartbeat: null, error: null }));
    fireEvent.click(screen.getByRole("button", { name: "Enable recording" }));
    expect(requests[1].path).toContain("/1/trade-progress/enrollment");
    view.rerender(<ProgressRecorderStatus account={2} />);
    expect(requests[0].signal?.aborted).toBe(true);
    expect(requests[1].signal?.aborted).toBe(true);
    expect(screen.getByText(/Checking recorder/)).toBeTruthy();
    await act(async () => requests[1].resolve({ enrolled: true, healthy: true, heartbeat: 1, error: null }));
    expect(screen.queryByText("Trade progress · Recording")).toBeNull();
    await act(async () => requests[2].resolve({ enrolled: true, healthy: true, open_positions: 0, heartbeat: 1, error: null }));
    expect(screen.getByText("Trade progress · Recording · account flat")).toBeTruthy();
  });

  it("labels a stale heartbeat independently of enrollment", async () => {
    vi.mocked(requestJson).mockResolvedValue({ enrolled: true, healthy: false, recording_state: "heartbeat_stale", heartbeat: 1, error: null });
    render(<ProgressRecorderStatus account={1} />);
    await screen.findByText("Trade progress · Stale heartbeat");
  });

  it("breaks the path for gaps, null prices and entry-basis changes", () => {
    const points=[sample(10),sample(11),sample(12,{ points:null,issue:"stale_price" }),sample(13),sample(14,{ average_entry:102 }),sample(17,{ average_entry:102 })];
    expect(chartSegments(points).map(part=>part.map(s=>s.ts))).toEqual([[10,11],[13],[14],[17]]);
  });
  it("shows observations, extremes, basis and honest coverage", () => {
    render(<TradeProgressChart data={timeline([sample(10,{ kind:"entry" }),sample(20),sample(30,{ kind:"scale_in",average_entry:102 }),sample(40,{ kind:"exit" })])}/>);
    expect(screen.getByText("Points over time")).toBeTruthy();
    expect(screen.getByText("Partial coverage")).toBeTruthy();
    expect(screen.getByText("Best 9 pts")).toBeTruthy();
    expect(screen.getByText("Worst -2 pts")).toBeTruthy();
    expect(screen.getByText(/No realized fill observations/)).toBeTruthy();
    expect(screen.getByText(/Lines break when the entry basis changes/)).toBeTruthy();
  });
  it("does not render missing observations as a flat chart", () => {
    const data=timeline([sample(10,{points:null,issue:"missing_price"})]);
    data.position.best=null; data.position.worst=null;
    render(<TradeProgressChart data={data}/>);
    expect(screen.queryByRole("img")).toBeNull();
    expect(screen.getByText(/This does not mean the position was flat/)).toBeTruthy();
  });
  it("labels reconstructed input distinctly", () => {
    render(<TradeProgressChart data={{...timeline([sample(10)]),source:"reconstruction"}}/>);
    expect(screen.getByText(/Reconstructed history/)).toBeTruthy();
  });
  it("shows broker-linked fragments and copy attribution without a second position request", async () => {
    HTMLDialogElement.prototype.showModal=function () { this.open=true; };
    vi.mocked(requestJson).mockResolvedValue({matches:[{id:"early"},{id:"confirmed"}],status:{enrolled:true},
      linked_timeline:timeline([sample(20)]),evidence:{fills:[],orders:[],plans:[],live_checked:true,
        missing_live_fill_ids:["37"],broker_decisions:[{order_id:"9",decision_id:"decision-1",role:"copy_follower",
          leader_account:101,leader_order:"8"}]}});
    render(<TradeProgressReview trade={{id:1,account_id:2} as AccountTrade} onClose={()=>{}}/>);
    expect(await screen.findByText(/Both path fragments are linked/)).toBeTruthy();
    expect(screen.getByText(/Copy follower · leader account 101/)).toBeTruthy();
    expect(screen.getByText(/missing from the live recorder/)).toBeTruthy();
    expect(vi.mocked(requestJson)).toHaveBeenCalledTimes(1);
  });
  it("does not pick an ambiguous position", async () => {
    HTMLDialogElement.prototype.showModal=function () { this.open=true; };
    vi.mocked(requestJson).mockResolvedValue({ matches:[{ id:"one",opened:10,direction:"long" },{ id:"two",opened:20,direction:"short" }],status:{ enrolled:true } });
    render(<TradeProgressReview trade={{id:1,account_id:1} as AccountTrade} onClose={()=>{}}/>);
    await waitFor(()=>expect(screen.getByText(/Several positions overlap/)).toBeTruthy());
    expect(vi.mocked(requestJson).mock.calls.length).toBe(1);
  });
  it("shows unavailable state on a local-store failure", async () => {
    HTMLDialogElement.prototype.showModal=function () { this.open=true; };
    vi.mocked(requestJson).mockRejectedValue(new Error("offline"));
    render(<TradeProgressReview trade={{id:1,account_id:1} as AccountTrade} onClose={()=>{}}/>);
    await waitFor(()=>expect(screen.getByRole("alert").textContent).toContain("Recording unavailable"));
    expect(screen.queryByRole("img")).toBeNull();
  });
  it("distinguishes unenrolled accounts from flat trades", async () => {
    HTMLDialogElement.prototype.showModal=function () { this.open=true; };
    vi.mocked(requestJson).mockResolvedValue({ matches:[],status:{ enrolled:false } });
    render(<TradeProgressReview trade={{id:1,account_id:1} as AccountTrade} onClose={()=>{}}/>);
    await waitFor(()=>expect(screen.getByText(/Account is not enrolled/)).toBeTruthy());
  });
});
