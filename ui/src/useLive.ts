import { useEffect, useRef } from "react";
import { api, parseEvent, type LiveEvent } from "./api";

const MAX_DELAY_MS = 15_000;

/** The /api/live socket, reconnecting with backoff. onOpen lets a page refetch what it missed. */
export function useLive(onEvent: (event: LiveEvent) => void, onOpen?: () => void) {
  const handlers = useRef({ onEvent, onOpen });
  useEffect(() => {
    handlers.current = { onEvent, onOpen };
  });

  useEffect(() => {
    let socket: WebSocket;
    let timer: ReturnType<typeof setTimeout>;
    let delay = 1000;
    let stopped = false;

    const connect = () => {
      socket = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/api/live`);
      socket.onopen = () => {
        delay = 1000;
        handlers.current.onOpen?.();
      };
      socket.onmessage = (message) => {
        const event = parseEvent(message.data);
        if (event) handlers.current.onEvent(event);
      };
      socket.onclose = () => {
        if (stopped) return;
        timer = setTimeout(() => {
          // A refused socket gives no status; this shows the login page if the session is gone.
          api.session(true).catch(() => {});
          connect();
        }, delay);
        delay = Math.min(delay * 2, MAX_DELAY_MS);
      };
    };
    connect();

    return () => {
      stopped = true;
      clearTimeout(timer);
      socket.close();
    };
  }, []);
}
