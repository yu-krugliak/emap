import { GLYPHS } from "../map/glyphs";

export function Glyph({ icon, size = "100%" }: { icon: string; size?: number | string }) {
  return (
    <svg viewBox="0 0 24 24" width={size} height={size} aria-hidden="true" fill="currentColor">
      <path d={GLYPHS[icon] ?? GLYPHS.dot} />
    </svg>
  );
}
