import { useCallback } from "react";
import { useTranslation } from "react-i18next";
import { useCatalog, useCategoryColor, useCategoryLabel } from "../../api/queries";
import type { EmapEvent } from "../../api/types";
import { regionName } from "../../geo/regions";
import { formatDateTime, formatRelative, formatTime } from "../../geo/time";
import { useNow } from "../../hooks";
import { Glyph } from "../layout/Glyph";
import { TrustChip } from "../layout/TrustChip";
import styles from "./EventRow.module.css";

// Prefers the specific threat subtype label when we have one, falling back to the category name
export function useEventTitle(): (e: EmapEvent) => string {
  const { t } = useTranslation();
  const categoryLabel = useCategoryLabel();
  return useCallback(
    (e: EmapEvent) => {
      const sub = t(`subtype.${e.threatSubtype}`, { defaultValue: "" });
      return sub || categoryLabel(e.category);
    },
    [t, categoryLabel],
  );
}

interface Props {
  event: EmapEvent;
  selected: boolean;
  showDate?: boolean;
  onOpen: (e: EmapEvent) => void;
}

export function EventRow({ event: e, selected, showDate = false, onOpen }: Props) {
  const { t, i18n } = useTranslation();
  const lang = i18n.language;
  const now = useNow();
  const color = useCategoryColor()(e.category);
  const icon = useCatalog().data?.categories.find((c) => c.code === e.category)?.icon ?? "dot";
  const title = useEventTitle()(e);
  const places = e.details.place_names?.join(", ");
  const ended = e.isExpired || Date.parse(e.expiresAt) <= now;
  const endedAt = e.endedAt ?? e.expiresAt;

  return (
    <li>
      <button
        type="button"
        className={styles.row}
        aria-current={selected ? "true" : undefined}
        aria-label={t("log.open", { title })}
        onClick={() => {
          onOpen(e);
        }}
      >
        <span className={styles.time}>
          <span className="tnum">
            {showDate ? formatDateTime(e.startedAt, lang) : formatTime(e.startedAt, lang)}
          </span>
          {!showDate && (
            <span className={styles.ago}>{formatRelative(e.startedAt, lang, now)}</span>
          )}
        </span>
        <span className={styles.icon} style={{ color }}>
          <Glyph icon={icon} />
        </span>
        <span className={styles.body}>
          <span className={styles.title}>
            {title}
            {e.impact && <span className={styles.impact}>{t("card.impact")}</span>}
          </span>
          <span className={styles.meta}>
            {places && <span className={styles.places}>{places}</span>}
            {e.oblastCode && <span>{regionName(e.oblastCode, lang)}</span>}
          </span>
          <span className={styles.foot}>
            <TrustChip trust={e.trust} official={e.isOfficial} compact />
            <span className="tnum">{t("log.sources", { count: e.sourcesCount })}</span>
            <span className={ended ? styles.ended : styles.active}>
              {ended ? t("log.ended", { time: formatTime(endedAt, lang) }) : t("log.active")}
            </span>
          </span>
        </span>
      </button>
    </li>
  );
}
