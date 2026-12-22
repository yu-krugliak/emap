import { useTranslation } from "react-i18next";
import { useRegionLog } from "../../api/queries";
import { COUNTRY, type EmapEvent, type Origin } from "../../api/types";
import { regionName } from "../../geo/regions";
import { EmptyState } from "../layout/EmptyState";
import { EventRow } from "./EventRow";
import styles from "./EventLog.module.css";

interface Props {
  oblast: string | null;
  origin: Origin;
  categories: string[];
  selectedId: number | null;
  onOpen: (e: EmapEvent) => void;
}

// Lists the last 12 hours of events (both active and expired) for the current region, newest first
export function EventLog({ oblast, origin, categories, selectedId, onOpen }: Props) {
  const { t, i18n } = useTranslation();
  const region = oblast ?? COUNTRY;
  const log = useRegionLog(region, origin, categories);
  const items = log.data?.pages.flatMap((p) => p.items) ?? [];
  const regionLabel = oblast ? regionName(oblast, i18n.language) : t("filters.allUkraine");

  return (
    <section className={styles.log} aria-labelledby="log-heading">
      <h2 id="log-heading" className={styles.heading}>
        {t("log.heading", { region: regionLabel })}
      </h2>
      {log.isPending ? (
        <p className={styles.note}>{t("loading")}</p>
      ) : items.length === 0 ? (
        <EmptyState text={t("log.empty")} />
      ) : (
        <ul className={styles.list} aria-live="polite" aria-relevant="additions">
          {items.map((e) => (
            <EventRow key={e.id} event={e} selected={e.id === selectedId} onOpen={onOpen} />
          ))}
        </ul>
      )}
      {log.hasNextPage && (
        <button
          type="button"
          className={styles.more}
          disabled={log.isFetchingNextPage}
          onClick={() => void log.fetchNextPage()}
        >
          {t("log.loadMore")}
        </button>
      )}
    </section>
  );
}
