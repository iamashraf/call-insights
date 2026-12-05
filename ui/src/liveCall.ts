// Builds a CallDetail out of live events.
import type { CallDetail, LiveEvent, Turn } from "./api";

export function blank(uuid: string): CallDetail {
  return {
    call: {
      uuid,
      source: "unknown",
      caller: "",
      callee: "",
      started_at: "",
      duration: null,
      status: "in_progress",
      outcome: null,
      overall_sentiment: null,
      dominant_tone: null,
      summary_short: null,
      reason_category: null,
      needs_review: null,
      analysis_version: null,
    },
    insights: null,
    live_turns: [],
    summary: null,
    quality: null,
  };
}

const byTime = (a: Turn, b: Turn) => a.t - b.t;

const RANK = { in_progress: 0, processing: 1, failed: 2, ready: 3 };

/** A fetched snapshot may be older than what the page already knows, so status only moves forward. */
export function merge(current: CallDetail | null, fetched: CallDetail): CallDetail {
  const turns = new Map(current?.live_turns.map((t) => [t.turn_id, t]));
  for (const turn of fetched.live_turns) {
    if (turn.sentiment !== null || !turns.has(turn.turn_id)) turns.set(turn.turn_id, turn);
  }
  let { call, insights, quality } = fetched;
  if (current && RANK[call.status] < RANK[current.call.status]) {
    const { status, duration, outcome } = current.call;
    call = { ...call, status, duration: duration ?? call.duration, outcome: outcome ?? call.outcome };
    insights ??= current.insights;
    quality = current.quality ?? quality;
  }
  return {
    call,
    insights,
    quality,
    live_turns: [...turns.values()].sort(byTime),
    summary: fetched.summary ?? current?.summary ?? null,
  };
}

export function applyEvent(detail: CallDetail, event: LiveEvent): CallDetail {
  switch (event.type) {
    case "call_started":
      return { ...detail, call: { ...detail.call, ...event.data } };
    case "utterance": {
      const old = detail.live_turns.find((t) => t.turn_id === event.data.turn_id);
      // A redelivery keeps its scores; other words under the same id do not inherit them.
      const same = old?.speaker === event.data.speaker && old.text === event.data.text;
      const turn = same
        ? { ...old, ...event.data }
        : { ...event.data, sentiment: null, label: null, tone: null, tone_conf: null };
      const others = detail.live_turns.filter((t) => t.turn_id !== turn.turn_id);
      return { ...detail, live_turns: [...others, turn].sort(byTime) };
    }
    case "turn_scored":
      return {
        ...detail,
        live_turns: detail.live_turns.map((t) => (t.turn_id === event.data.turn_id ? { ...t, ...event.data } : t)),
      };
    case "summary_updated":
      return { ...detail, summary: event.data.summary };
    case "call_ended": {
      const status = detail.call.status === "in_progress" ? "processing" : detail.call.status;
      return { ...detail, call: { ...detail.call, status, duration: event.data.duration_s } };
    }
    default:
      return detail;
  }
}
