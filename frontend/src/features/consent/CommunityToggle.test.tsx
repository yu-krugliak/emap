import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { beforeEach, describe, expect, it } from "vitest";
import { consentStorage, useUi } from "../../store/ui";
import { renderWithProviders } from "../../test/render";
import { catalog, server } from "../../test/server";
import { CommunityToggle } from "./CommunityToggle";

beforeEach(() => {
  useUi.setState({ origin: "official", consentOpen: false });
});

describe("community layer consent", () => {
  it("asks first, explains the threshold, and turns the layer on after consent", async () => {
    const user = userEvent.setup();
    renderWithProviders(<CommunityToggle />);
    const toggle = screen.getByRole("switch", { name: "Спільнота" });
    expect(toggle).toHaveAttribute("aria-checked", "false");

    await user.click(toggle);
    const dialog = await screen.findByRole("dialog", { name: "Показати повідомлення спільноти?" });
    expect(dialog).toHaveTextContent("від 75 %");

    await user.click(screen.getByRole("button", { name: "Показати" }));
    expect(useUi.getState().origin).toBe("all");
    expect(consentStorage.hasConsent()).toBe(true);
    expect(sessionStorage.getItem("emap.communityLayer")).toBe("on");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(toggle).toHaveAttribute("aria-checked", "true");

    // Turning it off hides community events immediately; turning it back on shouldn't re-prompt in the same session
    await user.click(toggle);
    expect(useUi.getState().origin).toBe("official");
    await user.click(toggle);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(useUi.getState().origin).toBe("all");
  });

  it("keeps the official layer when consent is declined or the dialog is dismissed", async () => {
    const user = userEvent.setup();
    renderWithProviders(<CommunityToggle />);

    await user.click(screen.getByRole("switch"));
    await user.click(await screen.findByRole("button", { name: "Лише офіційні" }));
    expect(useUi.getState().origin).toBe("official");
    expect(consentStorage.hasConsent()).toBe(false);

    await user.click(screen.getByRole("switch"));
    await screen.findByRole("dialog");
    await user.keyboard("{Escape}");
    expect(useUi.getState().origin).toBe("official");
  });

  it("says every community event is shown when there is no threshold", async () => {
    server.use(
      http.get("*/api/categories", () => HttpResponse.json({ ...catalog, displayThreshold: 0 })),
    );
    const user = userEvent.setup();
    renderWithProviders(<CommunityToggle />);
    await user.click(screen.getByRole("switch"));
    const dialog = await screen.findByRole("dialog");
    expect(await screen.findByText(/без порогу довіри/)).toBeInTheDocument();
    expect(dialog).not.toHaveTextContent("від 0 %");
  });
});
