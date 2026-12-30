import { useEffect, useRef, useState } from "react";
import { botsApi } from "../../lib/api";
import type { BotActivity, BotConfig } from "../../lib/types";
import { PracticeReview, PracticeSchedule } from "./PracticeReview";
import { easternTime, lastWallEntry } from "./topBotPresentation";
import { boundedBotRequest } from "./botPageRequests";
import { usePageVisibility } from "./usePageVisibility";
import { TopBotAuditTrail } from "./TopBotAuditTrail";
import { savedVersionLabel } from "./imbalanceReport";
import { TopBotExecutionEvidence, type ExecutionEvidence, type ExcursionCoverage, type RecordingEvidence } from "./TopBotExecutionEvidence";

type RunnerTrade = {
  entry_id: number; side: string; stats_status: string; entry_at?: string; exit_at?: string;
  net_pnl_usd?: number; fees_usd?: number; hold_seconds?: number; mfe_points?: number; mae_points?: number;
  giveback_points?: number; plus_10?: number; plus_25?: number; minus_10?: number;
  confirmed_stop?: number; management_status?: string; exit_reason?: string;
  execution?: ExecutionEvidence; coverage?: ExcursionCoverage;
  strategy_class?: string; classification_basis?: string; strategy_version_id?: string;
  attempt_status?: string; display_status?: { kind: string; label: string; reason: string | null };
};
export type FutureExitSettings = { exit_mode: "fixed" | "trailing"; take_profit_points: number | null; initial_stop_points: number;
  trading_start_time?: string; trading_end_time?: string; protected_position_cutoff?: string | null;
  reviewed_entry_cutoff?: string | null;
  trail_activation_points: number | null; trail_points: number | null; persistent: boolean; fixed_bracket_session: string | null;
  bot_enabled: boolean; source: string };
export type OpenTradeProtection = { entry_id: number; side?: string; exit_mode?: string; take_profit_points?: number | null;
  initial_stop_points?: number; confirmed_stop?: number | null; confirmed_target?: number | null; exit_deadline?: string | null };
export type TopBotStatistics = {
  depth?: { ready: boolean; reason: string; bid_total?: number; ask_total?: number; imbalance?: number; persistence_seconds?: number; evidence?: RecordingEvidence } | null;
  scope: string; items: RunnerTrade[]; closed_trades: number; wins: number; losses: number; net_pnl_usd: number;
  winner_hold_mean_seconds: number | null; winner_hold_median_seconds: number | null;
  loser_hold_mean_seconds: number | null; loser_hold_median_seconds: number | null;
  account_id?: number;
  exit_settings?: { future_entries: FutureExitSettings | null; open_trades: OpenTradeProtection[]; as_of: string };
};
function futureLabel(future: FutureExitSettings) {
  return future.exit_mode === "fixed"
    ? `Fixed stop ${future.initial_stop_points} pts · Take-profit ${future.take_profit_points} pts · No trailing${future.persistent || !future.fixed_bracket_session ? "" : ` · Session ${future.fixed_bracket_session} only`}`
    : `Initial stop ${future.initial_stop_points} pts · Trail ${future.trail_points} pts after +${future.trail_activation_points} · No fixed trade target`;
}
function cutoffTime(value?: string | null) {
  if (!value || !Number.isFinite(Date.parse(value))) return null;
  return easternTime(Date.parse(value));
}
function protectionLabel(trade: OpenTradeProtection) {
  const saved = trade.exit_mode === "fixed" ? `fixed take-profit ${trade.take_profit_points ?? "—"} / stop ${trade.initial_stop_points ?? "—"} pts`
    : `trailing, initial stop ${trade.initial_stop_points ?? "—"} pts`;
  const broker = [trade.confirmed_stop != null ? `stop ${trade.confirmed_stop}` : null, trade.confirmed_target != null ? `target ${trade.confirmed_target}` : null].filter(Boolean).join(", ");
  const deadline = cutoffTime(trade.exit_deadline);
  return `Open entry ${trade.entry_id}: saved ${saved}${broker ? ` · broker-confirmed ${broker}` : " · broker prices not yet confirmed"}` +
    (deadline ? ` · Scheduled close ${deadline}` : "");
}
const duration = (value: number | null | undefined) => value == null ? "—" : `${(value / 60).toFixed(1)}m`;
const number = (value: number | undefined) => value == null ? "—" : value.toFixed(2);

type RunProps = {
  resumeAfterDeployment?: boolean;
  configId?: number; review?: BotActivity["practice_review"];
  accountId: number | null; stopId: number | null; startBlock: string | null;
  demoMode: boolean; onChanged: (confirmedStopId?: number | null) => void;
};

export function BotRunControl({ accountId, configId, review, stopId, startBlock, demoMode, onChanged, resumeAfterDeployment }: RunProps) {
  const [actionError, setActionError] = useState<string | null>(null);
  const [pending, setPending] = useState<"start" | "stop" | "review" | null>(null);
  const action = useRef(0);
  // The worker can commit a run before its initial evaluation returns. Once
  // polling sees it, Stop must remain usable even if Start is still pending.
  const busy = pending === "stop" || (pending !== null && stopId == null);
  const reviewing = stopId == null && !demoMode && accountId != null && configId != null && review;
  const disabled = busy || accountId == null || demoMode || (stopId == null && (startBlock !== null || review?.approved === false));
  async function changeReview(body: Parameters<typeof botsApi.reviewTopBot>[1]) {
    if (!reviewing || accountId == null || busy || (body.action === "approve" && startBlock)) return;
    const current = ++action.current;
    setPending("review"); setActionError(null);
    try {
      const result = await botsApi.reviewTopBot(accountId, body);
      if (result.account_id !== accountId || result.config_id !== configId || result.approved !== (body.action === "approve")) {
        throw new Error("Practice review could not be confirmed.");
      }
    } catch (error) {
      if (current === action.current) setActionError(error instanceof Error ? error.message : "Practice review failed.");
    } finally {
      if (current === action.current) { setPending(null); onChanged(); }
    }
  }
  async function act() {
    if (accountId == null || disabled) return;
    const current = ++action.current;
    setPending(stopId == null ? "start" : "stop"); setActionError(null);
    try {
      if (stopId != null) {
        const run = await botsApi.stop(stopId);
        if (!run || run.account_id !== accountId || run.bot_config_id !== stopId
          || !["stopped", "blocked", "error"].includes(run.status)) {
          throw new Error("The server did not confirm the stop. Checking bot status.");
        }
        onChanged(null);
      } else {
        const { config, run } = review?.approved && review.session_ends?.length
          ? await botsApi.startTopBot(accountId, false, review.version)
          : await botsApi.startTopBot(accountId, false);
        if (current !== action.current) return;
        if (!config?.enabled || config.account_id !== accountId || run?.account_id !== accountId
          || run.bot_config_id !== config.id || run.status !== "running" || run.dry_run !== false) {
          throw new Error("The server did not confirm a running practice bot. Checking bot status.");
        }
        onChanged(config.id);
      }
    } catch (error) {
      if (current !== action.current) return;
      setActionError(error instanceof Error ? error.message : "Practice action failed");
      // A lost response does not tell us whether the server committed the action.
      onChanged();
    } finally { if (current === action.current) setPending(null); }
  }
  const controlNote = demoMode ? "Demo mode is read only." : accountId == null ? "A connected ProjectX account is required."
    : stopId != null ? "Stopping entries keeps protection and position management active." : startBlock;
  return <div className="bot-run-control">
    {(!reviewing || review.approved) && <button className="topbot-run-button" disabled={disabled}
      title={controlNote ?? undefined}
      aria-description={controlNote ?? undefined}
      onClick={() => void act()}>{busy ? "Updating…" : stopId != null ? "Stop new entries" : "Start practice bot"}</button>}
    {stopId != null && review && <PracticeSchedule review={review} />}
    {reviewing && <PracticeReview key={`${accountId}:${configId}:${review.version}:${review.expires_at}:${review.session_ends}`}
      accountId={accountId} configId={configId} review={review} busy={busy} blocked={startBlock !== null}
      resumeAfterDeployment={resumeAfterDeployment}
      onChange={changeReview} />}
    {controlNote && disabled && !busy && <small>{controlNote}</small>}
    {actionError && <p role="alert" className="text-sm text-app-negative">{actionError}</p>}
  </div>;
}

export function TopBotStrategyPanel({ accountId, bot, demoMode, versionLabels }: {
  accountId: number | null; bot: BotConfig | null; demoMode: boolean; versionLabels?: Record<string, string>;
}) {
  const [report, setReport] = useState<{ version: string; data: TopBotStatistics } | null>(null);
  const version = `${accountId}:${bot?.id}:${bot?.updated_at}`;
  const stats = report?.version === version ? report.data : null;
  const [error, setError] = useState<string | null>(null);
  const visible = usePageVisibility();
  const future = stats?.exit_settings?.future_entries ?? null;
  const positionCutoff = cutoffTime(future?.protected_position_cutoff);
  const fixed = future?.exit_mode === "fixed";
  const persistentFixed = Boolean(future?.persistent);
  const following = bot?.strategy_params?.imbalance_direction === "following";
  const reclaim = bot?.strategy_params?.revision === "qqq_wall_reclaim_v2";
  const dailyLimit = bot?.strategy_params?.daily_pnl_limit ?? 500;
  useEffect(() => {
    if (accountId == null || demoMode || !visible) return;
    let controller: AbortController;
    let disposed = false;
    let timer: ReturnType<typeof setTimeout>;
    async function poll() {
      controller = new AbortController();
      try {
        const result = await boundedBotRequest(botsApi.getTopBotStatistics(accountId!, { signal: controller.signal }),
          controller, "Statistics request timed out", 15_000);
        if (result.account_id != null && result.account_id !== accountId) throw new Error("Account mismatch");
        if (!disposed) { setReport({ version, data: result }); setError(null); }
      } catch {
        if (!disposed) setError("Statistics unavailable.");
      } finally {
        if (!disposed) timer = setTimeout(poll, 15_000);
      }
    }
    void poll();
    return () => { disposed = true; controller?.abort(); clearTimeout(timer); };
  }, [accountId, demoMode, visible, version]);
  return <section className="topbot-panel topbot-strategy" aria-label="DOM strategy and trade statistics">
    <div className="topbot-strategy-heading"><div><h2>Trade management <span className="topbot-muted">/ Practice API</span></h2>
      {reclaim ? <p className="topbot-muted">QQQ wall reclaim · New trades stay open until the stop or target fills, unless a risk rule or the session cutoff closes them earlier.</p>
      : <p className="topbot-muted">Up to 100 available levels per side · {Number(bot?.strategy_params?.imbalance_threshold ?? .1) * 100}% imbalance for {Number(bot?.strategy_params?.persistence_seconds ?? 30)}s
        {bot?.strategy_params?.entry_imbalance_threshold != null && ` · ${(bot.strategy_params.entry_imbalance_threshold * 100).toLocaleString("en-US")}% at entry`}
        {" · "}{following ? "Bid-heavy → long · Ask-heavy → short" : "Bid-heavy → short · Ask-heavy → long"}</p>}
    </div></div>
    <p className="topbot-muted">{bot?.order_size ?? 1} MNQ · New entries: {future ? futureLabel(future) : stats ? "exit settings unavailable" : "checking exit settings…"} · Daily loss limit ${bot?.max_daily_loss ?? 500} · {bot?.strategy_params?.daily_entry_limit_enabled === false ? "Daily entry-count limit disabled" : `Up to ${bot?.max_trades_per_day ?? 4} entries/day`}</p>
    {stats?.exit_settings?.open_trades.map(trade => <p key={trade.entry_id} className="topbot-muted">{protectionLabel(trade)}</p>)}
    <p className="topbot-muted">{reclaim
      ? <>Account profit target +${dailyLimit} · TopBot loss stop −${bot?.max_daily_loss ?? dailyLimit} · Only trades opened by this bot count toward its loss limit.</>
      : <>Daily profit target +${dailyLimit} · Daily loss stop −${bot?.max_daily_loss ?? dailyLimit}</>}
      {" "}Either threshold closes the TopBot position and pauses entries until the next trading session. Includes unrealized P&amp;L. Resets at 18:00 New York.</p>
    {fixed && <p className="topbot-muted">{persistentFixed ? "Fixed exits stay selected across sessions and restarts. Open trades keep their saved exit settings." : "Applies to new entries. Trailing exits resume for new entries next session; open trades keep their saved exit settings."}</p>}
    <p className="topbot-muted">{reclaim && future?.reviewed_entry_cutoff
      ? `Last approved entry today at ${lastWallEntry(future.reviewed_entry_cutoff)}. `
      : reclaim && future && !future.bot_enabled ? "Entry approval ends by 2:30 PM ET. "
      : future?.trading_start_time && future.trading_end_time &&
      `TopBot trades from ${future.trading_start_time} to ${future.trading_end_time} New York time. `}
      {reclaim ? <>New entries stop 126 seconds before the cutoff. {positionCutoff
        ? `For new trades with a verified stop and target, TopBot schedules a close at ${positionCutoff}.`
        : "Open trades keep their saved close times."}</>
        : "At the cutoff TopBot stops entering and closes any open position it manages."}
      {" "}Exchange early closes can shorten the window.</p>
    {stats?.depth && <p className="topbot-muted">Entry check: {stats.depth.ready
      ? `${stats.depth.bid_total} bid / ${stats.depth.ask_total} ask · ${((stats.depth.imbalance ?? 0) * 100).toFixed(1)}% imbalance` +
        (reclaim ? " · Confirmed reclaim" : ` · ${(stats.depth.persistence_seconds ?? 0).toFixed(0)}s sustained`)
      : stats.depth.reason}</p>}
    <p className="topbot-footnote">Stopping entries keeps protection and position management active. {future && (fixed ? "The fixed stop and target stay at the broker if the worker disconnects." : "The broker stop stays in place if the worker disconnects. Trailing resumes with the worker.")}</p>
    {error && <p aria-live="polite" className="text-app-warning">{error}{stats && " Showing the last received results."}</p>}
    <dl className="topbot-levels topbot-stat-summary">
      <div><dt>Closed / wins / losses</dt><dd>{stats ? `${stats.closed_trades} / ${stats.wins} / ${stats.losses}` : "—"}</dd></div>
      <div><dt>Net after fees</dt><dd>{stats ? `$${stats.net_pnl_usd.toFixed(2)}` : "—"}</dd></div>
      <div><dt>Winner hold · avg / median</dt><dd>{duration(stats?.winner_hold_mean_seconds)} / {duration(stats?.winner_hold_median_seconds)}</dd></div>
      <div><dt>Loser hold · avg / median</dt><dd>{duration(stats?.loser_hold_mean_seconds)} / {duration(stats?.loser_hold_median_seconds)}</dd></div>
    </dl>
    {stats?.items.length ? <div className="topbot-stat-table"><table><thead><tr>
      <th>Entry (New York)</th><th>Exit plan</th><th>Side</th><th>Net / fees</th><th>Hold</th><th>Best / worst (pts)</th>
      <th>Giveback (pts)</th><th>Time to +10 / +25 / −10</th><th>Exit / status</th><th>Evidence</th>
    </tr></thead><tbody>{stats.items.map(row => <tr key={row.entry_id}>
      <td>{row.entry_at ? new Date(row.entry_at).toLocaleString("en-US", { timeZone: "America/New_York", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }) : "No fill"}</td>
      <td title={row.strategy_version_id && savedVersionLabel(row.strategy_version_id, versionLabels)}>{row.strategy_class ?? "unknown"}<small> · {row.classification_basis?.replaceAll("_", " ") ?? "unsupported"}</small></td>
      <td>{row.side}</td><td>{number(row.net_pnl_usd)} / {number(row.fees_usd)}</td><td>{duration(row.hold_seconds)}</td>
      <td>{number(row.mfe_points)} / {number(row.mae_points)}</td><td>{number(row.giveback_points)}</td>
      <td>{duration(row.plus_10)} / {duration(row.plus_25)} / {duration(row.minus_10)}</td>
      <td title={row.display_status?.reason ?? undefined}>{row.display_status && !row.exit_at && row.display_status.kind !== "open" ? row.display_status.label
        : (row.exit_reason ?? row.management_status ?? row.stats_status).replaceAll("_", " ")}
        {row.display_status?.reason && !row.entry_at && <small> · {row.display_status.reason}</small>}
        {row.confirmed_stop != null && !row.exit_at && <small> · Stop {row.confirmed_stop}</small>}</td>
      <td><TopBotExecutionEvidence execution={row.execution} coverage={row.coverage} /></td>
    </tr>)}</tbody></table></div> : stats && <p className="topbot-muted">No strategy fills recorded yet. Holding times and P&amp;L populate from broker executions.</p>}
    <p className="topbot-footnote">{stats?.scope ?? "Most recent 500 strategy entries on this account"}. Excursions and milestone times use observed executable quotes and may miss moves during data gaps. A dash means not observed, not zero. Holding-time statistics do not delay stops.</p>
    <TopBotAuditTrail key={`audit:${accountId}`} accountId={accountId} demoMode={demoMode} />
  </section>;
}
