import { useRef, useState } from "react";
import type { botsApi } from "../../lib/api";
import type { BotActivity } from "../../lib/types";
import { easternTime, lastWallEntry } from "./topBotPresentation";

type Props = {
  accountId: number; configId: number; review: NonNullable<BotActivity["practice_review"]>;
  busy: boolean; blocked: boolean;
  onChange: (body: Parameters<typeof botsApi.reviewTopBot>[1]) => Promise<void>;
};

export function PracticeReview({ accountId, configId, review, busy, blocked, onChange }: Props) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [owner, setOwner] = useState(false);
  const [direct, setDirect] = useState(false);
  const [noCopy, setNoCopy] = useState(false);
  const { version, expires_at } = review;
  if (!expires_at) return <small>Entries are closed for this session. TopBot still manages protected trades.</small>;
  const end = easternTime(Date.parse(expires_at));
  if (review.approved) return <small>Last entry {lastWallEntry(expires_at)} · Approved until {end} · <button className="underline" disabled={busy}
    onClick={() => void onChange({ config_id: configId, version, action: "revoke" })}>Revoke approval</button></small>;

  return <>
    <button className="topbot-run-button" disabled={busy || blocked}
      onClick={() => { setOwner(false); setDirect(false); setNoCopy(false); dialog.current?.showModal(); }}>
      {busy ? "Verifying…" : "Review practice account"}
    </button>
    <dialog className="practice-review" ref={dialog} aria-labelledby="practice-heading">
      <h2 id="practice-heading">Review practice account</h2>
      <p>Check account {accountId} in TopstepX. Approval ends today at {end} or when the service restarts.</p>
      <p><strong>Last entry {lastWallEntry(expires_at)}.</strong> TopBot reserves the final 126 seconds.</p>
      <p>A trade with a verified stop and target stays open when entry approval ends. TopBot manages it until a stop, target, risk limit or the safety close at 4:07 PM ET on regular days. Short sessions close earlier.</p>
      <label><input type="checkbox" checked={owner} onChange={e => setOwner(e.target.checked)} />
        <span>I own {review.provider_name} and verified it is a Practice account.</span></label>
      <label><input type="checkbox" checked={noCopy} onChange={e => setNoCopy(e.target.checked)} />
        It is neither a copier leader nor a follower.</label>
      <label><input type="checkbox" checked={direct} onChange={e => setDirect(e.target.checked)} />
        My personal PC sends orders directly to Topstep without a VPN, VPS or remote relay.</label>
      <p>The bot stays stopped until you select Start practice bot.</p>
      <footer>
        <button onClick={() => dialog.current?.close()}>Cancel</button>
        <button className="topbot-run-button" disabled={!owner || !direct || !noCopy || busy || blocked}
          onClick={() => {
            if (!owner || !direct || !noCopy || busy || blocked) return;
            dialog.current?.close();
            void onChange({ config_id: configId, version, action: "approve", expires_at,
              confirmed_practice_owner: owner, confirmed_direct_device: direct, confirmed_no_copier: noCopy });
          }}>Approve until {end}</button>
      </footer>
    </dialog>
  </>;
}
