import { useEffect, useRef, useState } from "react";
import { requestMultipart } from "../../lib/api";
import { Button } from "../../components/ui/Button";

interface Preview {
  id: string; source: string; trade_date: string; stage: string; rows: number; duplicates: number; existing: boolean;
  issues: Record<string, number>; revisions: {id: string; stage: string; received: number; published:number|null}[];
  sample: {delivery: string; strike: number; right: string; oi: number | null}[];
}
export function NasdaqGexImport({ onSaved }: { onSaved: () => void }) {
  const form = useRef<HTMLFormElement>(null);
  const active = useRef<AbortController | null>(null);
  const [preview, setPreview] = useState<Preview | null>(null);
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);
  useEffect(() => () => active.current?.abort(), []);
  async function submit(commit: boolean) {
    if (!form.current?.reportValidity()) return;
    const controller = new AbortController();
    active.current = controller;
    const formData = new FormData(form.current);
    if (commit && preview) formData.set("expected_id", preview.id);
    setBusy(true); setMessage("");
    try {
      const path = "/api/market-data/nasdaq-gex/imports/";
      const options = { formData, signal: controller.signal };
      if (commit) {
        const result = await requestMultipart<{duplicate: boolean}>(path+"confirm", options);
        if (!controller.signal.aborted) {
          setMessage(result.duplicate ? "This revision is already saved." : "Revision saved. Levels refreshed.");
          setPreview(null); onSaved();
        }
      } else {
        const result = await requestMultipart<Preview>(path+"preview", options);
        if (!controller.signal.aborted) setPreview(result);
      }
    } catch (e) {
      if (!controller.signal.aborted) setMessage(e instanceof Error ? e.message : "Could not read the options file.");
    } finally { if (!controller.signal.aborted) setBusy(false); }
  }
  return <details className="mt-2"><summary className="cursor-pointer">Import daily options</summary>
    <form ref={form} className="mt-2 space-y-2" onChange={() => {setPreview(null); setMessage("");}}
      onSubmit={e => {e.preventDefault(); void submit(false);}}>
      <p>Choose <b>Download option chain CSV</b> for one session, then preview the original file. <a className="underline" href="https://trading-commodity.com/download/nq/" target="_blank" rel="noreferrer">Free NQ export</a></p>
      <fieldset disabled={busy} className="space-y-2">
        <input type="file" name="file" required accept=".csv,text/csv" aria-label="NQ options CSV"/>
        <details><summary className="cursor-pointer">Metadata for other permitted exports</summary>
          <div className="mt-2 flex flex-wrap gap-3">
            <label>Source <input name="source" maxLength={120} /></label>
            <label>Trade date <input name="trade_date" type="date"/></label>
            <label>Revision <select name="stage"><option value="unclassified">Unclassified</option><option>preliminary</option><option>final</option></select></label>
            <label>Source publication <input name="published_at" placeholder="ISO time with UTC offset"/></label>
          </div><p>Use the normalized header in the GEX import guide. Publication is optional. TopSignal records receipt on confirmation.</p>
          <code className="block select-all break-all">series,underlying,expiry_at,exercise,strike,right,multiplier,open_interest,oi_as_of,iv,option_price,vol_as_of,future_price,future_as_of</code>
        </details>
        <Button size="sm" variant="secondary" type="submit">Preview file</Button>
      </fieldset>
    </form>
    {preview && <div className="mt-2 space-y-1" aria-label="Options import preview">
      <p>{preview.source} · {preview.trade_date} · {preview.stage} · {preview.rows.toLocaleString()} unique series/strikes · {preview.duplicates} duplicate rows · {preview.revisions.length} recent prior revision(s).</p>
      {Object.entries(preview.issues).map(([issue,count]) => <p key={issue}>{issue} · {count} rows</p>)}
      {preview.revisions.length>0 && <details><summary>Earlier revisions</summary>{preview.revisions.map(r=><p key={r.id}>{r.stage} · received {new Date(r.received*1000).toISOString()} · published {r.published ? new Date(r.published*1000).toISOString() : "unreported"}</p>)}</details>}
      <p>Sample · {preview.sample.map(r => `${r.delivery} ${r.strike}${r.right} (OI ${r.oi ?? "unknown"})`).join(" · ")}</p>
      {preview.existing ? <p>This exact revision is already saved.</p> :
        <Button size="sm" disabled={busy} onClick={() => void submit(true)}>Import this revision</Button>}
    </div>}
    {message && <p role="status">{message}</p>}
  </details>;
}
