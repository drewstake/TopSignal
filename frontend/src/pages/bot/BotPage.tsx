import { memo, useCallback, useEffect, useMemo, useState } from "react";
import { useOutletContext, useSearchParams } from "react-router-dom";
import type { AppShellOutletContext } from "../../app/AppShell";
import { useDemoMode } from "../../lib/demoMode";
import { getBotProviderAccountId } from "./botAccountIsolation";
import { AccountEmergency, type EmergencyState } from "./AccountEmergency";
import { Button } from "../../components/ui/Button";
import { BotLogsPanel } from "./BotLogsPanel";
import { BotSignalChart } from "./BotSignalChart";
import { ProjectXSignalChart } from "./ProjectXSignalChart";
import { OrderBookPanel } from "./OrderBookPanel";
import { OrderBookStore } from "./orderBook";
import { TopBotBiasStrip } from "./TopBotBiasStrip";
import { SessionOrderFlowPanel } from "./SessionOrderFlowPanel";
import { TopBotActivity, TopBotEvaluation, TopBotThinking } from "./TopBotEvaluation";
import { TopBotPosition } from "./TopBotPosition";
import { BotRunControl, TopBotStrategyPanel } from "./TopBotStrategyPanel";
import { TopBotEdgePanel } from "./TopBotEdgePanel";
import { BlockedTradesPanel } from "./BlockedTradesPanel";
import { WallSetupHistory } from "./WallSetupHistory";
import { OrderflowSettings } from "./OrderflowSettings";
import { useImbalanceReport } from "./imbalanceReport";
import { TopBotLiveImbalance } from "./TopBotLiveImbalance";
import { useTopBotMonitor } from "./useTopBotMonitor";
import { usePageVisibility } from "./usePageVisibility";
import { latestBotRun } from "./botRunPresentation";
import { decisionIsStale, latestDecision, priceLabel, timeLabel } from "./topBotPresentation";
import type { BotMarketSnapshot } from "./botMarketContext";
import type { BotChartMarket } from "./botChartData";
import "./TopBotDashboard.css";

const SignalChart = memo(BotSignalChart);
const MarketChart = memo(ProjectXSignalChart);
const Depth = memo(OrderBookPanel);
const dotColors = { green: "bg-emerald-400", yellow: "bg-amber-400", red: "bg-red-400" };

export function BotPage() {
  const { accounts, accountsLoading, accountsError, selectedAccountId } = useOutletContext<AppShellOutletContext>();
  const { enabled: demoMode } = useDemoMode();
  const accountId = getBotProviderAccountId(accounts.find(account => account.id === selectedAccountId) ?? null);
  const [searchParams, setSearchParams] = useSearchParams();
  const logsSelected = searchParams.get("view") === "logs";
  const [emergencies, setEmergencies] = useState<Record<number, EmergencyState>>({});
  const emergencyId = demoMode || accountsLoading || accountsError ? null : accountId;
  const emergency = emergencyId !== null ? emergencies[emergencyId] : undefined;
  return <div className="space-y-4">
    <div className="page-bar">{!logsSelected && <h1 className="text-2xl font-semibold">TopBot</h1>}
    <nav aria-label="Bot views" className="ml-auto flex gap-2">
      {(["overview", "logs"] as const).map(view => <Button key={view}
        variant={logsSelected === (view === "logs") ? "secondary" : "ghost"}
        aria-current={logsSelected === (view === "logs") ? "page" : undefined}
        onClick={() => {
          const next = new URLSearchParams(searchParams);
          if (view === "logs") next.set("view", "logs");
          else next.delete("view");
          setSearchParams(next);
        }}>{view === "logs" ? "Logs" : "Overview"}</Button>)}
    </nav>
    {emergencyId !== null && <AccountEmergency key={emergencyId} accountId={emergencyId} state={emergency}
      onChange={next => setEmergencies(current => ({ ...current, [emergencyId]: next }))} />}
    </div>
    {logsSelected
      ? <BotLogsPanel accountId={accountsLoading || accountsError ? null : accountId} demoMode={demoMode} />
      : <TopBotDashboard key={`${accountId}:${demoMode}:${accountsLoading}:${Boolean(accountsError)}`}
          accountId={accountId} pending={accountsLoading} unavailable={Boolean(accountsError)} demoMode={demoMode}
          emergency={emergency} />}
  </div>;
}

function TopBotDashboard({ accountId, pending, unavailable, demoMode, emergency }: {
  accountId: number | null; pending: boolean; unavailable: boolean; demoMode: boolean;
  emergency?: EmergencyState;
}) {
  const monitor = useTopBotMonitor(accountId, pending, unavailable, demoMode);
  const { refreshStatus } = monitor;
  useEffect(() => {
    if (emergency && emergency.phase !== "pending") refreshStatus();
  }, [emergency, refreshStatus]);
  const reportAccount = demoMode || pending || unavailable ? null : accountId;
  const edge = useImbalanceReport(reportAccount);
  const [resolvedMarket, setResolvedMarket] = useState<BotChartMarket | null>(null);
  const [snapshot, setSnapshot] = useState<BotMarketSnapshot | null>(null);
  const [now, setNow] = useState(Date.now);
  const visible = usePageVisibility();
  useEffect(() => {
    if (!visible) return;
    const timer = setInterval(() => setNow(Date.now()), 15_000);
    return () => clearInterval(timer);
  }, [visible]);
  const onMarketResolved = useCallback((market: BotChartMarket | null) => {
    setResolvedMarket(market); setSnapshot(null);
  }, []);
  const market = monitor.bot ?? resolvedMarket;
  const depthContract = demoMode || pending || unavailable ? null : market?.contract_id;
  // Reset buffered depth when the authenticated account scope changes.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  const depthStore = useMemo(() => new OrderBookStore(depthContract, "all", 100), [depthContract, monitor.scope]);
  const matchingSnapshot = market && snapshot?.contractKey.split(":")[0] === market.contract_id ? snapshot : null;
  const strategyActivity = monitor.bot?.strategy_params?.revision === "custom_unconfigured" ? null : monitor.activity;
  const strategyUnconfigured = monitor.status.label === "Inactive · strategy not configured";
  const run = latestBotRun(monitor.activity);
  const decision = latestDecision(strategyActivity);
  const asOf = Math.max(now, Date.parse(monitor.updatedAt ?? "") || 0);
  const stale = decision && strategyActivity && (monitor.error || decisionIsStale(decision, strategyActivity, asOf));
  const mode = run?.status === "running" ? (run.dry_run ? "dry_run" : "live") : monitor.bot?.execution_mode;
  let modeLabel = "Unknown";
  if (demoMode) modeLabel = "Demo";
  else if (mode === "live") modeLabel = "Live · practice";
  else if (mode === "dry_run") modeLabel = "Dry run";
  else if (!monitor.bot && monitor.updatedAt && !monitor.error) modeLabel = "Monitor only";

  const guard = monitor.activity?.profit_guard;
  const guardAge = asOf - Date.parse(guard?.observed_at ?? "");
  const wall = monitor.bot?.strategy_params?.revision === "qqq_wall_reclaim_v2";
  const lossStop = wall && guard?.trigger === "daily_loss_limit_reached"
    ? `${guard.trigger_loss_config_id != null ? "TopBot" : "Account"} daily loss stop triggered. Entries paused until 6 p.m. New York.`
    : null;
  const positionPausesEntries = visible && monitor.status.color === "green" && run?.status === "running" && !run.dry_run
    && guard?.available && !guard.error && !guard.trigger && guard.has_open_position && guardAge >= 0 && guardAge <= 30_000;
  const submissionWarning = monitor.activity?.submission_warning;
  const review = monitor.activity?.practice_review;
  const scheduled = monitor.status.color === "green" && run?.status === "running" && !run.dry_run
    && review?.approved && Boolean(review.session_ends?.length);
  const waitingForSession = scheduled && !review.session_verified;
  const decisionOverdue = run?.status === "running" && stale && !positionPausesEntries && !waitingForSession;
  let waiting = "No decision recorded.";
  if (strategyUnconfigured) waiting = "Waiting for entry, exit and risk rules.";
  else if (monitor.error) waiting = monitor.updatedAt ? "Showing the last confirmed account state." : "Waiting for an account status update.";
  else if (waitingForSession) waiting = "Waiting for the next approved entry window and account checks.";
  else if (monitor.status.color === "green") waiting = "Waiting for the first recorded evaluation.";
  return <div className="topbot-dashboard" aria-label="Bot workspace">
    <header className="glance-panel">
      <dl className="glance-metrics">
        <div><dt>Account</dt><dd>{accountId ?? "None selected"}</dd></div>
        <div><dt>{monitor.error && monitor.bot ? "Last known mode" : "Execution mode"}</dt><dd>{modeLabel}</dd></div>
        <div><dt>Bot status</dt><dd role="status" title={monitor.status.label}>
          <span aria-hidden="true" className={`mr-2 inline-block h-2 w-2 rounded-full ${dotColors[monitor.status.color]}`} />
          {monitor.status.color === "green" && !scheduled ? "Running" : monitor.status.label}
        </dd></div>
        <TopBotPosition key={market?.contract_id} accountId={reportAccount} contractId={market?.contract_id} demoMode={demoMode} />
      </dl>
      <div className="glance-action">
        <div className="glance-decision min-w-0 flex-1 break-words text-sm">
          {positionPausesEntries && <p>Entry evaluations paused while the account has an open position.</p>}
          <p>{decision ? <>
            <span className={decisionOverdue ? "text-app-warning" : "text-app-muted"}>
              {monitor.error ? "Last known decision" : decisionOverdue ? "Decision update overdue" : "Last recorded decision"} · {timeLabel(decision.created_at)}
            </span><br/>
            <strong>{decision.action === "HOLD" ? "Hold" : decision.action}</strong> · {decision.reason}
          </> : waiting}</p>
        </div>
        <BotRunControl accountId={reportAccount} stopId={monitor.stopId}
          configId={monitor.bot?.id} review={monitor.activity?.practice_review}
          resumeAfterDeployment={monitor.bot?.strategy_params?.practice_auto_resume === true}
          startBlock={emergency && emergency.phase !== "confirmed" ? "Emergency flatten pending or unconfirmed." : monitor.startBlock}
          demoMode={demoMode} onChanged={monitor.refreshStatus} />
      </div>
      {guard && (guard.trigger || guard.error || !guard.available) && <p role="alert" className="glance-warning">Daily trading guard · {guard.message || guard.error || lossStop || guard.trigger?.replaceAll("_", " ") || "Unavailable"}</p>}
      {wall && guard?.available && !guard.trigger && !guard.error && !monitor.error && guardAge >= 0 && guardAge <= 30_000
        && guard.loss_config_id === monitor.bot?.id && typeof guard.loss_pnl === "number" &&
        <p className="topbot-muted">TopBot daily P&amp;L {guard.loss_pnl < 0 ? "−" : "+"}${priceLabel(Math.abs(guard.loss_pnl))} · Loss limit ${guard.loss_limit ?? 500} · Only trades opened by this bot count.</p>}
      {submissionWarning && <p className="glance-warning" role="alert">
        {monitor.error ? `Last checked ${timeLabel(monitor.updatedAt)} · ` : ""}{submissionWarning}
      </p>}
    </header>
    <div className="bot-live-workspace">
      <section className="topbot-chart-shell" aria-label="Live market chart">
        {monitor.bot ? <SignalChart key={monitor.bot.id} monitorOnly bot={monitor.bot} authenticatedCacheScope={monitor.scope}
          monitorDecision={monitor.status.color === "green" && !stale && !waitingForSession ? decision : null}
          activity={monitor.activity} lastEvaluation={null} refreshToken={0} onMarketData={setSnapshot} />
          : <MarketChart monitorOnly enabled={!demoMode} onMarketData={setSnapshot} onMarketResolved={onMarketResolved} />}
      </section>
      <TopBotActivity activity={monitor.activity} />
    </div>
    <div className="bot-inspection">
      <section aria-labelledby="bot-order-flow">
        <h2 id="bot-order-flow">Order flow</h2>
        <aside className="topbot-book-shell"><Depth key={`${monitor.scope}:${depthContract}`} contractId={depthContract} symbol={market?.symbol} demoMode={demoMode} sharedStore={depthStore} /></aside>
        <SessionOrderFlowPanel accountId={accountId} contractId={market?.contract_id ?? null} scope={monitor.scope}
          enabled={!demoMode && !pending && !unavailable} />
        <TopBotBiasStrip key={`${market?.contract_id ?? "pending"}:${demoMode}`} market={market} demoMode={demoMode} />
        <TopBotThinking snapshot={matchingSnapshot} now={now}
          liveImbalance={monitor.bot?.strategy_params?.revision === "dom_contrarian_v1" && <TopBotLiveImbalance
            key={`${accountId}:${monitor.bot.id}:${monitor.bot.contract_id}`} contractId={monitor.bot.contract_id}
            threshold={monitor.bot.strategy_params.imbalance_threshold ?? .1}
            entryThreshold={monitor.bot.strategy_params.entry_imbalance_threshold}
            requiredSeconds={monitor.bot.strategy_params.persistence_seconds ?? 30}
            following={monitor.bot.strategy_params.imbalance_direction === "following"}
            monitor={monitor}
            enabled={!demoMode && !pending && !unavailable && accountId != null} />} />
      </section>
      <section aria-labelledby="bot-strategy-settings">
        <h2 id="bot-strategy-settings">Strategy settings</h2>
        {reportAccount != null && monitor.bot?.account_id === reportAccount &&
          ["dom_contrarian_v1", "qqq_wall_reclaim_v2"].includes(monitor.bot.strategy_params?.revision ?? "") &&
          <OrderflowSettings key={`${monitor.bot.id}:${monitor.bot.strategy_params.revision}`} bot={monitor.bot} onChanged={monitor.refreshStatus} />}
        <TopBotStrategyPanel accountId={accountId} bot={monitor.bot} versionLabels={edge.data?.version_labels} demoMode={demoMode || pending || unavailable} />
      </section>
      <section aria-labelledby="bot-evaluation-history">
        <h2 id="bot-evaluation-history">Evaluation history</h2>
        {reportAccount != null && monitor.bot?.account_id === reportAccount && monitor.bot.strategy_params?.revision === "qqq_wall_reclaim_v2" &&
          <WallSetupHistory key={`${reportAccount}:${monitor.bot.id}`} account={reportAccount} config={monitor.bot.id} />}
        <TopBotEvaluation activity={strategyActivity} now={asOf} positionPausesEntries={Boolean(positionPausesEntries)} failed={Boolean(monitor.error)} strategyUnconfigured={strategyUnconfigured} />
        {reportAccount != null && <TopBotEdgePanel state={edge} now={now} />}
        {reportAccount != null && monitor.bot?.account_id === reportAccount && monitor.bot.strategy_params?.revision === "dom_contrarian_v1" &&
          <BlockedTradesPanel key={monitor.bot.id} account={reportAccount} config={monitor.bot.id} />}
      </section>
    </div>
  </div>;
}
