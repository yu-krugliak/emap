import { http, HttpResponse } from "msw";
import { setupServer } from "msw/node";
import type { Catalog, EmapEvent } from "../api/types";

export const catalog: Catalog = {
  displayThreshold: 0.75,
  categories: [
    {
      code: "air_alert",
      labelUk: "Повітряна тривога",
      color: "#E53935",
      icon: "siren",
      ttlMinutes: 60,
      isLayer: true,
    },
    {
      code: "drone",
      labelUk: "Безпілотники",
      color: "#FB8C00",
      icon: "drone",
      ttlMinutes: 35,
      isLayer: false,
    },
    {
      code: "missile",
      labelUk: "Ракети",
      color: "#D32F2F",
      icon: "missile",
      ttlMinutes: 8,
      isLayer: false,
    },
  ],
};

export function makeEvent(overrides: Partial<EmapEvent> = {}): EmapEvent {
  const now = Date.now();
  return {
    id: 1,
    category: "drone",
    threatSubtype: "shahed",
    severity: "local",
    trust: 1,
    isOfficial: true,
    impact: false,
    regionCode: "UA32000000000030281",
    oblastCode: "UA32000000000030281",
    geometryKind: "locus",
    vectorMode: null,
    geometry: { type: "Point", coordinates: [30.6, 50.4] },
    centroid: { type: "Point", coordinates: [30.6, 50.4] },
    details: { place_names: ["Бровари"], credibility_factors: { official_override: 1 } },
    startedAt: new Date(now - 60_000).toISOString(),
    lastSeenAt: new Date(now - 60_000).toISOString(),
    expiresAt: new Date(now + 30 * 60_000).toISOString(),
    endedAt: null,
    isExpired: false,
    sourcesCount: 1,
    updatedAt: new Date(now - 60_000).toISOString(),
    ...overrides,
  };
}

// Wildcard host matches whatever origin jsdom uses for relative /api requests
export const server = setupServer(
  http.get("*/api/categories", () => HttpResponse.json(catalog)),
  http.get("*/api/regions/:code/timeline", ({ request }) => {
    const url = new URL(request.url);
    return HttpResponse.json({
      from: url.searchParams.get("from"),
      to: url.searchParams.get("to"),
      items: [],
      truncated: false,
    });
  }),
);
