// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { IPrimitivePaneRenderer, SeriesAttachedParameter } from "lightweight-charts";
import * as api from "../../lib/api";
import { QqqLevelsPanel } from "./QqqLevelsPanel";
import { chartLines, defaults, layout, QqqOverlay, type Feed, type QqqSnapshot } from "./qqqOverlay";

const contract = "CON.F.US.MNQ.H27";
const sample = {quoted: 998, oi: 2000, exposure: 120_000_000, expirations: ["2026-12-16"]};
const snapshot: QqqSnapshot = {
  available: 999, contract, qqq: 630, future: 26145, ratio: 41.5, qqq_at: 998, future_at: 997, duration: 6.5,
  expirations: sample.expirations, available_expirations: 31, net: 0, totals: {C: 2, P: 2},
  coverage: {C: 2, P: 1, used_C: 2, used_P: 1},
  oi_peaks: {C: {strike: 633, price: 26269.5, oi: 100}, P: {strike: 630, price: 26145, oi: 200}},
  walls: [
    {...sample, side: "C", rank: 1, strike: 633, price: 26269.5},
    {...sample, side: "C", rank: 2, strike: 641, price: 26601.5},
    {...sample, side: "P", rank: 1, strike: 630, price: 26145},
  ], flip: {strike: 632, price: 26228},
};
const feed: Feed = {scope: "today", status: "live", server_time: 1000, expires: 1010, close: 1800, snapshot};

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(1_000_000);
  vi.spyOn(api, "requestJson").mockResolvedValue(feed);
});
afterEach(() => {
  cleanup();
  localStorage.clear();
  vi.restoreAllMocks();
  vi.useRealTimers();
});

it("keeps primary prices on the pane coordinates, separates labels and ignores offscreen levels", () => {
  const lines = chartLines(snapshot, defaults, "live", 0);
  expect(lines.map(l => l.label)).toEqual(["CALL WALL", "PUT WALL", "GAMMA FLIP", "CALL WALL 2"]);
  expect(lines[0].detail.join(" ")).toMatch(/633\.00.*120M.*2,000.*2026-12-16/);
  expect(lines.map(l => l.dashed)).toEqual([false, false, true, true]);
  const view = layout(lines, p => (26300-p)*2, 400, [60]);
  expect(view.map(r => r.y)).toEqual([61, 310, 144]);
  expect(view[0].labelY).not.toBe(61);
  const zoom = layout(lines, p => (26320-p)/5, 400, []);
  expect(zoom.map(r => r.y)).toEqual([10.1, 35, 18.4]);
  expect(new Set(zoom.map(r => r.labelY)).size).toBe(3);
  expect(layout(lines, () => null, 400, [])).toHaveLength(0);
  expect(new QqqOverlay()).not.toHaveProperty("autoscaleInfo");
  expect(chartLines(snapshot, {...defaults, count: 1, puts: false, flip: false}, "closed", 0)
    .map(l => l.label)).toEqual(["CLOSED  CALL WALL"]);
});

it("persists filters per owner and drops hidden levels independently", async () => {
  const onLines = vi.fn();
  const mount = () => render(<QqqLevelsPanel contract={contract} owner="owner" onLines={onLines}/>);
  const view = mount();
  await act(async () => {});
  expect(screen.getByText("Live")).toBeTruthy();
  fireEvent.click(screen.getByText("Level settings"));
  fireEvent.click(screen.getByLabelText("Put walls"));
  expect(onLines.mock.calls.at(-1)?.[0]).toHaveLength(3);
  fireEvent.click(screen.getByRole("checkbox", {name: "QQQ Options Levels"}));
  expect(onLines).toHaveBeenLastCalledWith([]);
  fireEvent.change(screen.getByLabelText("Expiration"), {target: {value: "week"}});
  await act(async () => {});
  view.unmount();
  mount();
  await act(async () => {});
  fireEvent.click(screen.getByText("Level settings"));
  expect((screen.getByLabelText("Put walls") as HTMLInputElement).checked).toBe(false);
  expect((screen.getByLabelText("Expiration") as HTMLSelectElement).value).toBe("week");
  expect(api.requestJson).toHaveBeenLastCalledWith("/api/market-data/nasdaq-gex/qqq",
    expect.objectContaining({query: {contract, scope: "week"}}));
});

it("paints both colors at a shared tick, separates badges and exposes hover details", () => {
  const overlay = new QqqOverlay();
  const subscribe = vi.fn();
  const chart = {subscribeCrosshairMove: subscribe, unsubscribeCrosshairMove: vi.fn()};
  const series = {priceToCoordinate: () => 120, priceLines: () => []};
  overlay.attached({chart, series, requestUpdate: vi.fn()} as unknown as SeriesAttachedParameter);
  const lines = chartLines(snapshot, {...defaults, flip: false, secondary: false}, "live", 0);
  overlay.update(lines.map(line => ({...line, price: 26145})));
  const ctx = {
    beginPath: vi.fn(), moveTo: vi.fn(), lineTo: vi.fn(), setLineDash: vi.fn(), stroke: vi.fn(),
    fill: vi.fn(), roundRect: vi.fn(), measureText: () => ({width: 150}), fillText: vi.fn(),
  };
  const target = {
    useMediaCoordinateSpace: (draw: (args: unknown) => void) => draw({context: ctx, mediaSize: {width: 800, height: 350}}),
  } as unknown as Parameters<IPrimitivePaneRenderer["draw"]>[0];
  const draw = () => overlay.paneViews().forEach(view => view.renderer()?.draw(target));
  draw();
  expect(ctx.moveTo.mock.calls.slice(0, 2)).toEqual([[0, 120], [0, 120]]);
  expect(ctx.setLineDash.mock.calls).toEqual([[[]], [[8, 8]]]);
  const [call, put] = ctx.fillText.mock.calls;
  expect(Math.abs(call[2]-put[2])).toBeGreaterThanOrEqual(22);
  subscribe.mock.calls[0][0]({point: {x: 740, y: put[2]}, paneIndex: 0});
  draw();
  expect(ctx.fillText.mock.calls.some(([text]) => text.includes("QQQ $630.00"))).toBe(true);
  overlay.detached();
  expect(chart.unsubscribeCrosshairMove).toHaveBeenCalledWith(subscribe.mock.calls[0][0]);
});

it("expires a live label even when a request hangs and retains identified closed levels", async () => {
  const onLines = vi.fn();
  render(<QqqLevelsPanel contract={contract} owner="owner" onLines={onLines}/>);
  await act(async () => {});
  vi.mocked(api.requestJson).mockImplementation(() => new Promise(() => {}));
  await act(async () => { await vi.advanceTimersByTimeAsync(11_000); });
  expect(screen.getByText("Stale")).toBeTruthy();
  expect(onLines.mock.calls.at(-1)?.[0][0].label).toContain("STALE");
  cleanup();
  vi.mocked(api.requestJson).mockResolvedValue({...feed, status: "closed"});
  render(<QqqLevelsPanel contract={contract} owner="owner" onLines={onLines}/>);
  await act(async () => {});
  expect(screen.getByText("Market closed")).toBeTruthy();
  expect(onLines.mock.calls.at(-1)?.[0][0].label).toContain("CLOSED");
});

it("keeps intelligence collapsed and requires explicit choices for extra overlays", async () => {
  const onLines = vi.fn();
  const reading: QqqSnapshot = {...snapshot, regime: "pinning", confidence: "high", received_expirations: 31,
    model_check: {checked: 3, coverage: .99, gamma_error: .04, move: 3.25, atm_iv: .34,
      options_close: {gamma_error: .012, delta_mae: .0023}},
    clusters: [{strike: 630, price: 26145, low: 629, high: 631, exposure: 500000, share: .25}],
    trends: [{minutes: 1, seconds: 60, net: 2000, C: {shift: 1, change: .1}, P: {shift: 0, change: null}, flip_shift: null}],
    flow: {seconds: 10, contracts: 20, premium: null, buys: null, sells: null, priced: 0, signed: 0, gamma: 750,
      signed_gamma: null, compared: 2, resets: 0, unusual: 0, leaders: []},
  };
  vi.mocked(api.requestJson).mockResolvedValue({...feed, snapshot: {...reading, public_front_ms: 85,
    spot_source: "webull", coverage: {...reading.coverage, webull: 12, public: 7}}, archive_failures: 2,
    webull: {status: "matched", attempts: 6, responses: 5, matches: 3, at: reading.available,
      public_ms: 92, latency_ms: 148, requested: 20, returned: 19, fresh: 17, public_fresh: 18,
      matched: 10, public_age: 1.7, age: 1.1, mid_pairs: 8, gamma_pairs: 9, oi_pairs: 10, oi_match: .9}});
  render(<QqqLevelsPanel contract={contract} owner="test" onLines={onLines}/>);
  await act(async () => {});
  expect(screen.queryByText(/pinning/)).toBeNull();
  expect(screen.getByText(/Webull \+ Public ·/)).toBeTruthy();
  fireEvent.click(screen.getByText("Options Intelligence"));
  expect(screen.getByText(/pinning · high confidence/)).toBeTruthy();
  const clockCheck = screen.getByText(/Equity close.*Gamma error 4.0%/);
  expect(clockCheck.closest("details")?.open).toBe(false);
  fireEvent.click(clockCheck);
  expect(screen.getByText(/Options close.*Gamma error 1.2%.*Delta MAE 0.0023/)).toBeTruthy();
  expect(screen.getByText(/Archive failures since start 2/)).toBeTruthy();
  const estimate = screen.getByText(/Snapshot estimate.*20 contracts · — inferred premium/);
  expect(estimate.closest("details")?.open).toBe(false);
  fireEvent.click(estimate);
  expect(screen.getByText(/Individual executions can differ/)).toBeTruthy();
  expect(screen.getByText(/Estimated buy \/ sell — \/ — · Priced 0 · Classified 0/)).toBeTruthy();
  fireEvent.click(screen.getByText(/Webull comparison/));
  expect(screen.getByText(/85 ms this sweep/)).toBeTruthy();
  expect(screen.getByText(/5\/6 valid Webull responses · 3 synchronized/)).toBeTruthy();
  expect(screen.getByText(/19\/20 returned · Fresh within 15s · 18 Public \/ 17 Webull/)).toBeTruthy();
  expect(screen.getByText(/Public chain 92 ms \/ Webull sample 148 ms/)).toBeTruthy();
  expect(screen.getByText(/Matched quote ages \(10\/20\) · Public 1.7s \/ Webull 1.1s/)).toBeTruthy();
  expect(screen.getByText(/strike \+1.00/)).toBeTruthy();
  fireEvent.click(screen.getByText("Level settings"));
  expect(onLines.mock.calls.at(-1)?.[0]).toHaveLength(4);
  expect(screen.getByText(/Contracts used · Webull 12 · Public 7 · QQQ midpoint from Webull/)).toBeTruthy();
  fireEvent.click(screen.getByLabelText("Expected move"));
  fireEvent.click(screen.getByLabelText("Gamma clusters"));
  expect(onLines.mock.calls.at(-1)?.[0].map((l: {label:string})=>l.label)).toEqual(
    expect.arrayContaining(["PUT WALL + CLUSTER","+1σ","−1σ"]));
  fireEvent.click(screen.getByText("Options Intelligence"));
  expect(screen.queryByText(/pinning/)).toBeNull();
});

it("keeps the equity check for archived observations without the later comparison", async () => {
  const model_check = {checked: 2, coverage: .98, gamma_error: .09};
  vi.mocked(api.requestJson).mockResolvedValue({...feed, snapshot: {...snapshot, model_check}});
  render(<QqqLevelsPanel contract={contract} owner="test" onLines={vi.fn()}/>);
  await act(async () => {});
  fireEvent.click(screen.getByText("Options Intelligence"));
  expect(screen.getByText(/Equity close.*Gamma error 9.0%.*Delta MAE —/)).toBeTruthy();
  expect(screen.queryByText(/Options close/)).toBeNull();
});

it("shows scoped feed health during a recording interruption without a chart publication", async () => {
  const endpoint = { rpm: 246, limit: 300, status: "ok", last_ok: 999, errors: 0, throttles: 0,
    median_ms: 141, p95_ms: 315, retry: 0 };
  vi.mocked(api.requestJson).mockResolvedValue({ ...feed, status: "unavailable", snapshot: null,
    health: { start: 120, last_commit: 990, startup: {previous: 87, first_commit: 128, reason: "release"},
      fault: "recorder_quality", stream: {state: "subscribed", quote: 998, tick: 997},
      webull: { snapshots: endpoint, directory: {...endpoint, rpm: 48, limit: 60} },
      public: { chains: {...endpoint, rpm: 176, throttles: 1, errors: 1, retry: 14} }, public_peak: 7,
      rows: { valued: 987, webull: 75, public: 25, fresh: 100, expected: 120, stale: 13, missing: 2,
        rejected: 5, median_age: 2, p95_age: 11.8, pair_ms: 197, spot: "webull", duration: .5,
        webull_missing: 3, webull_rejected: 6, webull_stale: 36 },
      scanner: {front_seconds: 8.2, pending: 2, in_flight: 20, archive_lost: 0},
      trades: {pending: 15, cuts: 0}, wide: {available: 992, duration: 5.3, received: 30, expected: 30, complete: true},
      sync_failures: {recorder_quality: 2}, recoveries: {midpoint: 4}, publications: {today: 42, wide: 40},
      archives: {public: {ms: 2190, pending: 1, failures: 1}} } });
  const onLines = vi.fn();
  render(<QqqLevelsPanel contract={contract} owner="test" onLines={onLines}/>);
  await act(async () => {});
  expect(screen.queryByText(/Feed health/)).toBeNull();
  fireEvent.click(screen.getByText("Options Intelligence"));
  const toggle = screen.getByText(/Feed health.*Webull 75.0%.*Public 25.0%/);
  expect(toggle.closest("details")?.open).toBe(false);
  fireEvent.click(toggle);
  expect(screen.getByText(/100\/120 usable · 13 stale · 2 missing · 5 rejected/)).toBeTruthy();
  expect(screen.getByText(/p95 11.80s · QQQ\/MNQ gap 197 ms/)).toBeTruthy();
  expect(screen.getByText(/Release change · 41.00s/)).toBeTruthy();
  expect(screen.getByText(/Missed pairs · recorder quality 2/)).toBeTruthy();
  expect(screen.getByText(/Recovered on retry · midpoint 4/)).toBeTruthy();
  expect(screen.getByText("82.0%")).toBeTruthy();
  expect(screen.getByText("80.0%")).toBeTruthy();
  expect(screen.getByText("Retry in 14s")).toBeTruthy();
  expect(screen.getByText(/Public peak 7\/10/)).toBeTruthy();
  expect(screen.getByText(/public 2190 ms \(1 failed\)/)).toBeTruthy();
  expect(onLines).toHaveBeenLastCalledWith([]);
});
