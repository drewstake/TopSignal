import { useCallback, useEffect, useRef, useState } from "react";

import { describeProviderRefreshException, summarizeAccountProviderSync } from "./accountProviderState";
import type { AccountInfo } from "./types";

const REFRESH_INTERVAL_MS = 5 * 60_000;

function refreshDueAt(accounts: readonly AccountInfo[]) {
  const deadlines = accounts.filter(account => account.trade_data_source === "projectx").map(account => {
    const confirmed = Date.parse(account.provider_last_successful_refresh_at ?? account.last_seen_at ?? "");
    if (!Number.isFinite(confirmed) || account.provider_data_stale || account.provider_sync_status === "cached_fallback") {
      return 0;
    }
    const staleAt = Date.parse(account.provider_data_stale_at ?? "");
    return Math.min(confirmed + REFRESH_INTERVAL_MS, Number.isFinite(staleAt) ? staleAt : Infinity);
  });
  return deadlines.length ? Math.min(...deadlines) : 0;
}

export function useAccountRefresh({
  accounts, enabled, automatic = true, fetchAccounts, setAccounts, beginRequest,
}: {
  accounts: readonly AccountInfo[];
  enabled: boolean;
  automatic?: boolean;
  fetchAccounts: (options: { refreshProvider: true; bypassCache: true }) => Promise<AccountInfo[]>;
  setAccounts: (accounts: AccountInfo[]) => void;
  beginRequest: () => () => boolean;
}) {
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const pending = useRef(false);
  const retryAt = useRef(0);
  const dueAt = refreshDueAt(accounts);

  const refresh = useCallback(async () => {
    if (!enabled || pending.current) return;
    const isCurrent = beginRequest();
    pending.current = true;
    setRefreshing(true);
    let nextAttempt = 0;
    try {
      const rows = await fetchAccounts({ refreshProvider: true, bypassCache: true });
      if (isCurrent()) {
        setAccounts(rows);
        const summary = summarizeAccountProviderSync(rows);
        setError(summary?.status === "cached_fallback"
          ? summary.errorMessage ?? "ProjectX account refresh failed."
          : null);
        // An omitted account or failed request must not create a tight retry loop.
        if (refreshDueAt(rows) <= Date.now()) nextAttempt = Date.now() + REFRESH_INTERVAL_MS;
      }
    } catch (cause) {
      if (isCurrent()) setError(describeProviderRefreshException(cause));
      nextAttempt = Date.now() + REFRESH_INTERVAL_MS;
    } finally {
      retryAt.current = nextAttempt;
      pending.current = false;
      setRefreshing(false);
    }
  }, [beginRequest, enabled, fetchAccounts, setAccounts]);

  useEffect(() => {
    if (!enabled || !automatic || refreshing) return;
    let timer: number | undefined;
    function check() {
      window.clearTimeout(timer);
      if (document.visibilityState === "hidden" || pending.current) return;
      const remaining = Math.max(dueAt, retryAt.current) - Date.now();
      if (remaining <= 0) void refresh();
      else timer = window.setTimeout(check, Math.min(remaining, REFRESH_INTERVAL_MS));
    }
    check();
    document.addEventListener("visibilitychange", check);
    window.addEventListener("focus", check);
    window.addEventListener("pageshow", check);
    return () => {
      window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", check);
      window.removeEventListener("focus", check);
      window.removeEventListener("pageshow", check);
    };
  }, [automatic, dueAt, enabled, refresh, refreshing]);

  return { refresh, refreshing, error };
}
