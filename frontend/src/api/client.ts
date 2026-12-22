import type {
  Alerts,
  Catalog,
  EmapEvent,
  EventCard,
  EventPage,
  FeedbackRequest,
  Origin,
  ProblemDetails,
  Regions,
  Timeline,
} from "./types";

// Wraps non-2xx responses with the parsed ProblemDetails body and optional Retry-After (for 429s)
export class ApiError extends Error {
  constructor(
    readonly status: number,
    readonly problem: ProblemDetails | null,
    readonly retryAfterSeconds: number | null,
  ) {
    super(`HTTP ${status}`);
    this.name = "ApiError";
  }
}

// Retry network errors, 5xxs, and 429s, but don't bother retrying other 4xxs
export function isRetryable(error: unknown): boolean {
  if (error instanceof ApiError) {
    return error.status >= 500 || error.status === 429;
  }
  return true;
}

// Jittered exponential backoff for retries (1s, 2s, 4s... up to 15s max)
export function retryDelay(attempt: number): number {
  const base = Math.min(15_000, 1000 * 2 ** attempt);
  return base / 2 + Math.random() * (base / 2);
}

async function parseError(response: Response): Promise<ApiError> {
  let problem: ProblemDetails | null = null;
  try {
    problem = (await response.json()) as ProblemDetails;
  } catch {
    problem = null;
  }
  const header = response.headers.get("Retry-After");
  const retryAfter =
    header && /^\d+$/.test(header) ? Number(header) : (problem?.retryAfterSeconds ?? null);
  return new ApiError(response.status, problem, retryAfter);
}

async function request<T>(path: string, init?: RequestInit, signal?: AbortSignal): Promise<T> {
  const headers = new Headers(init?.headers);
  headers.set("Accept", "application/json");
  const url = new URL(path, window.location.href);
  const response = await fetch(url, { ...init, signal: signal ?? null, headers });
  if (!response.ok) {
    throw await parseError(response);
  }
  return (await response.json()) as T;
}

function query(params: Record<string, string | number | null | undefined>): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== null && value !== undefined && value !== "") {
      search.set(key, String(value));
    }
  }
  const text = search.toString();
  return text ? `?${text}` : "";
}

export interface LogParams {
  region: string;
  origin: Origin;
  categories: string[];
  status?: "active" | "expired" | "any";
  from?: string | null;
  to?: string | null;
  page?: number;
}

export interface TimelineParams {
  region: string;
  origin: Origin;
  from: string;
  to: string;
}

export const api = {
  catalog: (signal?: AbortSignal) => request<Catalog>("/api/categories", undefined, signal),
  regions: (signal?: AbortSignal) => request<Regions>("/api/regions", undefined, signal),
  alerts: (signal?: AbortSignal) => request<Alerts>("/api/alerts", undefined, signal),
  activeEvents: (origin: Origin, signal?: AbortSignal) =>
    request<EmapEvent[]>(`/api/events${query({ origin })}`, undefined, signal),
  card: (id: number, origin: Origin, signal?: AbortSignal) =>
    request<EventCard>(`/api/events/${id}${query({ origin })}`, undefined, signal),
  log: (p: LogParams, signal?: AbortSignal) =>
    request<EventPage>(
      `/api/regions/${encodeURIComponent(p.region)}/events${query({
        origin: p.origin,
        category: p.categories.join(","),
        status: p.status,
        from: p.from,
        to: p.to,
        page: p.page,
      })}`,
      undefined,
      signal,
    ),
  timeline: (p: TimelineParams, signal?: AbortSignal) =>
    request<Timeline>(
      `/api/regions/${encodeURIComponent(p.region)}/timeline${query({
        origin: p.origin,
        from: p.from,
        to: p.to,
      })}`,
      undefined,
      signal,
    ),
  feedback: (body: FeedbackRequest) =>
    request<{ id: number; createdAt: string }>("/api/feedback", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }),
};
