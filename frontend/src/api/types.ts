// API response DTOs (camelCase). Note: `details` comes straight from the worker's JSONB, so its keys are snake_case.

export type Origin = "official" | "all";

export interface Category {
  code: string;
  labelUk: string;
  color: string;
  icon: string;
  ttlMinutes: number;
  isLayer: boolean;
}

export interface Catalog {
  categories: Category[];
  displayThreshold: number;
}

export type Geometry =
  | { type: "Point"; coordinates: [number, number] }
  | { type: "LineString"; coordinates: [number, number][] }
  | { type: "Polygon"; coordinates: [number, number][][] }
  | { type: "MultiPolygon"; coordinates: [number, number][][][] }
  | { type: "MultiLineString"; coordinates: [number, number][][] }
  | { type: "MultiPoint"; coordinates: [number, number][] }
  | { type: "GeometryCollection"; geometries: Geometry[] };

export type Severity = "object" | "local" | "regional" | "state";
export type GeometryKind = "locus" | "vector" | "country";
// Usually "trajectory", "heading_ray", or "approach_ray", left as string so new modes don't break parsing
export type VectorMode = string;

export interface EventDetails {
  place_names?: string[];
  bearing_deg?: number;
  credibility_factors?: Record<string, number>;
  inherited_category?: boolean;
  inherited_region?: boolean;
  [key: string]: unknown;
}

export interface EmapEvent {
  id: number;
  category: string;
  threatSubtype: string;
  severity: Severity;
  trust: number;
  isOfficial: boolean;
  impact: boolean;
  regionCode: string | null;
  oblastCode: string | null;
  geometryKind: GeometryKind;
  vectorMode: VectorMode | null;
  geometry: Geometry | null;
  centroid: { type: "Point"; coordinates: [number, number] } | null;
  details: EventDetails;
  startedAt: string;
  lastSeenAt: string;
  expiresAt: string;
  endedAt: string | null;
  isExpired: boolean;
  sourcesCount: number;
  updatedAt: string;
}

export interface EventSource {
  name: string;
  isOfficial: boolean;
  role: string;
  publishedAt: string;
  text: string;
  url: string | null;
}

export interface EventCard {
  event: EmapEvent;
  sources: EventSource[];
}

export interface EventPage {
  items: EmapEvent[];
  page: number;
  pageSize: number;
  total: number;
}

// All events that were active at any point within [from, to], ordered oldest first
export interface Timeline {
  from: string;
  to: string;
  items: EmapEvent[];
  // Set to true if the server hit its item cap and had to drop some events
  truncated: boolean;
}

export interface EventExpired {
  id: number;
  endedAt: string;
  reason: "expired" | "deleted" | "hidden";
}

export type AlertState = "active" | "partial" | "none";

export interface Alerts {
  enabled: boolean;
  updatedAt: string | null;
  oblasts: { code: string; state: AlertState }[];
}

export interface RegionProperties {
  code: string;
  name: string;
  lon?: number;
  lat?: number;
}

export interface RegionFeature {
  type: "Feature";
  id: string;
  properties: RegionProperties;
  geometry: Geometry;
}

export interface Regions {
  type: "FeatureCollection";
  features: RegionFeature[];
}

export type FeedbackType = "geo_error" | "wrong_category" | "new_source" | "other";

export interface FeedbackRequest {
  type: FeedbackType;
  description: string;
  eventId?: number | null;
}

export interface ProblemDetails {
  title?: string;
  status?: number;
  errors?: Record<string, string[]>;
  retryAfterSeconds?: number;
}

// Sentinel region code representing all of Ukraine
export const COUNTRY = "UA";
