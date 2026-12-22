import { fireEvent, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { TimeWindow } from "../../geo/timeline";
import { useUi } from "../../store/ui";
import { renderWithProviders } from "../../test/render";
import { makeEvent } from "../../test/server";
import { Timeline } from "./Timeline";

const H = 3600_000;
const TO = Date.parse("2026-12-21T06:00:00Z"); // 08:00 Kyiv time
const live: TimeWindow = { from: TO - 24 * H, to: TO, live: true };
const event = makeEvent({
  startedAt: new Date(TO - 2 * H).toISOString(),
  expiresAt: new Date(TO - H).toISOString(),
});

function setup(overrides: Partial<Parameters<typeof Timeline>[0]> = {}) {
  const props = {
    window: live,
    events: [event],
    cursor: null,
    count: 3,
    truncated: false,
    loading: false,
    span: "24h" as const,
    onSpan: vi.fn(),
    onRange: vi.fn(),
    onCommit: vi.fn(),
    onLive: vi.fn(),
    onJumpLatest: vi.fn(),
    ...overrides,
  };
  renderWithProviders(<Timeline {...props} />);
  return props;
}

afterEach(() => {
  useUi.setState({ scrubAt: null, playing: false });
});

describe("timeline", () => {
  it("reads out the live moment and moves the cursor with the keyboard", () => {
    const props = setup();
    const slider = screen.getByRole("slider", { name: "Момент на мапі" });
    expect(slider).toHaveAttribute("aria-valuetext", "Наживо, 3 події на мапі");
    expect(screen.getByText("21 груд., 08:00")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Наживо" })).not.toBeInTheDocument();

    // Props stay fixed here to simulate rapid key repeats before React re-renders; steps should accumulate
    fireEvent.keyDown(slider, { key: "ArrowLeft" });
    expect(props.onCommit).toHaveBeenLastCalledWith(TO - 15 * 60_000);
    fireEvent.keyDown(slider, { key: "PageDown" });
    expect(props.onCommit).toHaveBeenLastCalledWith(TO - H - 15 * 60_000);
    fireEvent.keyDown(slider, { key: "Home" });
    expect(props.onCommit).toHaveBeenLastCalledWith(TO - 24 * H);
  });

  it("in history shows the moment in the readout and offers the way back to live", async () => {
    const at = TO - 2 * H;
    const props = setup({ cursor: at });
    const slider = screen.getByRole("slider");
    expect(slider).toHaveAttribute("aria-valuetext", "21 груд., 06:00, 3 події на мапі");

    // Hitting End on a live window snaps back to live mode
    fireEvent.keyDown(slider, { key: "End" });
    expect(props.onCommit).toHaveBeenLastCalledWith(null);

    await userEvent.click(screen.getByRole("button", { name: "Наживо" }));
    expect(props.onLive).toHaveBeenCalled();
  });

  it("a fixed window ends where it ends, not at live", () => {
    const fixed: TimeWindow = { from: TO - 6 * H, to: TO - 2 * H, live: false };
    const props = setup({ window: fixed, cursor: TO - 3 * H, span: null });
    fireEvent.keyDown(screen.getByRole("slider"), { key: "End" });
    expect(props.onCommit).toHaveBeenLastCalledWith(TO - 2 * H);
    expect(screen.getByRole("radio", { name: "24 год" })).not.toBeChecked();
  });

  it("changes the span with the presets", async () => {
    const props = setup();
    expect(screen.getByRole("radio", { name: "24 год" })).toBeChecked();
    await userEvent.click(screen.getByRole("radio", { name: "3 дні" }));
    expect(props.onSpan).toHaveBeenCalledWith("3d");
  });

  it("offers the latest event when the window is empty, and says when it is cut short", async () => {
    const props = setup({ events: [], truncated: true });
    expect(screen.getByRole("status")).toHaveTextContent("Подій за цей період немає");
    expect(screen.getByRole("button", { name: "Відтворити" })).toBeDisabled();
    await userEvent.click(screen.getByRole("button", { name: "Перейти до останньої події" }));
    expect(props.onJumpLatest).toHaveBeenCalled();
    expect(screen.getByText("Показано перші 0 подій")).toBeInTheDocument();
  });

  it("drags without touching the URL until release, also from the very end", () => {
    const props = setup();
    const track = screen.getByRole("slider").parentElement as HTMLElement;
    vi.spyOn(track, "getBoundingClientRect").mockReturnValue(
      DOMRect.fromRect({ x: 100, y: 0, width: 1000, height: 52 }),
    );
    track.setPointerCapture = vi.fn();
    // In live mode the cursor sits at the right edge; grabbing slightly past it should still work
    fireEvent.pointerDown(track, { clientX: 1105, pointerId: 1, button: 0 });
    expect(useUi.getState().scrubAt).toBe(TO);
    fireEvent.pointerMove(track, { clientX: 600, pointerId: 1 });
    expect(useUi.getState().scrubAt).toBe(TO - 12 * H);
    expect(props.onCommit).not.toHaveBeenCalled();
    fireEvent.pointerUp(track, { clientX: 350, pointerId: 1 });
    expect(props.onCommit).toHaveBeenCalledWith(TO - 18 * H);
    expect(useUi.getState().scrubAt).toBeNull();
  });

  it("labels a fixed window's ends and selects it among the presets", () => {
    const fixed: TimeWindow = {
      from: Date.parse("2026-12-07T22:00:00Z"),
      to: Date.parse("2026-12-09T22:00:00Z"),
      live: false,
    };
    setup({ window: fixed, cursor: fixed.from + H, span: null });
    expect(screen.getByRole("button", { name: "Змінити період 8 груд. – 10 груд." })).toBeVisible();
    expect(screen.getByRole("radio", { name: "24 год" })).not.toBeChecked();
    expect(screen.getAllByText("8 груд.").length).toBeGreaterThan(0);
    expect(screen.getAllByText("10 груд.").length).toBeGreaterThan(0);
  });

  it("sets a custom period in the band, of any length", async () => {
    const props = setup();
    await userEvent.click(screen.getByRole("button", { name: "Свій період…" }));
    const form = screen.getByRole("form", { name: "Свій період…" });
    const from = screen.getByLabelText("Від");
    const to = screen.getByLabelText("До");
    expect(from).toHaveFocus();

    fireEvent.change(from, { target: { value: "2026-12-01T00:00" } });
    fireEvent.change(to, { target: { value: "2026-11-30T00:00" } });
    await userEvent.click(screen.getByRole("button", { name: "Показати" }));
    expect(screen.getByRole("alert")).toHaveTextContent("Початок має бути раніше");
    expect(props.onRange).not.toHaveBeenCalled();

    fireEvent.change(from, { target: { value: "2026-10-01T00:00" } });
    fireEvent.change(to, { target: { value: "2026-12-03T12:00" } });
    await userEvent.click(screen.getByRole("button", { name: "Показати" }));
    // Kyiv is UTC+3 in October (DST) and UTC+2 in December
    expect(props.onRange).toHaveBeenCalledWith(
      Date.parse("2026-09-30T21:00:00Z"),
      Date.parse("2026-12-03T10:00:00Z"),
    );
    expect(form).not.toBeInTheDocument();
  });

  it("closes the period editor with Escape", async () => {
    setup();
    await userEvent.click(screen.getByRole("button", { name: "Свій період…" }));
    await userEvent.keyboard("{Escape}");
    expect(screen.queryByRole("form")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Свій період…" })).toHaveFocus();
    expect(screen.getByRole("button", { name: "Свій період…" })).toHaveAttribute(
      "aria-expanded",
      "false",
    );
  });
});
