import * as Dialog from "@radix-ui/react-dialog";
import * as Tabs from "@radix-ui/react-tabs";
import { useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useMemo, useState, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { Route, Routes, useLocation, useNavigate } from "react-router";
import { dropExpired, keys } from "./api/cache";
import { useRealtime } from "./api/hub";
import {
  useActiveEvents,
  useAlerts,
  useCatalog,
  useCategoryColor,
  useEventCard,
  useRegions,
  useTimeline,
} from "./api/queries";
import { COUNTRY, type AlertState, type EmapEvent } from "./api/types";
import {
  activeAt,
  DEFAULT_SPAN,
  resolveWindow,
  SPAN_MS,
  windowAround,
  type Span,
  type TimeWindow,
} from "./geo/timeline";
import { geometryBounds, visualGeometry } from "./geo/vectors";
import { useIsMobile, useNow } from "./hooks";
import { useUi } from "./store/ui";
import { Archive } from "./features/archive/Archive";
import { EventCard } from "./features/event-card/EventCard";
import { FeedbackDialog } from "./features/feedback/FeedbackDialog";
import { Filters } from "./features/filters/Filters";
import { useFilters } from "./features/filters/useFilters";
import { BottomSheet } from "./features/layout/BottomSheet";
import {
  CountryBanner,
  Disclaimer,
  Legend,
  OfflineBanner,
  Toasts,
  TopBar,
} from "./features/layout/Chrome";
import { EventLog } from "./features/log/EventLog";
import { useEventTitle } from "./features/log/EventRow";
import { MapView, type MapFocus } from "./features/map/MapView";
import { findLatest } from "./features/timeline/latest";
import { Timeline } from "./features/timeline/Timeline";
import dialog from "./features/layout/Dialog.module.css";
import styles from "./App.module.css";

export function App() {
  return (
    <Routes>
      <Route path="/archive" element={<Shell tab="archive" />} />
      <Route path="*" element={<Shell tab="log" />} />
    </Routes>
  );
}

type Tab = "log" | "archive";

function Shell({ tab }: { tab: Tab }) {
  const { t } = useTranslation();
  const client = useQueryClient();
  const navigate = useNavigate();
  const location = useLocation();
  const isMobile = useIsMobile();
  const filters = useFilters();
  const origin = useUi((s) => s.origin);
  const setSheet = useUi((s) => s.setSheet);
  const setFeedbackOpen = useUi((s) => s.setFeedbackOpen);
  const filtersOpen = useUi((s) => s.filtersOpen);
  const setFiltersOpen = useUi((s) => s.setFiltersOpen);

  useRealtime(filters.oblast);

  const catalog = useCatalog();
  const regions = useRegions();
  const alerts = useAlerts();
  const active = useActiveEvents(origin);
  const selectedCard = useEventCard(filters.eventId, origin);
  const colorOf = useCategoryColor();
  const titleOf = useEventTitle();
  const toast = useUi((s) => s.toast);
  const scrubAt = useUi((s) => s.scrubAt);
  const [focus, setFocus] = useState<MapFocus | null>(null);

  // Fallback sweep to clear out expired events in case we missed a SignalR expiry push
  useEffect(() => {
    const id = setInterval(() => {
      client.setQueryData<EmapEvent[]>(keys.active(origin), (list) =>
        list ? dropExpired(list, Date.now()) : list,
      );
    }, 15_000);
    return () => {
      clearInterval(id);
    };
  }, [client, origin]);

  // Timeline state: active window, events in it, and the selected timestamp (null means live)
  const now = useNow(60_000);
  const region = filters.oblast ?? COUNTRY;
  const timeWindow = useMemo(
    () =>
      resolveWindow(
        { span: filters.span, from: filters.from, to: filters.to, at: filters.at },
        now,
      ),
    [filters.span, filters.from, filters.to, filters.at, now],
  );
  const timeline = useTimeline(region, origin, timeWindow);
  // In live mode, anchor the axis to the exact range the server returned so it shifts smoothly on refetch
  const axis = useMemo<TimeWindow>(() => {
    const data = timeline.data;
    if (timeWindow.live && data) {
      return { from: Date.parse(data.from), to: Date.parse(data.to), live: true };
    }
    return timeWindow;
  }, [timeWindow, timeline.data]);
  const cursor = scrubAt ?? filters.at;
  const history = cursor !== null;
  const moment = history ? Math.min(axis.to, Math.max(axis.from, cursor)) : null;

  const iconOf = useCallback(
    (code: string) => catalog.data?.categories.find((c) => c.code === code)?.icon ?? "dot",
    [catalog.data],
  );
  const labelOf = useCallback(
    (e: EmapEvent) => {
      const places = e.details.place_names?.join(", ");
      return places ? `${titleOf(e)}: ${places}` : titleOf(e);
    },
    [titleOf],
  );

  const matchesCategory = useCallback(
    (e: EmapEvent) => filters.categories.length === 0 || filters.categories.includes(e.category),
    [filters.categories],
  );
  const windowItems = useMemo(() => timeline.data?.items ?? [], [timeline.data]);
  const windowEvents = useMemo(
    () => windowItems.filter(matchesCategory),
    [windowItems, matchesCategory],
  );
  // Live mode pulls from active events (all oblasts); history mode slices the timeline window
  // (which the server already scoped to the chosen oblast)
  const all = useMemo(
    () => (moment === null ? (active.data ?? []) : activeAt(windowItems, moment)),
    [moment, active.data, windowItems],
  );
  const inRegion = useMemo(
    () => all.filter((e) => filters.oblast === null || e.oblastCode === filters.oblast),
    [all, filters.oblast],
  );
  const shownEvents = useMemo(
    () => inRegion.filter((e) => e.geometryKind !== "country" && matchesCategory(e)),
    [inRegion, matchesCategory],
  );
  const mapEvents = useMemo(() => {
    // Still render an event on the map if the user opened it from the log/archive and it isn't in the active slice
    const picked = selectedCard.data?.event;
    if (
      picked &&
      picked.geometryKind !== "country" &&
      !shownEvents.some((e) => e.id === picked.id)
    ) {
      return [...shownEvents, picked];
    }
    return shownEvents;
  }, [shownEvents, selectedCard.data]);
  const countryEvents = useMemo(
    () => all.filter((e) => e.geometryKind === "country" && matchesCategory(e)),
    [all, matchesCategory],
  );
  // We don't have historical air-alert states, so only tint oblasts in live mode
  const alertStates = useMemo(
    () =>
      new Map<string, AlertState>(
        history ? [] : (alerts.data?.oblasts ?? []).map((o) => [o.code, o.state]),
      ),
    [alerts.data, history],
  );

  const focusOn = useCallback((e: EmapEvent) => {
    const geom = visualGeometry(e);
    const bounds = geom ? geometryBounds(geom) : null;
    if (bounds) {
      setFocus({ bounds, nonce: Date.now() });
    }
  }, []);

  const openEvent = useCallback(
    (e: EmapEvent) => {
      filters.selectEvent(e.id);
      focusOn(e);
      if (isMobile) {
        setSheet("half");
      }
    },
    [filters, focusOn, isMobile, setSheet],
  );

  const selectFromMap = useCallback(
    (id: number) => {
      filters.selectEvent(id);
      if (isMobile) {
        setSheet("half");
      }
    },
    [filters, isMobile, setSheet],
  );

  const jumpToLatest = useCallback(async () => {
    const latest = await findLatest({ region, origin, categories: filters.categories }).catch(
      () => null,
    );
    if (!latest) {
      toast("info", t("timeline.noneAtAll"));
      return;
    }
    const at = Date.parse(latest.startedAt);
    const range = windowAround(at, SPAN_MS[DEFAULT_SPAN], Date.now());
    filters.showMoment({ ...range, at, event: latest.id });
    focusOn(latest);
    if (isMobile) {
      setSheet("half");
    }
  }, [region, origin, filters, focusOn, isMobile, setSheet, toast, t]);

  const showOnTimeline = useCallback(
    (e: EmapEvent) => {
      const at = Date.parse(e.startedAt);
      filters.showMoment({ ...windowAround(at, SPAN_MS[DEFAULT_SPAN], Date.now()), at });
      focusOn(e);
    },
    [filters, focusOn],
  );

  const changeSpan = useCallback(
    (span: Span) => {
      const current = Date.now();
      // Preserve the current cursor if it still falls inside the newly picked span
      const keep = moment !== null && moment >= current - SPAN_MS[span] ? moment : null;
      filters.setSpan(span, keep);
    },
    [filters, moment],
  );

  const switchTab = (next: string) => {
    void navigate({ pathname: next === "archive" ? "/archive" : "/", search: location.search });
  };

  const padding = isMobile
    ? {
        topLeft: [12, 56] as [number, number],
        bottomRight: [12, Math.max(220, Math.round(window.innerHeight * 0.3))] as [number, number],
      }
    : { topLeft: [288, 16] as [number, number], bottomRight: [16, 16] as [number, number] };

  const filtersPanel = (
    <Filters
      oblast={filters.oblast}
      categories={filters.categories}
      events={inRegion}
      onOblast={filters.setOblast}
      onToggleCategory={filters.toggleCategory}
      onReset={filters.reset}
    />
  );

  const panelBody: ReactNode =
    filters.eventId !== null ? (
      <EventCard
        eventId={filters.eventId}
        origin={origin}
        onBack={() => {
          filters.selectEvent(null);
        }}
        onLocate={focusOn}
        onShowOnTimeline={showOnTimeline}
        onReport={() => {
          setFeedbackOpen(true);
        }}
      />
    ) : (
      <Tabs.Root value={tab} onValueChange={switchTab} className={styles.tabs}>
        <Tabs.List className={styles.tabList} aria-label={t("tabs.label")}>
          <Tabs.Trigger value="log" className={styles.tab}>
            {t("tabs.log")}
          </Tabs.Trigger>
          <Tabs.Trigger value="archive" className={styles.tab}>
            {t("tabs.archive")}
          </Tabs.Trigger>
        </Tabs.List>
        <Tabs.Content value="log" className={styles.tabContent}>
          <EventLog
            oblast={filters.oblast}
            origin={origin}
            categories={filters.categories}
            selectedId={filters.eventId}
            onOpen={openEvent}
          />
        </Tabs.Content>
        <Tabs.Content value="archive" className={styles.tabContent}>
          <Archive
            oblast={filters.oblast}
            origin={origin}
            categories={filters.categories}
            from={axis.from}
            to={axis.to}
            page={filters.page}
            selectedId={filters.eventId}
            onPage={filters.setPage}
            onOpen={openEvent}
            onJumpLatest={() => void jumpToLatest()}
          />
        </Tabs.Content>
      </Tabs.Root>
    );

  const filterCount = (filters.oblast ? 1 : 0) + filters.categories.length;
  const failed = history ? timeline.isError : active.isError;

  const band = (
    <Timeline
      window={axis}
      events={windowEvents}
      cursor={filters.at}
      count={shownEvents.length + countryEvents.length}
      truncated={timeline.data?.truncated ?? false}
      loading={timeline.isPending}
      span={filters.from && filters.to ? null : filters.span}
      compact={isMobile}
      onSpan={changeSpan}
      onRange={(from, to) => {
        filters.setRange(new Date(from).toISOString(), new Date(to).toISOString());
      }}
      onCommit={filters.setAt}
      onLive={filters.goLive}
      onJumpLatest={() => void jumpToLatest()}
    />
  );

  return (
    <div className={styles.app}>
      <TopBar />
      <main className={`${styles.main} ${history ? styles.history : ""}`}>
        <div className={styles.stage}>
          <MapView
            events={mapEvents}
            regions={regions.data}
            alertStates={alertStates}
            selectedOblast={filters.oblast}
            selectedEventId={filters.eventId}
            focus={focus}
            padding={padding}
            colorOf={colorOf}
            iconOf={iconOf}
            labelOf={labelOf}
            live={!history}
            onSelectRegion={filters.setOblast}
            onSelectEvent={selectFromMap}
          />

          {failed ? (
            <OfflineBanner onRetry={() => void (history ? timeline.refetch() : active.refetch())} />
          ) : (
            <CountryBanner events={countryEvents} onOpen={openEvent} />
          )}

          <Legend history={history} />

          {isMobile ? (
            <>
              <button
                type="button"
                className={styles.filtersFab}
                onClick={() => {
                  setFiltersOpen(true);
                }}
              >
                {t("filters.open")}
                {filterCount > 0 && (
                  <span className={styles.badge}>
                    <span className="visually-hidden">: </span>
                    {filterCount}
                  </span>
                )}
              </button>
              <Dialog.Root open={filtersOpen} onOpenChange={setFiltersOpen}>
                <Dialog.Portal>
                  <Dialog.Content className={styles.filtersSheet} aria-describedby={undefined}>
                    <div className={styles.filtersHead}>
                      <Dialog.Title className={dialog.title}>{t("filters.title")}</Dialog.Title>
                      <Dialog.Close asChild>
                        <button type="button" className={dialog.primary}>
                          {t("filters.done")}
                        </button>
                      </Dialog.Close>
                    </div>
                    {filtersPanel}
                  </Dialog.Content>
                </Dialog.Portal>
              </Dialog.Root>
            </>
          ) : (
            <aside className={styles.rail} aria-label={t("filters.title")}>
              {filtersPanel}
            </aside>
          )}
        </div>

        {isMobile ? (
          <BottomSheet header={band}>{panelBody}</BottomSheet>
        ) : (
          <>
            <div className={styles.band}>{band}</div>
            <aside className={styles.panel} aria-label={t("tabs.label")}>
              {panelBody}
            </aside>
          </>
        )}
      </main>
      <Disclaimer />
      <FeedbackDialog eventId={filters.eventId} />
      <Toasts />
    </div>
  );
}
