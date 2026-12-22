// Always render times in Kyiv time regardless of the user's local browser timezone
export const KYIV_TZ = "Europe/Kyiv";

const locales: Record<string, string> = { uk: "uk-UA", en: "en-GB" };
export const localeFor = (lang: string) => locales[lang] ?? "uk-UA";

export const FRESH_MS = 5 * 60 * 1000;

export function formatTime(iso: string, lang: string): string {
  return new Intl.DateTimeFormat(localeFor(lang), {
    timeZone: KYIV_TZ,
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  }).format(new Date(iso));
}

export function formatDateTime(iso: string, lang: string): string {
  return new Intl.DateTimeFormat(localeFor(lang), {
    timeZone: KYIV_TZ,
    day: "2-digit",
    month: "2-digit",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  }).format(new Date(iso));
}

// Formats relative timestamps like "5 хв тому" / "5 min ago" (or "через 5 хв" / "in 5 min" for future ones)
export function formatRelative(iso: string, lang: string, now = Date.now()): string {
  const diffS = Math.round((Date.parse(iso) - now) / 1000);
  const rtf = new Intl.RelativeTimeFormat(localeFor(lang), { numeric: "auto", style: "short" });
  const abs = Math.abs(diffS);
  if (abs < 45) {
    return rtf.format(0, "second");
  }
  if (abs < 3600) {
    return rtf.format(Math.round(diffS / 60), "minute");
  }
  if (abs < 86_400) {
    return rtf.format(Math.round(diffS / 3600), "hour");
  }
  return rtf.format(Math.round(diffS / 86_400), "day");
}

export function isFresh(startedAt: string, now = Date.now()): boolean {
  const age = now - Date.parse(startedAt);
  return age >= 0 && age < FRESH_MS;
}

// Formats an epoch timestamp for <input type="datetime-local"> in Kyiv wall-clock time
export function toKyivInput(ms: number): string {
  const parts = new Intl.DateTimeFormat("en-CA", {
    timeZone: KYIV_TZ,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  }).formatToParts(new Date(ms));
  const get = (type: string) => parts.find((p) => p.type === type)?.value ?? "00";
  return `${get("year")}-${get("month")}-${get("day")}T${get("hour")}:${get("minute")}`;
}

// Parses a Kyiv datetime-local string back into UTC ms (returns NaN on invalid input)
export function fromKyivInput(value: string): number {
  const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})$/.exec(value);
  if (!m) {
    return Number.NaN;
  }
  const [, y, mo, d, h, mi] = m.map(Number) as [number, number, number, number, number, number];
  const asUtc = Date.UTC(y, mo - 1, d, h, mi);
  // Figure out Kyiv's DST-aware offset by checking what Kyiv wall-clock time `asUtc` maps to
  const shown = Date.parse(`${toKyivInput(asUtc)}:00Z`);
  return asUtc - (shown - asUtc);
}
