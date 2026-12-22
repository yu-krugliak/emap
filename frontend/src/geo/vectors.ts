import type { EmapEvent, Geometry } from "../api/types";

export type LonLat = [number, number];

const EARTH_RADIUS_KM = 6371.0088;
// Rays are stored as just an anchor point + bearing; these lengths are purely for drawing them on the map
export const RAY_LENGTH_LOCAL_KM = 90;
export const RAY_LENGTH_REGIONAL_KM = 180;

const toRad = (deg: number) => (deg * Math.PI) / 180;
const toDeg = (rad: number) => (rad * 180) / Math.PI;

// Initial great-circle bearing from `from` to `to`, in degrees clockwise from north [0, 360)
export function bearingDeg(from: LonLat, to: LonLat): number {
  const [lon1, lat1] = from;
  const [lon2, lat2] = to;
  const dLon = toRad(lon2 - lon1);
  const phi1 = toRad(lat1);
  const phi2 = toRad(lat2);
  const y = Math.sin(dLon) * Math.cos(phi2);
  const x = Math.cos(phi1) * Math.sin(phi2) - Math.sin(phi1) * Math.cos(phi2) * Math.cos(dLon);
  return (toDeg(Math.atan2(y, x)) + 360) % 360;
}

// Destination [lon, lat] after traveling `distKm` along `bearing`
export function destinationPoint([lon, lat]: LonLat, bearing: number, distKm: number): LonLat {
  const ang = distKm / EARTH_RADIUS_KM;
  const brng = toRad(bearing);
  const lat1 = toRad(lat);
  const lon1 = toRad(lon);
  const lat2 = Math.asin(
    Math.sin(lat1) * Math.cos(ang) + Math.cos(lat1) * Math.sin(ang) * Math.cos(brng),
  );
  const lon2 =
    lon1 +
    Math.atan2(
      Math.sin(brng) * Math.sin(ang) * Math.cos(lat1),
      Math.cos(ang) - Math.sin(lat1) * Math.sin(lat2),
    );
  return [toDeg(lon2), toDeg(lat2)];
}

export function isRay(e: Pick<EmapEvent, "vectorMode">): boolean {
  return e.vectorMode === "heading_ray" || e.vectorMode === "approach_ray";
}

export function rayLengthKm(e: Pick<EmapEvent, "severity">): number {
  return e.severity === "regional" || e.severity === "state"
    ? RAY_LENGTH_REGIONAL_KM
    : RAY_LENGTH_LOCAL_KM;
}

// Turns stored event geometry into what we actually render on the map.
// Heading rays shoot outward from the anchor along the bearing; approach rays come in from
// the opposite direction and terminate at the anchor. Everything else renders as-is.
export function visualGeometry(
  e: Pick<EmapEvent, "geometry" | "centroid" | "details" | "vectorMode" | "severity">,
): Geometry | null {
  const geom = e.geometry ?? e.centroid;
  if (!geom) {
    return null;
  }
  const bearing = e.details.bearing_deg;
  if (geom.type === "Point" && typeof bearing === "number" && isRay(e)) {
    const anchor = geom.coordinates;
    const dist = rayLengthKm(e);
    if (e.vectorMode === "heading_ray") {
      return { type: "LineString", coordinates: [anchor, destinationPoint(anchor, bearing, dist)] };
    }
    const from = destinationPoint(anchor, (bearing + 180) % 360, dist);
    return { type: "LineString", coordinates: [from, anchor] };
  }
  return geom;
}

// Tip position and bearing for a line's arrowhead (aligned with the final segment)
export function arrowHead(coords: readonly LonLat[]): { at: LonLat; bearing: number } | null {
  if (coords.length < 2) {
    return null;
  }
  const end = coords[coords.length - 1] as LonLat;
  const prev = coords[coords.length - 2] as LonLat;
  return { at: end, bearing: bearingDeg(prev, end) };
}

// Finds the halfway point along a polyline (using planar distance) and its segment bearing
export function lineMidpoint(coords: readonly LonLat[]): { at: LonLat; bearing: number } | null {
  if (coords.length === 0) {
    return null;
  }
  const first = coords[0] as LonLat;
  if (coords.length === 1) {
    return { at: first, bearing: 0 };
  }
  const lengths: number[] = [];
  let total = 0;
  for (let i = 1; i < coords.length; i++) {
    const a = coords[i - 1] as LonLat;
    const b = coords[i] as LonLat;
    const len = Math.hypot(b[0] - a[0], b[1] - a[1]);
    lengths.push(len);
    total += len;
  }
  if (total === 0) {
    return { at: first, bearing: 0 };
  }
  let half = total / 2;
  for (let i = 0; i < lengths.length; i++) {
    const len = lengths[i] as number;
    const a = coords[i] as LonLat;
    const b = coords[i + 1] as LonLat;
    if (half <= len && len > 0) {
      const t = half / len;
      return {
        at: [a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t],
        bearing: bearingDeg(a, b),
      };
    }
    half -= len;
  }
  return { at: coords[coords.length - 1] as LonLat, bearing: 0 };
}

// Picks where to drop the event marker: prefers the DB centroid, otherwise falls back to the geometry center
export function markerPosition(e: Pick<EmapEvent, "geometry" | "centroid">): LonLat | null {
  if (e.centroid) {
    return e.centroid.coordinates;
  }
  const g = e.geometry;
  if (!g) {
    return null;
  }
  switch (g.type) {
    case "Point":
      return g.coordinates;
    case "LineString":
      return lineMidpoint(g.coordinates)?.at ?? null;
    case "Polygon":
      return ringCentre(g.coordinates[0] ?? []);
    case "MultiPolygon":
      return ringCentre(g.coordinates[0]?.[0] ?? []);
    default:
      return null;
  }
}

function ringCentre(ring: readonly LonLat[]): LonLat | null {
  if (ring.length === 0) {
    return null;
  }
  const lon = ring.reduce((s, p) => s + p[0], 0) / ring.length;
  const lat = ring.reduce((s, p) => s + p[1], 0) / ring.length;
  return [lon, lat];
}

// Computes Leaflet-style [[south, west], [north, east]] bounds for any GeoJSON geometry
export function geometryBounds(g: Geometry): [[number, number], [number, number]] | null {
  const points: LonLat[] = [];
  const walk = (geom: Geometry) => {
    switch (geom.type) {
      case "Point":
        points.push(geom.coordinates);
        break;
      case "LineString":
      case "MultiPoint":
        points.push(...geom.coordinates);
        break;
      case "Polygon":
      case "MultiLineString":
        geom.coordinates.forEach((r) => points.push(...r));
        break;
      case "MultiPolygon":
        geom.coordinates.forEach((p) => {
          p.forEach((r) => points.push(...r));
        });
        break;
      case "GeometryCollection":
        geom.geometries.forEach(walk);
        break;
    }
  };
  walk(g);
  if (points.length === 0) {
    return null;
  }
  const lons = points.map((p) => p[0]);
  const lats = points.map((p) => p[1]);
  return [
    [Math.min(...lats), Math.min(...lons)],
    [Math.max(...lats), Math.max(...lons)],
  ];
}

// Converts a bearing in degrees to an 8-point compass i18n key suffix (n, ne, e, etc.)
export function compassPoint(deg: number): string {
  const points = ["n", "ne", "e", "se", "s", "sw", "w", "nw"];
  const idx = Math.round((((deg % 360) + 360) % 360) / 45) % 8;
  return points[idx] as string;
}
