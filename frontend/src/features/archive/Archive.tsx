import { useTranslation } from "react-i18next";
import { useArchive } from "../../api/queries";
import { COUNTRY, type EmapEvent, type Origin } from "../../api/types";
import { formatEdge } from "../../geo/timeline";
import { EmptyState } from "../layout/EmptyState";
import { EventRow } from "../log/EventRow";
import styles from "./Archive.module.css";

interface Props {
  oblast: string | null;
  origin: Origin;
  categories: string[];
  // Active timeline window in ms; we list events that started within this range
  from: number;
  to: number;
  page: number;
  selectedId: number | null;
  onPage: (page: number) => void;
  onOpen: (e: EmapEvent) => void;
  onJumpLatest: () => void;
}

// Paginated list of events that started during the current timeline window (newest first)
export function Archive(props: Props) {
  const { t, i18n } = useTranslation();
  const lang = i18n.language;
  const archive = useArchive({
    region: props.oblast ?? COUNTRY,
    origin: props.origin,
    categories: props.categories,
    from: new Date(props.from).toISOString(),
    to: new Date(props.to).toISOString(),
    page: props.page,
  });
  const data = archive.data;
  const pages = data ? Math.max(1, Math.ceil(data.total / data.pageSize)) : 1;
  const range = `${formatEdge(props.from, lang)} – ${formatEdge(props.to, lang)}`;

  return (
    <section className={styles.archive} aria-label={t("tabs.archive")}>
      <h2 className={styles.heading}>{t("archive.heading", { range })}</h2>
      {archive.isPending ? (
        <p className={styles.note}>{t("loading")}</p>
      ) : !data || data.total === 0 ? (
        <EmptyState
          text={t("archive.empty")}
          action={t("archive.jumpLatest")}
          onAction={props.onJumpLatest}
        />
      ) : (
        <>
          <p className={styles.total} role="status">
            {t("archive.total", { count: data.total })}
          </p>
          <ul className={styles.list}>
            {data.items.map((e) => (
              <EventRow
                key={e.id}
                event={e}
                showDate
                selected={e.id === props.selectedId}
                onOpen={props.onOpen}
              />
            ))}
          </ul>
          {pages > 1 && (
            <nav className={styles.pager} aria-label={t("tabs.archive")}>
              <button
                type="button"
                disabled={props.page <= 1}
                onClick={() => {
                  props.onPage(props.page - 1);
                }}
                aria-label={t("archive.prev")}
              >
                ‹
              </button>
              <span className="tnum">{t("archive.page", { page: props.page, pages })}</span>
              <button
                type="button"
                disabled={props.page >= pages}
                onClick={() => {
                  props.onPage(props.page + 1);
                }}
                aria-label={t("archive.next")}
              >
                ›
              </button>
            </nav>
          )}
        </>
      )}
    </section>
  );
}
