import { useEffect, useMemo, useState } from "react";
import { botsApi } from "../../lib/api";
import type { ManualOrderState } from "../../lib/manualOrderTypes";
import { boundedBotRequest } from "./botPageRequests";
import { priceLabel, timeLabel } from "./topBotPresentation";
import { usePageVisibility } from "./usePageVisibility";

export function TopBotPosition({ accountId, contractId, demoMode }: { accountId: number | null; contractId?: string; demoMode: boolean }) {
  const visible = usePageVisibility();
  const scope = useMemo(() => ({ accountId, contractId, demoMode, visible }), [accountId, contractId, demoMode, visible]);
  const [result, setResult] = useState<{ scope: typeof scope; value: ManualOrderState | null; at: string } | null>(null);
  useEffect(() => {
    if (!accountId || !contractId || demoMode || !visible) return;
    let stopped = false;
    let timer: ReturnType<typeof setTimeout>;
    let controller: AbortController;
    const refresh = async () => {
      controller = new AbortController();
      try {
        const value = await boundedBotRequest(botsApi.getManualOrderState(accountId, { signal: controller.signal }), controller, "Position read timed out", 15_000);
        if (value.account_id !== accountId) throw new Error("Account mismatch");
        if (!stopped) setResult({ scope, value, at: new Date().toISOString() });
      } catch { if (!stopped) setResult({ scope, value: null, at: new Date().toISOString() }); }
      finally { if (!stopped) timer = setTimeout(refresh, 30_000); }
    };
    void refresh();
    return () => { stopped = true; clearTimeout(timer); controller?.abort(); };
  }, [accountId, contractId, demoMode, visible, scope]);
  const data = result?.scope === scope ? result : null;
  const positions = data?.value?.positions.filter(position => position.contract_id === contractId);
  const others = (data?.value?.positions.length ?? 0) - (positions?.length ?? 0);
  return <div aria-label="Account position">
    <dt>Position{contractId && ` · ${contractId.split(".").slice(-2).join(" ")}`}</dt>
    <dd title={data ? `Account position checked ${timeLabel(data.at)}` : undefined}>
      {demoMode || !accountId || !contractId ? "Unavailable" : !data ? "Checking…" : !positions ? "Status unknown" : !positions.length ? "Flat" :
        positions.map(position => `${position.type === 1 ? "Long" : position.type === 2 ? "Short" : "Position"} ${position.size} @ ${priceLabel(position.average_price)}`).join(" · ")}
      {others > 0 && <small className="block text-app-warning">{others} open {others === 1 ? "position" : "positions"} on other contracts</small>}
    </dd>
  </div>;
}
