import {
  HubConnectionBuilder,
  HubConnectionState,
  LogLevel,
  type HubConnection,
} from "@microsoft/signalr";
import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef } from "react";
import { useUi } from "../store/ui";
import { createCachePatcher, keys } from "./cache";
import { retryDelay } from "./client";
import type { Alerts, EmapEvent, EventExpired } from "./types";

export const HUB_PATH = "/hubs/events";

// Single app-wide SignalR connection. Incoming events patch the React Query cache directly,
// and we re-subscribe whenever the selected oblast or community layer changes. On reconnect,
// invalidate everything so we don't miss anything pushed while we were offline.
export function useRealtime(oblast: string | null): void {
  const client = useQueryClient();
  const origin = useUi((s) => s.origin);
  const setStatus = useUi((s) => s.setHubStatus);
  const connectionRef = useRef<HubConnection | null>(null);
  const subscriptionRef = useRef<{ oblasts: string[]; community: boolean }>({
    oblasts: [],
    community: false,
  });

  useEffect(() => {
    const connection = new HubConnectionBuilder()
      .withUrl(HUB_PATH)
      .withAutomaticReconnect({
        nextRetryDelayInMilliseconds: (ctx) => retryDelay(ctx.previousRetryCount),
      })
      .configureLogging(LogLevel.Warning)
      .build();
    connectionRef.current = connection;

    const patch = createCachePatcher(client, () => useUi.getState().origin);
    connection.on("EventCreated", (e: EmapEvent) => {
      patch.upsert(e);
    });
    connection.on("EventUpdated", (e: EmapEvent) => {
      patch.upsert(e);
    });
    connection.on("EventExpired", (e: EventExpired) => {
      patch.expire(e);
    });
    connection.on("AlertChanged", (a: Alerts) => {
      patch.alerts(a);
    });

    const subscribe = () => {
      const { oblasts, community } = subscriptionRef.current;
      return connection.invoke("Subscribe", oblasts, community);
    };

    let stopped = false;
    let attempt = 0;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let everConnected = false;

    const start = async () => {
      try {
        await connection.start();
        await subscribe();
        attempt = 0;
        setStatus("live");
        if (everConnected) {
          void client.invalidateQueries();
        }
        everConnected = true;
      } catch {
        if (stopped) {
          return;
        }
        setStatus(everConnected || attempt > 0 ? "offline" : "reconnecting");
        timer = setTimeout(() => void start(), retryDelay(attempt++));
      }
    };

    connection.onreconnecting(() => {
      setStatus("reconnecting");
    });
    connection.onreconnected(() => {
      void subscribe().then(() => {
        setStatus("live");
        void client.invalidateQueries();
      });
    });
    connection.onclose(() => {
      if (stopped) {
        return;
      }
      setStatus("offline");
      timer = setTimeout(() => void start(), retryDelay(attempt++));
    });

    void start();
    return () => {
      stopped = true;
      clearTimeout(timer);
      connectionRef.current = null;
      void connection.stop();
    };
  }, [client, setStatus]);

  useEffect(() => {
    subscriptionRef.current = { oblasts: oblast ? [oblast] : [], community: origin === "all" };
    const connection = connectionRef.current;
    if (connection?.state === HubConnectionState.Connected) {
      void connection
        .invoke("Subscribe", subscriptionRef.current.oblasts, subscriptionRef.current.community)
        .then(() => client.invalidateQueries({ queryKey: keys.active(origin) }));
    }
  }, [client, oblast, origin]);
}
