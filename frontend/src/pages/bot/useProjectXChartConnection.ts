import { useEffect, useState } from "react";
import { botsApi, getAuthenticatedCacheScope } from "../../lib/api";
import { BOT_CHART_INITIAL_BARS, type BotChartMarket } from "./botChartData";
import type { ProjectXContract } from "../../lib/types";

export function useProjectXChartConnection(enabled: boolean, retry = 0, includeNq = false) {
  const [deliveries, setDeliveries] = useState<ProjectXContract[]>([]);
  const [connection, setConnection] = useState<{ market: BotChartMarket; scope: string } | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!enabled) return;

    const controller = new AbortController();
    const timeout = window.setTimeout(() => {
      controller.abort();
      setError("ProjectX contract lookup timed out. Check your connection and try again.");
    }, 30_000);
    void Promise.all([
      getAuthenticatedCacheScope(),
      botsApi.searchContracts({ searchText: "MNQ", live: false }, { signal: controller.signal }),
      includeNq ? botsApi.searchContracts({ searchText: "NQ", live: false }, { signal: controller.signal }).catch(() => []) : [],
      // Only Terminal includes alternate deliveries. Keep the Bot's default contract lookup unchanged.
      includeNq ? botsApi.searchContracts({ searchText: "MES", live: false }, { signal: controller.signal }).catch(() => []) : [],
    ]).then(([scope, contracts, extra, mes]) => {
      if (controller.signal.aborted) return;
      const available = includeNq ? [...new Map([...contracts, ...extra, ...mes]
        .filter(c => /^CON\.F\.US\.[EM]?NQ\.[HMUZ]\d{2}$/.test(c.id) ||
          (c.active_contract && /^CON\.F\.US\.MES\.[HMUZ]\d{2}$/.test(c.id))).map(c => [c.id, c])).values()] : [];
      const contract = (includeNq ? available : contracts).find(row => row.active_contract === true && (
        row.symbol_id?.split(".").at(-1)?.toUpperCase() === "MNQ"
        || /^MNQ(?:[FGHJKMNQUVXZ]\d+)?$/i.test(row.name)
      )) ?? available.find(row => row.active_contract);
      if (!contracts.length && !available.length) {
        throw new Error("ProjectX returned no MNQ contracts for the configured connection.");
      }
      if (!contract) {
        throw new Error("ProjectX returned contracts, but no active MNQ contract is available.");
      }
      setError(null);
      if (includeNq) setDeliveries(available);
      setConnection({
        scope,
        market: {
          contract_id: contract.id,
          symbol: contract.symbol_id ?? (includeNq ? contract.name : "MNQ"),
          tick_size: contract.tick_size,
          timeframe_unit: "minute",
          timeframe_unit_number: 5,
          lookback_bars: BOT_CHART_INITIAL_BARS,
        },
      });
    }).catch(reason => {
      if (!controller.signal.aborted) {
        setError(reason instanceof Error ? reason.message : "Could not connect to ProjectX market data.");
      }
    }).finally(() => window.clearTimeout(timeout));
    return () => {
      controller.abort();
      window.clearTimeout(timeout);
    };
  }, [enabled, retry, includeNq]);

  return { connection, error, deliveries };
}
