import { useState } from "react";
import { requestJson } from "../../lib/api";
import { Button } from "../../components/ui/Button";

export interface RecordingPlan {
  decision_id: string; contract: string; side: string; role: string; setup: string;
  entry: number; stop: number; target: number; daily_loss_room: number | null; drawdown_room: number | null;
  expires_at?: number; recorded_at?: number; initial_risk_usd?: number | null;
}
type Quote = { bid: number; ask: number; timestamp: number };
export interface ExecutionEvidence {
  fills: { trade_id: string; order_id: string; side: string; quantity: number; price: number; ts: number;
    realized_dollars?: number|null; bbo?: Quote }[];
  orders: { ts: number; source: string; fields: { id: string | number; status?: number; type?: number; size?: number; creationTimestamp?: string; stopPrice?: number; limitPrice?: number; filledPrice?: number }; bbo?: Quote; submission_bbo?: Quote }[];
  broker_decisions?: {decision_id: string; role: string; order_id: string; leader_account: number; leader_order: string}[];
  plans: RecordingPlan[]; live_checked: boolean; missing_live_fill_ids: string[]; truncated: boolean;
}
const inputClass = "mt-1 w-full rounded border border-slate-700 bg-slate-950 px-2 py-1.5 text-slate-100";
const et = (epoch: number) => new Date(epoch * 1000).toLocaleTimeString("en-US", { timeZone: "America/New_York" });
const numericFields = [
  ["entry", "Intended entry"], ["stop", "Original stop"], ["target", "Original target"],
  ["daily_loss_room", "Daily loss room ($, optional)"], ["drawdown_room", "Drawdown room ($, optional)"],
] as const;

export function RecordingPlanForm({account, plans, onRefresh}: {account: number; plans: RecordingPlan[]; onRefresh: () => void}) {
  const [busy,setBusy] = useState(false);
  const [message,setMessage] = useState("");
  const [decision,setDecision] = useState(() => crypto.randomUUID() as string);
  const path = `/api/accounts/${account}/trade-progress/plans`;
  return <details className="w-full border-t border-slate-800 pt-2 text-slate-300">
    <summary className="cursor-pointer">Entry plan{plans.length ? ` · ${plans.length} pending` : ""}</summary>
    <p className="mt-2">Save before entry. The next matching opening fill within one hour uses this plan. Use the same decision ID on accounts copying the trade.</p>
    {plans.map(p => <div key={p.decision_id} className="my-2 flex flex-wrap items-center gap-2">
      <span>{p.setup} · {p.contract} · {p.side} · until {et(p.expires_at!)} ET · {p.decision_id}</span>
      <Button variant="ghost" size="sm" disabled={busy} onClick={async () => {
        setBusy(true);
        try { await requestJson(path+"/"+p.decision_id,{method:"DELETE"}); setMessage("Plan cancelled."); onRefresh(); }
        catch (e) { setMessage(e instanceof Error ? e.message : "Could not cancel plan."); }
        finally { setBusy(false); }
      }}>Cancel plan</Button>
    </div>)}
    <form className="mt-3 grid gap-3 sm:grid-cols-3" onSubmit={async e => {
      e.preventDefault();
      const form=e.currentTarget, fields=new FormData(form);
      const body: Record<string,unknown> = Object.fromEntries(fields);
      for (const [key] of numericFields) body[key]=fields.get(key) ? Number(fields.get(key)) : null;
      setBusy(true); setMessage("");
      try {
        await requestJson(path,{method:"PUT",body});
        setMessage("Saved decision "+decision); form.reset(); setDecision(crypto.randomUUID()); onRefresh();
      } catch (err) { setMessage(err instanceof Error ? err.message : "Could not save plan."); }
      finally { setBusy(false); }
    }}>
      <label>Decision ID<input className={inputClass} required name="decision_id" value={decision} onChange={e=>setDecision(e.target.value)}/></label>
      <label>Execution role<select className={inputClass} name="role"><option value="manual">Manual</option><option value="copy_leader">Copy leader</option><option value="copy_follower">Copy follower</option></select></label>
      <label>Contract ID<input required name="contract" className={inputClass} placeholder="CON.F.US.ENQ.Z26" maxLength={100}/></label>
      <label>Setup<input required name="setup" className={inputClass} maxLength={100}/></label>
      <label>Planned contracts<input className={inputClass} type="number" min="1" max="10000" step="1" required name="quantity"/></label>
      <label>Entry side<select name="side" className={inputClass}><option>BUY</option><option>SELL</option></select></label>
      {numericFields.map(([key,title],i)=><label key={key}>{title}<input className={inputClass} type="number" step="any" min={i<3 ? "0.00000001" : "0"} required={i<3} name={key}/></label>)}
      <div className="self-end"><Button size="sm" type="submit" disabled={busy}>Save entry plan</Button></div>
    </form>
    {message && <p role="status" className="mt-2">{message}</p>}
  </details>;
}

function book(q?: Quote) { return q ? `${q.bid} bid / ${q.ask} ask at ${et(q.timestamp)} ET` : "Quote unavailable"; }
const orderStatus: Record<number,string>={1:"Open",2:"Filled",3:"Cancelled",4:"Expired",5:"Rejected",6:"Pending"};
export function TradeExecutionEvidence({evidence}: {evidence: ExecutionEvidence}) {
  return <section className="my-4 space-y-3 rounded-xl border border-slate-800 p-4 text-sm text-slate-300">
    <h3 className="font-semibold text-slate-100">Broker fills and entry plan</h3>
    {evidence.fills.map(f=><p key={f.trade_id}>{et(f.ts)} ET · {f.side} {f.quantity} @ {f.price} · order {f.order_id} · {book(f.bbo)}</p>)}
    {evidence.live_checked && evidence.missing_live_fill_ids.length>0 && <p className="text-amber-200">{evidence.missing_live_fill_ids.length} broker fill(s) missing from the live recorder.</p>}
    {evidence.broker_decisions?.map(d=><p key={d.order_id}>{d.role==="copy_leader" ? "Copy leader" : "Copy follower"} · leader account {d.leader_account} · order {d.leader_order} · decision {d.decision_id}</p>)}
    {evidence.plans.map(p=><div key={p.decision_id}><p>{p.setup} · {p.role.replaceAll("_"," ")} · decision {p.decision_id}</p>
      <p>Planned entry {p.entry} · stop {p.stop} · target {p.target} · initial risk {p.initial_risk_usd == null ? "unknown" : "$"+p.initial_risk_usd.toFixed(2)}</p>
      <p>Daily loss room {p.daily_loss_room ?? "unknown"} · drawdown room {p.drawdown_room ?? "unknown"}</p></div>)}
    <details><summary className="cursor-pointer">Order changes ({evidence.orders.length})</summary>
      {evidence.orders.map((o,i)=><p key={i} className="mt-2">{et(o.ts)} ET · {o.source==="broker_order_history" ? "Broker history" : "Live update"} · order {o.fields.id} · {orderStatus[o.fields.status ?? -1] ?? "Status unknown"}
        {o.fields.limitPrice != null && ` · limit ${o.fields.limitPrice}`}{o.fields.stopPrice != null && ` · stop ${o.fields.stopPrice}`}{o.fields.filledPrice != null && ` · fill ${o.fields.filledPrice}`} · {book(o.bbo)}
        {o.fields.creationTimestamp && <span className="block text-xs text-slate-400">Submitted {new Date(o.fields.creationTimestamp).toLocaleTimeString("en-US",{timeZone:"America/New_York"})} ET · {book(o.submission_bbo)}</span>}</p>)}
    </details>
    {evidence.truncated && <p>Evidence display limit reached.</p>}
  </section>;
}
