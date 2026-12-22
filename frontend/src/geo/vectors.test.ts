import { describe, expect, it } from "vitest";
import {
  arrowHead,
  bearingDeg,
  compassPoint,
  destinationPoint,
  geometryBounds,
  lineMidpoint,
  markerPosition,
  RAY_LENGTH_LOCAL_KM,
  RAY_LENGTH_REGIONAL_KM,
  visualGeometry,
  type LonLat,
} from "./vectors";

const KYIV: LonLat = [30.52, 50.45];

// Independent haversine distance (km) so we can verify ray lengths without reusing vectors.ts math
function distanceKm(a: LonLat, b: LonLat): number {
  const r = (d: number) => (d * Math.PI) / 180;
  const dLat = r(b[1] - a[1]);
  const dLon = r(b[0] - a[0]);
  const h =
    Math.sin(dLat / 2) ** 2 + Math.cos(r(a[1])) * Math.cos(r(b[1])) * Math.sin(dLon / 2) ** 2;
  return 2 * 6371.0088 * Math.asin(Math.sqrt(h));
}

const ray = (vectorMode: string, severity: "local" | "regional", bearing = 90) => ({
  geometry: { type: "Point" as const, coordinates: KYIV },
  centroid: null,
  details: { bearing_deg: bearing },
  vectorMode,
  severity,
});

describe("vectors", () => {
  it("goes the requested distance along the bearing", () => {
    const north = destinationPoint(KYIV, 0, 100);
    expect(north[0]).toBeCloseTo(KYIV[0], 6);
    expect(distanceKm(KYIV, north)).toBeCloseTo(100, 3);
    expect(bearingDeg(KYIV, destinationPoint(KYIV, 135, 50))).toBeCloseTo(135, 1);
  });

  it("draws a heading ray from the anchor, 90 km local and 180 km regional", () => {
    const local = visualGeometry(ray("heading_ray", "local"));
    expect(local?.type).toBe("LineString");
    const coords = (local as { coordinates: LonLat[] }).coordinates;
    expect(coords[0]).toEqual(KYIV);
    expect(distanceKm(KYIV, coords[1] as LonLat)).toBeCloseTo(RAY_LENGTH_LOCAL_KM, 1);

    const regional = visualGeometry(ray("heading_ray", "regional"));
    const far = (regional as { coordinates: LonLat[] }).coordinates[1] as LonLat;
    expect(distanceKm(KYIV, far)).toBeCloseTo(RAY_LENGTH_REGIONAL_KM, 1);
  });

  it("draws an approach ray ending at the anchor, coming from the opposite side", () => {
    const g = visualGeometry(ray("approach_ray", "local", 90)) as { coordinates: LonLat[] };
    expect(g.coordinates[1]).toEqual(KYIV);
    expect((g.coordinates[0] as LonLat)[0]).toBeLessThan(KYIV[0]); // starts west, pointing east
    // Great-circle bearing drifts by ~1° over 90 km at Kyiv's latitude
    expect(Math.abs((arrowHead(g.coordinates)?.bearing ?? 0) - 90)).toBeLessThan(2);
  });

  it("leaves non-ray geometry as stored", () => {
    const poly = {
      type: "Polygon" as const,
      coordinates: [
        [
          [30, 50],
          [31, 50],
          [31, 51],
          [30, 50],
        ],
      ] as LonLat[][],
    };
    expect(visualGeometry({ ...ray("trajectory", "local"), geometry: poly })).toBe(poly);
    expect(visualGeometry({ ...ray("heading_ray", "local"), details: {} })?.type).toBe("Point");
    expect(visualGeometry({ ...ray("heading_ray", "local"), geometry: null })).toBeNull();
  });

  it("finds the midpoint and arrowhead of a line", () => {
    const line: LonLat[] = [
      [30, 50],
      [32, 50],
    ];
    expect(lineMidpoint(line)?.at).toEqual([31, 50]);
    expect(arrowHead(line)?.at).toEqual([32, 50]);
    expect(arrowHead([[30, 50]])).toBeNull();
  });

  it("places markers and bounds", () => {
    expect(
      markerPosition({ centroid: { type: "Point", coordinates: [1, 2] }, geometry: null }),
    ).toEqual([1, 2]);
    expect(
      geometryBounds({
        type: "LineString",
        coordinates: [
          [30, 50],
          [32, 49],
        ],
      }),
    ).toEqual([
      [49, 30],
      [50, 32],
    ]);
    expect(compassPoint(0)).toBe("n");
    expect(compassPoint(359)).toBe("n");
    expect(compassPoint(135)).toBe("se");
  });
});
