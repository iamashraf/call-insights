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
    },
    insights: null,
    live_turns: [],
    summary: null,
  };
}

const byTime = (a: Turn, b: Turn) => a.t - b.t;

/** A fetched snapshot may be older than events that already arrived, so keep both. */
export function merge(current: CallDetail | null, fetched: CallDetail): CallDetail {
  const turns = new Map(current?.live_turns.map((t) => [t.turn_id, t]));
  for (const turn of fetched.live_turns) {
    if (turn.sentiment !== null || !turns.has(turn.turn_id)) turns.set(turn.turn_id, turn);
  }
  return {
    ...fetched,
    live_turns: [...turns.values()].sort(byTime),
    summary: fetched.summary ?? current?.summary ?? null,
  };
}

export function applyEvent(detail: CallDetail, event: LiveEvent): CallDetail {
  switch (event.type) {
    case "call_started":
      return { ...detail, call: { ...detail.call, ...event.data } };
    case "utterance": {
      const turn = { ...event.data, sentiment: null, label: null, tone: null, tone_conf: null };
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
    case "call_ended":
      return { ...detail, call: { ...detail.call, status: "processing", duration: event.data.duration_s } };
    default:
      return detail;
  }
}
