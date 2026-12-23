// @vitest-environment jsdom
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import type { BotConfig } from "../../lib/types";
import { botsApi } from "../../lib/api";
import { OrderflowSettings } from "./OrderflowSettings";

it("shows imbalance as observation only for wall reclaims and keeps the fixed exits editable", () => {
  const bot = { id: 40, order_size: 1, max_daily_loss: 500, updated_at: "2026-12-16T12:00:00Z",
    strategy_params: { revision: "qqq_wall_reclaim_v2", initial_stop_points: 24, take_profit_points: 36,
      imbalance_threshold: .1, persistence_seconds: 0, exit_mode: "fixed" } } as BotConfig;
  const view = render(<OrderflowSettings bot={bot} onChanged={vi.fn()} />);
  expect(screen.getByText("QQQ wall reclaim v2")).toBeTruthy();
  expect(screen.queryByText(/seconds to qualify/)).toBeNull();
  expect(screen.getByLabelText<HTMLInputElement>(/Contracts/).disabled).toBe(true);
  expect(screen.getByText(/records imbalance.*for review only/)).toBeTruthy();
  expect(screen.getByText(/Only an entry fill starts the 126-second wait.*fresh setup.*one filled entry per New York day/)).toBeTruthy();
  expect(screen.queryByText(/After each candidate/)).toBeNull();
  expect(screen.queryByText(/first qualifying reclaim/i)).toBeNull();
  expect(screen.queryByLabelText(/Minimum entry/)).toBeNull();
  expect(screen.queryByText(/checks the entry imbalance|10%/)).toBeNull();
  expect(screen.getByLabelText<HTMLInputElement>(/Stop-loss/).value).toBe("24");
  expect(screen.getByLabelText<HTMLInputElement>(/Take-profit/).value).toBe("36");
  expect(screen.getByLabelText<HTMLInputElement>(/Take-profit/).disabled).toBe(false);
  view.unmount();
});

it("saves automatic rollover independently without resubmitting trade settings", async () => {
  const bot = { id: 40, contract_id: "CON.F.US.MNQ.H27", order_size: 1, max_daily_loss: 500,
    updated_at: "2026-12-14T15:00:00Z", strategy_params: { exit_mode: "trailing" } } as BotConfig;
  const onChanged = vi.fn();
  const save = vi.spyOn(botsApi, "saveOrderflowSettings").mockResolvedValue({
    ...bot, updated_at: "2026-12-14T15:01:00Z", strategy_params: { ...bot.strategy_params, auto_roll_mnq: true },
  });
  const view = render(<OrderflowSettings bot={bot} onChanged={onChanged} />);
  const toggle = screen.getByRole<HTMLInputElement>("checkbox", { name: "Automatic MNQ rollover" });
  expect(toggle.checked).toBe(false);
  expect(screen.getByText(/Current contract H27/)).toBeTruthy();
  fireEvent.click(toggle);
  await waitFor(() => expect(onChanged).toHaveBeenCalledOnce());
  expect(save).toHaveBeenCalledWith(40, { auto_roll_mnq: true, expected_updated_at: bot.updated_at });
  expect(toggle.checked).toBe(true);
  save.mockRejectedValueOnce(new Error("Settings changed"));
  fireEvent.click(toggle);
  expect((await screen.findByRole("alert")).textContent).toBe("Settings changed");
  expect(toggle.checked).toBe(true);
  view.unmount();
  save.mockRestore();
});

it("keeps unsaved edits through polling and saves the entry threshold and fixed bracket", async () => {
  const bot = { id: 40, order_size: 2, max_daily_loss: 800, updated_at: "2026-11-19T10:00:00Z",
    strategy_params: { daily_pnl_limit: 800, imbalance_direction: "following" } } as BotConfig;
  const onChanged = vi.fn();
  const save = vi.spyOn(botsApi, "saveOrderflowSettings").mockResolvedValue({ ...bot, max_daily_loss: 450,
    updated_at: "2026-11-19T11:00:00Z", strategy_params: { ...bot.strategy_params, take_profit_points: 37.5, entry_imbalance_threshold: .2 } });
  const view = render(<OrderflowSettings bot={bot} onChanged={onChanged} />);
  fireEvent.change(screen.getByLabelText("Daily loss limit ($)"), { target: { value: "450" } });
  fireEvent.change(screen.getByLabelText("Take-profit (points)"), { target: { value: "37.5" } });
  fireEvent.change(screen.getByLabelText("Minimum entry imbalance (%)"), { target: { value: "20" } });
  view.rerender(<OrderflowSettings bot={{ ...bot }} onChanged={onChanged} />);
  expect(screen.getByRole<HTMLInputElement>("checkbox").disabled).toBe(true);
  expect(save).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
  await waitFor(() => expect(onChanged).toHaveBeenCalledOnce());
  expect(save).toHaveBeenCalledWith(40, { contracts: 2, daily_profit_target: 800, daily_loss_limit: 450,
    take_profit_points: 37.5, stop_loss_points: 25, entry_imbalance_threshold: .2, expected_updated_at: bot.updated_at });
  expect(screen.getByRole<HTMLInputElement>("spinbutton", { name: "Minimum entry imbalance (%)" }).value).toBe("20");
  expect(screen.getByRole<HTMLInputElement>("spinbutton", { name: "Daily loss limit ($)" }).value).toBe("450");
  save.mockRestore();
});
