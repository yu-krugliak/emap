import { act, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { MemoryRouter, useLocation } from "react-router";
import { describe, expect, it } from "vitest";
import { parseFilters, useFilters } from "./useFilters";

const KYIV = "UA32000000000030281";

function setup(route: string) {
  const wrapper = ({ children }: { children: ReactNode }) => (
    <MemoryRouter initialEntries={[route]}>{children}</MemoryRouter>
  );
  return renderHook(() => ({ filters: useFilters(), location: useLocation() }), { wrapper });
}

describe("filters in the URL", () => {
  it("parses and ignores malformed values", () => {
    const f = parseFilters(
      new URLSearchParams(`oblast=${KYIV}&cat=missile,drone,BAD&event=12&page=3`),
    );
    expect(f).toMatchObject({
      oblast: KYIV,
      categories: ["drone", "missile"],
      eventId: 12,
      page: 3,
    });
    const bad = parseFilters(new URLSearchParams("oblast=kyiv&event=-1&page=x"));
    expect(bad).toMatchObject({ oblast: null, eventId: null, page: 1, categories: [] });
  });

  it("writes oblast, categories and the open event to the search params", () => {
    const { result } = setup("/?page=2");
    act(() => {
      result.current.filters.setOblast(KYIV);
    });
    expect(result.current.location.search).toBe(`?oblast=${KYIV}`);
    act(() => {
      result.current.filters.toggleCategory("missile");
    });
    act(() => {
      result.current.filters.toggleCategory("drone");
    });
    expect(new URLSearchParams(result.current.location.search).get("cat")).toBe("drone,missile");
    act(() => {
      result.current.filters.toggleCategory("missile");
    });
    expect(result.current.filters.categories).toEqual(["drone"]);
    act(() => {
      result.current.filters.selectEvent(42);
    });
    expect(result.current.filters.eventId).toBe(42);
    expect(result.current.filters.hasFilters).toBe(true);

    act(() => {
      result.current.filters.reset();
    });
    expect(result.current.location.search).toBe("?event=42");
    expect(result.current.filters.hasFilters).toBe(false);
  });

  it("parses the timeline cursor and span", () => {
    const f = parseFilters(new URLSearchParams("at=2026-12-20T22:40:00.000Z&span=3d"));
    expect(f.at).toBe(Date.parse("2026-12-20T22:40:00.000Z"));
    expect(f.span).toBe("3d");
    const bad = parseFilters(new URLSearchParams("at=yesterday&span=2w"));
    expect(bad).toMatchObject({ at: null, span: "24h" });
  });

  it("moves the cursor, sets windows and returns to live", () => {
    const { result } = setup(`/?oblast=${KYIV}&page=2`);
    const at = Date.parse("2026-12-20T22:40:00.000Z");
    act(() => {
      result.current.filters.setAt(at);
    });
    expect(result.current.filters.at).toBe(at);
    expect(result.current.filters.page).toBe(2);

    act(() => {
      result.current.filters.setRange("2026-12-20T00:00:00.000Z", "2026-12-21T00:00:00.000Z");
    });
    expect(result.current.filters).toMatchObject({
      from: "2026-12-20T00:00:00.000Z",
      to: "2026-12-21T00:00:00.000Z",
      at: Date.parse("2026-12-21T00:00:00.000Z"),
      page: 1,
    });

    act(() => {
      result.current.filters.setSpan("6h", at);
    });
    const params = new URLSearchParams(result.current.location.search);
    expect(params.get("span")).toBe("6h");
    expect(params.has("from") || params.has("to")).toBe(false);
    expect(result.current.filters.at).toBe(at);

    act(() => {
      result.current.filters.setSpan("24h");
    });
    expect(result.current.location.search).toBe(`?oblast=${KYIV}`);

    act(() => {
      result.current.filters.setRange("2026-12-20T00:00:00.000Z", "2026-12-21T00:00:00.000Z");
    });
    act(() => {
      result.current.filters.goLive();
    });
    expect(result.current.location.search).toBe(`?oblast=${KYIV}`);
    expect(result.current.filters.at).toBeNull();
  });

  it("shows a moment and opens its event in one navigation", () => {
    const { result } = setup("/?event=3");
    const at = Date.parse("2026-12-20T22:40:00.000Z");
    act(() => {
      result.current.filters.showMoment({ from: at - 3600_000, to: at + 3600_000, at, event: 9 });
    });
    expect(result.current.filters).toMatchObject({
      from: "2026-12-20T21:40:00.000Z",
      to: "2026-12-20T23:40:00.000Z",
      at,
      eventId: 9,
    });
  });
});
