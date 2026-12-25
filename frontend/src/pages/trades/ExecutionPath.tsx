import { useEffect, useRef, useState } from "react";
import { Button } from "../../components/ui/Button";
import { requestJson } from "../../lib/api";
import type { AccountTrade } from "../../lib/types";

import { comparison, type Comparison, type Summary, type Dollars } from "./executionComparison";

type Path = Summary & {
  gross: Dollars; computed_gross?: number; fees: Dollars; commissions: Dollars;
  issues: string[]; opened: number; closed: number; prints: number;
  fills: { id: string; side: string; ts: number; price: number; quantity: number;
    fees: Dollars; commissions: Dollars; location?: string; bid?: number; ask?: number;
    spread?: number; quote_age_ms?: number }[];
};

const usd = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" });
const money = (n?: Dollars) => n == null ? "—" : usd.format(n);
const et = new Intl.DateTimeFormat("en-US", { timeZone: "America/New_York", hourCycle: "h23",
  hour: "2-digit", minute: "2-digit", second: "2-digit", fractionalSecondDigits: 3 });

export function ExecutionPath({ trade, reviews = [], remember }: {
  trade: AccountTrade; reviews?: Comparison[]; remember?: (row: Comparison) => void;
}) {
  const [path, setPath] = useState<Path>();
  const [status, setStatus] = useState<"idle" | "loading" | "failed">("idle");
  const controller = useRef<AbortController | null>(null);
  useEffect(() => () => controller.current?.abort(), []);
  async function inspect() {
    const request = new AbortController();
    controller.current = request;
    setStatus("loading");
    try {
      const data = await requestJson<Path>(`/api/accounts/${trade.account_id}/trades/${trade.id}/execution-path`,
        { signal: request.signal });
      if (request.signal.aborted) return;
      if (data.contract !== trade.contract_id) throw Error("Delivery changed");
      setPath(data);
      const { eligible, net, mae, mfe, contract } = data;
      remember?.({account:trade.account_id, trade:trade.id, eligible, net, mae, mfe, contract});
      setStatus("idle");
    } catch {
      if (!request.signal.aborted) setStatus("failed");
    }
  }
  const avg = comparison(reviews, trade.account_id, trade.contract_id);
  return <section aria-label="Execution review" className="mb-4 space-y-3 rounded-xl border border-slate-700 bg-slate-900/70 p-4 text-sm text-slate-300">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <div><h3 className="font-semibold text-white">Execution review</h3>
        <p className="text-xs text-slate-400">{trade.contract_id} · sealed ProjectX recordings</p></div>
      <Button size="sm" variant="ghost" onClick={inspect} disabled={status === "loading"}>
        {status === "loading" ? "Checking recordings…" : path ? "Recheck path" : "Reconstruct trade"}
      </Button>
    </div>
    {status === "failed" && <p role="alert" className="text-amber-200">Could not verify this trade. Retry when recordings are available.</p>}
    {path && status === "idle" && <>
      <p className={path.eligible ? "text-cyan-200" : "text-amber-200"}>
        {path.eligible ? "Reconciled · continuous recorded path" : "Excluded · "+path.issues.map(i => i.replaceAll("_"," ")).join(" · ")}
      </p>
      <div className="grid grid-cols-2 gap-3 tabular-nums sm:grid-cols-4">
        {[["In / out", path.opened+" / "+path.closed], ["Broker gross",money(path.gross)], ["Fill gross",money(path.computed_gross)],
          ["After costs",money(path.net)], ["Fees",money(path.fees)], ["Commissions",money(path.commissions)],
          ["Adverse",money(path.mae)], ["Favorable",money(path.mfe)]].map(([label,value]) =>
          <div key={label}><div className="text-xs text-slate-400">{label}</div><strong className="text-slate-100">{value}</strong></div>)}
      </div>
      <div className="overflow-x-auto"><table className="w-full whitespace-nowrap text-left text-xs tabular-nums">
        <thead className="text-slate-400"><tr>{["Fill ET","Execution","Bid / ask","Spread (pt)","Location","Quote age","Fee + comm."].map(h =>
          <th className="py-2 pr-3 font-normal" key={h}>{h}</th>)}</tr></thead>
        <tbody>{path.fills.map((f,i) => <tr key={i} className="border-t border-slate-700">
          <td className="py-2 pr-3">{et.format(f.ts*1000)}</td><td className="pr-3">{f.side} {f.quantity} @ {f.price}</td>
          <td className="pr-3">{f.bid == null ? "—" : f.bid+" / "+f.ask}</td><td>{f.spread ?? "—"}</td>
          <td className="pr-3">{f.location ?? "Unknown"}</td><td>{f.quote_age_ms == null ? "—" : f.quote_age_ms+" ms"}</td>
          <td>{money(f.fees)} + {money(f.commissions)}</td>
        </tr>)}</tbody>
      </table></div>
      <p className="text-xs text-slate-400">{path.prints.toLocaleString()} recorded prints. Excursions use fills and observed prices before costs.
        Quotes use only information received by fill time. Exchange completeness is unverified.</p>
      <div className="border-t border-slate-700 pt-2 text-xs">
        Reviewed here · same account and delivery · {avg.count} included · {avg.excluded} excluded
        {avg.count > 0 && <p className="mt-1">Mean net {money(avg.net)} · adverse {money(avg.mae)} · favorable {money(avg.mfe)}</p>}
      </div>
    </>}
  </section>;
}
