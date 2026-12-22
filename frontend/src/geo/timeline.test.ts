import { describe, expect, it } from "vitest";
import { makeEvent } from "../test/server";
import {
  activeAt,
  binStarts,
  formatEdge,
  formatMoment,
  resolveWindow,
  pageFor,
  stepFor,
  ticks,
  windowAround,
} from "./timeline";

const H = 3600_000;
const T0 = Date.parse("2026-12-20T22:00:00Z"); // 21 Dec 00:00 Kyiv time (UTC+2)
const iso = (ms: number) => new Date(ms).toISOString();

describe("activeAt", () => {
  const ended = makeEvent({
    id: 1,
    startedAt: iso(T0),
    expiresAt: iso(T0 + 3 * H),
    endedAt: iso(T0 + H),
  });
  const open = makeEvent({
    id: 2,
    startedAt: iso(T0 + 2 * H),
    expiresAt: iso(T0 + 4 * H),
    endedAt: null,
  });

  it("keeps events started by then and not ended, using the TTL when there is no end", () => {
    expect(activeAt([ended, open], T0 - 1)).toEqual([]);
    expect(activeAt([ended, open], T0).map((e) => e.id)).toEqual([1]);
    expect(activeAt([ended, open], T0 + H).map((e) => e.id)).toEqual([]);
    expect(activeAt([ended, open], T0 + 3 * H).map((e) => e.id)).toEqual([2]);
    expect(activeAt([ended, open], T0 + 4 * H)).toEqual([]);
  });
});

describe("binStarts", () => {
  it("counts starts per bin and category, ignoring starts outside the window", () => {
    const events = [
      makeEvent({ id: 1, category: "drone", startedAt: iso(T0 + 10 * 60_000) }),
      makeEvent({ id: 2, category: "drone", startedAt: iso(T0 + 20 * 60_000) }),
      makeEvent({ id: 3, category: "missile", startedAt: iso(T0 + 50 * 60_000) }),
      makeEvent({ id: 4, category: "missile", startedAt: iso(T0 + 5 * H) }),
      makeEvent({ id: 5, category: "missile", startedAt: iso(T0 - 1) }),
    ];
    const { bins, max } = binStarts(events, T0, T0 + 2 * H, 4);
    expect(bins).toEqual([{ drone: 2 }, { missile: 1 }, {}, {}]);
    expect(max).toBe(2);
    expect(binStarts([], T0, T0 + H, 3).max).toBe(1);
  });
});

describe("stepFor", () => {
  it("is finer for shorter windows", () => {
    expect(stepFor(6 * H)).toBe(5 * 60_000);
    expect(stepFor(24 * H)).toBe(15 * 60_000);
    expect(stepFor(7 * 24 * H)).toBe(30 * 60_000);
    expect(stepFor(30 * 24 * H)).toBe(3 * H);
    expect(stepFor(365 * 24 * H)).toBe(24 * H);
    expect(pageFor(24 * H)).toBe(H);
    expect(pageFor(30 * 24 * H)).toBe(12 * H);
  });
});

describe("ticks", () => {
  it("falls on whole Kyiv hours, with the date at midnight", () => {
    const day = ticks(T0 - 6 * H, T0 + 6 * H, "uk");
    expect(day.map((t) => t.label)).toEqual(["18:00", "21:00", "21 груд.", "03:00", "06:00"]);
    expect(day.find((t) => t.day)?.at).toBe(T0);

    const week = ticks(T0 - 3 * 24 * H, T0 + 3 * 24 * H, "en");
    expect(week.map((t) => t.label)).toEqual([
      "18 Dec",
      "19 Dec",
      "20 Dec",
      "21 Dec",
      "22 Dec",
      "23 Dec",
      "24 Dec",
    ]);
    expect(ticks(T0, T0 + 2 * H, "uk").map((t) => t.label)).toEqual(["21 груд.", "01:00", "02:00"]);

    // Month span: roughly weekly midnight ticks, crossing the March 29 DST spring-forward
    const spring = Date.parse("2027-03-14T22:00:00Z"); // 15 March 00:00 Kyiv time
    const month = ticks(spring, spring + 30 * 24 * H, "en");
    expect(month.map((t) => t.label)).toEqual([
      "15 Mar",
      "20 Mar",
      "25 Mar",
      "30 Mar",
      "4 Apr",
      "9 Apr",
      "14 Apr",
    ]);
    expect(month.every((t) => t.day)).toBe(true);
  });

  it("formats a window's ends: the date alone at Kyiv midnight", () => {
    expect(formatEdge(T0, "uk")).toBe("21 груд.");
    expect(formatEdge(T0 + 90 * 60_000, "en")).toBe("21 Dec, 01:30");
  });

  it("formats the cursor moment in Kyiv time", () => {
    expect(formatMoment(T0 + 40 * 60_000, "uk")).toBe("21 груд., 00:40");
    expect(formatMoment(T0 + 40 * 60_000, "en")).toBe("21 Dec, 00:40");
  });
});

describe("resolveWindow", () => {
  const now = T0 + 12 * H;

  it("anchors a span at now by default", () => {
    expect(resolveWindow({ span: "6h", from: null, to: null, at: null }, now)).toEqual({
      from: now - 6 * H,
      to: now,
      live: true,
    });
    expect(resolveWindow({ span: "24h", from: null, to: null, at: now - H }, now).live).toBe(true);
  });

  it("uses a valid fixed range, of any length", () => {
    expect(resolveWindow({ span: "24h", from: iso(T0), to: iso(T0 + H), at: null }, now)).toEqual({
      from: T0,
      to: T0 + H,
      live: false,
    });
    const long = resolveWindow(
      { span: "24h", from: iso(T0 - 30 * 24 * H), to: iso(T0), at: null },
      now,
    );
    expect(long).toEqual({ from: T0 - 30 * 24 * H, to: T0, live: false });
    expect(resolveWindow({ span: "6h", from: iso(T0 + H), to: iso(T0), at: null }, now).live).toBe(
      true,
    );
    expect(resolveWindow({ span: "6h", from: "nope", to: iso(T0), at: null }, now).live).toBe(true);
  });

  it("centres the window on a cursor older than the span", () => {
    const at = now - 5 * 24 * H;
    expect(resolveWindow({ span: "24h", from: null, to: null, at }, now)).toEqual({
      from: at - 12 * H,
      to: at + 12 * H,
      live: false,
    });
  });

  it("builds a window around a moment that stops at now", () => {
    expect(windowAround(T0, 24 * H, now)).toEqual({ from: T0 - 12 * H, to: T0 + 12 * H });
    expect(windowAround(now - H, 24 * H, now)).toEqual({ from: now - 24 * H, to: now });
  });
});
