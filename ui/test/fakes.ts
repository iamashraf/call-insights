import { act } from "@testing-library/react";
import { vi } from "vitest";

export const UUID = "0b6f9a52-1111-4222-8333-444455556666";

export class FakeSocket {
  static all: FakeSocket[] = [];
  onopen: (() => void) | null = null;
  onmessage: ((e: { data: unknown }) => void) | null = null;
  onclose: (() => void) | null = null;
  closed = false;
  constructor(readonly url: string) {
    FakeSocket.all.push(this);
  }
  close() {
    this.closed = true;
  }
  static get last(): FakeSocket {
    const socket = FakeSocket.all.at(-1);
    if (!socket) throw new Error("no socket");
    return socket;
  }
  static event(type: string, data: object, call_uuid: string = UUID) {
    act(() => {
      FakeSocket.last.onmessage?.({
        data: JSON.stringify({ type, call_uuid, at: "2026-12-02T10:00:00Z", data }),
      });
    });
  }
}

export interface Request {
  method: string;
  url: string;
  headers: Record<string, string>;
  body: unknown;
}

/** Routes are "METHOD /path" -> body, or [status, body]. Anything else is a 404. */
export function fakeApi(routes: Record<string, unknown>): Request[] {
  const seen: Request[] = [];
  FakeSocket.all = [];
  vi.stubGlobal("WebSocket", FakeSocket);
  vi.stubGlobal("fetch", (url: string, init: RequestInit = {}) => {
    const method = init.method ?? "GET";
    seen.push({
      method,
      url,
      headers: (init.headers ?? {}) as Record<string, string>,
      body: typeof init.body === "string" ? JSON.parse(init.body) : undefined,
    });
    const key = `${method} ${url}`;
    // The overview asks for its numbers on every visit to "/", so tests that are about something else get them for free.
    const fallback = key === "GET /api/dashboard" ? dashboard() : [404, { detail: "not found" }];
    const route = key in routes ? routes[key] : fallback;
    // A route may be a promise, to answer requests out of order.
    return Promise.resolve(route).then((answer: unknown) => {
      const [status, body]: unknown[] =
        Array.isArray(answer) && typeof answer[0] === "number" ? (answer as unknown[]) : [200, answer];
      return new Response(status === 204 ? null : JSON.stringify(body), { status: status as number });
    });
  });
  return seen;
}

export const call = (over: object = {}) => ({
  uuid: UUID,
  source: "softphone",
  caller: "1000",
  callee: "2000",
  started_at: "2026-12-02T10:00:00Z",
  duration: 75,
  status: "ready",
  outcome: "resolved",
  overall_sentiment: -0.6,
  dominant_tone: "angry",
  summary_short: "Refund issued.",
  reason_category: "billing",
  needs_review: false,
  analysis_version: 2,
  ...over,
});

export const turn = (over: object = {}) => ({
  turn_id: "1",
  t: 12.4,
  end: 15.1,
  speaker: "caller",
  text: "<script>alert(1)</script> <img src=x onerror=alert(2)>",
  sentiment: -0.7,
  label: "negative",
  tone: "angry",
  tone_conf: 0.81,
  ...over,
});

export const insights = {
  call_uuid: UUID,
  source: "softphone",
  summary: "Caller was charged twice.",
  reason: "duplicate charge",
  outcome: "resolved",
  next_steps: ["refund posts in 5 to 7 days"],
  caller_sentiment: { start: -0.7, end: 0.3, overall: -0.2, trajectory: "improved" },
  caller_tone: { dominant: "angry", distribution: { angry: 0.4, neutral: 0.5, happy: 0.1 } },
  agent_tone: { dominant: "neutral" },
  tone_text_mismatches: [{ t: 63.2, text: "Oh great, thanks a lot.", text_label: "positive", tone: "angry" }],
  key_moments: [{ t: 41, type: "frustration", note: "Raised voice" }],
  turns: [{ ...turn(), turn_id: undefined }],
  models: { asr: "a", llm: "b", tone: "c" },
  processing_ms: 1,
};

export const detail = (over: object = {}, callOver: object = {}) => ({
  call: call(callOver),
  insights,
  live_turns: [],
  summary: null,
  ...over,
});

export const dashboard = (over: object = {}) => ({
  calls: 24,
  needs_review: 5,
  resolved_share: 0.708,
  outcomes_known: 24,
  average_sentiment: -0.12,
  sentiment_calls: 21,
  not_categorised: 3,
  unknown_outcomes: 1,
  reasons: [
    { key: "billing", count: 9, unsupported: 2 },
    { key: "account_access", count: 1, unsupported: 0 },
  ],
  outcomes: [{ key: "resolved", count: 17, unsupported: 0 }],
  sentiment_by_day: [{ day: "2026-12-02", average: -0.25, calls: 3 }],
  scorecard: [
    { item: "identity", label: "Identity checked", passed: 8, missed: 2, unsupported: 1, rate: 0.8 },
    { item: "empathy", label: "Empathy shown", passed: 0, missed: 0, unsupported: 0, rate: null },
  ],
  ...over,
});
