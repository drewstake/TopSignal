import { BOT_CHART_TIMEFRAMES, type BotChartTimeframeId } from "../bot/botChartData";

export const tabs = ["Options", "GEX", "Heatmap", "Footprint", "Order Flow", "Time & Sales", "Volume Profile", "Context"] as const;
export type Tab = typeof tabs[number];
export const panels = ["Chart", "Order book", "Key levels", "Analytics"] as const;
export type Panel = typeof panels[number];
export const layers = {
  qqq: "QQQ walls", spy: "SPY walls · 0DTE",
  ndx: "NDX gamma", overlaps: "Nearby levels on hover", sweeps: "MNQ breaks & reclaims",
  calls: "Call walls", puts: "Put walls", secondary: "Secondary walls", flip: "Gamma flip",
  clusters: "Gamma concentrations", move: "Expected move", liquidity: "Liquidity levels", resting: "Resting orders",
  previous: "Previous high / low", overnight: "Overnight high / low", opening: "Opening range · 15m",
  session: "Session high / low", profile: "Volume profile", vwap: "VWAP line", vwapLabel: "5m VWAP label",
  averages: "Moving averages", volume: "Volume bars", weighted: "Weight walls by strength", grid: "Grid", hollow: "Hollow up candles",
  ema: "Exponential averages",
};
export type Layer = keyof typeof layers;
export const contextSections = {
  stocks: "Nasdaq participation", event: "MNQ breaks & reclaims", gamma: "NDX positioning",
  confirmation: "SPX & SPY", volatility: "VIX & option IV", premium: "Webull prints",
};
export type ContextSection = keyof typeof contextSections;
export const overview = {
  name: "Overview", order: [...panels], hidden: [] as Panel[], max: null as Panel | null,
  width: 75, height: 66, split: 55, tab: "Options" as Tab, flow: false,
  source: "qqq" as "qqq" | "nq" | "compare", scope: "auto",
  frame: "5m" as BotChartTimeframeId, depth: "20", count: 3, fast: 9, slow: 21,
  minSize: 1, minutes: 5, center: true, cachedDepth: true, cachedOpacity: 25,
  context: { stocks:true, event:true, gamma:true, confirmation:true, volatility:true, premium:true },
  flags: { qqq: true, spy: true, ndx:false, overlaps:false, sweeps:false, calls: true, puts: true, secondary: false, flip: true, clusters: false, move: false, liquidity: false, resting: true,
    previous: false, overnight: false, opening: false, session: false, vwap: true, vwapLabel: true, profile: false, averages: false,
    volume: true, weighted: true, grid: true, hollow: false, ema: true },
};
export type Layout = typeof overview;
export type Change = (patch: Partial<Layout>) => void;
export const presets: Layout[] = [
  overview,
  { ...overview, name: "Chart Focus", max: "Chart" },
  { ...overview, name: "Order Flow", width: 67, height: 57, tab: "Heatmap", flow: true },
  { ...overview, name: "Options Focus", height: 52, split: 40, tab: "GEX",
    flags: { ...overview.flags, secondary: true, move: true } },
];
export const clamp = (n: number, min: number, max: number) => Math.max(min, Math.min(max, n));
function sanitize(value: unknown): Layout {
  if (!value || typeof value !== "object") return overview;
  const raw = value as Layout;
  const result = { ...overview, flags: { ...overview.flags }, context: { ...overview.context } };
  if (typeof raw.name === "string" && raw.name.trim()) result.name = raw.name.slice(0, 40);
  if (Array.isArray(raw.order) && raw.order.length === panels.length && panels.every(p => raw.order.includes(p))) result.order = raw.order;
  if (Array.isArray(raw.hidden)) result.hidden = panels.filter(p => raw.hidden.includes(p)).slice(0, 3);
  if (panels.includes(raw.max as Panel) && !result.hidden.includes(raw.max as Panel)) result.max = raw.max;
  if (tabs.includes(raw.tab)) result.tab = raw.tab;
  if (["qqq", "nq", "compare"].includes(raw.source)) result.source = raw.source;
  if (typeof raw.scope === "string" && /^(auto|all|next|week|today|\d{4}-\d{2}-\d{2})$/.test(raw.scope)) result.scope = raw.scope;
  if (BOT_CHART_TIMEFRAMES.some(t => t.id === raw.frame)) result.frame = raw.frame;
  if (["10", "20", "50", "all"].includes(raw.depth)) result.depth = raw.depth;
  if ([1, 5, 15, 30].includes(raw.minutes)) result.minutes = raw.minutes;
  for (const key of ["flow", "center", "cachedDepth"] as const) if (typeof raw[key] === "boolean") result[key] = raw[key];
  for (const key of Object.keys(layers) as Layer[]) if (typeof raw.flags?.[key] === "boolean") result.flags[key] = raw.flags[key];
  // Older layouts used one switch for both the line and the label.
  if (typeof raw.flags?.vwapLabel !== "boolean") result.flags.vwapLabel = result.flags.vwap;
  for (const key of Object.keys(contextSections) as ContextSection[])
    if (typeof raw.context?.[key] === "boolean") result.context[key] = raw.context[key];
  for (const [key, min, max] of [["height", 32, 84], ["width", 35, 85], ["split", 20, 80], ["minSize", 1, 10000],
    ["count", 1, 5], ["fast", 1, 500], ["slow", 1, 500], ["cachedOpacity", 15, 75]] as const) {
    if (Number.isFinite(raw[key])) result[key] = clamp(Math.round(raw[key]), min, max);
  }
  return result;
}

export interface Saved {
  current: Layout; saved: Layout[]; instrument: string;
  paired: boolean; mnq: Layout; mes: Layout;
}
export function loadLayouts(key: string): Saved {
  try {
    const raw = JSON.parse(localStorage.getItem(key) || "{}");
    const mnq = sanitize(raw.mnq);
    return { current: sanitize(raw.current), saved: Array.isArray(raw.saved) ? raw.saved.slice(0, 20).map(sanitize) : [],
      paired: raw.paired === true, mnq, mes: {...sanitize(raw.mes), frame:mnq.frame},
      instrument: typeof raw.instrument === "string" ? raw.instrument : "" };
  } catch { return { current: overview, saved: [], instrument: "", paired:false, mnq:overview, mes:overview }; }
}

export function updatePair(state: Saved, side: "mnq" | "mes", patch: Partial<Layout>): Saved {
  const next = {...state, [side]:{...state[side], ...patch}};
  if (patch.frame) {
    next.mnq = {...next.mnq, frame:patch.frame};
    next.mes = {...next.mes, frame:patch.frame};
  }
  return next;
}

export function grid(layout: Layout) {
  const order = layout.order;
  const visible = order.map(panel => layout.max ? layout.max === panel : !layout.hidden.includes(panel));
  const [main, upper, lower, bottom] = visible;
  const top = main || upper || lower;
  const across = main && (upper || lower);
  const down = top && bottom;
  const side = upper && lower;
  const h = down ? layout.height : top ? 100 : 0;
  const s = side ? layout.split : upper ? 100 : 0;
  return {
    across, down, side, visible,
    areas: [
      "1 / 1 / 4 / " + (across ? 2 : 4), "1 / 3 / 2 / 4", "3 / 3 / 4 / 4", "5 / 1 / 6 / 4",
    ],
    style: {
      gridTemplateColumns: across ? "minmax(0,"+layout.width+"fr) 7px minmax(min(310px,42%),"+(100-layout.width)+"fr)"
        : main ? "1fr 0 0" : "0 0 1fr",
      gridTemplateRows: [h*s/100+"fr", side ? "7px" : "0", h*(100-s)/100+"fr", down ? "7px" : "0", 100-h+"fr"].join(" "),
    },
  };
}
