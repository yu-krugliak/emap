import { useRef, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { useUi, type SheetState } from "../../store/ui";
import styles from "./BottomSheet.module.css";

const ORDER: SheetState[] = ["peek", "half", "full"];

// Mobile bottom sheet with 3 snap heights (peek / half / full). Tap or drag the handle to cycle;
// the header (timeline bar) stays visible in all states.
export function BottomSheet({ header, children }: { header?: ReactNode; children: ReactNode }) {
  const { t } = useTranslation();
  const state = useUi((s) => s.sheet);
  const setState = useUi((s) => s.setSheet);
  const drag = useRef<{ y: number } | null>(null);
  const dragged = useRef(false);

  const step = (dir: 1 | -1) => {
    const idx = ORDER.indexOf(state) + dir;
    const next = ORDER[Math.max(0, Math.min(ORDER.length - 1, idx))];
    if (next) {
      setState(next);
    }
  };

  return (
    <section className={styles.sheet} data-state={state}>
      <button
        type="button"
        className={styles.handle}
        aria-expanded={state !== "peek"}
        aria-label={state === "full" ? t("sheet.collapse") : t("sheet.expand")}
        onPointerDown={(e) => {
          drag.current = { y: e.clientY };
          e.currentTarget.setPointerCapture(e.pointerId);
        }}
        onPointerUp={(e) => {
          const start = drag.current;
          drag.current = null;
          if (!start) {
            return;
          }
          const dy = e.clientY - start.y;
          if (Math.abs(dy) > 24) {
            step(dy < 0 ? 1 : -1);
            dragged.current = true;
          }
        }}
        onClick={() => {
          // Pointer drags still fire a click on release, so ignore it if we just dragged
          if (dragged.current) {
            dragged.current = false;
            return;
          }
          setState(state === "full" ? "peek" : (ORDER[ORDER.indexOf(state) + 1] ?? "full"));
        }}
      >
        <span className={styles.grip} aria-hidden="true" />
      </button>
      {header && <div className={styles.header}>{header}</div>}
      <div className={styles.content}>{children}</div>
    </section>
  );
}
