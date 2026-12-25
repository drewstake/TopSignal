import { useRef, useState } from "react";
import { Button } from "../../components/ui/Button";
import { ApiError, botsApi } from "../../lib/api";
import type { AccountEmergencyFlattenResult } from "../../lib/types";

export type EmergencyState = { phase: "pending" | "unconfirmed" | "confirmed"; message: string };

function outcome(id: number, result: AccountEmergencyFlattenResult): EmergencyState {
  if (result.account_id !== id || result.audit.scope !== "entire_account" || !result.audit_id) {
    throw new Error("Unverified emergency response");
  }
  const { audit } = result;
  const positions = Object.entries(audit.positions_after_close ?? {});
  const orders = Array.isArray(audit.remaining_order_ids) ? audit.remaining_order_ids : null;
  const reference = `Audit #${result.audit_id}.`;
  if (result.confirmed_flat === true && result.status === "confirmed_account_flat"
    && audit.confirmed_flat === true && audit.state_verified === true && !result.risk_block
    && audit.positions_after_close && !positions.length && orders?.length === 0) {
    return { phase: "confirmed", message: `Verified flat at ${new Date().toLocaleTimeString()}. No positions or working orders remained. ${reference}` };
  }
  const details = [result.risk_block?.message, reference];
  if (audit.state_verified === true) {
    if (positions.length) details.push(`Positions remaining · ${positions.map(([c, q]) => `${c} × ${q}`).join(", ")}.`);
    if (orders?.length) details.push(`Working orders · ${orders.join(", ")}.`);
    if (Array.isArray(audit.protection_unverified) && audit.protection_unverified.length) {
      details.push(`Protection unverified on ${audit.protection_unverified.join(", ")}.`);
    }
  }
  return { phase: "unconfirmed", message: details.filter(Boolean).join(" ") };
}

export function AccountEmergency({ accountId, state, onChange }: {
  accountId: number; state?: EmergencyState; onChange: (value: EmergencyState) => void;
}) {
  const [phrase, setPhrase] = useState<string | null>(null);
  const sending = useRef(false);
  const expected = `FLATTEN ${accountId}`;
  const busy = state?.phase === "pending";

  async function submit() {
    if (phrase !== expected || sending.current || busy) return;
    sending.current = true;
    setPhrase(null);
    onChange({ phase: "pending", message: "Request sent. Waiting for broker verification…" });
    try {
      onChange(outcome(accountId, await botsApi.emergencyFlattenAccount(accountId, true)));
    } catch (error) {
      const message = error instanceof ApiError && error.status === 409 && typeof error.detail === "string"
        ? error.detail : "The request outcome is unknown.";
      onChange({ phase: "unconfirmed", message });
    } finally {
      sending.current = false;
    }
  }

  return <>
    <Button variant="ghost" className="border-app-negative/60 text-app-negative" disabled={busy}
      aria-expanded={phrase !== null} onClick={() => setPhrase(phrase === null ? "" : null)}>
      {busy ? "Flattening account…" : "Emergency flatten"}
    </Button>
    {state && <p role={state.phase === "unconfirmed" ? "alert" : "status"}
      className={`w-full break-words text-sm ${state.phase === "unconfirmed" ? "text-app-warning" : "text-app-text"}`}>
      <strong>ProjectX account {accountId} · </strong>{state.message}
      {state.phase === "unconfirmed" && " Flatness unconfirmed. Check positions, protection and orders in ProjectX before retrying."}
    </p>}
    {phrase !== null && <section aria-label="Confirm emergency flatten" className="w-full space-y-3 rounded-xl border border-app-negative/60 bg-app-negative/5 p-4 text-sm">
      <h2 className="font-semibold">Flatten all of ProjectX account {accountId}?</h2>
      <p>This sends real broker instructions. It stops all bots on this account, closes every position and cancels all working orders across every contract, including manual trades. Check any linked accounts separately.</p>
      <div className="flex flex-wrap items-center gap-3">
        <label>Type <strong>{expected}</strong> to confirm
          <input className="ml-2 rounded-lg border border-app-border bg-app-bg px-3 py-2 font-mono"
            autoComplete="off" value={phrase} onChange={event => setPhrase(event.target.value)} />
        </label>
        <Button variant="ghost" onClick={() => setPhrase(null)}>Cancel</Button>
        <Button variant="danger" disabled={busy || phrase !== expected} onClick={() => void submit()}>
          Flatten account {accountId}
        </Button>
      </div>
    </section>}
  </>;
}
