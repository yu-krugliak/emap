import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { describe, expect, it, vi } from "vitest";
import type { EventCard as Card } from "../../api/types";
import i18n from "../../i18n";
import { renderWithProviders } from "../../test/render";
import { makeEvent, server } from "../../test/server";
import { EventCard } from "./EventCard";

const card: Card = {
  event: makeEvent({
    id: 7,
    trust: 0.82,
    isOfficial: false,
    impact: true,
    vectorMode: "heading_ray",
    details: {
      place_names: ["Бровари", "Бориспіль"],
      bearing_deg: 270,
      credibility_factors: { source_trust: 0.6, independent_sources: 0.7, uncertainty: 0 },
    },
  }),
  sources: [
    {
      name: "Монітор Київ",
      isOfficial: false,
      role: "primary",
      publishedAt: "2026-12-21T10:00:00Z",
      text: "Група шахедів курсом на захід",
      url: "https://t.me/kyiv_monitor/15",
    },
    {
      name: "Закритий канал",
      isOfficial: false,
      role: "corroboration",
      publishedAt: "2026-12-21T10:01:00Z",
      text: "Підтверджую",
      url: null,
    },
  ],
};

describe("event card", () => {
  it("shows trust factors, places, direction and the source posts with links", async () => {
    let requested = "";
    server.use(
      http.get("*/api/events/7", ({ request }) => {
        requested = request.url;
        return HttpResponse.json(card);
      }),
    );
    const onBack = vi.fn();
    renderWithProviders(
      <EventCard
        eventId={7}
        origin="all"
        onBack={onBack}
        onLocate={vi.fn()}
        onShowOnTimeline={vi.fn()}
        onReport={vi.fn()}
      />,
    );

    expect(await screen.findByRole("heading", { name: "Шахед / БпЛА" })).toBeInTheDocument();
    expect(requested).toContain("origin=all");
    expect(screen.getByTitle("Довіра 82 %")).toHaveTextContent("Неперевірено82%");
    expect(screen.getByText("Бровари, Бориспіль")).toBeInTheDocument();
    expect(screen.getByText(/на захід \(270°\)/)).toBeInTheDocument();
    expect(screen.getByText("Надійність джерел")).toBeInTheDocument();
    expect(screen.getByText("Група шахедів курсом на захід")).toBeInTheDocument();
    const link = screen.getByRole("link", { name: /Відкрити в Telegram/ });
    expect(link).toHaveAttribute("href", "https://t.me/kyiv_monitor/15");
    expect(link).toHaveAttribute("rel", "noopener noreferrer");
    expect(screen.getByText("Закритий канал, посилання немає")).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: /Назад/ }));
    expect(onBack).toHaveBeenCalled();
  });

  it("shows the end time of an ended event, in English too", async () => {
    await i18n.changeLanguage("en");
    server.use(
      http.get("*/api/events/7", () =>
        HttpResponse.json({
          ...card,
          event: { ...card.event, isExpired: true, endedAt: "2026-12-21T10:30:00Z" },
        }),
      ),
    );
    renderWithProviders(
      <EventCard
        eventId={7}
        origin="all"
        onBack={vi.fn()}
        onLocate={vi.fn()}
        onShowOnTimeline={vi.fn()}
        onReport={vi.fn()}
      />,
    );
    expect(await screen.findByRole("heading", { name: "Shahed / UAV" })).toBeInTheDocument();
    expect(screen.getAllByText("Ended").length).toBeGreaterThan(0);
    expect(screen.getByText(/21\/12\/2026, 12:30/)).toBeInTheDocument();
  });

  it("says so when the event is hidden or gone", async () => {
    server.use(http.get("*/api/events/7", () => new HttpResponse(null, { status: 404 })));
    renderWithProviders(
      <EventCard
        eventId={7}
        origin="official"
        onBack={vi.fn()}
        onLocate={vi.fn()}
        onShowOnTimeline={vi.fn()}
        onReport={vi.fn()}
      />,
    );
    expect(await screen.findByRole("alert")).toHaveTextContent("Подію не знайдено");
  });
});
