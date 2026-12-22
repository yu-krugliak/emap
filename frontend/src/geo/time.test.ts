import { describe, expect, it } from "vitest";
import {
  formatDateTime,
  formatRelative,
  formatTime,
  fromKyivInput,
  isFresh,
  toKyivInput,
} from "./time";

describe("Kyiv time", () => {
  it("formats in Europe/Kyiv whatever the browser zone", () => {
    expect(formatTime("2026-12-21T10:05:00Z", "uk")).toBe("12:05"); // winter (UTC+2)
    expect(formatTime("2026-07-01T10:05:00Z", "en")).toBe("13:05"); // summer (UTC+3)
    expect(formatDateTime("2026-12-21T22:30:00Z", "uk")).toContain("22.12.2026");
  });

  it("round-trips datetime-local values", () => {
    const ms = Date.parse("2026-07-01T10:05:00Z");
    expect(toKyivInput(ms)).toBe("2026-07-01T13:05");
    expect(fromKyivInput("2026-07-01T13:05")).toBe(ms);
    expect(fromKyivInput("2026-12-21T12:00")).toBe(Date.parse("2026-12-21T10:00:00Z"));
    expect(fromKyivInput("garbage")).toBeNaN();
  });

  it("formats relative times and freshness", () => {
    const now = Date.parse("2026-12-21T10:00:00Z");
    expect(formatRelative("2026-12-21T09:55:00Z", "en", now)).toBe("5 min ago");
    expect(formatRelative("2026-12-21T09:59:50Z", "en", now)).toBe("now");
    expect(isFresh("2026-12-21T09:56:00Z", now)).toBe(true);
    expect(isFresh("2026-12-21T09:54:00Z", now)).toBe(false);
  });
});
