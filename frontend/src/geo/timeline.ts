import type { EmapEvent } from "../api/types";
import { KYIV_TZ, localeFor } from "./time";

const MINUTE = 60_000;
const HOUR = 60 * MINUTE;
const DAY = 24 * HOUR;

export const SPANS = ["6h", "24h", "3d", "7d"] as const;
export type Span = (typeof SPANS)[number];
export const DEFAULT_SPAN: Span = "24h";

export const SPAN_MS: Record<Span, number> = {
  "6h": 6 * HOUR,
  "24h": DAY,
  "3d": 3 * DAY,
  "7d": 7 * DAY,
};

export interface TimeWindow {
  from: number;
  to: number;
  // True for rolling span presets anchored to "now"; false for fixed custom ranges
  live: boolean;
}

// When an event left the map (explicit end time, falling back to its TTL)
const endOf = (e: EmapEvent) => Date.parse(e.endedAt ?? e.expiresAt);

// Filter to events that were active at `ms` (started on or before `ms`, not yet ended)
export function activeAt(events: readonly EmapEvent[], ms: number): EmapEvent[] {
  return events.filter((e) => Date.parse(e.startedAt) <= ms && ms < endOf(e));
}

export interface Bins {
  // Event start counts per category for each bin
  bins: Record<string, number>[];
  // Peak bin total (clamped to at least 1 so we don't divide by zero)
  max: number;
}

// Buckets event starts into `n` equal slices across [from, to) by category for the density ribbon
export function binStarts(events: readonly EmapEvent[], from: number, to: number, n: number): Bins {
  const bins: Record<string, number>[] = Array.from({ length: n }, () => ({}));
  const totals = new Array<number>(n).fill(0);
  const width = (to - from) / n;
  if (width > 0) {
    for (const e of events) {
      const at = Date.parse(e.startedAt);
      if (at < from || at >= to) {
        continue;
      }
      const i = Math.min(n - 1, Math.floor((at - from) / width));
      const bin = bins[i];
      if (bin) {
        bin[e.category] = (bin[e.category] ?? 0) + 1;
        totals[i] = (totals[i] ?? 0) + 1;
      }
    }
  }
  return { bins, max: Math.max(1, ...totals) };
}

// Step size for arrow keys and step buttons; scales down for shorter windows
export function stepFor(spanMs: number): number {
  if (spanMs <= 6 * HOUR) {
    return 5 * MINUTE;
  }
  if (spanMs <= DAY) {
    return 15 * MINUTE;
  }
  if (spanMs <= 7 * DAY) {
    return 30 * MINUTE;
  }
  if (spanMs <= 31 * DAY) {
    return 3 * HOUR;
  }
  return DAY;
}

// Bigger jump for PageUp/PageDown: at least 1 hour, or 4 normal steps on wider ranges
export function pageFor(spanMs: number): number {
  return Math.max(HOUR, 4 * stepFor(spanMs));
}

export interface Tick {
  at: number;
  label: string;
  // True at Kyiv midnight so the axis renders a date label instead of "00:00"
  day: boolean;
}

const hourFormat = new Intl.DateTimeFormat("en-GB", {
  timeZone: KYIV_TZ,
  hour: "2-digit",
  hourCycle: "h23",
});

function kyivHour(ms: number): number {
  return Number(hourFormat.format(new Date(ms)));
}

// Finds the first Kyiv midnight at or after `ms` (expects `ms` to be on a whole hour)
function nextMidnight(ms: number): number {
  let at = ms;
  while (kyivHour(at) !== 0) {
    at += HOUR;
  }
  return at;
}

// Builds axis ticks aligned to whole Kyiv hours:
// hourly for <=6h, every 3h for <=24h, every 12h for <=3d, every midnight up to a week,
// and every Nth midnight beyond that (~7 ticks total). Since Kyiv's UTC offset is always
// a whole number of hours, whole UTC hours line up with whole Kyiv hours.
export function ticks(from: number, to: number, lang: string): Tick[] {
  const span = to - from;
  const time = new Intl.DateTimeFormat(localeFor(lang), {
    timeZone: KYIV_TZ,
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  });
  const date = new Intl.DateTimeFormat(localeFor(lang), {
    timeZone: KYIV_TZ,
    day: "numeric",
    month: "short",
  });
  const out: Tick[] = [];
  const start = Math.ceil(from / HOUR) * HOUR;
  if (span > 3 * DAY) {
    // Walk midnight to midnight so DST transitions (23h / 25h days) don't drift off 00:00
    const everyDays = Math.max(1, Math.ceil(span / DAY / 7));
    let n = 0;
    for (let at = nextMidnight(start); at <= to; at = nextMidnight(at + 20 * HOUR), n++) {
      if (n % everyDays === 0) {
        out.push({ at, day: true, label: date.format(new Date(at)) });
      }
    }
    return out;
  }
  const every = span <= 6 * HOUR ? 1 : span <= DAY ? 3 : 12;
  for (let at = start; at <= to; at += HOUR) {
    const hour = kyivHour(at);
    if (hour % every !== 0) {
      continue;
    }
    const day = hour === 0;
    out.push({ at, day, label: (day ? date : time).format(new Date(at)) });
  }
  return out;
}

// Formats the timeline readout in Kyiv time, e.g. "21 груд., 00:40" / "21 Dec, 00:40"
export function formatMoment(ms: number, lang: string): string {
  return new Intl.DateTimeFormat(localeFor(lang), {
    timeZone: KYIV_TZ,
    day: "numeric",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  }).format(new Date(ms));
}

// Formats a window boundary: just the date if it's exact Kyiv midnight, otherwise date + time
export function formatEdge(ms: number, lang: string): string {
  if (ms % HOUR === 0 && kyivHour(ms) === 0) {
    return new Intl.DateTimeFormat(localeFor(lang), {
      timeZone: KYIV_TZ,
      day: "numeric",
      month: "short",
    }).format(new Date(ms));
  }
  return formatMoment(ms, lang);
}

export interface WindowInput {
  span: Span;
  from: string | null;
  to: string | null;
  at: number | null;
}

// Resolves the active timeline window from URL params.
// A valid from/to pair gives a fixed window; otherwise we use a trailing `span` ending at `now`,
// or center it around `at` if someone opened an older shared link.
export function resolveWindow(input: WindowInput, now: number): TimeWindow {
  const from = input.from ? Date.parse(input.from) : Number.NaN;
  const to = input.to ? Date.parse(input.to) : Number.NaN;
  if (Number.isFinite(from) && Number.isFinite(to) && from < to) {
    return { from, to, live: false };
  }
  const span = SPAN_MS[input.span];
  if (input.at !== null && input.at < now - span) {
    const end = Math.min(now, input.at + span / 2);
    return { from: end - span, to: end, live: false };
  }
  return { from: now - span, to: now, live: true };
}

// Centers a fixed `span` window around `ms`, clamped so it doesn't extend into the future
export function windowAround(ms: number, span: number, now: number): { from: number; to: number } {
  const to = Math.min(now, ms + span / 2);
  return { from: to - span, to };
}
