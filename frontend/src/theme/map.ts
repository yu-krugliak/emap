// Raw hex colors for Leaflet vector styles (Leaflet can't resolve CSS custom properties).
// Keep these in sync with theme/tokens.css.
export const MAP_COLORS = {
  regionStroke: "#2B3B55", // --hairline
  regionHover: "#93A3B8", // --haze
  selected: "#E9EEF5", // --moon
  alertFill: "#E53935", // --alert
  alertStroke: "#B23A3A",
  halo: "#E9EEF5", // --moon
  fallback: "#93A3B8", // --haze, used when a category has no color
} as const;
