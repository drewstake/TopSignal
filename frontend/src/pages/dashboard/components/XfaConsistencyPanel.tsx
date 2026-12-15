import { useEffect, useState } from "react";
import { Badge } from "../../../components/ui/Badge";
import { Card, CardDescription, CardHeader, CardTitle } from "../../../components/ui/Card";
import { accountsApi } from "../../../lib/api";
import { useXfaPayoutDay, xfaPayoutDayKey } from "../../../lib/xfaPayoutDay";
import { getXfaSession } from "../../../lib/tradingDay";
import { ACCOUNT_TRADES_SYNCED_EVENT, type AccountTradesSyncedDetail } from "../../../lib/tradeSyncEvents";
import type { AccountInfo, AccountPnlCalendarDay } from "../../../lib/types";
import { formatCurrency, formatPercent, formatPnl } from "../../../utils/formatters";
import { getXfaConsistency, getXfaPayoutStatus, XFA_CONSISTENCY_PERCENT, XFA_REQUIRED_DAYS } from "../xfaConsistency";

function SessionRange({ range }: { range: ReturnType<typeof getXfaConsistency>["sessionRange"] }) {
  if (!range) return <span className="text-app-muted-text">Needs more trading days</span>;
  if (range.minNet === range.maxNet) return <>{formatCurrency(range.minNet)}</>;
  return <>{formatCurrency(range.minNet)} to {formatCurrency(range.maxNet)}</>;
}

type RowProps = {
  account: AccountInfo;
  storageKey: string;
  session: ReturnType<typeof getXfaSession>;
  reloadVersion: number;
};

function ConsistencyRow({ account, storageKey, session, reloadVersion }: RowProps) {
  const { tradingDay, sessionClosed, payoutDayLocked } = session;
  const payoutDay = useXfaPayoutDay(storageKey, tradingDay);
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

  const stats = Array.isArray(calendar) ? getXfaConsistency(calendar, payoutDay, tradingDay, sessionClosed) : null;
  const payout = stats && getXfaPayoutStatus(stats, account, payoutDayLocked);
  let shareLabel = "—";
  if (stats && stats.share !== null) {
    shareLabel = formatPercent(stats.share);
    if (stats.share !== XFA_CONSISTENCY_PERCENT && shareLabel === formatPercent(XFA_CONSISTENCY_PERCENT)) {
      shareLabel = `${stats.share < XFA_CONSISTENCY_PERCENT ? "<" : ">"}${XFA_CONSISTENCY_PERCENT}%`;
    }
  }
  return <tr className="border-t border-app-border align-top">
    <th scope="row" className="p-2 text-left font-medium">
      {account.name}
    </th>
    {stats && payout ? <>
      <td className="p-2">{formatPnl(stats.net)}</td>
      <td className="p-2">{stats.best === null ? "—" : formatPnl(stats.best)}</td>
      <td className="p-2">{shareLabel}</td>
      <td className="p-2"><SessionRange range={stats.sessionRange} /></td>
      <td className="p-2">{stats.lockedDays}{stats.openDay && <span className="block text-xs text-app-muted-text">+1 pending</span>}</td>
      <td className="p-2" aria-live="polite">
        <Badge variant={payout.label === "Likely eligible" ? "positive" : "warning"} className="whitespace-nowrap">
          {payout.label}
        </Badge>
        {payout.detail && <span className="mt-1 block text-xs text-app-muted-text">{payout.detail}</span>}
      </td>
    </> : <td colSpan={6} className="p-2 text-app-muted-text" role="status">
      {calendar === "error" ? "Trade history unavailable." : "Loading trade history…"}
    </td>}
  </tr>;
}

export function XfaConsistencyPanel({ account, reloadVersion }: { account: AccountInfo; reloadVersion: number }) {
  const [session, setSession] = useState(() => getXfaSession(Date.now()));
  useEffect(() => {
    const sync = () => setSession(getXfaSession(Date.now()));
    const timer = window.setTimeout(sync, Math.max(0, session.nextChangeAt - Date.now()));
    document.addEventListener("visibilitychange", sync);
    return () => {
      window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", sync);
    };
  }, [session]);
  const storageKey = xfaPayoutDayKey(account.id);
  return <Card aria-label="XFA consistency">
    <CardHeader>
      <CardTitle>XFA consistency</CardTitle>
      <CardDescription>Trade at least {XFA_REQUIRED_DAYS} days and keep your best day at or below {XFA_CONSISTENCY_PERCENT}% of net profit. The range targets under {XFA_CONSISTENCY_PERCENT}% and updates with locked days at 4:10 p.m. ET. Topstep confirms payout eligibility.</CardDescription>
    </CardHeader>
    <div className="overflow-x-auto"><table className="w-full text-left text-sm tabular-nums">
      <thead className="text-app-muted-text"><tr>{["Account", "Net profit", "Best day", "Best day share", "Session net range", "Locked days", "Payout eligibility"].map(label =>
        <th scope="col" className="p-2" key={label}>{label}</th>)}</tr></thead>
      <tbody>
        <ConsistencyRow key={storageKey} account={account} storageKey={storageKey} session={session} reloadVersion={reloadVersion} />
      </tbody>
    </table></div>
  </Card>;
}
