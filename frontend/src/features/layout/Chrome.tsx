import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { useAlerts, useCatalog, useCategoryLabel } from "../../api/queries";
import type { EmapEvent } from "../../api/types";
import { formatTime } from "../../geo/time";
import { formatMoment } from "../../geo/timeline";
import { useUi, type HubStatus } from "../../store/ui";
import { CommunityToggle } from "../consent/CommunityToggle";
import { useFilters } from "../filters/useFilters";
import { useEventTitle } from "../log/EventRow";
import { Glyph } from "./Glyph";
import { TrustChip } from "./TrustChip";
import styles from "./Chrome.module.css";

export function TopBar() {
  const { t, i18n } = useTranslation();
  const setFeedbackOpen = useUi((s) => s.setFeedbackOpen);
  const nextLang = i18n.language === "uk" ? "en" : "uk";

  return (
    <header className={styles.topbar}>
      <div className={styles.brand}>
        <span className={styles.logo} aria-hidden="true" />
        <h1 className={styles.name}>
          <span className={styles.full}>{t("app.title")}</span>
          <span className={styles.short}>{t("app.short")}</span>
        </h1>
        <HubIndicator />
      </div>
      <div className={styles.tools}>
        <CommunityToggle />
        <button
          type="button"
          className={styles.tool}
          lang={nextLang}
          aria-label={t("lang.switchToFull")}
          onClick={() => void i18n.changeLanguage(nextLang)}
        >
          {t("lang.switchTo")}
        </button>
        <button
          type="button"
          className={styles.tool}
          aria-label={t("feedback.open")}
          onClick={() => {
            setFeedbackOpen(true);
          }}
        >
          <span className={styles.full} aria-hidden="true">
            {t("feedback.open")}
          </span>
          <span className={styles.short} aria-hidden="true">
            ✉
          </span>
        </button>
      </div>
    </header>
  );
}

const STATUS_CLASS: Record<HubStatus, string | undefined> = {
  connecting: styles.connecting,
  live: styles.live,
  reconnecting: styles.reconnecting,
  offline: styles.offline,
};

// Shows SignalR connection status, or in history mode shows the active timestamp and lets you jump back to live
export function HubIndicator() {
  const { t, i18n } = useTranslation();
  const status = useUi((s) => s.hubStatus);
  const scrubAt = useUi((s) => s.scrubAt);
  const { at, goLive } = useFilters();
  const moment = scrubAt ?? at;
  if (moment !== null) {
    const label = t("timeline.history", { time: formatMoment(moment, i18n.language) });
    return (
      <button
        type="button"
        className={`${styles.status} ${styles.history}`}
        aria-label={`${label}. ${t("timeline.backToLive")}`}
        onClick={goLive}
      >
        <svg className={styles.clock} viewBox="0 0 16 16" aria-hidden="true" focusable="false">
          <circle cx="8" cy="8" r="6.25" />
          <path d="M8 4.5V8l2.5 1.5" />
        </svg>
        <span className={styles.statusText}>{label}</span>
      </button>
    );
  }
  return (
    <span
      className={`${styles.status} ${STATUS_CLASS[status] ?? ""}`}
      role="status"
      aria-live="polite"
    >
      <span className={styles.dot} aria-hidden="true" />
      <span className={styles.statusText}>{t(`status.${status}`)}</span>
    </span>
  );
}

// Always-visible footer noting this is an automated, unofficial map (intentionally not dismissible)
export function Disclaimer() {
  const { t } = useTranslation();
  return (
    <footer className={styles.disclaimer}>
      <p>{t("disclaimer")}</p>
    </footer>
  );
}

export function OfflineBanner({ onRetry }: { onRetry: () => void }) {
  const { t } = useTranslation();
  return (
    <div className={styles.offlineBanner} role="alert">
      <span>{t("offline.banner")}</span>
      <button type="button" onClick={onRetry}>
        {t("offline.retry")}
      </button>
    </div>
  );
}

// Nationwide alerts get shown in this top banner rather than as map markers
export function CountryBanner({
  events,
  onOpen,
}: {
  events: EmapEvent[];
  onOpen: (e: EmapEvent) => void;
}) {
  const { t } = useTranslation();
  const titleOf = useEventTitle();
  if (events.length === 0) {
    return null;
  }
  return (
    <section className={styles.countryBanner} aria-label={t("banner.country")}>
      <strong>{t("banner.country")}</strong>
      <ul>
        {events.map((e) => (
          <li key={e.id}>
            <button
              type="button"
              onClick={() => {
                onOpen(e);
              }}
            >
              {titleOf(e)}
              {!e.isOfficial && <TrustChip trust={e.trust} official={false} compact />}
            </button>
          </li>
        ))}
      </ul>
    </section>
  );
}

// Hides air-alert swatches in history mode since we only have live alert states
export function Legend({ history }: { history: boolean }) {
  const { t, i18n } = useTranslation();
  const open = useUi((s) => s.legendOpen);
  const setOpen = useUi((s) => s.setLegendOpen);
  const catalog = useCatalog().data;
  const labelOf = useCategoryLabel();
  const alerts = useAlerts().data;

  return (
    <section className={styles.legend} aria-label={t("legend.title")}>
      <button
        type="button"
        className={styles.legendToggle}
        aria-expanded={open}
        aria-controls="legend-body"
        onClick={() => {
          setOpen(!open);
        }}
      >
        {t("legend.title")} <span aria-hidden="true">{open ? "▾" : "▸"}</span>
      </button>
      {open && (
        <div id="legend-body" className={styles.legendBody}>
          <h3>{t("legend.categories")}</h3>
          <ul>
            {(catalog?.categories ?? [])
              .filter((c) => !c.isLayer)
              .map((c) => (
                <li key={c.code}>
                  <span className={styles.legendGlyph} style={{ color: c.color }}>
                    <Glyph icon={c.icon} />
                  </span>
                  {labelOf(c.code)}
                </li>
              ))}
          </ul>
          <h3>{t("legend.status")}</h3>
          <ul>
            <li>
              <span className={`${styles.swatch} ${styles.ringSolid}`} aria-hidden="true" />
              {t("legend.official")}
            </li>
            <li>
              <span className={`${styles.swatch} ${styles.ringDashed}`} aria-hidden="true" />
              {t("legend.community")}
            </li>
            <li>
              <span className={`${styles.swatch} ${styles.burst}`} aria-hidden="true">
                ✸
              </span>
              {t("legend.impact")}
            </li>
            <li>
              <span className={`${styles.swatch} ${styles.ringPulse}`} aria-hidden="true" />
              {t("legend.fresh")}
            </li>
            <li>
              <span className={`${styles.swatch} ${styles.lineSolid}`} aria-hidden="true" />
              {t("legend.trajectory")}
            </li>
            <li>
              <span className={`${styles.swatch} ${styles.lineDashed}`} aria-hidden="true" />
              {t("legend.ray")}
            </li>
            {alerts?.enabled && !history && (
              <>
                <li>
                  <span className={`${styles.swatch} ${styles.alertActive}`} aria-hidden="true" />
                  {t("legend.alertActive")}
                </li>
                <li>
                  <span className={`${styles.swatch} ${styles.alertPartial}`} aria-hidden="true" />
                  {t("legend.alertPartial")}
                </li>
              </>
            )}
          </ul>
          <p className={styles.legendNote}>
            {history
              ? t("alerts.liveOnly")
              : alerts?.enabled
                ? alerts.updatedAt
                  ? t("alerts.updated", { time: formatTime(alerts.updatedAt, i18n.language) })
                  : t("alerts.stale")
                : t("alerts.off")}
          </p>
        </div>
      )}
    </section>
  );
}

export function Toasts() {
  const { t } = useTranslation();
  const toasts = useUi((s) => s.toasts);
  const dismiss = useUi((s) => s.dismissToast);
  return (
    <div className={styles.toasts} aria-live="polite">
      {toasts.map((toast) => (
        <ToastItem
          key={toast.id}
          id={toast.id}
          kind={toast.kind}
          text={toast.text}
          onDismiss={dismiss}
          closeLabel={t("close")}
        />
      ))}
    </div>
  );
}

function ToastItem({
  id,
  kind,
  text,
  onDismiss,
  closeLabel,
}: {
  id: number;
  kind: string;
  text: string;
  onDismiss: (id: number) => void;
  closeLabel: string;
}) {
  const [leaving, setLeaving] = useState(false);
  useEffect(() => {
    const timer = setTimeout(() => {
      setLeaving(true);
      onDismiss(id);
    }, 5000);
    return () => {
      clearTimeout(timer);
    };
  }, [id, onDismiss]);
  return (
    <div
      className={`${styles.toast} ${kind === "error" ? styles.toastError : ""}`}
      data-leaving={leaving}
    >
      <span>{text}</span>
      <button
        type="button"
        aria-label={closeLabel}
        onClick={() => {
          onDismiss(id);
        }}
      >
        ×
      </button>
    </div>
  );
}
