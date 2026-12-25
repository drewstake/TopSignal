import type { IPrimitivePaneRenderer, IPrimitivePaneView, ISeriesPrimitive, ITimeScaleApi, MouseEventParams, SeriesAttachedParameter, Time } from "lightweight-charts";
import type { FeedHealth } from "./OptionsFeedHealth";
import { drawDepth, projectDepth, type DepthBar, type DepthColors, type RestingBook } from "./restingDepth";

const depthTime = new Intl.DateTimeFormat("en-US", { timeZone:"America/New_York",
  month:"short", day:"numeric", hourCycle:"h23", hour:"2-digit", minute:"2-digit", second:"2-digit" });

// Leave room for the level badges and, when enabled, the resting book.
export const levelSpace = (width: number, resting = false) => resting ? Math.min(260, width/3) : Math.min(180, width/4);
export function returnToLive(scale: ITimeScaleApi<Time>, resting = false) {
  scale.scrollToPosition(levelSpace(scale.width(), resting) / scale.options().barSpacing, true);
}

type Side = "C" | "P";
interface Wall {
  side: Side; rank: number; strike: number; price: number; exposure: number; oi: number;
  expirations: string[]; quoted: number; strength?: number; changes?: Record<string, number|null>;
}
type Migration = { shift: number; change: number|null };
type FlowLine = { side: Side; strike: number; expiry: string; volume: number; oi: number; ratio: number|null;
  change: number|null; unusual: boolean; pressure: string|null; premium: number|null; gamma: number|null };
export interface OptionsContext {
  available: number; contract: string; expiration: string; walls: Wall[]; net: number;
  regime?: string|null; confidence?: string|null; flip: { price: number; strike: number }|null;
}
export interface QqqSnapshot {
  spot_source?: "public" | "webull";
  contract: string; available: number; qqq: number; qqq_at: number; future: number; future_at: number;
  ratio: number; duration: number; public_front_ms?: number|null; expirations: string[]; available_expirations: number;
  partition?: "front" | "wide";
  walls: Wall[]; net: number; totals: Record<Side, number>; coverage: Record<string, number>;
  flip: {price: number; strike: number} | null;
  oi_peaks: Record<Side, {strike: number; price: number; oi: number}>;
  oldest?: number; received_expirations?: number; repairs?: number; confidence?: string; regime?: string; analysis_unavailable?: boolean;
  clusters?: {strike: number; price: number; low: number; high: number; exposure: number; share: number}[];
  zero?: {net: number; share: number}|null;
  model_check?: {checked: number; delta_checked?: number; coverage: number; gamma_error?: number|null;
    options_close?: {gamma_error: number|null; delta_mae: number|null};
    delta_mae?: number|null; delta_shares?: number; vanna_shares?: number; charm_shares?: number;
    atm_iv?: number; move?: number; skew?: number};
  attribution?: {seconds: number; matched: number; price: number; volatility: number; time: number;
    reported_oi: number; residual: number}|null;
  trends?: {minutes: number; seconds: number; net: number; C: Migration; P: Migration; flip_shift: number|null;
    signed_contracts?: number; classified?: number; signed_gamma?: number}[];
  flow?: {seconds: number|null; contracts: number|null; gamma: number|null; buys: number|null; sells: number|null;
    premium: number|null; signed_gamma: number|null; priced: number; signed: number; compared: number;
    resets: number; unusual: number; leaders: FlowLine[]};
}
export type Status = "live" | "closed" | "stale" | "unavailable";
export interface Feed {
  near_spot?: Record<Side, {expected:number; used:number}>;
  health?: FeedHealth;
  scope: string; status: Status; reason?: string; expired?: boolean; server_time: number; expires: number; close: number;
  storage_warning?: boolean; snapshot: QqqSnapshot | null;
  attempts?: number; complete?: number; observation_warning?: boolean; archive_failures?: number;
  webull?: {status: string; cached?: boolean; attempts: number; responses?: number; matches: number; at?: number; latency_ms?: number;
    public_ms?: number|null; public_fresh?: number; fresh?: number; returned?: number; oi_pairs?: number;
    requested?: number; matched?: number; gamma_gap?: number|null; mid_gap?: number|null; oi_match?: number|null;
    gamma_pairs?: number; mid_pairs?: number; age?: number|null; public_age?: number|null};
}
export interface Settings {
  show: boolean; calls: boolean; puts: boolean; flip: boolean; secondary: boolean; clusters: boolean;
  move: boolean; count: number; scope: string;
}
export const defaults: Settings = {
  show: true, calls: true, puts: true, flip: true, secondary: true, clusters: false, move: false, count: 2, scope: "auto",
};
export const scopes: Record<string, string> = {
  auto: "0DTE or nearest", today: "0DTE only", nearest: "Nearest active", week: "Next 7 days", all: "All expirations",
};
export const price = (value: number) => value.toLocaleString("en-US", {minimumFractionDigits: 2, maximumFractionDigits: 2});
export const usd = (value: number) => value.toLocaleString("en-US", {
  style: "currency", currency: "USD", notation: "compact", minimumFractionDigits: 0, maximumFractionDigits: 2,
});
export const age = (seconds: number) => {
  const n = Math.max(0, Math.floor(seconds));
  return n < 60 ? n + "s" : n < 3600 ? Math.floor(n / 60) + "m" : Math.floor(n / 3600) + "h";
};

export interface QqqLine {
  optionKey?: string;
  id?: string;
  selected?: boolean;
  badgeOnly?: boolean;
  short?: string[]; // Badge text for narrow charts, in place of the bare price
  width?: number;
  zone?: { low: number; high: number };
  band?: boolean;
  freshness?: string;
  source?: string;
  label: string; price: number; color: string; secondary: boolean; dashed: boolean; muted: boolean;
  detail: string[]; quoted: number; clockOffset: number;
}
const paint = { C: "#ff676e", P: "#35d599", flip: "#be94ff" };
export function providers(data: QqqSnapshot) {
  return data.coverage.webull ? (data.coverage.public ? "Webull + Public" : "Webull") : "Public.com";
}
function expiry(days: string[]) {
  return days.length <= 2 ? days.join(" · ") : `${days[0]} – ${days.at(-1)}  (${days.length})`;
}
export function chartLines(data: QqqSnapshot, prefs: Settings, status: Status, clockOffset: number): QqqLine[] {
  if (!prefs.show || status === "unavailable") return [];
  const prefix = status === "live" ? "" : status === "closed" ? "CLOSED  " : "STALE  ";
  const common = { muted: status !== "live", clockOffset, source: providers(data) };
  const lines = data.walls.filter(w => (w.side === "C" ? prefs.calls : prefs.puts) &&
    w.rank <= (prefs.secondary ? prefs.count : 1)).map(w => ({
    ...common, price: w.price, color: paint[w.side], secondary: w.rank > 1, dashed: w.rank > 1,
    label: prefix + (w.side === "C" ? "CALL WALL" : "PUT WALL") + (w.rank > 1 ? " " + w.rank : ""),
    detail: [
      `QQQ $${price(w.strike)}  ·  ${usd(w.exposure)} / 1%`,
      `Daily OI  ${w.oi.toLocaleString("en-US")} contracts` +
        (w.strength == null ? "" : ` · ${Math.round(w.strength*100)}% of side`),
      `Expiry  ${expiry(w.expirations)}`,
    ],
    quoted: w.quoted,
  }));
  if (data.flip && prefs.flip) lines.push({
    ...common, price: data.flip.price, color: paint.flip, secondary: false, dashed: true,
    label: prefix + "GAMMA FLIP", quoted: data.qqq_at,
    detail: [`QQQ $${price(data.flip.strike)}  ·  modeled net zero`,
      "Daily OI  ·  long calls, short puts assumed", `Expiry  ${expiry(data.expirations)}`],
  });
  if (prefs.clusters) for (const zone of data.clusters ?? []) {
    const coincident = lines.find(line => line.price === zone.price);
    if (coincident) {
      coincident.label += " + CLUSTER";
      coincident.detail[2] += ` · cluster ${(zone.share*100).toFixed(1)}%`;
      continue;
    }
    lines.push({...common, price: zone.price, color: "#e8b968", secondary: true, dashed: true,
      label: prefix+"CLUSTER", quoted: data.oldest ?? data.qqq_at, detail: [
        `QQQ $${zone.low} – $${zone.high} · gross concentration`,
        `${usd(zone.exposure)} · ${(zone.share*100).toFixed(1)}% of gross`, expiry(data.expirations)]});
  }
  const move = data.model_check?.move;
  if (prefs.move && move) for (const sign of [1, -1]) {
    const level = Math.round((data.qqq+sign*move)*data.ratio*4)/4;
    lines.push({...common, price: level, color: "#77b9ec", secondary: true, dashed: true,
      label: prefix+(sign > 0 ? "+1σ" : "−1σ"), quoted: data.oldest ?? data.qqq_at, detail: [
        `QQQ ±$${price(move)} · ATM volatility`, "Modeled move to equity close", data.expirations[0]]});
  }
  return lines.sort((a, b) => Number(a.secondary) - Number(b.secondary));
}

export interface Placement {
  line: QqqLine; y: number; labelY: number | null;
  zone?: { top: number; bottom: number };
}
export function layout(lines: QqqLine[], coordinate: (price: number) => number | null, height: number, occupied: number[]) {
  const items: Placement[] = [];
  const reservedCount = occupied.length;
  for (const line of lines) {
    const y = coordinate(line.price);
    if (y == null || !Number.isFinite(y)) continue;
    let zone: Placement["zone"];
    if (line.zone) {
      const a = coordinate(line.zone.high), b = coordinate(line.zone.low);
      if (a != null && b != null && Number.isFinite(a) && Number.isFinite(b))
        zone = { top: Math.min(a,b), bottom: Math.max(a,b) };
    }
    if (y < 0 || y > height) {
      if (zone && zone.top < height && zone.bottom > 0) items.push({line, y, labelY: null, zone});
      continue;
    }
    const anchor = Math.max(12, Math.min(y, height-12));
    let labelY = null;
    for (let step = 0; step <= 54; step += 3) {
      const candidate = [anchor-step, anchor+step].find(v =>
        v >= 11 && v <= height-11 && occupied.every((existing,i) =>
          Math.abs(existing-v) >= (line.badgeOnly && i < reservedCount ? 12 : 22)));
      if (candidate !== undefined) {
        labelY = candidate;
        occupied.push(candidate);
        break;
      }
    }
    items.push({line, y, labelY, zone});
  }
  return items;
}

// Price coordinates are obtained on each pane draw. No data series or autoscale
// contribution, and the canvas never takes pointer capture from chart tools.
export class QqqOverlay implements ISeriesPrimitive {
  // Terminal walls span the right half of the pane. The live guide and
  // interactive area follow the latest candle as the user pans.
  private readonly currentBar?: () => Time | undefined;
  constructor(currentBar?: () => Time | undefined) { this.currentBar = currentBar; }
  onSelect?: (line: QqqLine) => void;
  profile: { price: number; fraction: number; poc: boolean }[] = [];
  reference: number | null = null;
  setReference(price: number | null) { this.reference = price; }
  setProfile(profile: QqqOverlay["profile"]) { this.profile = profile; }
  setSelect(fn?: (line: QqqLine) => void) { this.onSelect = fn; }
  private api?: SeriesAttachedParameter;
  private lines: QqqLine[] = [];
  private placements: Placement[] = [];
  private hover?: QqqLine;
  private left = 0;
  private wallLeft = 0;
  private right = 0;
  private depth?: { book: RestingBook; tick: number; colors: DepthColors };
  private cursor?: { x: number; y: number };
  private depthHover?: DepthBar;
  private labels = new Map<QqqLine, {left: number; right: number}>();

  setDepth(book: RestingBook | null, tick: number, colors: DepthColors) {
    this.depth = book && book.bids[0]?.[0] < book.asks[0]?.[0] && tick > 0 &&
      book.bids[0][3] !== false && book.asks[0][3] !== false ? {book, tick, colors} : undefined;
    this.api?.requestUpdate();
  }

  private hit = ({point, paneIndex}: MouseEventParams<Time>) => {
    const items = point && !paneIndex && point.x >= this.left && point.x <= this.right ? this.placements : [];
    const item = point && (items.find(p => {
      const bounds = this.labels.get(p.line);
      return bounds && p.labelY !== null && point.x >= bounds.left && point.x <= bounds.right &&
        Math.abs(point.y-p.labelY) <= 10;
    }) ?? items.find(p => !p.line.badgeOnly && !p.zone && Math.abs(point.y-p.y) <= 5) ??
      items.find(p => p.zone && point.x >= this.wallLeft && point.y >= p.zone.top && point.y <= p.zone.bottom));
    return item?.line;
  };
  private click = (param: MouseEventParams<Time>) => {
    const line = this.hit(param);
    if (line) this.onSelect?.(line);
  };
  private crosshair = (param: MouseEventParams<Time>) => {
    const previous = this.cursor;
    this.cursor = !param.paneIndex ? param.point : undefined;
    const line = this.hit(param);
    const changed = previous?.y !== this.cursor?.y || previous?.x !== this.cursor?.x;
    if (line !== this.hover || (changed && this.depth && ((previous?.x ?? 0) > this.right || (this.cursor?.x ?? 0) > this.right))) {
      this.hover = line;
      this.api?.requestUpdate();
    }
  };

  attached(api: SeriesAttachedParameter) {
    this.api = api;
    api.chart.subscribeCrosshairMove(this.crosshair);
    api.chart.subscribeClick?.(this.click);
  }
  detached() {
    this.api?.chart.unsubscribeCrosshairMove(this.crosshair);
    this.api?.chart.unsubscribeClick?.(this.click);
    this.api = undefined;
  }
  update(lines: QqqLine[]) {
    const hovered = this.hover;
    this.hover = lines.find(l => l.label === hovered?.label && l.price === hovered.price);
    // Give VWAP its price first. Other badges have horizontal guides and
    // can move aside without detaching the VWAP label from the curve.
    const pinned = lines.find(l => l.badgeOnly);
    this.lines = pinned ? [pinned, ...lines.filter(l => l !== pinned)] : lines;
    this.api?.requestUpdate();
  }

  private strokes: IPrimitivePaneRenderer = {
    draw: target => target.useMediaCoordinateSpace(({context: ctx, mediaSize: {width, height}}) => {
      this.right = width;
      this.depthHover = undefined;
      this.placements = [];
      if (!this.api || (!this.currentBar && !this.lines.length && !this.profile.length)) return;
      const {series, chart} = this.api;
      const y = (p: number) => series.priceToCoordinate(p);
      for (const bin of this.profile) {
        const top = y(bin.price + .125), bottom = y(bin.price - .125);
        if (top == null || bottom == null || top > height || bottom < 0) continue;
        ctx.fillStyle = bin.poc ? "rgba(243,189,95,.85)" : "rgba(111,172,236,.35)";
        ctx.fillRect(0, top, bin.fraction * width * .14, Math.max(bin.poc ? 2 : 1, bottom-top));
      }
      if (this.currentBar) {
        const time = this.currentBar();
        const x = time == null ? null : chart.timeScale().timeToCoordinate(time);
        if (x == null || !Number.isFinite(x) || x < 0 || x >= width) return;
        this.left = x;
      }
      // Reserve the depth strip for labels and hit testing. Paint the bars
      // last so extended walls and the price guide don't obscure quantities.
      let depthArgs: Parameters<typeof drawDepth> | undefined;
      if (this.currentBar && this.depth && width-this.left >= 48 && Date.now()-this.depth.book.timestampMs <= 2000) {
        const {book, colors, tick} = this.depth;
        const depth = projectDepth(book, y, height, v => series.coordinateToPrice?.(v) ?? null);
        const first = depth.bars[0];
        if (first) {
          const span = Math.min(140, Math.floor((width-this.left)*.35));
          this.right = width-span-5;
          const cursor = this.cursor;
          const step = Math.abs((y(first.price+tick) ?? first.y)-first.y);
          if (cursor && cursor.x > this.right) {
            let nearest = Math.min(6, Math.max(1, step/2));
            for (const bar of depth.bars) {
              const distance = Math.abs(cursor.y-bar.y);
              if (distance <= nearest) { this.depthHover = bar; nearest = distance; }
            }
          }
          depthArgs = [ctx, depth, colors, width, span, step, this.depthHover];
        }
      }
      const span = this.right-this.left;
      this.wallLeft = this.currentBar ? width/2 : 0;
      const wallWidth = width-this.wallLeft;
      const band = this.lines.filter(l => l.band).map(l => y(l.price));
      if (band.length === 2 && band[0] != null && band[1] != null) {
        ctx.fillStyle = "rgba(115,171,245,.085)";
        ctx.fillRect(this.left, band[0], span, band[1]-band[0]);
      }
      const levels = series.priceLines().map(l => l.options());
      const reserved = levels.flatMap(opts => {
        const v = y(opts.price);
        return opts.axisLabelVisible && (opts.title || opts.id === "terminal-live") && v != null ? [Number(v)] : [];
      });
      this.placements = layout(this.lines, y, height, reserved);
      const painted = new Set<number>();
      for (const {line, y, zone} of [...this.placements].reverse()) {
        if (line.badgeOnly) continue;
        ctx.beginPath();
        ctx.globalAlpha = line.selected ? 1 : (line.secondary ? .52 : .85) * (line.muted ? .55 : 1);
        ctx.strokeStyle = line.color;
        ctx.lineWidth = line.selected ? 3 : line.width ?? (line.secondary ? 1 : 1.65);
        // Two sides can legitimately peak at the very same strike. Reveal
        // both colors without shifting either line off the actual tick.
        const shared = painted.has(line.price);
        ctx.setLineDash(shared ? [8, 8] : line.dashed ? [6, 5] : []);
        ctx.lineDashOffset = shared ? 8 : 0;
        painted.add(line.price);
        if (line.zone) {
          if (!zone || zone.bottom <= zone.top) continue;
          // Strength changes the tint, never the price boundaries.
          const alpha = ctx.globalAlpha;
          ctx.fillStyle = line.color;
          ctx.globalAlpha = alpha * (line.selected ? .32 : .12 + .05 * (line.width ?? 1));
          ctx.fillRect(this.wallLeft, zone.top, wallWidth, zone.bottom-zone.top);
          ctx.globalAlpha = alpha;
          ctx.lineWidth = line.selected ? 2 : 1;
          ctx.strokeRect(this.wallLeft, zone.top, wallWidth, zone.bottom-zone.top);
          continue;
        }
        ctx.moveTo(this.left, y);
        ctx.lineTo(this.right, y);
        ctx.stroke();
      }
      const live = this.currentBar && levels.find(l => l.id === "terminal-live");
      const at = live ? y(live.price) : null;
      if (live && at != null && at >= 0 && at <= height) {
        ctx.beginPath();
        ctx.globalAlpha = 1;
        ctx.strokeStyle = live.color;
        ctx.lineWidth = live.lineWidth;
        ctx.setLineDash([4, 4]);
        ctx.lineDashOffset = 0;
        ctx.moveTo(this.left, at);
        ctx.lineTo(width, at);
        ctx.stroke();
      }
      if (depthArgs) drawDepth(...depthArgs);
    }),
  };

  private badges: IPrimitivePaneRenderer = {
    draw: target => target.useMediaCoordinateSpace(({context: ctx, mediaSize: {width, height}}) => {
      this.labels.clear();
      const right = this.right-13;
      ctx.textBaseline = "middle";
      ctx.font = "600 11px Segoe UI, sans-serif";
      for (const {line, y, labelY} of this.placements) {
        if (labelY === null) continue;
        const value = price(line.price);
        const start = line.zone ? Math.max(this.left, this.wallLeft) : this.left;
        const text = [line.label + "   " + value, line.label, ...line.short ?? [value]]
          .find(t => ctx.measureText(t).width + 20 <= right-start);
        if (!text) continue;
        const w = ctx.measureText(text).width+16;
        const left = line.badgeOnly ? this.left+12 : right-w;
        this.labels.set(line, {left, right:left+w});
        ctx.globalAlpha = line.secondary || line.muted ? .84 : .98;
        ctx.strokeStyle = line.color;
        ctx.lineWidth = 1;
        if (!line.badgeOnly || labelY !== y) {
          ctx.beginPath();
          ctx.moveTo(line.badgeOnly ? left+2 : right-2, labelY);
          ctx.lineTo(line.badgeOnly ? this.left : this.right, y);
          ctx.stroke();
        }
        ctx.fillStyle = line.selected ? line.color : "#101920";
        ctx.beginPath();
        ctx.roundRect(left, labelY-9, w, 18, 4);
        ctx.fill();
        ctx.stroke();
        ctx.fillStyle = line.selected ? "#101920" : line.color;
        ctx.fillText(text, left+8, labelY+.5);
      }
      if (this.depthHover && this.depth) {
        const {price: at, side, size, y, updatedMs, cached} = this.depthHover;
        const text = side+"  "+price(at)+"  ·  "+size.toLocaleString("en-US")+(size === 1 ? " contract" : " contracts");
        const detail = (cached ? "Cached · Last seen " : "Live · Updated ")+depthTime.format(updatedMs ?? this.depth.book.timestampMs)+" ET";
        const w = Math.min(width-12, Math.max(ctx.measureText(text).width,ctx.measureText(detail).width)+20);
        const x = Math.max(6, this.right-w-6), top = Math.max(0, Math.min(height-42, y > height/2 ? y-54 : y+12));
        ctx.globalAlpha = 1;
        ctx.fillStyle = "#0b141c";
        ctx.beginPath();
        ctx.roundRect(x, top, w, 42, 4);
        ctx.fill();
        ctx.fillStyle = cached ? "#ffcf89" : "#bbcad7";
        ctx.fillText(detail, x+10, top+29, w-20);
        ctx.fillStyle = side === "Bid" ? this.depth.colors.positive : this.depth.colors.negative;
        ctx.fillText(text, x+10, top+13, w-20);
        return;
      }
      const hovered = this.placements.find(p => p.line === this.hover);
      if (!hovered) return;
      const {line, y} = hovered;
      const distance = this.reference === null ? "" : "   " + (line.price >= this.reference ? "+" : "") +
        (line.price-this.reference).toFixed(2)+" pts";
      const rows = [line.label+"   "+price(line.price)+distance, ...line.detail,
        (line.source ?? "QQQ")+"  ·  "+(line.freshness ?? "quote age ") + age(Date.now()/1000+line.clockOffset-line.quoted)];
      const x = 12;
      const size = rows.length*18+10;
      const top = y > height/2 ? 28 : Math.max(0,height-size-10);
      const w = Math.min(width-x-6, line.id ? 345 : 278);
      ctx.globalAlpha = .98;
      ctx.fillStyle = "#0b141c";
      ctx.strokeStyle = line.color;
      ctx.beginPath();
      ctx.roundRect(x, top, w, size, 7);
      ctx.fill();
      ctx.stroke();
      rows.forEach((row, i) => {
        ctx.fillStyle = i === 0 ? line.color : "#e2e8f0";
        ctx.font = i === 0 ? "bold 12px Segoe UI" : "12px Segoe UI";
        ctx.fillText(row, x+11, top+15+18*i, w-22);
      });
    }),
  };
  private views: IPrimitivePaneView[] = [
    { zOrder: () => "bottom", renderer: () => this.strokes },
    { zOrder: () => "top", renderer: () => this.badges },
  ];
  paneViews() { return this.views; }
}
