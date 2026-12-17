// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { requestJson } from "../../lib/api";
import { WallSetupHistory, type WallHistory } from "./WallSetupHistory";

vi.mock("../../lib/api", () => ({ requestJson: vi.fn() }));
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.clearAllMocks(); vi.unstubAllGlobals(); });

const report: WallHistory = {
  account_id: 7, config_id: 40, day: "2026-12-16", interruptions: 1,
  health: { running: true, heartbeat: 1797450000, reason: "Waiting for an approach", dropped: 0 },
  items: [
    { id: "1", at: 1797450000, status: "closed", reason: "take_profit",
      actual: { net_pnl_usd: 70.78, entry_price: 20000, exit_price: 20036 },
      simulation: { status: "complete", net: -49.22, reason: "stop" } },
    { id: "2", at: 1797451000, status: "skipped", reason: "weak_imbalance",
      approach: { setup: { side: "P", strike: 500, direction: -1, price: 20000 } },
      decision: { quote: { bid: 19997.75, ask: 19998.25, imbalance: -.05 } },
      simulation: { status: "complete", net: 68.78, reason: "target" } },
    { id: "3", at: 1797451100, status: "skipped", reason: "level_used", simulation: { status: "book_gap" } },
  ],
};

it("separates actual net from overlapping simulations and excludes missing prices", async () => {
  vi.mocked(requestJson).mockResolvedValue(report);
  render(<WallSetupHistory account={7} config={40} />);
  expect(await screen.findByText("Weak imbalance")).toBeTruthy();
  expect(screen.getByText(/saved stop and target until the session cutoff/)).toBeTruthy();
  expect(screen.getByText("500P · Short")).toBeTruthy();
  expect(screen.getByText("-5.0%")).toBeTruthy();
  expect(screen.getByText("1 / 1")).toBeTruthy();
  expect(screen.getAllByText("$70.78")).toHaveLength(2);
  expect(screen.getByText("book gap")).toBeTruthy();
  expect(screen.getByText(/input interruptions/)).toBeTruthy();
  fireEvent.change(screen.getByRole("combobox"), { target: { value: "fills" } });
  expect(screen.queryByText("Weak imbalance")).toBeNull();
  expect(screen.getByText("20000 → 20036")).toBeTruthy();
  expect(requestJson).toHaveBeenCalledWith("/api/accounts/7/topbot/40/wall-setups", expect.anything());
});

it("exports the full day, and refuses a response for another account or day", async () => {
  vi.mocked(requestJson).mockResolvedValueOnce(report).mockResolvedValue({ ...report, account_id: 8 });
  const create = vi.fn(() => "blob:test");
  vi.stubGlobal("URL", { createObjectURL: create, revokeObjectURL: vi.fn() });
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  render(<WallSetupHistory account={7} config={40} />);
  await screen.findByText("Weak imbalance");
  fireEvent.change(screen.getByRole("combobox"), { target: { value: "fills" } });
  fireEvent.click(screen.getByText("Export day CSV"));
  expect(click).toHaveBeenCalledTimes(1);
  const blob = vi.mocked(URL.createObjectURL).mock.calls[0][0] as Blob;
  const reader = new FileReader();
  reader.readAsText(blob);
  await waitFor(() => expect(reader.readyState).toBe(2));
  expect(reader.result).toContain("actual.net_pnl_usd");
  expect(reader.result).toContain("simulation.net");
  expect(reader.result).toContain("weak_imbalance");
  fireEvent.change(screen.getByLabelText("Session date"), { target: { value: "2026-12-15" } });
  expect(await screen.findByRole("alert")).toBeTruthy();
  expect(screen.queryByText("20000 → 20036")).toBeNull();
  expect(requestJson).toHaveBeenLastCalledWith("/api/accounts/7/topbot/40/wall-setups?day=2026-12-15", expect.anything());
});
