import { useEffect, useState } from "react";
import { Card, CardDescription, CardHeader, CardTitle } from "../../../components/ui/Card";
import { Input } from "../../../components/ui/Input";
import { accountsApi } from "../../../lib/api";
import { getScopedStorageKey } from "../../../lib/storageScope";
import { getTradingDayRange, tradingDayKey } from "../../../lib/tradingDay";
import { ACCOUNT_TRADES_SYNCED_EVENT, type AccountTradesSyncedDetail } from "../../../lib/tradeSyncEvents";
import type { AccountInfo, AccountPnlCalendarDay } from "../../../lib/types";
import { formatCurrency, formatPercent, formatPnl } from "../../../utils/formatters";
import { getXfaConsistency, XFA_CONSISTENCY_PERCENT, XFA_REQUIRED_DAYS } from "../xfaConsistency";

function readPayoutDay(key: string, today: string) {
  try {
    const value = localStorage.getItem(key) ?? "";
    return /^\d{4}-\d\d-\d\d$/.test(value) && value <= today ? value : "";
  } catch {
    return "";
  }
}

type RowProps = {
  account: AccountInfo;
  storageKey: string;
  tradingDay: string;
  sessionClosed: boolean;
  reloadVersion: number;
};

function ConsistencyRow({ account, storageKey, tradingDay, sessionClosed, reloadVersion }: RowProps) {
  const [payoutDay, setPayoutDay] = useState(() => readPayoutDay(storageKey, tradingDay));
  const [saveError, setSaveError] = useState(false);
  const [calendar, setCalendar] = useState<AccountPnlCalendarDay[] | "error" | null>(null);
  useEffect(() => {
    let generation = 0;
    async function load() {
      const request = ++generation;
      try {
        const days = await accountsApi.getPnlCalendar(account.id, { all_time: true });
        if (request === generation) setCalendar(days);
      } catch {
        if (request === generation) setCalendar("error");
      }
    }
    function onSync(event: Event) {
      const detail = (event as CustomEvent<AccountTradesSyncedDetail>).detail;
      if (detail?.accountId === account.id && !detail.error && detail.insertedCount > 0) void load();
    }
    void load();
    window.addEventListener(ACCOUNT_TRADES_SYNCED_EVENT, onSync);
    return () => {
      generation++;
      window.removeEventListener(ACCOUNT_TRADES_SYNCED_EVENT, onSync);
    };
  }, [account.id, account.last_trade_at, tradingDay, reloadVersion]);

  useEffect(() => {
    function onStorage(event: StorageEvent) {
      if (event.key === storageKey || event.key === null) {
        setPayoutDay(readPayoutDay(storageKey, tradingDay));
        setSaveError(false);
      }
    }
    window.addEventListener("storage", onStorage);
    return () => window.removeEventListener("storage", onStorage);
  }, [storageKey, tradingDay]);

  function changePayoutDay(value: string) {
    setPayoutDay(value);
    try {
      if (value) localStorage.setItem(storageKey, value);
      else localStorage.removeItem(storageKey);
      setSaveError(false);
    } catch {
      setSaveError(true);
    }
  }

  const stats = Array.isArray(calendar) ? getXfaConsistency(calendar, payoutDay, tradingDay, sessionClosed) : null;
  let shareLabel = "—";
  if (stats && stats.share !== null) {
    shareLabel = formatPercent(stats.share);
    if (stats.share > XFA_CONSISTENCY_PERCENT && shareLabel === formatPercent(XFA_CONSISTENCY_PERCENT)) {
      shareLabel = `>${XFA_CONSISTENCY_PERCENT}%`;
    }
  }
  return <tr className="border-t border-app-border align-top">
    <th scope="row" className="p-2 text-left font-medium">
      {account.name}
      <details className="mt-1 text-xs font-normal text-app-muted-text">
        <summary className="cursor-pointer">{payoutDay ? `After ${payoutDay}` : "All recorded days"}</summary>
        <label className="mt-2 block">Last payout request day
          <Input type="date" aria-label={`Last payout request day for ${account.name}`} max={tradingDay}
            value={payoutDay} onChange={event => { if (event.target.validity.valid) changePayoutDay(event.target.value); }} />
        </label>
        {saveError && <span role="status">Date applies to this view only. Browser storage is unavailable.</span>}
      </details>
    </th>
    {stats ? <>
      <td className="p-2">{formatPnl(stats.net)}</td>
      <td className="p-2">{stats.best === null ? "—" : formatPnl(stats.best)}</td>
      <td className="p-2">{shareLabel}</td>
      <td className="p-2">{stats.remaining === null ? "—" : formatCurrency(stats.remaining)}</td>
      <td className="p-2">{stats.lockedDays}{stats.openDay && <span className="block text-xs text-app-muted-text">+1 pending</span>}</td>
    </> : <td colSpan={5} className="p-2 text-app-muted-text" role="status">
      {calendar === "error" ? "Trade history unavailable." : "Loading trade history…"}
    </td>}
  </tr>;
}

export function XfaConsistencyPanel({ accounts, reloadVersion }: { accounts: AccountInfo[]; reloadVersion: number }) {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 60_000);
    return () => window.clearInterval(timer);
  }, []);
  const day = tradingDayKey(new Date(now));
  const sessionClosed = now > Date.parse(getTradingDayRange(day)!.end);
  return <Card aria-label="XFA consistency">
    <CardHeader>
      <CardTitle>XFA consistency</CardTitle>
      <CardDescription>Trade at least {XFA_REQUIRED_DAYS} days and keep the best day at or below {XFA_CONSISTENCY_PERCENT}% of net profit. The amount still needed uses your current best day. The open session locks at 4 p.m. CT.</CardDescription>
      <CardDescription>After a payout request, open the period under the account name and set the request day. The next trading day starts a new cycle.</CardDescription>
    </CardHeader>
    <div className="overflow-x-auto"><table className="w-full text-left text-sm tabular-nums">
      <thead className="text-app-muted-text"><tr>{["Account / period", "Net profit", "Best day", "Best day share", "Additional net needed", "Locked days"].map(label =>
        <th scope="col" className="p-2" key={label}>{label}</th>)}</tr></thead>
      <tbody>{accounts.map(account => {
        const storageKey = getScopedStorageKey(`topsignal.xfa.lastPayoutDay.${account.id}`);
        return <ConsistencyRow key={storageKey} account={account} storageKey={storageKey}
          tradingDay={day} sessionClosed={sessionClosed} reloadVersion={reloadVersion} />;
      })}</tbody>
    </table></div>
  </Card>;
}
