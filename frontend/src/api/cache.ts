import type { QueryClient } from "@tanstack/react-query";
import type { Alerts, EmapEvent, EventExpired, Origin } from "./types";

export const keys = {
  catalog: ["catalog"] as const,
  regions: ["regions"] as const,
  alerts: ["alerts"] as const,
  active: (origin: Origin) => ["events", "active", origin] as const,
  card: (id: number, origin: Origin) => ["events", "card", id, origin] as const,
  log: ["events", "log"] as const,
  archive: ["events", "archive"] as const,
  timeline: ["events", "timeline"] as const,
};

// Sort newest first to match the API's default ordering
function byStartDesc(a: EmapEvent, b: EmapEvent): number {
  return b.startedAt.localeCompare(a.startedAt) || b.id - a.id;
}

// Add or update an event in place (we treat create and update pushes identically)
export function upsertEvent(list: readonly EmapEvent[] | undefined, event: EmapEvent): EmapEvent[] {
  const rest = (list ?? []).filter((e) => e.id !== event.id);
  return [...rest, event].sort(byStartDesc);
}

export function removeEvent(list: readonly EmapEvent[] | undefined, id: number): EmapEvent[] {
  return (list ?? []).filter((e) => e.id !== id);
}

// Filter out events whose TTL is already up, just in case we missed an expiry push
export function dropExpired(list: readonly EmapEvent[] | undefined, now: number): EmapEvent[] {
  const kept = (list ?? []).filter((e) => Date.parse(e.expiresAt) > now);
  return list && kept.length === list.length ? (list as EmapEvent[]) : kept;
}

// Applies incoming SignalR updates to React Query's cache. Active map events are
// updated in place; server-paginated lists (log/archive) and open event cards just get invalidated.
export function createCachePatcher(client: QueryClient, origin: () => Origin, debounceMs = 500) {
  // Bulk expirations come in as a rapid burst, so debounce the log invalidation
  let timer: ReturnType<typeof setTimeout> | undefined;
  const refreshLists = () => {
    clearTimeout(timer);
    timer = setTimeout(() => {
      void client.invalidateQueries({ queryKey: keys.log });
    }, debounceMs);
  };
  return {
    upsert(event: EmapEvent) {
      client.setQueryData<EmapEvent[]>(keys.active(origin()), (list) => upsertEvent(list, event));
      void client.invalidateQueries({ queryKey: ["events", "card", event.id] });
      refreshLists();
    },
    expire(message: EventExpired) {
      client.setQueryData<EmapEvent[]>(keys.active(origin()), (list) =>
        removeEvent(list, message.id),
      );
      void client.invalidateQueries({ queryKey: ["events", "card", message.id] });
      refreshLists();
    },
    alerts(alerts: Alerts) {
      client.setQueryData<Alerts>(keys.alerts, alerts);
    },
  };
}
