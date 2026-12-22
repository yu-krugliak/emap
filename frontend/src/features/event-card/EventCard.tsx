import { useTranslation } from "react-i18next";
import { useCatalog, useCategoryColor, useEventCard } from "../../api/queries";
import type { EmapEvent, Origin } from "../../api/types";
import { regionName } from "../../geo/regions";
import { formatDateTime, formatRelative } from "../../geo/time";
import { compassPoint } from "../../geo/vectors";
import { useNow } from "../../hooks";
import { Glyph } from "../layout/Glyph";
import { TrustChip } from "../layout/TrustChip";
import { useEventTitle } from "../log/EventRow";
import styles from "./EventCard.module.css";

interface Props {
  eventId: number;
  origin: Origin;
  onBack: () => void;
  onLocate: (e: EmapEvent) => void;
  // Jumps the timeline cursor to when this event started
  onShowOnTimeline: (e: EmapEvent) => void;
  onReport: () => void;
}

const FACTOR_ORDER = [
  "official_override",
  "source_trust",
  "independent_sources",
  "detail_consistency",
  "temporal_proximity",
  "uncertainty",
];

export function EventCard({
  eventId,
  origin,
  onBack,
  onLocate,
  onShowOnTimeline,
  onReport,
}: Props) {
  const { t, i18n } = useTranslation();
  const lang = i18n.language;
  const now = useNow();
  const card = useEventCard(eventId, origin);
  const colorOf = useCategoryColor();
  const catalog = useCatalog().data;
  const titleOf = useEventTitle();

  const back = (
    <button type="button" className={styles.back} onClick={onBack}>
      <span aria-hidden="true">←</span> {t("card.back")}
    </button>
  );

  if (card.isPending) {
    return (
      <article className={styles.card} aria-busy="true">
        {back}
        <p className={styles.note}>{t("loading")}</p>
      </article>
    );
  }
  if (card.isError) {
    return (
      <article className={styles.card}>
        {back}
        <p className={styles.note} role="alert">
          {t("card.notFound")}
        </p>
      </article>
    );
  }

  const { event: e, sources } = card.data;
  const color = colorOf(e.category);
  const icon = catalog?.categories.find((c) => c.code === e.category)?.icon ?? "dot";
  const ended = e.isExpired || Date.parse(e.expiresAt) <= now;
  const factors = Object.entries(e.details.credibility_factors ?? {}).sort(
    ([a], [b]) => FACTOR_ORDER.indexOf(a) - FACTOR_ORDER.indexOf(b),
  );
  const bearing = e.details.bearing_deg;
  const mode = e.vectorMode ?? e.geometryKind;

  return (
    <article className={styles.card} aria-labelledby="card-title">
      {back}
      <header className={styles.header}>
        <span className={styles.icon} style={{ color, borderColor: color }}>
          <Glyph icon={icon} />
        </span>
        <div className={styles.headText}>
          <h2 id="card-title" className={styles.title}>
            {titleOf(e)}
          </h2>
          <div className={styles.chips}>
            <TrustChip trust={e.trust} official={e.isOfficial} />
            {e.impact && <span className={styles.impact}>{t("card.impact")}</span>}
            <span className={ended ? styles.ended : styles.active}>
              {ended ? t("card.ended") : t("log.active")}
            </span>
          </div>
        </div>
      </header>

      <dl className={styles.facts}>
        <dt>{t("card.started")}</dt>
        <dd className="tnum">
          {formatDateTime(e.startedAt, lang)}{" "}
          <span className={styles.dim}>({formatRelative(e.startedAt, lang, now)})</span>
        </dd>
        <dt>{t("card.lastSeen")}</dt>
        <dd className="tnum">{formatDateTime(e.lastSeenAt, lang)}</dd>
        <dt>{ended ? t("card.ended") : t("card.expires")}</dt>
        <dd className="tnum">
          {formatDateTime(ended ? (e.endedAt ?? e.expiresAt) : e.expiresAt, lang)}
        </dd>
        <dt>{t("card.severity")}</dt>
        <dd>{t(`severity.${e.severity}`)}</dd>
        {e.oblastCode && (
          <>
            <dt>{t("card.region")}</dt>
            <dd>{regionName(e.oblastCode, lang)}</dd>
          </>
        )}
        {e.details.place_names && e.details.place_names.length > 0 && (
          <>
            <dt>{t("card.places")}</dt>
            <dd>{e.details.place_names.join(", ")}</dd>
          </>
        )}
        <dt>{t("card.direction")}</dt>
        <dd>
          {t(`vector.${mode}`, { defaultValue: mode })}
          {typeof bearing === "number" &&
            `, ${t(`compass.${compassPoint(bearing)}`)} (${Math.round(bearing)}°)`}
        </dd>
      </dl>

      {(e.details.inherited_category === true || e.details.inherited_region === true) && (
        <p className={styles.hint}>{t("card.inherited")}</p>
      )}

      <div className={styles.actions}>
        <button
          type="button"
          className={styles.secondary}
          onClick={() => {
            onLocate(e);
          }}
        >
          {t("card.locate")}
        </button>
        <button
          type="button"
          className={styles.secondary}
          onClick={() => {
            onShowOnTimeline(e);
          }}
        >
          {t("timeline.showOn")}
        </button>
        <button type="button" className={styles.secondary} onClick={onReport}>
          {t("card.report")}
        </button>
      </div>

      {factors.length > 0 && (
        <section aria-labelledby="factors-title" className={styles.section}>
          <h3 id="factors-title" className={styles.sectionTitle}>
            {t("card.factors")}
          </h3>
          <ul className={styles.factors}>
            {factors.map(([name, value]) => (
              <li key={name}>
                <span>{t(`factor.${name}`, { defaultValue: name })}</span>
                <span className={styles.bar} aria-hidden="true">
                  <span style={{ width: `${Math.max(0, Math.min(1, value)) * 100}%` }} />
                </span>
                <span className="tnum">{Math.round(value * 100)}%</span>
              </li>
            ))}
          </ul>
        </section>
      )}

      <section aria-labelledby="sources-title" className={styles.section}>
        <h3 id="sources-title" className={styles.sectionTitle}>
          {t("card.sources")} <span className="tnum">({sources.length})</span>
        </h3>
        <ol className={styles.sources}>
          {sources.map((s, i) => (
            <li key={`${s.publishedAt}-${String(i)}`} className={styles.source}>
              <div className={styles.sourceHead}>
                <span className={styles.sourceName}>{s.name}</span>
                {s.isOfficial && <TrustChip trust={1} official />}
                <span className={styles.dim}>{t(`role.${s.role}`, { defaultValue: s.role })}</span>
                <time className={`${styles.dim} tnum`} dateTime={s.publishedAt}>
                  {formatDateTime(s.publishedAt, lang)}
                </time>
              </div>
              <p className={styles.text}>{s.text}</p>
              {s.url ? (
                <a className={styles.link} href={s.url} target="_blank" rel="noopener noreferrer">
                  {t("card.openTelegram")} <span aria-hidden="true">↗</span>
                </a>
              ) : (
                <span className={styles.dim}>{t("card.privateChannel")}</span>
              )}
            </li>
          ))}
        </ol>
      </section>
    </article>
  );
}
