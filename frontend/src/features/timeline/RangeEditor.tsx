import { useEffect, useRef, useState, type ReactNode } from "react";
import { useLatest } from "../../hooks";
import { useTranslation } from "react-i18next";
import { fromKyivInput, toKyivInput } from "../../geo/time";
import styles from "./Timeline.module.css";

interface Props {
  id: string;
  // Initial time range in ms
  from: number;
  to: number;
  // Span preset buttons shown above the inputs on mobile (where the bar itself is too narrow)
  presets?: ReactNode;
  onApply: (from: number, to: number) => void;
  onClose: () => void;
}

// Inline form for picking a custom timeline range in Kyiv time
export function RangeEditor({ id, from, to, presets, onApply, onClose }: Props) {
  const { t } = useTranslation();
  const [fromInput, setFromInput] = useState(() => toKyivInput(from));
  const [toInput, setToInput] = useState(() => toKyivInput(to));
  const [error, setError] = useState<string | null>(null);
  const first = useRef<HTMLInputElement>(null);
  const form = useRef<HTMLFormElement>(null);
  const close = useLatest(onClose);

  useEffect(() => {
    first.current?.focus();
    // Let Escape dismiss the editor from any field inside it
    const el = form.current;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.stopPropagation();
        close.current();
      }
    };
    el?.addEventListener("keydown", onKey);
    return () => {
      el?.removeEventListener("keydown", onKey);
    };
  }, [close]);

  const submit = (e: React.SubmitEvent<HTMLFormElement>) => {
    e.preventDefault();
    const f = fromKyivInput(fromInput);
    const tt = fromKyivInput(toInput);
    if (Number.isNaN(f) || Number.isNaN(tt) || f >= tt) {
      setError(t("timeline.invalidRange"));
    } else {
      onApply(f, tt);
    }
  };

  return (
    <form
      id={id}
      className={styles.editor}
      aria-label={t("timeline.custom")}
      ref={form}
      onSubmit={submit}
    >
      {presets}
      <div className={styles.fields}>
        <label className={styles.field}>
          <span>{t("timeline.from")}</span>
          <input
            ref={first}
            type="datetime-local"
            value={fromInput}
            onChange={(e) => {
              setFromInput(e.target.value);
            }}
            required
          />
        </label>
        <label className={styles.field}>
          <span>{t("timeline.to")}</span>
          <input
            type="datetime-local"
            value={toInput}
            onChange={(e) => {
              setToInput(e.target.value);
            }}
            required
          />
        </label>
        <div className={styles.editorActions}>
          <button type="submit" className={styles.apply}>
            {t("timeline.apply")}
          </button>
          <button type="button" className={styles.cancel} onClick={onClose}>
            {t("timeline.cancel")}
          </button>
        </div>
      </div>
      {error && (
        <p className={styles.error} role="alert">
          {error}
        </p>
      )}
    </form>
  );
}
