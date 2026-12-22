import { useTranslation } from "react-i18next";
import styles from "./TrustChip.module.css";

// Solid badge for official sources, dashed badge with trust % for community ones
export function TrustChip({
  trust,
  official,
  compact = false,
}: {
  trust: number;
  official: boolean;
  compact?: boolean;
}) {
  const { t } = useTranslation();
  const percent = Math.round(trust * 100);
  if (official) {
    return <span className={`${styles.chip} ${styles.official}`}>{t("card.official")}</span>;
  }
  return (
    <span className={`${styles.chip} ${styles.community}`} title={t("trust", { value: percent })}>
      {!compact && <span>{t("card.unverified")}</span>}
      <span className="tnum">{percent}%</span>
      {compact && <span className="visually-hidden">{t("card.unverified")}</span>}
    </span>
  );
}
