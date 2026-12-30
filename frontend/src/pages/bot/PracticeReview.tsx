import { useRef, useState } from "react";
import type { botsApi } from "../../lib/api";
import type { BotActivity } from "../../lib/types";
import { easternTime, lastWallEntry } from "./topBotPresentation";

type Props = {
  resumeAfterDeployment?: boolean;
  accountId: number; configId: number; review: NonNullable<BotActivity["practice_review"]>;
  busy: boolean; blocked: boolean;
  onChange: (body: Parameters<typeof botsApi.reviewTopBot>[1]) => Promise<void>;
};

const day = (end: string) => new Date(end).toLocaleDateString("en-US", {
  timeZone: "America/New_York", weekday: "short", month: "short", day: "numeric",
});

export function PracticeSchedule({ review }: Pick<Props, "review">) {
  const dates = review.session_ends;
  if (!review.approved || !dates?.length) return null;
  return <small>{review.session_verified ? "Session verified" : "Waiting for a verified session"} · Automatic entries
    from 9:30 AM ET on {dates.map(day).join(" · ")}. Stopping cancels the schedule.</small>;
}

export function PracticeReview({ accountId, configId, review, busy, blocked, onChange, resumeAfterDeployment }: Props) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [owner, setOwner] = useState(false);
  const [direct, setDirect] = useState(false);
  const [noCopy, setNoCopy] = useState(false);
  const [count, setCount] = useState(0);
  const [automatic, setAutomatic] = useState(false);
  const { version, expires_at, session_ends: dates = [] } = review;
  const selected = dates.slice(0, count);
  const ready = owner && direct && noCopy && !busy && !blocked
    && (count ? automatic && count === selected.length : !!expires_at);
  if (!expires_at && !dates.length) return <small>Entries are closed for this session. TopBot still manages protected trades.</small>;
  const end = expires_at && easternTime(Date.parse(expires_at));
  if (review.approved && expires_at) return <small>
    {dates.length ? <>Approved for {dates.map(day).join(" · ")}. Press Start to enable the schedule.</>
      : <>Last entry {lastWallEntry(expires_at)} · Approved until {end}</>} · <button className="underline" disabled={busy}
    onClick={() => void onChange({ config_id: configId, version, action: "revoke" })}>Revoke approval</button></small>;

  return <>
    <button className="topbot-run-button" disabled={busy || blocked}
      onClick={() => { setCount(0); setAutomatic(false); setOwner(false); setDirect(false); setNoCopy(false); dialog.current?.showModal(); }}>
      {busy ? "Verifying…" : "Review practice account"}
    </button>
    <dialog className="practice-review" ref={dialog} aria-labelledby="practice-heading">
      <h2 id="practice-heading">Review practice account</h2>
      <p>Check account {accountId} in TopstepX.</p>
      {dates.length > 0 && <label className="practice-sessions">Entry schedule
        <select value={count} onChange={e => {
          setCount(Number(e.target.value)); setAutomatic(false); setOwner(false); setDirect(false); setNoCopy(false);
        }}>
          <option value={0}>{expires_at ? "Today only" : "Choose upcoming sessions"}</option>
          {dates.map((date, i) => (i || !expires_at) ?
            <option key={date} value={i + 1}>{i + 1} {i ? "sessions" : "session"} through {day(date)}</option> : null)}
        </select>
      </label>}
      {count > 0 ? <>
        <p>Scanning starts at 9:30 AM ET after account checks.</p>
        <table><thead><tr><th>Session</th><th>Last entry</th><th>Cutoff</th></tr></thead>
          <tbody>{selected.map(date => <tr key={date}>
            <td>{day(date)}</td><td>{lastWallEntry(date)}</td><td>{easternTime(Date.parse(date))}</td>
          </tr>)}</tbody></table>
      </> : expires_at ? <p><strong>Last entry {lastWallEntry(expires_at)}.</strong> TopBot reserves the final 126 seconds.</p>
        : <p>Today’s entries are closed. Choose the dates you want to approve.</p>}
      <p>{resumeAfterDeployment
        ? "After a verified deployment, a running bot can resume on the remaining approved dates if all checks pass. A manual stop, safety block or unexpected restart cancels the schedule."
        : "A manual stop, safety block or restart clears approval."}</p>
      <p>A trade with a verified stop and target stays open when entry approval ends. TopBot manages it until a stop, target, risk limit or the safety close at 4:07 PM ET on regular days. Short sessions close earlier.</p>
      <label><input type="checkbox" checked={owner} onChange={e => setOwner(e.target.checked)} />
        <span>I own {review.provider_name} and verified it is a Practice account.</span></label>
      <label><input type="checkbox" checked={noCopy} onChange={e => setNoCopy(e.target.checked)} />
        It is neither a copier leader nor a follower.</label>
      <label><input type="checkbox" checked={direct} onChange={e => setDirect(e.target.checked)} />
        My personal PC sends orders directly to Topstep without a VPN, VPS or remote relay.</label>
      {count > 0 && <label><input type="checkbox" checked={automatic} onChange={e => setAutomatic(e.target.checked)} />
        After I select Start practice bot, TopBot may automatically scan and place Practice orders on these dates.</label>}
      {!count && <p>The bot stays stopped until you select Start practice bot.</p>}
      <footer>
        <button onClick={() => dialog.current?.close()}>Cancel</button>
        <button className="topbot-run-button" disabled={!ready}
          onClick={() => {
            const expiry = count ? selected[count - 1] : expires_at;
            if (!ready || !expiry || !owner || !direct || !noCopy) return;
            dialog.current?.close();
            void onChange({ config_id: configId, version, action: "approve", expires_at: expiry,
              ...(count ? { session_ends: selected, confirmed_automatic_entries: true as const } : {}),
              confirmed_practice_owner: owner, confirmed_direct_device: direct, confirmed_no_copier: noCopy });
          }}>{count ? `Approve ${count} session${count > 1 ? "s" : ""}` : end ? `Approve until ${end}` : "Approve dates"}</button>
      </footer>
    </dialog>
  </>;
}
