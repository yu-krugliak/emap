import * as Dialog from "@radix-ui/react-dialog";
import { useMutation } from "@tanstack/react-query";
import { useId, useState } from "react";
import { useTranslation } from "react-i18next";
import { ApiError, api } from "../../api/client";
import type { FeedbackType } from "../../api/types";
import { useUi } from "../../store/ui";
import dialog from "../layout/Dialog.module.css";

export const MIN_LENGTH = 10;
export const MAX_LENGTH = 2000;
const TYPES: FeedbackType[] = ["geo_error", "wrong_category", "new_source", "other"];

// Anonymous feedback modal; optionally links the currently open event
export function FeedbackDialog({ eventId }: { eventId: number | null }) {
  const { t } = useTranslation();
  const open = useUi((s) => s.feedbackOpen);
  const setOpen = useUi((s) => s.setFeedbackOpen);

  return (
    <Dialog.Root open={open} onOpenChange={setOpen}>
      <Dialog.Portal>
        <Dialog.Overlay className={dialog.overlay} />
        <Dialog.Content className={dialog.content}>
          <Dialog.Title className={dialog.title}>{t("feedback.title")}</Dialog.Title>
          <Dialog.Description className={dialog.privacy}>
            {t("feedback.privacy")}
          </Dialog.Description>
          {/* Unmounts when closed so reopening always gives you a fresh form */}
          <FeedbackForm
            eventId={eventId}
            onSent={() => {
              setOpen(false);
            }}
          />
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

function FeedbackForm({ eventId, onSent }: { eventId: number | null; onSent: () => void }) {
  const { t } = useTranslation();
  const toast = useUi((s) => s.toast);
  const [type, setType] = useState<FeedbackType>("geo_error");
  const [description, setDescription] = useState("");
  const [attach, setAttach] = useState(eventId !== null);
  const [error, setError] = useState<string | null>(null);
  const descriptionId = useId();
  const hintId = useId();

  const length = description.trim().length;
  const valid = length >= MIN_LENGTH && length <= MAX_LENGTH;

  const send = useMutation({
    mutationFn: () =>
      api.feedback({
        type,
        description: description.trim(),
        eventId: attach && eventId !== null ? eventId : null,
      }),
    onSuccess: () => {
      toast("success", t("feedback.sent"));
      onSent();
    },
    onError: (err) => {
      if (err instanceof ApiError && err.status === 429) {
        const minutes = Math.max(1, Math.ceil((err.retryAfterSeconds ?? 600) / 60));
        setError(t("feedback.rateLimited", { minutes }));
      } else if (err instanceof ApiError && err.status === 400) {
        setError(t("feedback.invalid"));
      } else {
        setError(t("feedback.failed"));
      }
    },
  });

  return (
    <form
      className={dialog.body}
      onSubmit={(e) => {
        e.preventDefault();
        if (valid && !send.isPending) {
          setError(null);
          send.mutate();
        }
      }}
    >
      <fieldset className={dialog.field}>
        <legend>{t("feedback.type")}</legend>
        <div className={dialog.radios}>
          {TYPES.map((value) => (
            <label key={value} className={dialog.radio}>
              <input
                type="radio"
                name="feedback-type"
                value={value}
                checked={type === value}
                onChange={() => {
                  setType(value);
                }}
              />
              {t(`feedback.types.${value}`)}
            </label>
          ))}
        </div>
      </fieldset>
      <div className={dialog.field}>
        <label className={dialog.label} htmlFor={descriptionId}>
          {t("feedback.description")}
        </label>
        <textarea
          id={descriptionId}
          className={dialog.textarea}
          value={description}
          maxLength={MAX_LENGTH}
          aria-describedby={hintId}
          aria-invalid={description.length > 0 && !valid}
          onChange={(e) => {
            setDescription(e.target.value);
          }}
        />
        <div className={dialog.meta} id={hintId}>
          <span>{t("feedback.minHint", { min: MIN_LENGTH })}</span>
          <span className="tnum" aria-live="polite">
            {t("feedback.counter", { count: length, max: MAX_LENGTH })}
          </span>
        </div>
      </div>
      {eventId !== null && (
        <label className={dialog.check}>
          <input
            type="checkbox"
            checked={attach}
            onChange={(e) => {
              setAttach(e.target.checked);
            }}
          />
          {t("feedback.attach", { id: eventId })}
        </label>
      )}
      {error && (
        <p className={dialog.error} role="alert">
          {error}
        </p>
      )}
      <div className={dialog.actions}>
        <Dialog.Close asChild>
          <button type="button" className={dialog.secondary}>
            {t("feedback.cancel")}
          </button>
        </Dialog.Close>
        <button type="submit" className={dialog.primary} disabled={!valid || send.isPending}>
          {t("feedback.submit")}
        </button>
      </div>
    </form>
  );
}
