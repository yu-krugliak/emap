import { useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import { useCatalog, useCategoryLabel, useRegions } from "../../api/queries";
import type { EmapEvent } from "../../api/types";
import { regionName } from "../../geo/regions";
import { Glyph } from "../layout/Glyph";
import styles from "./Filters.module.css";

interface Props {
  oblast: string | null;
  categories: string[];
  // Events in the current region before category filtering, used for the badge counts on each chip
  events: EmapEvent[];
  onOblast: (code: string | null) => void;
  onToggleCategory: (code: string) => void;
  onReset: () => void;
}

export function Filters({
  oblast,
  categories,
  events,
  onOblast,
  onToggleCategory,
  onReset,
}: Props) {
  const { t, i18n } = useTranslation();
  const regions = useRegions().data;
  const catalog = useCatalog().data;
  const labelOf = useCategoryLabel();
  const [query, setQuery] = useState("");

  const options = useMemo(() => {
    const all = (regions?.features ?? []).map((f) => ({
      code: f.properties.code,
      name: regionName(f.properties.code, i18n.language, f.properties.name),
    }));
    all.sort((a, b) => a.name.localeCompare(b.name, i18n.language));
    const q = query.trim().toLocaleLowerCase();
    return q ? all.filter((o) => o.name.toLocaleLowerCase().includes(q)) : all;
  }, [regions, i18n.language, query]);

  const counts = useMemo(() => {
    const m = new Map<string, number>();
    for (const e of events) {
      m.set(e.category, (m.get(e.category) ?? 0) + 1);
    }
    return m;
  }, [events]);

  const eventCategories = (catalog?.categories ?? []).filter((c) => !c.isLayer);

  return (
    <div className={styles.filters}>
      <fieldset className={styles.group}>
        <legend>{t("filters.region")}</legend>
        <input
          type="search"
          className={styles.search}
          placeholder={t("filters.searchRegion")}
          aria-label={t("filters.searchRegion")}
          value={query}
          onChange={(e) => {
            setQuery(e.target.value);
          }}
        />
        <div className={styles.regions} role="radiogroup" aria-label={t("filters.region")}>
          {!query && (
            <RegionOption
              label={t("filters.allUkraine")}
              checked={oblast === null}
              onSelect={() => {
                onOblast(null);
              }}
            />
          )}
          {options.map((o) => (
            <RegionOption
              key={o.code}
              label={o.name}
              checked={oblast === o.code}
              onSelect={() => {
                onOblast(o.code);
              }}
            />
          ))}
          {options.length === 0 && <p className={styles.none}>{t("filters.noRegion")}</p>}
        </div>
      </fieldset>

      <fieldset className={styles.group}>
        <legend>{t("filters.categories")}</legend>
        <div className={styles.chips}>
          {eventCategories.map((c) => {
            const on = categories.includes(c.code);
            return (
              <button
                key={c.code}
                type="button"
                className={styles.chip}
                aria-pressed={on}
                style={{ "--c": c.color } as React.CSSProperties}
                onClick={() => {
                  onToggleCategory(c.code);
                }}
              >
                <span className={styles.chipIcon}>
                  <Glyph icon={c.icon} />
                </span>
                <span className={styles.chipLabel}>{labelOf(c.code)}</span>
                <span className={`${styles.count} tnum`}>{counts.get(c.code) ?? 0}</span>
              </button>
            );
          })}
        </div>
      </fieldset>

      {(oblast !== null || categories.length > 0) && (
        <button type="button" className={styles.reset} onClick={onReset}>
          {t("filters.reset")}
        </button>
      )}
    </div>
  );
}

function RegionOption({
  label,
  checked,
  onSelect,
}: {
  label: string;
  checked: boolean;
  onSelect: () => void;
}) {
  return (
    <button
      type="button"
      role="radio"
      aria-checked={checked}
      className={styles.region}
      onClick={onSelect}
    >
      {label}
    </button>
  );
}
