import { api } from "../../api/client";
import type { EmapEvent, Origin } from "../../api/types";

// Returns the most recent event matching the current filters (active or ended), or null if none exist
export async function findLatest(p: {
  region: string;
  origin: Origin;
  categories: string[];
}): Promise<EmapEvent | null> {
  const page = await api.log({ ...p, status: "any", page: 1 });
  return page.items[0] ?? null;
}
