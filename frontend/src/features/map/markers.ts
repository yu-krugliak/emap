import { ARROW, BURST, glyphSvg } from "./glyphs";

export interface MarkerLook {
  color: string;
  icon: string;
  official: boolean;
  trust: number;
  impact: boolean;
  fresh: boolean;
  selected: boolean;
}

const HEX = /^#[0-9a-fA-F]{6}$/;

// Builds the HTML string for a Leaflet divIcon marker.
// Solid ring = official, dashed ring + trust % = community, burst badge = impact, and fresh events pulse once.
export function markerHtml(look: MarkerLook): string {
  const color = HEX.test(look.color) ? look.color : "#90A4AE";
  const classes = [
    "ev-marker",
    look.official ? "ev-marker--official" : "ev-marker--community",
    look.fresh ? "ev-marker--fresh" : "",
    look.selected ? "ev-marker--selected" : "",
  ]
    .filter(Boolean)
    .join(" ");
  const trust = look.official
    ? ""
    : `<span class="ev-marker__trust">${Math.round(look.trust * 100)}%</span>`;
  const impact = look.impact
    ? `<span class="ev-marker__impact"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="${BURST}"/></svg></span>`
    : "";
  return `<div class="${classes}" style="--c:${color}"><span class="ev-marker__ring">${glyphSvg(look.icon)}</span>${trust}${impact}</div>`;
}

// Arrowhead HTML rotated to match `bearing` (degrees clockwise from north)
export function arrowHtml(color: string, bearing: number): string {
  const safe = HEX.test(color) ? color : "#90A4AE";
  return `<div class="ev-arrow" style="--c:${safe}"><svg viewBox="0 0 24 24" aria-hidden="true" style="transform:rotate(${Math.round(bearing)}deg)"><path d="${ARROW}"/></svg></div>`;
}
