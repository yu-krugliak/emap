import { useCallback, useMemo } from "react";
import { useSearchParams } from "react-router";
import { DEFAULT_SPAN, SPANS, type Span } from "../../geo/timeline";

const OBLAST = /^UA\d{17}$/;
const CATEGORY = /^[a-z_]{1,32}$/;

export interface Filters {
  oblast: string | null;
  categories: string[];
  eventId: number | null;
  from: string | null;
  to: string | null;
  page: number;
  // Timeline cursor timestamp in ms (null means live)
  at: number | null;
  span: Span;
}

const isSpan = (value: string | null): value is Span =>
  value !== null && (SPANS as readonly string[]).includes(value);

const iso = (ms: number) => new Date(ms).toISOString();

// Parse URL query params into Filters, silently dropping anything invalid
export function parseFilters(params: URLSearchParams): Filters {
  const oblast = params.get("oblast");
  const event = Number(params.get("event"));
  const page = Number(params.get("page"));
  const at = Date.parse(params.get("at") ?? "");
  const span = params.get("span");
  return {
    oblast: oblast && OBLAST.test(oblast) ? oblast : null,
    categories: (params.get("cat") ?? "")
      .split(",")
      .filter((c) => CATEGORY.test(c))
      .sort(),
    eventId: Number.isInteger(event) && event > 0 ? event : null,
    from: params.get("from"),
    to: params.get("to"),
    page: Number.isInteger(page) && page > 0 ? page : 1,
    at: Number.isFinite(at) ? at : null,
    span: isSpan(span) ? span : DEFAULT_SPAN,
  };
}

// Syncs filter state with the URL search params so links are shareable
// and browser Back/Forward works naturally.
export function useFilters() {
  const [params, setParams] = useSearchParams();
  const filters = useMemo(() => parseFilters(params), [params]);

  const update = useCallback(
    (changes: Record<string, string | null>, replace = false) => {
      setParams(
        (prev) => {
          const next = new URLSearchParams(prev);
          for (const [key, value] of Object.entries(changes)) {
            if (value === null || value === "") {
              next.delete(key);
            } else {
              next.set(key, value);
            }
          }
          return next;
        },
        { replace },
      );
    },
    [setParams],
  );

  return {
    ...filters,
    hasFilters: filters.oblast !== null || filters.categories.length > 0,
    setOblast: useCallback(
      (code: string | null) => {
        update({ oblast: code, page: null });
      },
      [update],
    ),
    toggleCategory: useCallback(
      (code: string) => {
        const set = new Set(filters.categories);
        if (set.has(code)) {
          set.delete(code);
        } else {
          set.add(code);
        }
        update({ cat: [...set].sort().join(",") || null, page: null });
      },
      [filters.categories, update],
    ),
    reset: useCallback(() => {
      update({ oblast: null, cat: null, page: null });
    }, [update]),
    selectEvent: useCallback(
      (id: number | null) => {
        update({ event: id === null ? null : String(id) });
      },
      [update],
    ),
    // Lock to a custom time range; defaults the cursor to the end of the range
    setRange: useCallback(
      (from: string | null, to: string | null, at: string | null = to) => {
        update({ from, to, at, page: null }, true);
      },
      [update],
    ),
    // Scrub the timeline cursor (pass null to go live), replacing the current history entry
    setAt: useCallback(
      (ms: number | null) => {
        update({ at: ms === null ? null : iso(ms) }, true);
      },
      [update],
    ),
    // Switch to a trailing window of `span` ending now; clears the cursor unless `keepAt` is passed
    setSpan: useCallback(
      (span: Span, keepAt: number | null = null) => {
        update(
          {
            span: span === DEFAULT_SPAN ? null : span,
            from: null,
            to: null,
            at: keepAt === null ? null : iso(keepAt),
            page: null,
          },
          true,
        );
      },
      [update],
    ),
    // Set a fixed window, cursor, and optional event ID in a single navigation
    // (calling two setters back-to-back would overwrite the first one because both read the same URL)
    showMoment: useCallback(
      (m: { from: number; to: number; at: number; event?: number }) => {
        update({
          from: iso(m.from),
          to: iso(m.to),
          at: iso(m.at),
          page: null,
          ...(m.event === undefined ? {} : { event: String(m.event) }),
        });
      },
      [update],
    ),
    // Jump back to live mode by clearing the cursor and custom window
    goLive: useCallback(() => {
      update({ at: null, from: null, to: null, page: null }, true);
    }, [update]),
    setPage: useCallback(
      (page: number) => {
        update({ page: page > 1 ? String(page) : null });
      },
      [update],
    ),
  };
}
