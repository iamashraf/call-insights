import { cleanup, configure } from "@testing-library/react";
import { afterEach, beforeAll, vi } from "vitest";

configure({ asyncUtilTimeout: 15_000 });
beforeAll(() => Promise.all([import("../src/views/CallPage"), import("../src/views/Dashboard")]), 120_000);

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
