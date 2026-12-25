import { useState } from "react";

export type Dollars = number | null;
export type Summary = {
  eligible: boolean; contract: string; net: Dollars; mae: Dollars; mfe: Dollars;
};
export type Comparison = Summary & { account: number; trade: number };

export function comparison(rows: Comparison[], account: number, contract: string) {
  const scoped = new Map(rows.filter(r => r.account === account && r.contract === contract).map(r => [r.trade, r]));
  const valid = [...scoped.values()].filter(r => r.eligible && [r.net,r.mae,r.mfe].every(Number.isFinite));
  const mean = (key: "net" | "mae" | "mfe") => valid.length
    ? valid.reduce((sum,row) => sum + row[key]!, 0) / valid.length : null;
  return { count: valid.length, excluded: scoped.size-valid.length, net: mean("net"), mae: mean("mae"), mfe: mean("mfe") };
}

export function useExecutionComparisons() {
  const [reviews, setReviews] = useState<Comparison[]>([]);
  function remember(result: Comparison) {
    setReviews(old => [...old.filter(row => row.trade !== result.trade || row.account !== result.account), result].slice(-100));
  }
  return { reviews, remember };
}
