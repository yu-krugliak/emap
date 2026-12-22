import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, type RenderResult } from "@testing-library/react";
import type { ReactElement, ReactNode } from "react";
import { MemoryRouter } from "react-router";

export function newQueryClient(): QueryClient {
  return new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
}

export function Providers({
  children,
  client,
  route = "/",
}: {
  children: ReactNode;
  client: QueryClient;
  route?: string;
}) {
  return (
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[route]}>{children}</MemoryRouter>
    </QueryClientProvider>
  );
}

export function renderWithProviders(
  ui: ReactElement,
  { route = "/", client = newQueryClient() }: { route?: string; client?: QueryClient } = {},
): RenderResult & { client: QueryClient } {
  const result = render(
    <Providers client={client} route={route}>
      {ui}
    </Providers>,
  );
  return { ...result, client };
}
