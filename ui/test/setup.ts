import { cleanup, configure } from "@testing-library/react";
import { afterEach, vi } from "vitest";

// The first lazy import of a page is slow under jsdom.
configure({ asyncUtilTimeout: 15_000 });

class NoResize {
  observe() {}
  unobserve() {}
  disconnect() {}
}
globalThis.ResizeObserver = NoResize;

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});
