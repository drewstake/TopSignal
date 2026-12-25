import type { BotTimeframeUnit, ProjectXMarketCandle } from "../../lib/types";

/**
 * Candle gap detection and classification for the bot signal chart.
 *
 * A "gap" is a run of expected candle buckets with no data between two loaded
 * candles. Gaps are classified as:
 * - "session": every missing bucket falls inside a scheduled market closure
 *   (CME Globex maintenance/weekend hours plus known equity-index halts and
 *   recurring holidays). These are normal and not a data quality problem.
 * - "data": at least one missing bucket falls inside regular trading hours.
 *   These are provider holes that can be repaired by a bounded refetch.
 */

export type CandleGapKind = "session" | "data";

export interface CandleGap {
  kind: CandleGapKind;
  /** Timestamp (ISO) of the last candle before the gap. */
  beforeTimestamp: string;
  /** Timestamp (ISO) of the first candle after the gap. */
  afterTimestamp: string;
  /** First missing bucket start, epoch ms. */
  fromMs: number;
  /** End of the gap (start of the first present bucket), epoch ms. */
  toMs: number;
  /** Total missing buckets. */
  missingBars: number;
  /** Missing buckets that fall inside regular session hours. */
  missingSessionBars: number;
}

export interface GapRepairWindow {
  start: string;
  end: string;
}

export interface BotCandleFetchQueryWindow extends GapRepairWindow {
  limit: number;
}

export type BotCandleFetchPriority = "foreground" | "background";
export type BotCandleFetchReason =
  | "cold"
  | "missing-tail"
  | "stale-tail"
  | "missing-history"
  | "interior-gap";

export interface BotCandleFetchRequest {
  reason: BotCandleFetchReason;
  priority: BotCandleFetchPriority;
  window: GapRepairWindow;
  limit: number;
  /** Only interior-hole requests trigger the backend automatic-repair path. */
  repair: boolean;
}

export interface BotCandleFetchCacheSnapshot {
  candles: ProjectXMarketCandle[];
  savedAt: Date | string | null;
  /** Query coverage can extend beyond the first/last returned trading bar. */
  coverage?: GapRepairWindow | null;
}

export interface PlanBotCandleFetchesInput {
  /** Full chart range ultimately desired (for example the bot lookback). */
  targetWindow: BotCandleFetchQueryWindow;
  /** Fast first-paint range, normally the 300-bar initial query. */
  initialWindow: BotCandleFetchQueryWindow;
  cache: BotCandleFetchCacheSnapshot | null;
  unit: BotTimeframeUnit;
  unitNumber: number;
  now: Date;
  /** Optional deterministic override; the default scales with the timeframe. */
  staleAfterMs?: number;
  /** Number of bars in a small overlapping tail revalidation. Defaults to 8. */
  tailBars?: number;
  /** Maximum independently repaired interior gaps. Defaults to 3. */
  maxRepairWindows?: number;
  /** Provider-result cap for any one interior repair. Defaults to 500. */
  maxRepairBars?: number;
}

export type BotCandleFetchCacheState = "cold" | "warm-fresh" | "warm-stale";

export interface BotCandleFetchPlan {
  cacheState: BotCandleFetchCacheState;
  cacheUsable: boolean;
  isStale: boolean;
  /** Ordered with every foreground request before all background work. */
  requests: BotCandleFetchRequest[];
  foreground: BotCandleFetchRequest[];
  background: BotCandleFetchRequest[];
}

/** Whether a gap was actually included in one of the bounded repair requests. */
export function isGapCoveredByRepairWindows(gap: CandleGap, windows: readonly GapRepairWindow[]): boolean {
  return windows.some((window_) => {
    const startMs = Date.parse(window_.start);
    const endMs = Date.parse(window_.end);
    return Number.isFinite(startMs) && Number.isFinite(endMs) && gap.fromMs >= startMs && gap.toMs <= endMs;
  });
}

const UNIT_SECONDS_BY_NAME: Record<BotTimeframeUnit, number> = {
  second: 1,
  minute: 60,
  hour: 60 * 60,
  day: 24 * 60 * 60,
  week: 7 * 24 * 60 * 60,
  month: 31 * 24 * 60 * 60,
};

const EASTERN_TIME_ZONE = "America/New_York";
/** Globex maintenance break: 17:00-17:59 ET Monday-Thursday (and Friday close). */
const SESSION_BREAK_START_MINUTES = 17 * 60;
const SESSION_BREAK_END_MINUTES = 18 * 60;
const EQUITY_HALT_START_MINUTES = 16 * 60 + 15;
const EQUITY_HALT_END_MINUTES = 16 * 60 + 30;
const EARLY_CLOSE_MINUTES = 13 * 60;
const LATE_EARLY_CLOSE_MINUTES = 13 * 60 + 15;
const GOOD_FRIDAY_CLOSE_MINUTES = 9 * 60 + 15;
const CME_EQUITY_ROOTS = new Set(["ES", "MES", "NQ", "MNQ", "YM", "MYM", "RTY", "M2K", "EMD", "MME", "NKD", "NIY"]);
/** Cap per-gap bucket scans; beyond this a gap is sampled instead of walked. */
const MAX_GAP_BUCKET_SCAN = 5_000;
const DEFAULT_TAIL_REVALIDATION_BARS = 8;
const DEFAULT_MAX_REPAIR_WINDOWS = 3;
const DEFAULT_MAX_REPAIR_BARS = 500;

const easternHourFormatter = new Intl.DateTimeFormat("en-US", {
  timeZone: EASTERN_TIME_ZONE,
  weekday: "short",
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  hourCycle: "h23",
});

interface EasternHourInfo {
  /** 0 = Sunday ... 6 = Saturday */
  weekday: number;
  year: number;
  month: number;
  day: number;
  hour: number;
}

const WEEKDAY_INDEX: Record<string, number> = {
  Sun: 0,
  Mon: 1,
  Tue: 2,
  Wed: 3,
  Thu: 4,
  Fri: 5,
  Sat: 6,
};

const easternHourInfoCache = new Map<number, EasternHourInfo>();

function easternHourInfo(timestampMs: number): EasternHourInfo {
  const hourKey = Math.floor(timestampMs / 3_600_000);
  const cached = easternHourInfoCache.get(hourKey);
  if (cached) {
    return cached;
  }

  let weekday = 1;
  let year = 1970;
  let month = 1;
  let day = 1;
  let hour = 0;
  for (const part of easternHourFormatter.formatToParts(new Date(hourKey * 3_600_000))) {
    if (part.type === "weekday") {
      weekday = WEEKDAY_INDEX[part.value] ?? 1;
    } else if (part.type === "year") {
      year = Number(part.value);
    } else if (part.type === "month") {
      month = Number(part.value);
    } else if (part.type === "day") {
      day = Number(part.value);
    } else if (part.type === "hour") {
      hour = Number(part.value);
    }
  }

  const info = { weekday, year, month, day, hour };
  if (easternHourInfoCache.size > 20_000) {
    easternHourInfoCache.clear();
  }
  easternHourInfoCache.set(hourKey, info);
  return info;
}

interface CalendarDate {
  year: number;
  month: number;
  day: number;
}

interface EquityHolidaySchedule {
  fullClose: boolean;
  earlyCloseMinutes?: number;
}

function calendarDateValue(value: CalendarDate): number {
  return Date.UTC(value.year, value.month - 1, value.day);
}

function calendarDateFromValue(value: number): CalendarDate {
  const parsed = new Date(value);
  return { year: parsed.getUTCFullYear(), month: parsed.getUTCMonth() + 1, day: parsed.getUTCDate() };
}

function addCalendarDays(value: CalendarDate, days: number): CalendarDate {
  return calendarDateFromValue(calendarDateValue(value) + days * 86_400_000);
}

function sameCalendarDate(left: CalendarDate, right: CalendarDate): boolean {
  return left.year === right.year && left.month === right.month && left.day === right.day;
}

function calendarWeekday(value: CalendarDate): number {
  return new Date(calendarDateValue(value)).getUTCDay();
}

function nthWeekday(year: number, month: number, weekday: number, occurrence: number): CalendarDate {
  const first = { year, month, day: 1 };
  const offset = (weekday - calendarWeekday(first) + 7) % 7;
  return addCalendarDays(first, offset + 7 * (occurrence - 1));
}

function lastWeekday(year: number, month: number, weekday: number): CalendarDate {
  const nextMonth = month === 12 ? { year: year + 1, month: 1, day: 1 } : { year, month: month + 1, day: 1 };
  const last = addCalendarDays(nextMonth, -1);
  return addCalendarDays(last, -((calendarWeekday(last) - weekday + 7) % 7));
}

function nearestWeekday(value: CalendarDate): CalendarDate {
  const weekday = calendarWeekday(value);
  if (weekday === 6) {
    return addCalendarDays(value, -1);
  }
  if (weekday === 0) {
    return addCalendarDays(value, 1);
  }
  return value;
}

function easterSunday(year: number): CalendarDate {
  const a = year % 19;
  const b = Math.floor(year / 100);
  const c = year % 100;
  const d = Math.floor(b / 4);
  const e = b % 4;
  const f = Math.floor((b + 8) / 25);
  const g = Math.floor((b - f + 1) / 3);
  const h = (19 * a + b - d - g + 15) % 30;
  const i = Math.floor(c / 4);
  const k = c % 4;
  const l = (32 + 2 * e + 2 * i - h - k) % 7;
  const m = Math.floor((a + 11 * h + 22 * l) / 451);
  const month = Math.floor((h + l - 7 * m + 114) / 31);
  const day = ((h + l - 7 * m + 114) % 31) + 1;
  return { year, month, day };
}

function usesCmeEquitySchedule(symbol: string | null | undefined): boolean {
  if (!symbol?.trim()) {
    return false;
  }
  return symbol
    .toUpperCase()
    .split(/[^A-Z0-9]+/)
    .some((token) => CME_EQUITY_ROOTS.has(token));
}

// Matches trading_day.py's audited equity overrides. Dates outside that
// inventory use the recurring approximation.
export const EQUITY_CALENDAR_VERSION = "equity-et-2026-09-04-v1";
function equityHolidaySchedule(value: CalendarDate): EquityHolidaySchedule | null {
  const year = value.year;
  const key = year*10000+value.month*100+value.day;
  if ([20190703,20230703,20240703,20250703].includes(key)) return {fullClose:false, earlyCloseMinutes:13*60+15};
  if ([20200410,20220415,20240329,20250418].includes(key)) return {fullClose:true};
  if (key === 20250109) return {fullClose:false, earlyCloseMinutes:9*60+30};
  const newYear = { year, month: 1, day: 1 };
  const observedNewYear = calendarWeekday(newYear) === 0 ? addCalendarDays(newYear, 1) : newYear;
  if (sameCalendarDate(value, observedNewYear)) {
    return { fullClose: true };
  }
  if (sameCalendarDate(value, nearestWeekday({ year, month: 12, day: 25 }))) {
    return { fullClose: true };
  }
  if (sameCalendarDate(value, addCalendarDays(easterSunday(year), -2))) {
    return { fullClose: false, earlyCloseMinutes: GOOD_FRIDAY_CLOSE_MINUTES };
  }

  const thanksgiving = nthWeekday(year, 11, 4, 4);
  if (
    sameCalendarDate(value, nthWeekday(year, 1, 1, 3)) ||
    sameCalendarDate(value, nthWeekday(year, 2, 1, 3)) ||
    sameCalendarDate(value, lastWeekday(year, 5, 1)) ||
    (year >= 2022 && sameCalendarDate(value, nearestWeekday({ year, month: 6, day: 19 }))) ||
    sameCalendarDate(value, nearestWeekday({ year, month: 7, day: 4 })) ||
    sameCalendarDate(value, nthWeekday(year, 9, 1, 1)) ||
    sameCalendarDate(value, thanksgiving)
  ) {
    return { fullClose: false, earlyCloseMinutes: EARLY_CLOSE_MINUTES };
  }
  if (sameCalendarDate(value, addCalendarDays(thanksgiving, 1))) {
    return { fullClose: false, earlyCloseMinutes: LATE_EARLY_CLOSE_MINUTES };
  }
  if (value.month === 12 && value.day === 24 && calendarWeekday(value) >= 1 && calendarWeekday(value) <= 5) {
    return { fullClose: false, earlyCloseMinutes: LATE_EARLY_CLOSE_MINUTES };
  }
  return null;
}

/**
 * Whether a candle bucket starting at `timestampMs` falls inside CME Globex
 * futures trading hours (Sun 18:00 ET through Fri 17:00 ET, with a daily
 * 17:00-18:00 ET maintenance break). Known equity-index symbols additionally
 * honor the 16:15-16:30 halt and recurring holiday schedules.
 *
 * The ET offset is always a whole number of hours, so the UTC minute is the
 * ET minute; only weekday+hour need the timezone conversion (memoized per hour).
 */
export function isFuturesSessionOpen(timestampMs: number, symbol?: string | null): boolean {
  const local = easternHourInfo(timestampMs);
  const { weekday, hour } = local;
  const minute = new Date(timestampMs).getUTCMinutes();
  const minutesOfDay = hour * 60 + minute;

  if (weekday === 6) {
    return false; // Saturday
  }
  if (weekday === 0 && minutesOfDay < SESSION_BREAK_END_MINUTES) {
    return false; // Sunday opens 18:00 ET
  }
  if (weekday === 5 && minutesOfDay >= SESSION_BREAK_START_MINUTES) {
    return false; // Friday closes 17:00 ET
  }
  if (minutesOfDay >= SESSION_BREAK_START_MINUTES && minutesOfDay < SESSION_BREAK_END_MINUTES) {
    return false;
  }
  if (!usesCmeEquitySchedule(symbol)) {
    return true;
  }

  const localDate = { year: local.year, month: local.month, day: local.day };
  const tradingDate = minutesOfDay >= SESSION_BREAK_END_MINUTES ? addCalendarDays(localDate, 1) : localDate;
  const holiday = equityHolidaySchedule(tradingDate);
  if (holiday?.fullClose) {
    return false;
  }
  if (sameCalendarDate(localDate, tradingDate)) {
    const closeMinutes = holiday?.earlyCloseMinutes ?? SESSION_BREAK_START_MINUTES;
    if (minutesOfDay >= closeMinutes) {
      return false;
    }
    const dateKey = tradingDate.year * 10000 + tradingDate.month * 100 + tradingDate.day;
    if (dateKey < 20210628 && minutesOfDay >= EQUITY_HALT_START_MINUTES && minutesOfDay < EQUITY_HALT_END_MINUTES) {
      return false;
    }
  }
  return true;
}

/**
 * Weekday (Mon-Fri) check for daily bars. Daily buckets are date-stamped, so
 * the UTC weekday is used; converting to ET would shift a midnight-stamped bar
 * into the previous evening and misclassify weekends.
 */
function isUtcTradingDay(timestampMs: number, symbol?: string | null): boolean {
  const timestamp = new Date(timestampMs);
  const weekday = timestamp.getUTCDay();
  if (weekday < 1 || weekday > 5) {
    return false;
  }
  if (!usesCmeEquitySchedule(symbol)) {
    return true;
  }
  return !equityHolidaySchedule({
    year: timestamp.getUTCFullYear(),
    month: timestamp.getUTCMonth() + 1,
    day: timestamp.getUTCDate(),
  })?.fullClose;
}

function inferCandleSessionSymbol(candles: readonly ProjectXMarketCandle[]): string | null {
  for (const candle of candles) {
    if (candle.symbol?.trim()) {
      return candle.symbol;
    }
    if (candle.contract_id?.trim()) {
      return candle.contract_id;
    }
  }
  return null;
}

export function intervalSecondsFor(unit: BotTimeframeUnit, unitNumber: number): number {
  return UNIT_SECONDS_BY_NAME[unit] * Math.max(1, Math.trunc(unitNumber));
}

/**
 * Build a stale-while-revalidate request plan without reading clocks, storage,
 * or network state. Any valid cached row is immediately usable; request
 * priority determines scheduling, not whether cache hydration is allowed.
 *
 * Cold loads fetch only the small initial window in the foreground. Warm loads
 * fetch a missing/stale overlapping tail only when the futures session is open.
 * Older target coverage and bounded interior-hole repairs are background work.
 */
export function planBotCandleFetches(input: PlanBotCandleFetchesInput): BotCandleFetchPlan {
  const target = parseQueryWindow(input.targetWindow);
  const initial = parseQueryWindow(input.initialWindow);
  const intervalMs = intervalSecondsFor(input.unit, input.unitNumber) * 1000;
  if (!target || !initial || !Number.isFinite(intervalMs) || intervalMs <= 0) {
    return finishFetchPlan("cold", false, true, [], []);
  }

  const cacheBounds = findCandleBounds(input.cache?.candles ?? []);
  const cacheUsable = cacheBounds !== null;
  if (!input.cache || !cacheUsable) {
    const foreground: BotCandleFetchRequest[] = [
      fetchRequest("cold", "foreground", initial, initial.limit, false),
    ];
    const background = buildMissingHistoryRequests(target, initial.startMs, Math.max(1, target.limit - initial.limit));
    return finishFetchPlan("cold", false, true, foreground, background);
  }

  const nowMs = input.now.getTime();
  const savedAtMs = parseTimestamp(input.cache.savedAt);
  const staleAfterMs = Number.isFinite(input.staleAfterMs)
    ? Math.max(0, Number(input.staleAfterMs))
    : defaultStaleAfterMs(intervalMs);
  const ageMs = Number.isFinite(nowMs) && savedAtMs !== null ? Math.max(0, nowMs - savedAtMs) : Number.POSITIVE_INFINITY;
  const isStale = ageMs > staleAfterMs;
  const coverage = parseCoverageWindow(input.cache.coverage) ?? {
    startMs: cacheBounds.firstMs,
    endMs: cacheBounds.lastMs,
  };

  const foreground: BotCandleFetchRequest[] = [];
  const background = buildMissingHistoryRequests(target, coverage.startMs, target.limit);
  const sessionSymbol = inferCandleSessionSymbol(input.cache.candles);
  const sessionOpen = Number.isFinite(nowMs) && isFuturesSessionOpen(nowMs, sessionSymbol);
  const uncoveredTailMs = target.endMs - coverage.endMs;
  const normalizedTailBars = Math.max(2, Math.trunc(input.tailBars ?? DEFAULT_TAIL_REVALIDATION_BARS));

  // Closing the market pauses live polling, not recovery of already completed
  // bars. Query coverage alone cannot prove the tail is current: a provider
  // failure can return older cached rows for an otherwise up-to-date window.
  const missingClosedSessionTail = !sessionOpen
    && (isStale || uncoveredTailMs > intervalMs)
    && countMissingBuckets(
      cacheBounds.lastMs + intervalMs,
      Math.floor(Math.min(nowMs, target.endMs) / intervalMs) * intervalMs,
      intervalMs, input.unit, sessionSymbol,
    ).missingSessionBars > 0;

  if (missingClosedSessionTail) {
    const startMs = Math.max(target.startMs, cacheBounds.lastMs);
    foreground.push(fetchRequest(
      "missing-tail", "foreground", { startMs, endMs: target.endMs },
      estimateWindowLimit(startMs, target.endMs, intervalMs, target.limit), false,
    ));
  } else if (sessionOpen && uncoveredTailMs > intervalMs) {
    const startMs = Math.max(target.startMs, coverage.endMs - intervalMs);
    foreground.push(
      fetchRequest(
        "missing-tail",
        "foreground",
        { startMs, endMs: target.endMs },
        estimateWindowLimit(startMs, target.endMs, intervalMs, target.limit),
        false,
      ),
    );
  } else if (sessionOpen && isStale) {
    const startMs = Math.max(target.startMs, target.endMs - intervalMs * (normalizedTailBars - 1));
    foreground.push(
      fetchRequest(
        "stale-tail",
        "foreground",
        { startMs, endMs: target.endMs },
        Math.min(target.limit, normalizedTailBars),
        false,
      ),
    );
  }

  const maxRepairWindows = Math.max(0, Math.trunc(input.maxRepairWindows ?? DEFAULT_MAX_REPAIR_WINDOWS));
  if (maxRepairWindows > 0) {
    const interiorGaps = findCandleGaps(input.cache.candles, input.unit, input.unitNumber).filter(
      (gap) => gap.kind === "data" && gap.fromMs >= target.startMs && gap.toMs <= target.endMs,
    );
    const repairWindows = buildGapRepairWindows(
      interiorGaps,
      input.unit,
      input.unitNumber,
      maxRepairWindows,
    );
    const maxRepairBars = Math.max(1, Math.trunc(input.maxRepairBars ?? DEFAULT_MAX_REPAIR_BARS));
    for (const repairWindow of repairWindows) {
      const parsedRepair = parseCoverageWindow(repairWindow);
      if (!parsedRepair) {
        continue;
      }
      const startMs = Math.max(target.startMs, parsedRepair.startMs);
      const endMs = Math.min(target.endMs, parsedRepair.endMs);
      if (startMs >= endMs) {
        continue;
      }
      background.push(
        fetchRequest(
          "interior-gap",
          "background",
          { startMs, endMs },
          estimateWindowLimit(startMs, endMs, intervalMs, maxRepairBars),
          true,
        ),
      );
    }
  }

  return finishFetchPlan(isStale ? "warm-stale" : "warm-fresh", true, isStale, foreground, background);
}

/**
 * Scan sorted candles for missing buckets and classify each gap.
 * Detection is supported for second/minute/hour/day timeframes; week/month
 * gaps are not meaningful enough to flag and return [].
 */
export function findCandleGaps(
  candles: ProjectXMarketCandle[],
  unit: BotTimeframeUnit,
  unitNumber: number,
): CandleGap[] {
  if (unit === "week" || unit === "month") {
    return [];
  }

  const intervalMs = intervalSecondsFor(unit, unitNumber) * 1000;
  if (intervalMs <= 0) {
    return [];
  }

  const sortedTimestamps = dedupeSortedTimestamps(candles);
  if (sortedTimestamps.length < 2) {
    return [];
  }

  const gaps: CandleGap[] = [];
  const sessionSymbol = inferCandleSessionSymbol(candles);
  for (let index = 1; index < sortedTimestamps.length; index += 1) {
    const previous = sortedTimestamps[index - 1];
    const current = sortedTimestamps[index];
    const deltaMs = current.ms - previous.ms;
    if (deltaMs <= intervalMs) {
      continue;
    }

    const fromMs = previous.ms + intervalMs;
    const toMs = current.ms;
    const { missingBars, missingSessionBars } = countMissingBuckets(fromMs, toMs, intervalMs, unit, sessionSymbol);
    if (missingBars <= 0) {
      continue;
    }

    gaps.push({
      kind: missingSessionBars > 0 ? "data" : "session",
      beforeTimestamp: previous.iso,
      afterTimestamp: current.iso,
      fromMs,
      toMs,
      missingBars,
      missingSessionBars,
    });
  }

  return gaps;
}

function countMissingBuckets(
  fromMs: number,
  toMs: number,
  intervalMs: number,
  unit: BotTimeframeUnit,
  symbol: string | null,
): { missingBars: number; missingSessionBars: number } {
  const missingBars = Math.max(0, Math.round((toMs - fromMs) / intervalMs));
  if (missingBars === 0) {
    return { missingBars: 0, missingSessionBars: 0 };
  }

  const isInSession =
    unit === "day"
      ? (timestampMs: number) => isUtcTradingDay(timestampMs, symbol)
      : (timestampMs: number) => isFuturesSessionOpen(timestampMs, symbol);
  const step = missingBars > MAX_GAP_BUCKET_SCAN ? Math.ceil(missingBars / MAX_GAP_BUCKET_SCAN) : 1;
  let missingSessionBars = 0;
  for (let bucket = 0; bucket < missingBars; bucket += step) {
    if (isInSession(fromMs + bucket * intervalMs)) {
      missingSessionBars += step;
    }
  }

  return { missingBars, missingSessionBars: Math.min(missingBars, missingSessionBars) };
}

/**
 * Build bounded fetch windows that cover the data gaps, for backfill requests.
 * Adjacent/overlapping windows are merged. Optional bounded bridging groups
 * nearby gaps before applying the request cap, avoiding a request per hole.
 */
export function buildGapRepairWindows(
  gaps: CandleGap[],
  unit: BotTimeframeUnit,
  unitNumber: number,
  maxWindows = 3,
  grouping?: { maxBridgeBars: number; maxWindowBars: number },
): GapRepairWindow[] {
  if (maxWindows <= 0) {
    return [];
  }
  const intervalMs = intervalSecondsFor(unit, unitNumber) * 1000;
  const dataGaps = gaps
    .filter((gap) => gap.kind === "data")
    .sort((left, right) => right.missingSessionBars - left.missingSessionBars)
    .slice(0, grouping ? undefined : Math.max(1, Math.trunc(maxWindows)));

  const ranges = dataGaps
    .map((gap) => ({
      // Pad one interval on each side so the provider returns the bracketing bars too.
      fromMs: gap.fromMs - intervalMs,
      toMs: gap.toMs + intervalMs,
      missingBars: gap.missingSessionBars,
    }))
    .sort((left, right) => left.fromMs - right.fromMs);

  const bridgeMs = Math.max(1, grouping?.maxBridgeBars ?? 1) * intervalMs;
  const maxMergedSpanMs = (grouping?.maxWindowBars ?? Infinity) * intervalMs;
  const merged: { fromMs: number; toMs: number; missingBars: number }[] = [];
  for (const range of ranges) {
    const last = merged[merged.length - 1];
    if (last && range.fromMs <= last.toMs + bridgeMs
      && Math.max(last.toMs, range.toMs) - last.fromMs < maxMergedSpanMs) {
      last.toMs = Math.max(last.toMs, range.toMs);
      last.missingBars += range.missingBars;
    } else {
      merged.push({ ...range });
    }
  }

  const selected = grouping
    ? merged.sort((left, right) => right.missingBars - left.missingBars)
      .slice(0, Math.max(1, Math.trunc(maxWindows)))
      .sort((left, right) => left.fromMs - right.fromMs)
    : merged;
  return selected.map((range) => ({
    start: new Date(range.fromMs).toISOString(),
    end: new Date(range.toMs).toISOString(),
  }));
}

export function buildGapRangeKey(gap: CandleGap): string {
  return `${gap.fromMs}:${gap.toMs}`;
}

interface ParsedQueryWindow {
  startMs: number;
  endMs: number;
  limit: number;
}

interface ParsedWindow {
  startMs: number;
  endMs: number;
}

function parseQueryWindow(window_: BotCandleFetchQueryWindow): ParsedQueryWindow | null {
  const parsed = parseCoverageWindow(window_);
  if (!parsed || !Number.isFinite(window_.limit) || window_.limit <= 0) {
    return null;
  }
  return {
    ...parsed,
    limit: Math.max(1, Math.trunc(window_.limit)),
  };
}

function parseCoverageWindow(window_: GapRepairWindow | null | undefined): ParsedWindow | null {
  if (!window_) {
    return null;
  }
  const startMs = Date.parse(window_.start);
  const endMs = Date.parse(window_.end);
  if (!Number.isFinite(startMs) || !Number.isFinite(endMs) || startMs > endMs) {
    return null;
  }
  return { startMs, endMs };
}

function findCandleBounds(candles: readonly ProjectXMarketCandle[]): { firstMs: number; lastMs: number } | null {
  let firstMs = Number.POSITIVE_INFINITY;
  let lastMs = Number.NEGATIVE_INFINITY;
  for (const candle of candles) {
    const timestampMs = Date.parse(candle.timestamp);
    if (!Number.isFinite(timestampMs)) {
      continue;
    }
    firstMs = Math.min(firstMs, timestampMs);
    lastMs = Math.max(lastMs, timestampMs);
  }
  return Number.isFinite(firstMs) && Number.isFinite(lastMs) ? { firstMs, lastMs } : null;
}

function parseTimestamp(value: Date | string | null): number | null {
  if (value instanceof Date) {
    return Number.isFinite(value.getTime()) ? value.getTime() : null;
  }
  if (typeof value !== "string") {
    return null;
  }
  const timestampMs = Date.parse(value);
  return Number.isFinite(timestampMs) ? timestampMs : null;
}

function defaultStaleAfterMs(intervalMs: number): number {
  return Math.max(15_000, Math.min(60_000, Math.trunc(intervalMs / 2)));
}

function buildMissingHistoryRequests(
  target: ParsedQueryWindow,
  coveredFromMs: number,
  requestedLimit: number,
): BotCandleFetchRequest[] {
  if (!Number.isFinite(coveredFromMs) || target.startMs >= coveredFromMs) {
    return [];
  }
  const endMs = Math.min(target.endMs, coveredFromMs);
  if (target.startMs >= endMs) {
    return [];
  }
  return [
    fetchRequest(
      "missing-history",
      "background",
      { startMs: target.startMs, endMs },
      Math.min(target.limit, Math.max(1, Math.trunc(requestedLimit))),
      false,
    ),
  ];
}

function estimateWindowLimit(startMs: number, endMs: number, intervalMs: number, cap: number): number {
  const estimatedBars = Math.ceil(Math.max(0, endMs - startMs) / intervalMs) + 1;
  return Math.min(Math.max(1, Math.trunc(cap)), Math.max(1, estimatedBars));
}

function fetchRequest(
  reason: BotCandleFetchReason,
  priority: BotCandleFetchPriority,
  window_: ParsedWindow,
  limit: number,
  repair: boolean,
): BotCandleFetchRequest {
  return {
    reason,
    priority,
    window: {
      start: new Date(window_.startMs).toISOString(),
      end: new Date(window_.endMs).toISOString(),
    },
    limit: Math.max(1, Math.trunc(limit)),
    repair,
  };
}

function finishFetchPlan(
  cacheState: BotCandleFetchCacheState,
  cacheUsable: boolean,
  isStale: boolean,
  foreground: BotCandleFetchRequest[],
  background: BotCandleFetchRequest[],
): BotCandleFetchPlan {
  return {
    cacheState,
    cacheUsable,
    isStale,
    requests: [...foreground, ...background],
    foreground,
    background,
  };
}

function dedupeSortedTimestamps(candles: ProjectXMarketCandle[]): { ms: number; iso: string }[] {
  const byMs = new Map<number, { iso: string; isPartial: boolean }>();
  for (const candle of candles) {
    const ms = Date.parse(candle.timestamp);
    if (Number.isFinite(ms)) {
      const existing = byMs.get(ms);
      if (existing && !existing.isPartial && candle.is_partial) {
        continue;
      }
      byMs.set(ms, { iso: candle.timestamp, isPartial: candle.is_partial });
    }
  }
  return Array.from(byMs.entries())
    .map(([ms, row]) => ({ ms, iso: row.iso }))
    .sort((left, right) => left.ms - right.ms);
}
