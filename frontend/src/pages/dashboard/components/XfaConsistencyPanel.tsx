import { useEffect, useState } from "react";
import { Card, CardDescription, CardHeader, CardTitle } from "../../../components/ui/Card";
import { accountsApi } from "../../../lib/api";
import { useXfaPayoutDay, xfaPayoutDayKey } from "../../../lib/xfaPayoutDay";
import { getTradingDayRange, tradingDayKey } from "../../../lib/tradingDay";
import { ACCOUNT_TRADES_SYNCED_EVENT, type AccountTradesSyncedDetail } from "../../../lib/tradeSyncEvents";
import type { AccountInfo, AccountPnlCalendarDay } from "../../../lib/types";
import { formatCurrency, formatPercent, formatPnl } from "../../../utils/formatters";
import { getXfaConsistency, XFA_CONSISTENCY_PERCENT, XFA_REQUIRED_DAYS } from "../xfaConsistency";

function SessionLimit({ sessionLimit: limit, openDay }: Pick<ReturnType<typeof getXfaConsistency>, "sessionLimit" | "openDay">) {
  if (!limit) return <span className="text-app-muted-text">Needs more trading days</span>;
  return <>
    {formatCurrency(limit.maxNet)}
    {limit.maxNetBelow === null
      ? <span className="block text-xs text-app-muted-text">Exactly {XFA_CONSISTENCY_PERCENT}% only</span>
      : limit.maxNetBelow < limit.maxNet && <span className="block text-xs text-app-muted-text">
        {formatCurrency(limit.maxNetBelow)} for &lt;{XFA_CONSISTENCY_PERCENT}%
      </span>}
    {openDay && <span className="block text-xs text-app-muted-text">
      {formatCurrency(Math.abs(limit.room))} {limit.room < 0 ? "over max" : "left this session"}
    </span>}
  </>;
}

type RowProps = {
  account: AccountInfo;
  storageKey: string;
  tradingDay: string;
  sessionClosed: boolean;
  reloadVersion: number;
};

function ConsistencyRow({ account, storageKey, tradingDay, sessionClosed, reloadVersion }: RowProps) {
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
    </th>
    {stats ? <>
      <td className="p-2">{formatPnl(stats.net)}</td>
      <td className="p-2">{stats.best === null ? "—" : formatPnl(stats.best)}</td>
      <td className="p-2">{shareLabel}</td>
      <td className="p-2">{stats.remaining === null ? "—" : formatCurrency(stats.remaining)}</td>
      <td className="p-2"><SessionLimit sessionLimit={stats.sessionLimit} openDay={stats.openDay} /></td>
      <td className="p-2">{stats.lockedDays}{stats.openDay && <span className="block text-xs text-app-muted-text">+1 pending</span>}</td>
    </> : <td colSpan={6} className="p-2 text-app-muted-text" role="status">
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
      <CardDescription>Trade at least {XFA_REQUIRED_DAYS} days and keep the best day at or below {XFA_CONSISTENCY_PERCENT}% of net profit. Additional net needed uses your current best day. Max session net is the ceiling for the whole trading day. After the 4 p.m. CT lock, it applies to the next session.</CardDescription>
    </CardHeader>
    <div className="overflow-x-auto"><table className="w-full text-left text-sm tabular-nums">
      <thead className="text-app-muted-text"><tr>{["Account", "Net profit", "Best day", "Best day share", "Additional net needed", "Max session net", "Locked days"].map(label =>
        <th scope="col" className="p-2" key={label}>{label}</th>)}</tr></thead>
      <tbody>{accounts.map(account => {
        const storageKey = xfaPayoutDayKey(account.id);
        return <ConsistencyRow key={storageKey} account={account} storageKey={storageKey}
          tradingDay={day} sessionClosed={sessionClosed} reloadVersion={reloadVersion} />;
      })}</tbody>
    </table></div>
  </Card>;
}
