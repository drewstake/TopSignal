import { useCallback, useEffect, useMemo, useState } from "react";
import { botsApi } from "../../lib/api";
import type { BotActivity, BotConfig, DailyStopAccount } from "../../lib/types";
import { loadBotConfigsForProviderAccount } from "./botAccountIsolation";
import { boundedBotRequest } from "./botPageRequests";
import { botRunStatus, latestBotRun } from "./botRunPresentation";
import { usePageVisibility } from "./usePageVisibility";

export type MonitorStatus = { color: "green" | "yellow" | "red"; label: string };
const checking: MonitorStatus = { color: "yellow", label: "Checking bot status" };
export type MonitorSnapshot = {
  stopAccount?: DailyStopAccount | null;
  bot: BotConfig | null; activity: BotActivity | null; scope: string | null;
  status: MonitorStatus; updatedAt: string | null; error: string | null;
};
type CheckedSnapshot = MonitorSnapshot & { cycle: object | null; startBlock: string | null };
const empty: CheckedSnapshot = { bot: null, activity: null, scope: null, status: checking, updatedAt: null, error: null,
  cycle: null, startBlock: "Checking practice availability." };

/** Read-only monitoring. Never evaluates, starts, or places orders. */
export function useTopBotMonitor(accountId: number | null, pending: boolean, unavailable: boolean, demoMode: boolean) {
  const [snapshot, setSnapshot] = useState(empty);
  const [stopId, setStopId] = useState<number | null>(null);
  const [revision, setRevision] = useState(0);
  const [stopAccount, setStopAccount] = useState<DailyStopAccount | null>(null);
  const visible = usePageVisibility();
  // An old poll cannot authorize Start after a mutation or a hidden tab resumes.
  const cycle = useMemo(() => ({ visible, revision }), [visible, revision]);
  const refreshStatus = useCallback((confirmedStopId?: number | null) => {
    if (confirmedStopId !== undefined) setStopId(confirmedStopId);
    setRevision(value => value + 1);
  }, []);
  useEffect(() => {
    if (pending || unavailable || accountId === null || demoMode || !visible) return;
    let disposed = false;
    let timer: ReturnType<typeof setTimeout>;
    let controller: AbortController;
    const refresh = async () => {
      const requestController = new AbortController();
      controller = requestController;
      try {
        const next = await boundedBotRequest((async (): Promise<CheckedSnapshot> => {
          const result = await loadBotConfigsForProviderAccount(accountId,
            id => botsApi.listConfigsWithCacheScope(id, { signal: requestController.signal }));
          requestController.signal.throwIfAborted();
          const configs = result?.configs.items.filter(bot => bot.strategy_type === "topbot_adaptive") ?? [];
          // prepare_topbot reuses the first configuration in ascending ID order.
          configs.sort((a, b) => a.id - b.id);
          const bot = configs.find(bot => bot.enabled) ?? configs[0];
          // Keep Stop usable even when the activity or runtime read stalls.
          if (bot?.enabled) setStopId(bot.id);
          const activity = bot ? await botsApi.getActivity(bot.id, 20, { signal: requestController.signal }) : null;
          requestController.signal.throwIfAborted();
          if (bot && (activity?.config.id !== bot.id || activity.config.account_id !== accountId)) throw new Error("Account mismatch");
          // Scope every row as well as the response config before displaying it.
          const scoped: BotActivity | null = activity ? { ...activity,
            runs: activity.runs.filter(row => row.account_id === accountId && row.bot_config_id === bot.id),
            decisions: (activity.decisions ?? []).filter(row => row.account_id === accountId && row.bot_config_id === bot.id),
            order_attempts: (activity.order_attempts ?? []).filter(row => row.account_id === accountId && row.bot_config_id === bot.id),
            risk_events: (activity.risk_events ?? []).filter(row => row.account_id === accountId && row.bot_config_id === bot.id),
          } : null;
          const config = scoped?.config ?? null;
          const needsStop = Boolean(config?.enabled || scoped?.runs.some(row => row.status === "running"));
          if (config && needsStop) setStopId(config.id);
          const run = botRunStatus(config, scoped);
          let status: MonitorStatus = config ? { color: run.variant === "warning" ? "yellow" : "red", label: run.label }
            : { color: "red", label: "Inactive · no practice bot configured" };
          let startBlock: string | null = "Stop the current run before starting another.";
          const unconfigured = config?.strategy_params?.revision === "custom_unconfigured";
          if (unconfigured) status = { color: "red", label: "Inactive · strategy not configured" };
          if (!needsStop || (!unconfigured && run.variant === "positive")) {
            try {
              const runtime = await botsApi.getRuntimeStatus({ signal: requestController.signal });
              const admission = runtime.start_admission?.live;
              if (!needsStop) {
                startBlock = admission?.allowed === true ? null : admission?.message || "Practice routing is not confirmed.";
              } else {
                const mode = latestBotRun(scoped)?.dry_run ? "dry_run" : "live";
                status = runtime.ready && runtime.state === "running" && runtime.checks.worker_enabled
                  && runtime.checks.worker_task_healthy && runtime.checks.lease_healthy
                  && runtime.start_admission?.[mode]?.allowed === true
                  ? { color: "green", label: run.label }
                  : { color: "yellow", label: "Run recorded · worker needs attention" };
              }
            } catch {
              startBlock = "Worker status unavailable.";
              if (needsStop) status = { color: "yellow", label: "Worker status unavailable" };
            }
          }
          requestController.signal.throwIfAborted();
          if (!needsStop) setStopId(null);
          return { cycle, startBlock, scope: result?.cacheScope ?? null, error: null,
            updatedAt: new Date().toISOString(), bot: config, activity: scoped, status };
        })(), requestController, "Bot status check timed out", 15_000);
        if (!disposed) setSnapshot(previous => ({ ...next,
          bot: JSON.stringify(previous.bot) === JSON.stringify(next.bot) ? previous.bot : next.bot,
          activity: JSON.stringify(previous.activity) === JSON.stringify(next.activity) ? previous.activity : next.activity,
        }));
      } catch {
        if (!disposed) setSnapshot(previous => ({ ...previous, cycle, startBlock: "Waiting for a successful bot status check.",
          status: { color: "yellow", label: "Bot status unavailable" }, error: "Connection interrupted. Showing the last recorded update.",
        }));
      } finally {
        if (!disposed) timer = setTimeout(refresh, 15_000);
      }
    };
    void refresh();
    return () => { disposed = true; clearTimeout(timer); controller?.abort(); };
  }, [accountId, demoMode, pending, unavailable, visible, cycle]);
  const stopAt = snapshot.activity?.profit_guard?.triggered_at;
  const botId = snapshot.activity?.config.id;
  const currentAccount = snapshot.activity?.config.account_id;
  useEffect(() => {
    if (!visible || pending || unavailable || demoMode || snapshot.error || !stopAt || !botId || currentAccount !== accountId) return;
    // Refresh alongside the monitor. Slow broker reads must never delay the stop warning.
    const controller = new AbortController();
    let disposed = false;
    void boundedBotRequest(botsApi.getDailyStopAccount(botId, { signal: controller.signal }),
      controller, "Daily stop account check timed out", 12_000)
      .then(value => { if (!disposed) setStopAccount(value.account_id === accountId && value.triggered_at === stopAt ? value : null); })
      .catch(() => { if (!disposed) setStopAccount(null); });
    return () => { disposed = true; controller.abort(); };
  }, [accountId, currentAccount, botId, stopAt, snapshot.updatedAt, snapshot.error, visible, pending, unavailable, demoMode]);
  const status: MonitorStatus = demoMode ? { color: "yellow", label: "Demo mode · live bot status not checked" }
    : pending ? checking : unavailable ? { color: "yellow", label: "Account status unavailable" }
    : accountId === null ? { color: "red", label: "Inactive · no trading account selected" }
    : !visible || snapshot.cycle !== cycle ? checking : snapshot.status;
  return { ...snapshot, status, stopAccount, stopId, refreshStatus,
    startBlock: status === checking ? empty.startBlock : snapshot.startBlock };
}
