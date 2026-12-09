import { useSyncExternalStore } from "react";
import { getScopedStorageKey } from "./storageScope";

const PAYOUT_DAY_CHANGED = "topsignal:xfa-payout-day-changed";

export function xfaPayoutDayKey(accountId: number) {
  return getScopedStorageKey(`topsignal.xfa.lastPayoutDay.${accountId}`);
}

function subscribe(onChange: () => void) {
  window.addEventListener("storage", onChange);
  window.addEventListener(PAYOUT_DAY_CHANGED, onChange);
  return () => {
    window.removeEventListener("storage", onChange);
    window.removeEventListener(PAYOUT_DAY_CHANGED, onChange);
  };
}

export function useXfaPayoutDay(key: string, today: string) {
  return useSyncExternalStore(subscribe, () => {
    try {
      const value = localStorage.getItem(key) ?? "";
      return /^\d{4}-\d\d-\d\d$/.test(value) && value <= today ? value : "";
    } catch {
      return "";
    }
  }, () => "");
}

export function saveXfaPayoutDay(key: string, day: string) {
  if (day) localStorage.setItem(key, day);
  else localStorage.removeItem(key);
  window.dispatchEvent(new Event(PAYOUT_DAY_CHANGED));
}
