import { QueryClient } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import { makeEvent } from "../test/server";
import { createCachePatcher, dropExpired, keys, removeEvent, upsertEvent } from "./cache";
import type { EmapEvent } from "./types";

describe("hub cache patches", () => {
  it("upserts newest first and replaces by id", () => {
    const older = makeEvent({ id: 1, startedAt: "2026-12-21T10:00:00Z" });
    const newer = makeEvent({ id: 2, startedAt: "2026-12-21T11:00:00Z" });
    const list = upsertEvent(upsertEvent(undefined, older), newer);
    expect(list.map((e) => e.id)).toEqual([2, 1]);

    const updated = upsertEvent(list, { ...older, trust: 0.9 });
    expect(updated).toHaveLength(2);
    expect(updated.find((e) => e.id === 1)?.trust).toBe(0.9);
    expect(removeEvent(updated, 2).map((e) => e.id)).toEqual([1]);
  });

  it("drops events past their TTL and keeps the same array when nothing changed", () => {
    const now = Date.parse("2026-12-21T12:00:00Z");
    const live = makeEvent({ id: 1, expiresAt: "2026-12-21T12:30:00Z" });
    const gone = makeEvent({ id: 2, expiresAt: "2026-12-21T11:59:00Z" });
    expect(dropExpired([live, gone], now).map((e) => e.id)).toEqual([1]);
    const same = [live];
    expect(dropExpired(same, now)).toBe(same);
  });

  it("patches the active list of the current layer and refetches the log once per burst", async () => {
    vi.useFakeTimers();
    const client = new QueryClient();
    const invalidate = vi.spyOn(client, "invalidateQueries");
    client.setQueryData<EmapEvent[]>(keys.active("all"), [makeEvent({ id: 1 })]);
    const patch = createCachePatcher(client, () => "all", 100);

    patch.upsert(makeEvent({ id: 2 }));
    patch.expire({ id: 1, endedAt: "2026-12-21T12:00:00Z", reason: "expired" });
    patch.upsert(makeEvent({ id: 2, trust: 0.8 }));

    expect(
      client.getQueryData<EmapEvent[]>(keys.active("all"))?.map((e) => [e.id, e.trust]),
    ).toEqual([[2, 0.8]]);
    expect(client.getQueryData(keys.active("official"))).toBeUndefined();
    await vi.advanceTimersByTimeAsync(150);
    const logCalls = invalidate.mock.calls.filter(
      ([f]) => JSON.stringify(f?.queryKey) === JSON.stringify(keys.log),
    );
    expect(logCalls).toHaveLength(1);
    vi.useRealTimers();
  });

  it("stores alert updates as they arrive", () => {
    const client = new QueryClient();
    const patch = createCachePatcher(client, () => "official");
    const alerts = {
      enabled: true,
      updatedAt: "2026-12-21T12:00:00Z",
      oblasts: [{ code: "UA1", state: "active" as const }],
    };
    patch.alerts(alerts);
    expect(client.getQueryData(keys.alerts)).toEqual(alerts);
  });
});
