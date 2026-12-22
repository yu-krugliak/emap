import * as Dialog from "@radix-ui/react-dialog";
import { useTranslation } from "react-i18next";
import { useCatalog } from "../../api/queries";
import { useUi } from "../../store/ui";
import dialog from "../layout/Dialog.module.css";
import styles from "./CommunityToggle.module.css";

// Toggle for the community-sourced layer. The first time you flip it on in a session,
// we show a consent modal explaining the trust score and cutoff; flipping it off hides them right away.
export function CommunityToggle() {
  const { t } = useTranslation();
  const origin = useUi((s) => s.origin);
  const requestCommunity = useUi((s) => s.requestCommunity);
  const showOfficialOnly = useUi((s) => s.showOfficialOnly);
  const on = origin === "all";

  return (
    <>
      <button
        type="button"
        role="switch"
        aria-checked={on}
        className={styles.toggle}
        title={t("layer.communityHint")}
        onClick={() => {
          if (on) {
            showOfficialOnly();
          } else {
            requestCommunity();
          }
        }}
      >
        <span className={styles.track} aria-hidden="true">
          <span className={styles.thumb} />
        </span>
        <span>{t("layer.community")}</span>
      </button>
      <ConsentDialog />
    </>
  );
}

export function ConsentDialog() {
  const { t } = useTranslation();
  const open = useUi((s) => s.consentOpen);
  const accept = useUi((s) => s.acceptConsent);
  const decline = useUi((s) => s.declineConsent);
  const threshold = useCatalog().data?.displayThreshold ?? 0.75;

  return (
    <Dialog.Root
      open={open}
      onOpenChange={(next) => {
        if (!next) {
          decline();
        }
      }}
    >
      <Dialog.Portal>
        <Dialog.Overlay className={dialog.overlay} />
        <Dialog.Content className={dialog.content}>
          <Dialog.Title className={dialog.title}>{t("consent.title")}</Dialog.Title>
          <Dialog.Description asChild>
            <div className={dialog.body}>
              <p>{t("consent.body1")}</p>
              <p>
                {threshold > 0
                  ? t("consent.body2", { threshold: Math.round(threshold * 100) })
                  : t("consent.body2All")}
              </p>
              <p className={dialog.warning}>{t("consent.body3")}</p>
            </div>
          </Dialog.Description>
          <div className={dialog.actions}>
            <button type="button" className={dialog.secondary} onClick={decline}>
              {t("consent.decline")}
            </button>
            <button type="button" className={dialog.primary} onClick={accept}>
              {t("consent.accept")}
            </button>
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
