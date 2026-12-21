import { useRef, type ButtonHTMLAttributes, type ReactNode } from "react";
import { clamp } from "./layout";

const glyphs = {
  pair: "M3 4h18v16H3zM12 4v16M6 13l2-3 2 1M14 14l2-4 2 2",
  screen: "M3 4h18v13H3zM9 21h6m-3-4v4",
  maximize: "M4 9V4h5m6 0h5v5m0 6v5h-5m-6 0H4v-5",
  restore: "M4 9h5V4m6 0v5h5m0 6h-5v5m-6 0v-5H4",
  close: "M6 6l12 12M6 18 18 6", hide: "M5 12h14",
  grip: "M9 5v1m0 5v1m0 5v1M15 5v1m0 5v1m0 5v1",
  layers: "M2 7l10-5 10 5-10 5z M2 12l10 5 10-5 M2 17l10 5 10-5",
  measure: "M2 16 16 2l6 6L8 22z M6 12l3 3m0-6 2 2m1-5 3 3",
  live: "M4 5l10 7-10 7zM18 5v14",
  center: "M5 9V4h5m4 0h5v5m0 6v5h-5m-4 0H5v-5M2 12h20",
  layout: "M3 4h18v16H3z M3 15h18 M15 4v11 M15 10h6",
  reset: "M3 4v6h6M4 10a8 8 0 1 1 1 7",
  save: "M4 3h13l4 4v14H4zM8 3v6h8V3M8 21v-7h9v7",
  keys: "M2 5h20v14H2zM6 10h.1m4 0h.1m4 0h.1m4 0h.1M8 14h8",
  chart: "M4 4v16h16 M8 13l4-5 3 3 5-6",
  book: "M4 5h16M4 10h12M4 15h9M4 20h16",
  levels: "M3 6h12m4 0h2M3 12h4m4 0h10M3 18h12m4 0h2",
  arrow: "M4 12h16m-5-5 5 5-5 5",
};
export function Glyph({ name }: { name: keyof typeof glyphs }) {
  return <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={name === "grip" ? 3 : 1.7}
    strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" width="17" height="17"><path d={glyphs[name]}/></svg>;
}
export function Tool({ icon, title, children, ...rest }: ButtonHTMLAttributes<HTMLButtonElement> & { icon: keyof typeof glyphs; title: string }) {
  return <button type="button" className="tm-tool" aria-label={title} title={title} {...rest}><Glyph name={icon}/>{children}</button>;
}
export function NumberField({ label, value, min = 1, max, set }: {
  label: string; value: number; min?: number; max: number; set: (n: number) => void;
}) {
  return <label>{label}<input key={value} type="number" min={min} max={max} defaultValue={value}
    onKeyDown={e => { if (e.key === "Enter") { e.preventDefault(); e.currentTarget.blur(); } }}
    onBlur={e => { const n = clamp(Math.round(Number(e.target.value)) || value, min, max); e.target.value = String(n); set(n); }}/></label>;
}
export function Popup({ icon, title, children, caption }: {
  icon: keyof typeof glyphs; title: string; children: ReactNode; caption?: string;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  return <>
    <Tool icon={icon} title={title} onClick={() => ref.current?.showModal()}>{caption}</Tool>
    <dialog className="tm-dialog" ref={ref} aria-label={title} onClick={e => { if (e.target === ref.current) ref.current.close(); }}>
      <div><header><strong>{title}</strong><Tool icon="close" title="Close" onClick={() => ref.current?.close()}/></header>{children}</div>
    </dialog>
  </>;
}
