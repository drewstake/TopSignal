import { useState, type FormEvent } from "react";
import { botsApi } from "../../lib/api";
import type { BotConfig } from "../../lib/types";

const fields = [
  ["contracts", "Contracts (MNQ)", 1],
  ["daily_loss_limit", "Daily loss limit ($)", 0.01],
  ["daily_profit_target", "Daily profit target ($)", 0.01],
  ["take_profit_points", "Take-profit (points)", 0.25],
  ["stop_loss_points", "Stop-loss (points)", 0.25],
] as const;

function values(bot: BotConfig) {
  return {
    contracts: String(bot.order_size),
    daily_loss_limit: String(bot.max_daily_loss),
    daily_profit_target: String(bot.strategy_params.daily_pnl_limit ?? 500),
    take_profit_points: String(bot.strategy_params.take_profit_points ?? 25),
    stop_loss_points: String(bot.strategy_params.initial_stop_points ?? 25),
    entry_imbalance_pct: String((bot.strategy_params.entry_imbalance_threshold ?? bot.strategy_params.imbalance_threshold ?? .1) * 100),
    expected_updated_at: bot.updated_at,
  };
}

export function OrderflowSettings({ bot, onChanged }: { bot: BotConfig; onChanged: () => void }) {
  const [saved, setSaved] = useState<BotConfig | null>(null);
  const [draft, setDraft] = useState<ReturnType<typeof values> | null>(null);
  const [busy, setBusy] = useState(false);
  const [rollBusy, setRollBusy] = useState(false);
  const [rollError, setRollError] = useState("");
  const [message, setMessage] = useState("");
  const current = saved && Date.parse(saved.updated_at) > Date.parse(bot.updated_at) ? saved : bot;
  const timerPercent = (current.strategy_params.imbalance_threshold ?? .1) * 100;
  const reclaim = current.strategy_params.revision === "qqq_wall_reclaim_v2";
  const form = draft ?? values(current);
  async function changeRollover(enabled: boolean) {
    if (draft || busy || rollBusy) return;
    setRollBusy(true);
    setRollError("");
    setMessage("");
    try {
      const result = await botsApi.saveOrderflowSettings(bot.id, {
        auto_roll_mnq: enabled, expected_updated_at: current.updated_at,
      });
      setSaved(result);
    } catch (error) {
      setRollError(error instanceof Error ? error.message : "Could not change automatic rollover.");
    } finally {
      setRollBusy(false);
      onChanged();
    }
  }
  async function save(event: FormEvent) {
    event.preventDefault();
    if (!draft || busy) return;
    setBusy(true);
    setMessage("");
    try {
      const result = await botsApi.saveOrderflowSettings(bot.id, {
        expected_updated_at: draft.expected_updated_at, contracts: Number(draft.contracts),
        daily_loss_limit: Number(draft.daily_loss_limit), daily_profit_target: Number(draft.daily_profit_target),
        take_profit_points: Number(draft.take_profit_points), stop_loss_points: Number(draft.stop_loss_points),
        ...(reclaim || draft.entry_imbalance_pct === values(current).entry_imbalance_pct ? {} : { entry_imbalance_threshold: Number(draft.entry_imbalance_pct) / 100 }),
      });
      setSaved(result);
      setDraft(null);
      setMessage("Settings saved.");
      onChanged();
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "Could not save settings.");
      onChanged();
    } finally { setBusy(false); }
  }
  return <section className="topbot-panel" aria-labelledby="orderflow-title">
    <h2 id="orderflow-title" className="text-base font-semibold">{reclaim ? "QQQ wall reclaim v2" : "Orderflow Imbalance"}</h2>
    {reclaim ? <>
      <p className="topbot-muted">TopBot watches the strongest same-day QQQ call and put levels. Once MNQ comes within 5 points, it has 30 seconds to touch the level and recover 2 points without leaving that band.</p>
      <p className="topbot-muted">A bounce from above signals a long. A rejection from below signals a short. The spread must be 1 point or less. TopBot records imbalance across the nearest 10 levels per side for review only.</p>
      <p className="topbot-muted">TopBot counts a wall as used only after an entry fills. The limit is one trade per strike and option type each New York day. After each candidate, TopBot waits 126 seconds and requires a fresh setup.</p>
    </> : <p className="topbot-muted">{current.strategy_params.imbalance_direction === "following" ? "Bid-heavy → long · Ask-heavy → short" : "Bid-heavy → short · Ask-heavy → long"}
      {" · "}{timerPercent}% imbalance for {current.strategy_params.persistence_seconds ?? 30} seconds to qualify</p>}
    <div className="my-3">
      <label className="inline-flex items-center gap-2 font-medium">
        <input type="checkbox" checked={current.strategy_params.auto_roll_mnq === true}
          disabled={busy || rollBusy || !!draft} aria-describedby="rollover-description"
          onChange={event => void changeRollover(event.target.checked)} />
        Automatic MNQ rollover
      </label>
      <p id="rollover-description" className="topbot-muted">
        {current.contract_id && <>Current contract {current.contract_id.split(".").at(-1)}. </>}
        TopBot follows ProjectX to the next quarterly contract once the practice account is flat and all orders have cleared.
        {" "}{draft ? "Save or discard edits before changing rollover." : rollBusy ? "Saving…" : "This setting saves immediately."}
      </p>
      {rollError && <p role="alert" className="text-app-warning">{rollError}</p>}
    </div>
    <form onSubmit={save}>
      <div className="topbot-comparison-filters">
        {fields.map(([key, label, step]) => <label key={key}>{label}
          <input type="number" required disabled={busy || rollBusy || (reclaim && key === "contracts")} min={step} step={step} max={key === "contracts" ? 2 : undefined}
            value={form[key]} onChange={e => { setDraft({ ...form, [key]: e.target.value }); setMessage(""); }} />
        </label>)}
        {!reclaim && <label>Minimum entry imbalance (%)
          <input type="number" required disabled={busy || rollBusy} min={timerPercent} max={90} step="any"
            value={form.entry_imbalance_pct} onChange={e => { setDraft({ ...form, entry_imbalance_pct: e.target.value }); setMessage(""); }} />
        </label>}
      </div>
      <p className="topbot-muted">{!reclaim && "TopBot checks the entry imbalance when it signals and again before sending the order. "}Size and bracket apply to new entries. Daily limits apply to this practice account’s current trading session.</p>
      {current.strategy_params.exit_mode !== "fixed" && <p className="text-app-warning">
        Saving any change selects a fixed stop and take-profit for future entries across sessions. Open trades keep their saved exits.
      </p>}
      <button className="topbot-run-button" type="submit" disabled={!draft || busy}>{busy ? "Saving…" : "Save settings"}</button>
      {draft && <button className="topbot-run-button" type="button" disabled={busy} onClick={() => { setDraft(null); setMessage(""); }}>Discard edits</button>}
      {message && <span className="topbot-muted" role="status"> {message}</span>}
    </form>
  </section>;
}
