// @vitest-environment jsdom

import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { StrictMode } from "react";
import userEvent from "@testing-library/user-event";
import { RouterProvider, createMemoryRouter, useOutletContext } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { accountsApi } from "../lib/api";
import { TRADE_IMPORT_FILE_PICKER_REQUESTED_EVENT } from "../lib/tradeImportEvents";
import type { AccountInfo } from "../lib/types";
import { AccountRecords } from "../pages/accounts/AccountRecords";

const {
  getSelectableAccountsLocalFirstMock,
  getSelectableAccountsMock,
  refreshTradesMock,
} = vi.hoisted(() => ({
  getSelectableAccountsLocalFirstMock: vi.fn(),
  getSelectableAccountsMock: vi.fn(),
  refreshTradesMock: vi.fn(),
}));

vi.mock("../lib/appShellApi", () => ({
  getSelectableAccountsLocalFirst: getSelectableAccountsLocalFirstMock,
  getSelectableAccounts: getSelectableAccountsMock,
  refreshTrades: refreshTradesMock,
}));

import { AppShell, type AppShellOutletContext } from "./AppShell";
import { dispatchAccountListChanged } from "../lib/accountSelection";

function account(
  id: number,
  name: string,
  source: AccountInfo["trade_data_source"],
  isMain: boolean,
): AccountInfo {
  return {
    id,
    name,
    provider_name: name,
    custom_display_name: null,
    trade_data_source: source,
    balance: null,
    provider_data_stale: source === "projectx",
    last_seen_at: null,
    status: "ACTIVE",
    account_state: "ACTIVE",
    is_main: isMain,
    is_archived: false,
    can_trade: source === "projectx" ? true : null,
    is_visible: true,
    last_trade_at: null,
  };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((nextResolve, nextReject) => {
    resolve = nextResolve;
    reject = nextReject;
  });
  return { promise, resolve, reject };
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllEnvs();
  vi.useRealTimers();
  window.localStorage.clear();
  getSelectableAccountsLocalFirstMock.mockReset();
  getSelectableAccountsMock.mockReset();
  refreshTradesMock.mockReset();
});

describe("AppShell account lifecycle reconciliation", () => {
  it.each(["network", "cached fallback"])("retains the stale snapshot on %s failure and recovers in the same tab", async failure => {
    Element.prototype.scrollIntoView = vi.fn();
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-02T00:11:00Z"));
    const saved: AccountInfo = {
      ...account(7101, "Practice", "projectx", true),
      balance: 49876, can_trade: false, last_seen_at: "2026-12-01T22:48:00Z",
      provider_sync_status: "cache_stale", provider_data_stale_at: "2026-12-01T23:03:00Z",
    };
    const confirmed: AccountInfo = {
      ...saved, balance: 50123, can_trade: true, last_seen_at: "2026-12-02T00:11:00Z",
      provider_data_stale: false, provider_sync_status: "provider_fresh", provider_data_stale_at: "2026-12-02T00:26:00Z",
    };
    let visible = false;
    vi.spyOn(document, "visibilityState", "get").mockImplementation(() => visible ? "visible" : "hidden");
    getSelectableAccountsLocalFirstMock.mockResolvedValue([saved]);
    const first = deferred<AccountInfo[]>();
    getSelectableAccountsMock.mockReturnValueOnce(first.promise).mockResolvedValueOnce([confirmed]);
    function AccountValues() {
      const { accounts: [row] } = useOutletContext<AppShellOutletContext>();
      return row && <span>{row.balance} · {row.can_trade ? "enabled" : "locked"}</span>;
    }
    const router = createMemoryRouter([{
      path: "/", element: <AppShell />, children: [{ index: true, element: <AccountValues /> }],
    }], { initialEntries: ["/?account=7101"] });
    await act(async () => { render(<StrictMode><RouterProvider router={router} /></StrictMode>); });
    expect(getSelectableAccountsMock).not.toHaveBeenCalled();
    expect(screen.getByText(/Showing aged saved ProjectX account data/).textContent).toContain("Last confirmed by ProjectX Dec 1, 5:48:00 PM ET");
    visible = true;
    await act(async () => {
      document.dispatchEvent(new Event("visibilitychange"));
      window.dispatchEvent(new Event("focus"));
      screen.getByRole("button", { name: "Refresh accounts" }).click();
    });
    expect(getSelectableAccountsMock).toHaveBeenCalledTimes(1);
    await act(async () => {
      if (failure === "network") first.reject(new TypeError("network unavailable"));
      else first.resolve([{ ...saved, provider_sync_status: "cached_fallback", provider_sync_error_message: "ProjectX unavailable." }]);
    });
    expect(screen.getByRole("alert").textContent).toContain("Last confirmed by ProjectX Dec 1, 5:48:00 PM ET");
    expect(screen.getByText("49876 · locked")).toBeTruthy();
    await act(async () => { window.dispatchEvent(new Event("focus")); });
    expect(getSelectableAccountsMock).toHaveBeenCalledTimes(1);
    await act(async () => { screen.getByRole("button", { name: "Refresh accounts" }).click(); });
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByText(/Last confirmed by ProjectX Dec 1, 7:11:00 PM ET/)).toBeTruthy();
    expect(screen.getByText("50123 · enabled")).toBeTruthy();
    expect(router.state.location.search).toBe("?account=7101");

    getSelectableAccountsMock.mockResolvedValue([{ ...confirmed, last_seen_at: "2026-12-02T00:16:00Z" }]);
    await act(async () => { await vi.advanceTimersByTimeAsync(299_999); });
    expect(getSelectableAccountsMock).toHaveBeenCalledTimes(2);
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(getSelectableAccountsMock).toHaveBeenCalledTimes(3);
    visible = false;
    await act(async () => {
      document.dispatchEvent(new Event("visibilitychange"));
      await vi.advanceTimersByTimeAsync(900_000);
    });
    expect(getSelectableAccountsMock).toHaveBeenCalledTimes(3);
    visible = true;
    await act(async () => { window.dispatchEvent(new Event("focus")); });
    expect(getSelectableAccountsMock).toHaveBeenCalledTimes(4);
  });

  it("renames and sets Main from Dashboard without changing account scope", async () => {
    Element.prototype.scrollIntoView = vi.fn();
    const user = userEvent.setup();
    const current = account(7102, "Daily", "csv_import", false);
    getSelectableAccountsLocalFirstMock.mockResolvedValue([account(7101, "First", "csv_import", true), current]);
    const rename = vi.spyOn(accountsApi, "renameAccountDisplayName").mockResolvedValue({
      account_id: current.id, name: "Morning", provider_name: "Daily", custom_display_name: "Morning",
    });
    const setMain = vi.spyOn(accountsApi, "setMainAccount").mockImplementation(async id => {
      getSelectableAccountsLocalFirstMock.mockResolvedValue([account(7101, "First", "csv_import", false), { ...current, is_main: true }]);
      return { account_id: id, is_main: true };
    });
    HTMLDialogElement.prototype.showModal = function () { this.open = true; };
    HTMLDialogElement.prototype.close = function () { this.open = false; };
    const router = createMemoryRouter([{
      path: "/", element: <AppShell />, children: [
        { path: "dashboard", element: <div>Dashboard content</div> },
      ],
    }], { initialEntries: ["/dashboard?range=all&account=7101"] });
    render(<RouterProvider router={router} />);
    const picker = await screen.findByRole("button", { name: /Active Account: First/ });
    expect(screen.queryByRole("link", { name: "Accounts" })).toBeNull();
    await user.click(picker);
    await user.click(screen.getByRole("button", { name: "Rename Daily" }));
    const input = screen.getByRole("textbox", { name: "Display name" });
    await user.clear(input);
    await user.click(screen.getByRole("button", { name: "Save name" }));
    expect(screen.getByRole("alert").textContent).toMatch(/cannot be empty/);
    await user.type(input, " Morning {Enter}");
    expect(rename).toHaveBeenCalledExactlyOnceWith(7102, "Morning");
    await user.click(picker);
    await user.click(screen.getByRole("button", { name: "Set Daily as main" }));
    await user.click(screen.getByRole("button", { name: "Set as main" }));
    expect(setMain).toHaveBeenCalledExactlyOnceWith(7102);
    await user.click(picker);
    expect((await screen.findByRole("button", { name: "Main account: Daily" }) as HTMLButtonElement).disabled).toBe(true);
    expect(screen.queryByRole("link", { name: "Manage accounts" })).toBeNull();
    expect(router.state.location.search).toBe("?range=all&account=7101");
  });

  it.each(["9999", "", "bad", "7101&account=7102"])("does not fall back under an unavailable or invalid account URL: %s", async query => {
    Element.prototype.scrollIntoView = vi.fn();
    const available = account(7101, "Available", "csv_import", true);
    getSelectableAccountsLocalFirstMock.mockResolvedValue([available]);
    const router = createMemoryRouter([{
      path: "/", element: <AppShell />,
      children: [{ path: "bot", element: <div>Scoped content</div> }],
    }], { initialEntries: [`/bot?view=logs&account=${query}`] });
    render(<RouterProvider router={router} />);
    await screen.findByText("Account link unavailable");
    expect(screen.queryByText("Scoped content")).toBeNull();
    const select = screen.getByRole("combobox", { name: "Active Account" }) as HTMLSelectElement;
    expect(select.value).toBe("");
    expect(router.state.location.search).toBe(`?view=logs&account=${query}`);
    fireEvent.change(select, { target: { value: "7101" } });
    await screen.findByText("Scoped content");
    expect(router.state.location.search).toBe("?view=logs&account=7101");
    expect(select.value).toBe("7101");
  });

  it("writes the chosen default into a URL without an account", async () => {
    Element.prototype.scrollIntoView = vi.fn();
    getSelectableAccountsLocalFirstMock.mockResolvedValue([account(7101, "Default", "csv_import", true)]);
    const router = createMemoryRouter([{
      path: "/", element: <AppShell />, children: [{ index: true, element: <div>Content</div> }],
    }], { initialEntries: ["/?view=logs#saved"] });
    render(<RouterProvider router={router} />);
    await waitFor(() => expect(router.state.location.search).toBe("?view=logs&account=7101"));
    expect(router.state.location.hash).toBe("#saved");
  });

  it("discovers local accounts on opening with an empty snapshot, once across selection and navigation", async () => {
    Element.prototype.scrollIntoView = vi.fn();
    vi.stubEnv("VITE_LOCAL_PROJECTX", "true");
    const discovered = [account(7101, "Express First", "projectx", true), account(7102, "Express Second", "projectx", false)];
    getSelectableAccountsLocalFirstMock.mockResolvedValue([]);
    getSelectableAccountsMock.mockResolvedValue(discovered);
    const router = createMemoryRouter([{
      path: "/", element: <AppShell />,
      children: [{ index: true, element: <div>Dashboard</div> }, { path: "health", element: <div>Health</div> }],
    }]);
    render(<StrictMode><RouterProvider router={router} /></StrictMode>);

    const picker = await screen.findByRole("button", { name: /Active Account: Express First/ });
    fireEvent.click(picker);
    fireEvent.click(screen.getByRole("button", { name: /^Express Second/ }));
    expect(router.state.location.search).toBe("?account=7102");
    await act(async () => { await router.navigate("/health?account=7102"); });
    expect((screen.getByRole("combobox", { name: "Active Account" }) as HTMLSelectElement).value).toBe("7102");
    expect(getSelectableAccountsMock).toHaveBeenCalledExactlyOnceWith({ refreshProvider: true, bypassCache: true });
  });

  it("keeps saved local accounts usable when the one startup refresh fails", async () => {
    Element.prototype.scrollIntoView = vi.fn();
    vi.stubEnv("VITE_LOCAL_PROJECTX", "true");
    getSelectableAccountsLocalFirstMock.mockResolvedValue([account(7101, "Express Saved", "projectx", true)]);
    getSelectableAccountsMock.mockRejectedValue(new Error("ProjectX temporarily unavailable"));
    const router = createMemoryRouter([{
      path: "/", element: <AppShell />,
      children: [{ index: true, element: <div>Dashboard</div> }],
    }]);
    render(<RouterProvider router={router} />);
    expect((await screen.findByRole("alert")).textContent).toContain("ProjectX account refresh failed");
    expect(screen.getByRole("button", { name: /Active Account: Express Saved/ })).not.toBeNull();
    expect(getSelectableAccountsMock).toHaveBeenCalledTimes(1);
  });

  it("does not discover accounts in a disconnected empty workspace", async () => {
    Element.prototype.scrollIntoView = vi.fn();
    vi.stubEnv("VITE_LOCAL_PROJECTX", "false");
    getSelectableAccountsLocalFirstMock.mockResolvedValue([]);
    const router = createMemoryRouter([{
      path: "/", element: <AppShell />,
      children: [{ index: true, element: <div>Dashboard</div> }],
    }]);
    render(<RouterProvider router={router} />);
    await waitFor(() => expect(getSelectableAccountsLocalFirstMock).toHaveBeenCalled());
    expect(getSelectableAccountsMock).not.toHaveBeenCalled();
  });

  it("turns the Live account action into an enabled upload request", async () => {
    Element.prototype.scrollIntoView = vi.fn();
    const live = account(88001, "Live Active", "csv_import", true);
    getSelectableAccountsLocalFirstMock.mockResolvedValue([live]);
    const uploadRequested = vi.fn();
    window.addEventListener(TRADE_IMPORT_FILE_PICKER_REQUESTED_EVENT, uploadRequested, { once: true });
    const router = createMemoryRouter(
      [
        {
          path: "/",
          element: <AppShell />,
          children: [{ index: true, element: <div>Account-aware content</div> }],
        },
      ],
      { initialEntries: ["/?account=88001"] },
    );

    render(<RouterProvider router={router} />);
    const uploadButton = await screen.findByRole("button", { name: "Upload Trade File" });
    expect((uploadButton as HTMLButtonElement).disabled).toBe(false);

    uploadButton.click();

    expect(uploadRequested).toHaveBeenCalledTimes(1);
    expect(refreshTradesMock).not.toHaveBeenCalled();
  });

  it("applies a Live replacement before reloading so no transient Express refresh starts", async () => {
    Element.prototype.scrollIntoView = vi.fn();
    const live = account(88001, "Live Active", "csv_import", false);
    const replacement = account(88002, "Live Backup", "csv_import", false);
    const expressMain = account(7101, "Express Main", "projectx", true);
    getSelectableAccountsLocalFirstMock
      .mockResolvedValueOnce([live, replacement, expressMain])
      .mockResolvedValueOnce([replacement, expressMain]);
    const router = createMemoryRouter(
      [
        {
          path: "/",
          element: <AppShell />,
          children: [{ index: true, element: <div>Account-aware content</div> }],
        },
      ],
      { initialEntries: ["/?account=88001"] },
    );

    render(<RouterProvider router={router} />);
    const accountSelect = await screen.findByRole("button", { name: /^Active Account:/ });
    await waitFor(() => expect((accountSelect as HTMLButtonElement).value).toBe("88001"));

    act(() => {
      dispatchAccountListChanged({
        accountId: 88001,
        action: "archived",
        replacementAccountId: 88002,
      });
    });

    await waitFor(() => expect(getSelectableAccountsLocalFirstMock).toHaveBeenCalledTimes(2));
    await waitFor(() => expect((accountSelect as HTMLButtonElement).value).toBe("88002"));
    expect(router.state.location.search).toBe("?account=88002");
    fireEvent.click(accountSelect);
    expect(screen.queryByRole("button", { name: /^Live Active/ })).toBeNull();
    expect(screen.getByRole("button", { name: /^Live Backup/ })).not.toBeNull();
    expect(getSelectableAccountsMock).not.toHaveBeenCalled();
  });

  it("updates the shell dropdown after an explicit provider refresh starts from a Live CSV selection", async () => {
    Element.prototype.scrollIntoView = vi.fn();
    const user = userEvent.setup();
    const live = {
      ...account(88001, "Live Selected", "csv_import", true),
      provider_sync_status: "not_applicable" as const,
    };
    const refreshedExpress = {
      ...account(7101, "Express Refreshed", "projectx", false),
      provider_data_stale: false,
      provider_sync_status: "provider_fresh" as const,
      provider_last_successful_refresh_at: "2026-07-29T15:00:00Z",
    };
    const discoveredExpress = {
      ...refreshedExpress,
      id: 7102,
      name: "Express Newly Discovered",
      provider_name: "Express Newly Discovered",
    };
    const refreshedAccounts = [live, refreshedExpress, discoveredExpress];
    getSelectableAccountsLocalFirstMock
      .mockResolvedValueOnce([live])
      .mockResolvedValueOnce(refreshedAccounts);
    const getAccountsSpy = vi.spyOn(accountsApi, "getAccounts")
      .mockResolvedValueOnce([live])
      .mockResolvedValueOnce(refreshedAccounts);
    const router = createMemoryRouter(
      [
        {
          path: "/",
          element: <AppShell />,
          children: [{ path: "health", element: <AccountRecords /> }],
        },
      ],
      { initialEntries: ["/health?account=88001"] },
    );

    render(<RouterProvider router={router} />);
    const accountSelect = await screen.findByRole("combobox", { name: "Active Account" });
    await waitFor(() => expect((accountSelect as HTMLSelectElement).value).toBe("88001"));
    expect(getSelectableAccountsMock).not.toHaveBeenCalled();

    const refreshButton = await screen.findByRole("button", { name: "Refresh Express Accounts" });
    await waitFor(() => expect((refreshButton as HTMLButtonElement).disabled).toBe(false));
    await user.click(refreshButton);

    await waitFor(() => expect(getAccountsSpy).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(getSelectableAccountsLocalFirstMock).toHaveBeenCalledTimes(2));
    const shellOptionLabels = Array.from((accountSelect as HTMLSelectElement).options)
      .map((option) => option.textContent);
    expect(shellOptionLabels).toEqual(expect.arrayContaining([
      expect.stringContaining("Express Refreshed"),
      expect.stringContaining("Express Newly Discovered"),
    ]));
    expect((accountSelect as HTMLSelectElement).value).toBe("88001");
    expect(router.state.location.search).toBe("?account=88001");
  });

  it("populates an empty shell dropdown after explicit provider discovery", async () => {
    Element.prototype.scrollIntoView = vi.fn();
    const user = userEvent.setup();
    const discoveredAccounts = [7101, 7102].map((id) => ({
      ...account(id, `Express ${id}`, "projectx", false),
      provider_data_stale: false,
      provider_sync_status: "provider_fresh" as const,
    }));
    getSelectableAccountsLocalFirstMock
      .mockResolvedValueOnce([])
      .mockResolvedValue(discoveredAccounts);
    getSelectableAccountsMock.mockResolvedValue(discoveredAccounts);
    vi.spyOn(accountsApi, "getAccounts")
      .mockResolvedValueOnce([])
      .mockResolvedValue(discoveredAccounts);
    const router = createMemoryRouter(
      [{
        path: "/",
        element: <AppShell />,
        children: [{ path: "health", element: <AccountRecords /> }],
      }],
      { initialEntries: ["/health"] },
    );

    render(<RouterProvider router={router} />);
    const accountSelect = await screen.findByRole("combobox", { name: "Active Account" });
    await screen.findByRole("option", { name: "No accounts" });
    expect((accountSelect as HTMLSelectElement).disabled).toBe(true);
    expect(getSelectableAccountsMock).not.toHaveBeenCalled();

    await user.click(screen.getByRole("button", { name: "Refresh Express Accounts" }));

    await waitFor(() => expect((accountSelect as HTMLSelectElement).disabled).toBe(false));
    expect(screen.getByRole("option", { name: /Express 7101/ })).not.toBeNull();
    expect(screen.getByRole("option", { name: /Express 7102/ })).not.toBeNull();
    expect((accountSelect as HTMLSelectElement).value).toBe("7101");
    expect(screen.getByText("2 connected accounts")).not.toBeNull();
  });

  it("replaces the local-first dropdown after provider success while preserving a Live CSV selection", async () => {
    Element.prototype.scrollIntoView = vi.fn();
    const live = {
      ...account(88001, "Live Selected", "csv_import", false),
      provider_sync_status: "not_applicable" as const,
    };
    const savedExpress = {
      ...account(7101, "Express Saved", "projectx", true),
      provider_data_stale: true,
      provider_sync_status: "cache_stale" as const,
      provider_last_successful_refresh_at: "2026-07-20T14:00:00Z",
    };
    const refreshedExpress = {
      ...savedExpress,
      name: "Express Refreshed",
      provider_name: "Express Refreshed",
      provider_data_stale: false,
      provider_sync_status: "provider_fresh" as const,
      provider_last_successful_refresh_at: "2026-07-29T15:00:00Z",
    };
    const discoveredExpress = {
      ...refreshedExpress,
      id: 7102,
      name: "Express Newly Discovered",
      provider_name: "Express Newly Discovered",
      is_main: false,
    };
    const refresh = deferred<AccountInfo[]>();
    getSelectableAccountsLocalFirstMock.mockResolvedValue([live, savedExpress]);
    getSelectableAccountsMock.mockReturnValue(refresh.promise);
    const router = createMemoryRouter(
      [
        {
          path: "/",
          element: <AppShell />,
          children: [{ index: true, element: <div>Account-aware content</div> }],
        },
      ],
      { initialEntries: ["/?account=7101"] },
    );

    render(<RouterProvider router={router} />);
    const accountSelect = await screen.findByRole("button", { name: /^Active Account:/ });
    await waitFor(() => expect(getSelectableAccountsMock).toHaveBeenCalledWith({ refreshProvider: true, bypassCache: true }));
    expect(screen.getByText(/Refreshing ProjectX accounts/)).not.toBeNull();

    fireEvent.click(accountSelect);
    fireEvent.click(screen.getByRole("button", { name: /^Live Selected/ }));
    await waitFor(() => expect((accountSelect as HTMLButtonElement).value).toBe("88001"));

    await act(async () => {
      refresh.resolve([live, refreshedExpress, discoveredExpress]);
      await refresh.promise;
    });

    fireEvent.click(accountSelect);
    expect(screen.queryByRole("button", { name: /^Express Saved/ })).toBeNull();
    expect(screen.getByRole("button", { name: /^Express Refreshed/ })).not.toBeNull();
    expect(screen.getByRole("button", { name: /^Express Newly Discovered/ })).not.toBeNull();
    expect((accountSelect as HTMLButtonElement).value).toBe("88001");
    expect(router.state.location.search).toBe("?account=88001");
    expect(screen.getByText(/ProjectX account data refreshed successfully/)).not.toBeNull();
  });

  it("surfaces an HTTP-200 provider authentication fallback while keeping cached rows usable", async () => {
    Element.prototype.scrollIntoView = vi.fn();
    const savedExpress = {
      ...account(7101, "Express Cached", "projectx", true),
      provider_data_stale: false,
      provider_sync_status: "cache_fresh" as const,
    };
    const fallbackExpress = {
      ...savedExpress,
      provider_sync_status: "cached_fallback" as const,
      provider_sync_error_code: "projectx_auth_failed",
      provider_sync_error_message: "ProjectX rejected the saved credential for this signed-in user.",
    };
    getSelectableAccountsLocalFirstMock.mockResolvedValue([savedExpress]);
    getSelectableAccountsMock.mockResolvedValue([fallbackExpress]);
    const router = createMemoryRouter(
      [{
        path: "/",
        element: <AppShell />,
        children: [{ index: true, element: <div>Account-aware content</div> }],
      }],
      { initialEntries: ["/?account=7101"] },
    );

    render(<RouterProvider router={router} />);

    expect((await screen.findByRole("alert")).textContent).toContain(
      "ProjectX rejected the saved credential for this signed-in user.",
    );
    expect(screen.getByRole("button", { name: /^Active Account: .*cached after refresh failure/ })).not.toBeNull();
    expect((screen.getByRole("button", { name: /^Active Account:/ }) as HTMLButtonElement).value).toBe("7101");
  });

  it("surfaces a structured configuration failure instead of swallowing the rejected refresh", async () => {
    Element.prototype.scrollIntoView = vi.fn();
    const savedExpress = account(7101, "Express Cached", "projectx", true);
    getSelectableAccountsLocalFirstMock.mockResolvedValue([savedExpress]);
    getSelectableAccountsMock.mockRejectedValue({
      detail: {
        code: "projectx_credentials_unavailable",
        message: "The saved ProjectX credential cannot be opened by this runtime.",
      },
    });
    const router = createMemoryRouter(
      [{
        path: "/",
        element: <AppShell />,
        children: [{ index: true, element: <div>Account-aware content</div> }],
      }],
      { initialEntries: ["/?account=7101"] },
    );

    render(<RouterProvider router={router} />);

    expect((await screen.findByRole("alert")).textContent).toContain(
      "The saved ProjectX credential cannot be opened by this runtime. Saved account data remains available.",
    );
    expect(screen.getByRole("button", { name: /Active Account: Express Cached/ })).not.toBeNull();
  });
});
