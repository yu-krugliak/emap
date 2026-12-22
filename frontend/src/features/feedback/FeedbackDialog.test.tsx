import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { beforeEach, describe, expect, it } from "vitest";
import { useUi } from "../../store/ui";
import { renderWithProviders } from "../../test/render";
import { server } from "../../test/server";
import { FeedbackDialog } from "./FeedbackDialog";

beforeEach(() => {
  useUi.setState({ feedbackOpen: true, toasts: [] });
});

describe("feedback", () => {
  it("sends type, description and the attached event, then thanks", async () => {
    let body: unknown = null;
    server.use(
      http.post("*/api/feedback", async ({ request }) => {
        body = await request.json();
        return HttpResponse.json({ id: 1, createdAt: "2026-12-21T10:00:00Z" }, { status: 201 });
      }),
    );
    const user = userEvent.setup();
    renderWithProviders(<FeedbackDialog eventId={12} />);

    const submit = screen.getByRole("button", { name: "Надіслати" });
    await user.type(screen.getByLabelText("Опис"), "коротко");
    expect(submit).toBeDisabled();
    expect(screen.getByText("7 / 2000")).toBeInTheDocument();

    await user.type(screen.getByLabelText("Опис"), " — мітка не в тій громаді");
    await user.click(screen.getByRole("radio", { name: "Неправильна категорія" }));
    expect(screen.getByRole("checkbox", { name: "Стосується події #12" })).toBeChecked();
    await user.click(submit);

    expect(body).toEqual({
      type: "wrong_category",
      description: "коротко — мітка не в тій громаді",
      eventId: 12,
    });
    expect(useUi.getState().feedbackOpen).toBe(false);
    expect(useUi.getState().toasts.at(-1)?.text).toBe("Дякуємо! Звернення надіслано.");
  });

  it("tells the user when to try again after 429", async () => {
    server.use(
      http.post("*/api/feedback", () =>
        HttpResponse.json(
          { title: "Too many reports", retryAfterSeconds: 300 },
          { status: 429, headers: { "Retry-After": "300" } },
        ),
      ),
    );
    const user = userEvent.setup();
    renderWithProviders(<FeedbackDialog eventId={null} />);

    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
    await user.type(screen.getByLabelText("Опис"), "Пропоную канал @example_news");
    await user.click(screen.getByRole("button", { name: "Надіслати" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("Спробуйте через 5 хв");
    expect(useUi.getState().feedbackOpen).toBe(true);
  });

  it("reports validation errors from the server", async () => {
    server.use(
      http.post("*/api/feedback", () =>
        HttpResponse.json({ errors: { eventId: ["no such event"] } }, { status: 400 }),
      ),
    );
    const user = userEvent.setup();
    renderWithProviders(<FeedbackDialog eventId={99} />);
    await user.type(screen.getByLabelText("Опис"), "Достатньо довгий опис");
    await user.click(screen.getByRole("button", { name: "Надіслати" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Перевірте поля форми.");
  });
});
