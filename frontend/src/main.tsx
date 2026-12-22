import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { BrowserRouter } from "react-router";
import { isRetryable, retryDelay } from "./api/client";
import { App } from "./App";
import "./i18n";
import "./theme/global.css";

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      retry: (count, error) => count < 4 && isRetryable(error),
      retryDelay,
      refetchOnWindowFocus: false,
      staleTime: 30_000,
    },
  },
});

const root = document.getElementById("root");
if (!root) {
  throw new Error("#root is missing from index.html");
}

createRoot(root).render(
  <StrictMode>
    <QueryClientProvider client={queryClient}>
      <BrowserRouter>
        <App />
        <AlertPatterns />
      </BrowserRouter>
    </QueryClientProvider>
  </StrictMode>,
);

// Hidden SVG pattern for partial air-alert oblasts, referenced via url(#alert-stripes) in CSS
function AlertPatterns() {
  return (
    <svg width="0" height="0" style={{ position: "absolute" }} aria-hidden="true" focusable="false">
      <defs>
        <pattern
          id="alert-stripes"
          patternUnits="userSpaceOnUse"
          width="8"
          height="8"
          patternTransform="rotate(45)"
        >
          <rect width="8" height="8" fill="rgba(229,57,53,0.06)" />
          <rect width="3" height="8" fill="rgba(229,57,53,0.42)" />
        </pattern>
      </defs>
    </svg>
  );
}
