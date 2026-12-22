// 24x24 SVG path data keyed by the icon names from /api/categories (styled via fill="currentColor")
export const GLYPHS: Record<string, string> = {
  siren:
    "M12 3a7 7 0 0 0-7 7v6H4v3h16v-3h-1v-6a7 7 0 0 0-7-7Zm-3 13v-6a3 3 0 0 1 3-3v2a1 1 0 0 0-1 1v6H9ZM11 0h2v2h-2zM2.3 4.7l1.4-1.4 1.6 1.6-1.4 1.4zm16.4.2 1.6-1.6 1.4 1.4-1.6 1.6z",
  drone: "M12 2.5 21.5 20 12 15.6 2.5 20Z",
  missile:
    "M12 1.5c1.8 1.6 2.8 3.7 2.8 6.3v7.4l2.7 3.3v2.3l-3.4-1.6-.9 2.3h-2.4l-.9-2.3-3.4 1.6v-2.3l2.7-3.3V7.8c0-2.6 1-4.7 2.8-6.3Z",
  bomb: "M10.5 7.2V5h3v2.2A6.5 6.5 0 1 1 10.5 7.2ZM11 2h2v2h-2zm4.6 1.2 1.4 1.4-1.4 1.4-1.4-1.4z",
  flame:
    "M12.6 1.8c.6 3.4 2.4 5 4.1 7 1.4 1.6 2.3 3.4 2.3 5.6A7 7 0 0 1 5 14.4c0-2.6 1.2-4.5 2.8-6 .1 1.8.9 3.2 2.3 3.9-.4-3.7.6-7.7 2.5-10.5Z",
  bolt: "M13.5 1.5 4 14h6.5l-1 8.5L19 10h-6.5z",
  wave: "M2 8.5c2.5 0 2.5-2 5-2s2.5 2 5 2 2.5-2 5-2 2.5 2 5 2V11c-2.5 0-2.5-2-5-2s-2.5 2-5 2-2.5-2-5-2-2.5 2-5 2Zm0 6c2.5 0 2.5-2 5-2s2.5 2 5 2 2.5-2 5-2 2.5 2 5 2V17c-2.5 0-2.5-2-5-2s-2.5 2-5 2-2.5-2-5-2-2.5 2-5 2Z",
  factory: "M2 21V10l6 3.5V10l6 3.5V4h4v17Zm4-3h2v-2H6Zm5 0h2v-2h-2Zm5 0h2v-2h-2Z",
  car: "M5 11 6.8 5.6A2 2 0 0 1 8.7 4.2h6.6a2 2 0 0 1 1.9 1.4L19 11a2 2 0 0 1 2 2v5h-2v2h-3v-2H8v2H5v-2H3v-5a2 2 0 0 1 2-2Zm2.2 0h9.6l-1.3-4.3H8.5ZM6.5 16a1.5 1.5 0 1 0 0-3 1.5 1.5 0 0 0 0 3Zm11 0a1.5 1.5 0 1 0 0-3 1.5 1.5 0 0 0 0 3Z",
  dot: "M12 6.5a5.5 5.5 0 1 1 0 11 5.5 5.5 0 0 1 0-11Z",
};

export const BURST =
  "M12 1l2.1 5.4 5.7-1.8-2.6 5.3 5.3 2.6-5.6 1.6 1.4 5.8-5-3.2L9.3 22l-.6-5.9L3 14.9l4.3-3.9L4 6.1l5.8.8Z";

export const ARROW = "M12 2 21 21 12 16.5 3 21Z";

export function glyphSvg(icon: string, extraClass = ""): string {
  const path = GLYPHS[icon] ?? GLYPHS.dot;
  return `<svg viewBox="0 0 24 24" aria-hidden="true" class="${extraClass}"><path d="${path ?? ""}"/></svg>`;
}
