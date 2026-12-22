import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { useCatalog, useCategoryColor } from "../../api/queries";
import type { EmapEvent } from "../../api/types";
import {
  binStarts,
  formatEdge,
  formatMoment,
  pageFor,
  SPANS,
  stepFor,
  ticks,
  type Span,
  type TimeWindow,
} from "../../geo/timeline";
import { useLatest, useMediaQuery } from "../../hooks";
import { useUi } from "../../store/ui";
import { RangeEditor } from "./RangeEditor";
import styles from "./Timeline.module.css";

const MINUTE = 60_000;
const HOUR = 60 * MINUTE;
const DAY = 24 * HOUR;
// Target duration for a full playback sweep across the window
const PLAY_MS = 40_000;
const BINS = 96;

interface Props {
  window: TimeWindow;
  // Events in the current window after applying region + category filters
  events: EmapEvent[];
  // Committed cursor timestamp in ms (null means live)
  cursor: number | null;
  // Number of events on the map at the active timestamp, shown in the header readout
  count: number;
  truncated: boolean;
  loading: boolean;
  // Active span preset, or null when viewing a custom fixed window
  span: Span | null;
  compact?: boolean;
  onSpan: (span: Span) => void;
  // Callback for applying a custom range (ms)
  onRange: (from: number, to: number) => void;
  // Persists the cursor into the URL (pass null to return to live)
  onCommit: (ms: number | null) => void;
  onLive: () => void;
  onJumpLatest: () => void;
}

// Timeline bar with a stacked category activity ribbon and scrubber cursor.
// A hidden native range input handles keyboard nav and screen readers while the SVG ribbon is visual-only.
export function Timeline(props: Props) {
  const { window: win, events, cursor, count, compact = false } = props;
  const { t, i18n } = useTranslation();
  const lang = i18n.language;
  const scrubAt = useUi((s) => s.scrubAt);
  const setScrubAt = useUi((s) => s.setScrubAt);
  const playing = useUi((s) => s.playing);
  const setPlaying = useUi((s) => s.setPlaying);
  const reducedMotion = useMediaQuery("(prefers-reduced-motion: reduce)");
  const [editing, setEditing] = useState(false);
  const periodRef = useRef<HTMLButtonElement>(null);
  const closeEditor = () => {
    setEditing(false);
    periodRef.current?.focus();
  };
  const dragging = useRef(false);
  const trackRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  // Tracks the latest committed timestamp before React re-renders so fast key repeats stack properly
  const lastPos = useRef<number | null>(null);

  const span = win.to - win.from;
  const step = stepFor(span);
  const empty = !props.loading && events.length === 0;
  const pos = clamp(scrubAt ?? cursor ?? win.to, win.from, win.to);
  const history = scrubAt !== null || cursor !== null;
  const pct = span > 0 ? ((pos - win.from) / span) * 100 : 100;

  // Commits the cursor at `ms`, snapping back to live if we're within a minute of a live window's end
  const commit = (ms: number) => {
    const at = clamp(ms, win.from, win.to);
    lastPos.current = at;
    props.onCommit(win.live && at >= win.to - MINUTE ? null : at);
    setScrubAt(null);
  };
  // Clear the optimistic ref once the updated cursor or window actually lands
  useLayoutEffect(() => {
    lastPos.current = null;
  }, [cursor, scrubAt, win.from, win.to]);
  const commitRef = useLatest(commit);
  const playRef = useLatest({ win, step, reducedMotion, from: pos });

  useEffect(() => {
    if (!playing) {
      return;
    }
    const { win: w, step: s, reducedMotion: discrete } = playRef.current;
    const length = w.to - w.from;
    let at = playRef.current.from >= w.to - MINUTE ? w.from : playRef.current.from;
    setScrubAt(at);
    const finish = () => {
      setPlaying(false);
      commitRef.current(w.to);
    };
    if (discrete) {
      // Respect reduced motion by stepping in discrete chunks instead of smooth rAF scrubbing
      const id = setInterval(
        () => {
          at = Math.min(w.to, at + s);
          setScrubAt(at);
          if (at >= w.to) {
            clearInterval(id);
            finish();
          }
        },
        Math.max(150, (PLAY_MS * s) / length),
      );
      return () => {
        clearInterval(id);
      };
    }
    let frame = 0;
    let last = performance.now();
    const tick = (now: number) => {
      at = Math.min(w.to, at + ((now - last) * length) / PLAY_MS);
      last = now;
      setScrubAt(at);
      if (at >= w.to) {
        finish();
        return;
      }
      frame = requestAnimationFrame(tick);
    };
    frame = requestAnimationFrame(tick);
    return () => {
      cancelAnimationFrame(frame);
    };
  }, [playing, playRef, commitRef, setScrubAt, setPlaying]);

  // Stop playback when switching windows (ignoring the normal sliding of a live window)
  const windowKey = win.live ? `live:${String(span)}` : `${String(win.from)}-${String(win.to)}`;
  useEffect(() => {
    setPlaying(false);
  }, [windowKey, setPlaying]);

  const togglePlay = () => {
    if (playing) {
      setPlaying(false);
      commit(useUi.getState().scrubAt ?? pos);
    } else {
      setPlaying(true);
    }
  };

  const stepBy = (delta: number) => {
    setPlaying(false);
    commit((lastPos.current ?? pos) + delta);
  };

  const onKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
    const moves: Record<string, number> = {
      ArrowLeft: -step,
      ArrowDown: -step,
      ArrowRight: step,
      ArrowUp: step,
      PageDown: -pageFor(span),
      PageUp: pageFor(span),
    };
    const delta = moves[e.key];
    if (delta !== undefined) {
      e.preventDefault();
      stepBy(delta);
    } else if (e.key === "Home") {
      e.preventDefault();
      commit(win.from);
    } else if (e.key === "End") {
      e.preventDefault();
      commit(win.to);
    }
  };

  // Maps a pointer's clientX to a minute-rounded timestamp inside the current window
  const msAt = (clientX: number) => {
    const rect = trackRef.current?.getBoundingClientRect();
    if (!rect || rect.width <= 0) {
      return pos;
    }
    const at = win.from + clamp((clientX - rect.left) / rect.width, 0, 1) * span;
    return clamp(Math.round(at / MINUTE) * MINUTE, win.from, win.to);
  };

  // Handle pointer dragging ourselves instead of letting the native range input do it,
  // because native range thumbs are hard to grab right at the track edges (like the live edge)
  const onPointerDown = (e: React.PointerEvent<HTMLDivElement>) => {
    if (e.button !== 0 || empty || (e.target as HTMLElement).closest("button")) {
      return;
    }
    e.preventDefault();
    inputRef.current?.focus({ preventScroll: true });
    e.currentTarget.setPointerCapture(e.pointerId);
    dragging.current = true;
    setPlaying(false);
    setScrubAt(msAt(e.clientX));
  };
  const onPointerMove = (e: React.PointerEvent<HTMLDivElement>) => {
    if (dragging.current) {
      setScrubAt(msAt(e.clientX));
    }
  };
  const onPointerUp = (e: React.PointerEvent<HTMLDivElement>) => {
    if (dragging.current) {
      dragging.current = false;
      commit(msAt(e.clientX));
    }
  };
  const onPointerCancel = () => {
    if (dragging.current) {
      dragging.current = false;
      setScrubAt(null);
    }
  };

  const minutes = Math.round(span / MINUTE);
  const duration = (ms: number) =>
    ms >= DAY
      ? t("timeline.days", { count: ms / DAY })
      : ms >= HOUR
        ? t("timeline.hours", { count: ms / HOUR })
        : t("timeline.minutes", { count: ms / MINUTE });
  const moment = formatMoment(pos, lang);
  const countText = t("timeline.count", { count });

  const controls = (
    <div className={styles.controls}>
      <button
        type="button"
        className={styles.play}
        aria-label={playing ? t("timeline.pause") : t("timeline.play")}
        onClick={togglePlay}
        disabled={empty}
      >
        <PlayIcon playing={playing} />
      </button>
      {!compact && (
        <>
          <button
            type="button"
            className={styles.step}
            aria-label={t("timeline.stepBack", { step: duration(step) })}
            onClick={() => {
              stepBy(-step);
            }}
          >
            <span aria-hidden="true">‹</span>
          </button>
          <button
            type="button"
            className={styles.step}
            aria-label={t("timeline.stepForward", { step: duration(step) })}
            onClick={() => {
              stepBy(step);
            }}
            disabled={!history}
          >
            <span aria-hidden="true">›</span>
          </button>
        </>
      )}
    </div>
  );

  const rangeText = `${formatEdge(win.from, lang)} – ${formatEdge(win.to, lang)}`;

  const readout = (
    <p className={styles.readout}>
      <time className={styles.moment} dateTime={new Date(pos).toISOString()}>
        {moment}
      </time>
      <span className={styles.count}>{countText}</span>
    </p>
  );

  const fixed = props.span === null;
  const pickSpan = (next: Span) => {
    setEditing(false);
    props.onSpan(next);
  };
  const presets = (
    <fieldset className={styles.spans}>
      <legend className="visually-hidden">{t("timeline.span")}</legend>
      {SPANS.map((s) => (
        <label key={s} className={styles.spanOption}>
          <input
            type="radio"
            name="timeline-span"
            value={s}
            checked={props.span === s}
            onChange={() => {
              pickSpan(s);
            }}
          />
          <span>{t(`timeline.spans.${s}`)}</span>
        </label>
      ))}
    </fieldset>
  );
  const setSheet = useUi((st) => st.setSheet);
  const toggleEditor = () => {
    // On mobile the timeline sits in the sheet header, so expand the sheet to make room for the form
    if (compact && !editing) {
      setSheet("full");
    }
    setEditing(!editing);
  };
  // Desktop shows presets + custom button side-by-side; mobile collapses both into a single button
  const period = compact ? (
    <button
      ref={periodRef}
      type="button"
      className={styles.periodButton}
      aria-label={`${t("timeline.span")}: ${fixed ? rangeText : t(`timeline.spans.${props.span ?? "24h"}`)}`}
      aria-expanded={editing}
      aria-controls="timeline-range"
      onClick={toggleEditor}
    >
      <span className="tnum">{fixed ? rangeText : t(`timeline.spans.${props.span ?? "24h"}`)}</span>
      <svg viewBox="0 0 12 12" aria-hidden="true" focusable="false">
        <path d="M2.5 4.5 6 8l3.5-3.5" />
      </svg>
    </button>
  ) : (
    <div className={styles.segmented}>
      {presets}
      <button
        ref={periodRef}
        type="button"
        className={styles.customOption}
        data-selected={fixed}
        aria-label={fixed ? `${t("timeline.editRange")} ${rangeText}` : undefined}
        aria-expanded={editing}
        aria-controls="timeline-range"
        onClick={toggleEditor}
      >
        <span className="tnum">{fixed ? rangeText : t("timeline.custom")}</span>
      </button>
    </div>
  );

  return (
    <section
      className={`${styles.band} ${compact ? styles.compact : ""}`}
      data-history={history}
      aria-label={t("timeline.label")}
    >
      <div className={styles.head}>
        {controls}
        {readout}
        <div className={styles.tools}>
          {period}
          {history && (
            <button type="button" className={styles.live} onClick={props.onLive}>
              <span className={styles.liveDot} aria-hidden="true" />
              {t("timeline.live")}
            </button>
          )}
        </div>
      </div>

      {editing && (
        <RangeEditor
          id="timeline-range"
          from={win.from}
          to={win.to}
          {...(compact ? { presets } : {})}
          onApply={(from, to) => {
            closeEditor();
            props.onRange(from, to);
          }}
          onClose={closeEditor}
        />
      )}

      <div
        ref={trackRef}
        className={styles.track}
        onPointerDown={onPointerDown}
        onPointerMove={onPointerMove}
        onPointerUp={onPointerUp}
        onPointerCancel={onPointerCancel}
      >
        <Ribbon events={events} window={win} />
        {history && <div className={styles.after} style={{ left: `${pct}%` }} />}
        <div className={styles.cursor} style={{ left: `${pct}%` }} aria-hidden="true" />
        <input
          ref={inputRef}
          type="range"
          className={styles.input}
          min={0}
          max={minutes}
          step={1}
          value={Math.round((pos - win.from) / MINUTE)}
          aria-label={t("timeline.cursor")}
          aria-valuetext={`${history ? moment : t("timeline.live")}, ${countText}`}
          onKeyDown={onKeyDown}
          // Screen readers and assistive tech can update the range value directly
          onChange={(e) => {
            commit(win.from + Number(e.target.value) * MINUTE);
          }}
        />
        {empty && (
          <div className={styles.empty} role="status">
            <span>{t("timeline.empty")}</span>
            <button type="button" onClick={props.onJumpLatest}>
              {t("timeline.jumpLatest")}
            </button>
          </div>
        )}
      </div>

      <Axis window={win} lang={lang} compact={compact} nowLabel={t("timeline.now")} />

      {props.truncated && (
        <p className={styles.note}>{t("timeline.truncated", { count: events.length })}</p>
      )}
    </section>
  );
}

function clamp(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, value));
}

// Stacked vertical bars of event start counts per time bucket, colored by category
function Ribbon({ events, window: win }: { events: EmapEvent[]; window: TimeWindow }) {
  const colorOf = useCategoryColor();
  const order = useCatalog().data?.categories.map((c) => c.code);
  const { bins, max } = useMemo(() => binStarts(events, win.from, win.to, BINS), [events, win]);
  const rects: React.ReactElement[] = [];
  bins.forEach((bin, i) => {
    let y = 100;
    const codes = order ?? Object.keys(bin);
    for (const code of codes) {
      const n = bin[code];
      if (!n) {
        continue;
      }
      const h = (n / max) * 92;
      y -= h;
      rects.push(
        <rect
          key={`${String(i)}-${code}`}
          x={i + 0.12}
          y={y}
          width={0.76}
          height={h}
          fill={colorOf(code)}
        />,
      );
    }
  });
  return (
    <svg
      className={styles.ribbon}
      viewBox={`0 0 ${String(BINS)} 100`}
      preserveAspectRatio="none"
      aria-hidden="true"
      focusable="false"
    >
      <line x1={0} x2={BINS} y1={99.5} y2={99.5} className={styles.baseline} />
      {rects}
    </svg>
  );
}

function Axis({
  window: win,
  lang,
  compact,
  nowLabel,
}: {
  window: TimeWindow;
  lang: string;
  compact: boolean;
  nowLabel: string;
}) {
  const span = win.to - win.from;
  // Drop interior ticks too close to the edges so they don't collide with the pinned start/end labels
  // (fixed ranges pin dates on both ends; live windows pin "now" on the right)
  const startGap = win.live ? 0.03 : compact ? 0.2 : 0.12;
  const endGap = win.live ? 0.08 : compact ? 0.2 : 0.12;
  const inner = ticks(win.from, win.to, lang).filter(
    (tk) => (tk.at - win.from) / span > startGap && (win.to - tk.at) / span > endGap,
  );
  const shown = compact ? inner.filter((tk, i) => tk.day || i % 2 === 0) : inner;
  return (
    <div className={styles.axis} aria-hidden="true">
      {!win.live && <span className={styles.startTick}>{formatEdge(win.from, lang)}</span>}
      {shown.map((tk) => (
        <span
          key={tk.at}
          className={tk.day ? styles.dayTick : styles.tick}
          style={{ left: `${String(((tk.at - win.from) / span) * 100)}%` }}
        >
          {tk.label}
        </span>
      ))}
      <span className={styles.endTick}>{win.live ? nowLabel : formatEdge(win.to, lang)}</span>
    </div>
  );
}

function PlayIcon({ playing }: { playing: boolean }) {
  return (
    <svg viewBox="0 0 16 16" aria-hidden="true" focusable="false">
      {playing ? <path d="M4 3h3v10H4zM9 3h3v10H9z" /> : <path d="M4.5 2.5v11l9-5.5z" />}
    </svg>
  );
}
