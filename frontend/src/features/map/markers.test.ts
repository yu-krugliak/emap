import { describe, expect, it } from "vitest";
import { arrowHtml, markerHtml } from "./markers";

const base = {
  color: "#FB8C00",
  icon: "drone",
  official: true,
  trust: 1,
  impact: false,
  fresh: false,
  selected: false,
};

describe("markers", () => {
  it("shows status by shape: solid official, dashed community with trust, burst for impact", () => {
    const official = markerHtml(base);
    expect(official).toContain("ev-marker--official");
    expect(official).not.toContain("ev-marker__trust");

    const community = markerHtml({
      ...base,
      official: false,
      trust: 0.814,
      impact: true,
      fresh: true,
    });
    expect(community).toContain("ev-marker--community");
    expect(community).toContain(">81%<");
    expect(community).toContain("ev-marker__impact");
    expect(community).toContain("ev-marker--fresh");
  });

  it("never injects an unexpected colour into the style attribute", () => {
    expect(markerHtml({ ...base, color: 'red;"><script>' })).toContain("--c:#90A4AE");
    expect(arrowHtml("#123456", 44.6)).toContain("rotate(45deg)");
  });
});
