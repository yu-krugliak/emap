import { keepPreviousData, useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { useCallback } from "react";
import { ApiError, api } from "./client";
import { keys } from "./cache";
import type { Category, Origin } from "./types";
import type { TimeWindow } from "../geo/timeline";

export const useCatalog = () =>
  useQuery({
    queryKey: keys.catalog,
    queryFn: ({ signal }) => api.catalog(signal),
    staleTime: Infinity,
  });

export const useRegions = () =>
  useQuery({
    queryKey: keys.regions,
    queryFn: ({ signal }) => api.regions(signal),
    staleTime: Infinity,
  });

export const useAlerts = () =>
  useQuery({
    queryKey: keys.alerts,
    queryFn: ({ signal }) => api.alerts(signal),
    // SignalR pushes live alert updates; this 1-min poll is just a fallback for missed messages
    refetchInterval: 60_000,
  });

export const useActiveEvents = (origin: Origin) =>
  useQuery({
    queryKey: keys.active(origin),
    queryFn: ({ signal }) => api.activeEvents(origin, signal),
    // Keep retrying every 10s when the backend is down (the offline banner lets the user know)
    refetchInterval: (query) => (query.state.status === "error" ? 10_000 : false),
  });

export const useEventCard = (id: number | null, origin: Origin) =>
  useQuery({
    queryKey: keys.card(id ?? 0, origin),
    queryFn: ({ signal }) => api.card(id ?? 0, origin, signal),
    enabled: id !== null,
    retry: (count, error) => count < 2 && !(error instanceof ApiError && error.status === 404),
  });

const LOG_HOURS = 12;

// Last 12 hours of events for a region, newest first, 50 per page (refetched on hub pushes)
export const useRegionLog = (region: string, origin: Origin, categories: string[]) =>
  useInfiniteQuery({
    queryKey: [...keys.log, region, origin, categories.join(",")],
    queryFn: ({ pageParam, signal }) =>
      api.log(
        {
          region,
          origin,
          categories,
          status: "any",
          from: new Date(Date.now() - LOG_HOURS * 3600_000).toISOString(),
          page: pageParam,
        },
        signal,
      ),
    initialPageParam: 1,
    getNextPageParam: (last) =>
      last.page * last.pageSize < last.total ? last.page + 1 : undefined,
  });

export interface ArchiveParams {
  region: string;
  origin: Origin;
  categories: string[];
  from: string;
  to: string;
  page: number;
}

export const useArchive = (p: ArchiveParams) =>
  useQuery({
    queryKey: [...keys.archive, p],
    queryFn: ({ signal }) => api.log({ ...p, status: "any" }, signal),
    placeholderData: keepPreviousData,
  });

// Fetches all events active during the timeline window across every category (we filter
// categories client-side so filter counts stay accurate). Live windows are keyed by span
// rather than exact timestamps so the query slides forward on each refetch instead of
// spawning a fresh cache entry every minute.
export const useTimeline = (region: string, origin: Origin, window: TimeWindow) => {
  const span = window.to - window.from;
  return useQuery({
    queryKey: window.live
      ? [...keys.timeline, region, origin, "live", span]
      : [...keys.timeline, region, origin, window.from, window.to],
    queryFn: ({ signal }) => {
      const to = window.live ? Date.now() : window.to;
      return api.timeline(
        {
          region,
          origin,
          from: new Date(to - span).toISOString(),
          to: new Date(to).toISOString(),
        },
        signal,
      );
    },
    refetchInterval: window.live ? 60_000 : false,
    // Keep showing the previous window while a new one loads, unless the region or layer changed
    placeholderData: (previous, previousQuery) =>
      previousQuery?.queryKey[2] === region && previousQuery.queryKey[3] === origin
        ? previous
        : undefined,
  });
};

// Resolves a category's display name for the active UI language (Ukrainian comes from backend config)
export function useCategoryLabel(): (code: string) => string {
  const { t, i18n } = useTranslation();
  const { data } = useCatalog();
  return useCallback(
    (code: string) => {
      const cat: Category | undefined = data?.categories.find((c) => c.code === code);
      if (i18n.language === "uk" && cat) {
        return cat.labelUk;
      }
      return t(`category.${code}`, { defaultValue: cat?.labelUk ?? code });
    },
    [data, i18n.language, t],
  );
}

export function useCategoryColor(): (code: string) => string {
  const { data } = useCatalog();
  return useCallback(
    (code: string) => data?.categories.find((c) => c.code === code)?.color ?? "#90A4AE",
    [data],
  );
}
