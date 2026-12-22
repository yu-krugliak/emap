import { create } from "zustand";
import type { Origin } from "../api/types";

export type HubStatus = "connecting" | "live" | "reconnecting" | "offline";
export type SheetState = "peek" | "half" | "full";

export interface Toast {
  id: number;
  kind: "success" | "error" | "info";
  text: string;
}

const CONSENT_KEY = "emap.communityConsent";
const LAYER_KEY = "emap.communityLayer";

// Consent is intentionally session-scoped so users get prompted again on a new session
export const consentStorage = {
  hasConsent: () => sessionStorage.getItem(CONSENT_KEY) === "accepted",
  accept: () => {
    sessionStorage.setItem(CONSENT_KEY, "accepted");
  },
  layerOn: () => sessionStorage.getItem(LAYER_KEY) === "on",
  setLayer: (on: boolean) => {
    sessionStorage.setItem(LAYER_KEY, on ? "on" : "off");
  },
};

function initialOrigin(): Origin {
  try {
    return consentStorage.hasConsent() && consentStorage.layerOn() ? "all" : "official";
  } catch {
    return "official";
  }
}

interface UiState {
  origin: Origin;
  consentOpen: boolean;
  feedbackOpen: boolean;
  filtersOpen: boolean;
  legendOpen: boolean;
  sheet: SheetState;
  hubStatus: HubStatus;
  toasts: Toast[];
  // Live cursor position during drag or playback; only written to the URL on release/pause
  scrubAt: number | null;
  playing: boolean;
  // Turns on the community layer, or opens the consent modal first if the user hasn't agreed this session
  requestCommunity: () => void;
  acceptConsent: () => void;
  declineConsent: () => void;
  showOfficialOnly: () => void;
  setFeedbackOpen: (open: boolean) => void;
  setFiltersOpen: (open: boolean) => void;
  setLegendOpen: (open: boolean) => void;
  setSheet: (sheet: SheetState) => void;
  setHubStatus: (status: HubStatus) => void;
  setScrubAt: (ms: number | null) => void;
  setPlaying: (playing: boolean) => void;
  toast: (kind: Toast["kind"], text: string) => void;
  dismissToast: (id: number) => void;
}

let toastSeq = 0;

export const useUi = create<UiState>()((set) => ({
  origin: initialOrigin(),
  consentOpen: false,
  feedbackOpen: false,
  filtersOpen: false,
  legendOpen: false,
  sheet: "peek",
  hubStatus: "connecting",
  toasts: [],
  scrubAt: null,
  playing: false,
  requestCommunity: () => {
    if (consentStorage.hasConsent()) {
      consentStorage.setLayer(true);
      set({ origin: "all" });
    } else {
      set({ consentOpen: true });
    }
  },
  acceptConsent: () => {
    consentStorage.accept();
    consentStorage.setLayer(true);
    set({ origin: "all", consentOpen: false });
  },
  declineConsent: () => {
    set({ origin: "official", consentOpen: false });
  },
  showOfficialOnly: () => {
    consentStorage.setLayer(false);
    set({ origin: "official" });
  },
  setFeedbackOpen: (feedbackOpen) => {
    set({ feedbackOpen });
  },
  setFiltersOpen: (filtersOpen) => {
    set({ filtersOpen });
  },
  setLegendOpen: (legendOpen) => {
    set({ legendOpen });
  },
  setSheet: (sheet) => {
    set({ sheet });
  },
  setHubStatus: (hubStatus) => {
    set({ hubStatus });
  },
  setScrubAt: (scrubAt) => {
    set({ scrubAt });
  },
  setPlaying: (playing) => {
    set({ playing });
  },
  toast: (kind, text) => {
    const id = ++toastSeq;
    set((s) => ({ toasts: [...s.toasts.slice(-2), { id, kind, text }] }));
  },
  dismissToast: (id) => {
    set((s) => ({ toasts: s.toasts.filter((t) => t.id !== id) }));
  },
}));
