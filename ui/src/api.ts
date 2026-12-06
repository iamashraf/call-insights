// Everything from the network is parsed with zod before the UI sees it.
import { z } from "zod";

// zod's compiled parsers probe for eval, which the CSP blocks and reports.
z.config({ jitless: true });

const turnId = z.union([z.string(), z.number()]).transform(String);
const speaker = z.enum(["caller", "agent"]);
const nullable = <T extends z.ZodType>(schema: T) => schema.nullable();

const callItem = z.object({
  uuid: z.string(),
  source: z.string(),
  caller: z.string(),
  callee: z.string(),
  started_at: z.string(),
  duration: nullable(z.number()),
  status: z.enum(["in_progress", "processing", "ready", "failed"]),
  outcome: nullable(z.string()),
  overall_sentiment: nullable(z.number()),
  dominant_tone: nullable(z.string()),
  summary_short: nullable(z.string()),
  reason_category: nullable(z.string()),
  needs_review: nullable(z.boolean()),
  analysis_version: nullable(z.number()),
});

const liveTurn = z.object({
  turn_id: turnId,
  t: z.number(),
  end: z.number(),
  speaker,
  text: z.string(),
  sentiment: nullable(z.number()),
  label: nullable(z.string()),
  tone: nullable(z.string()),
  tone_conf: nullable(z.number()),
});

const stepName = z.enum(["sentiment", "summary", "reason", "outcome", "next_steps", "key_moments", "scorecard"]);
const quote = z.object({ turn: z.number(), words: z.string() });
const finding = z.object({
  evidence: z.enum(["quoted", "unsupported", "no_line", "not_found", "not_applicable", "failed"]),
  quotes: z.array(quote),
});
const findings = z.object({
  reason: finding.extend({ category: nullable(z.string()), text: z.string() }),
  outcome: finding.extend({ value: nullable(z.string()) }),
  next_steps: z.array(finding.extend({ text: z.string() })),
  key_moments: z.array(finding.extend({ t: nullable(z.number()), type: z.string(), note: z.string() })),
  scorecard: z.array(finding.extend({ item: z.string(), answer: nullable(z.string()) })),
  failed_steps: z.array(stepName),
  needs_review: z.array(z.string()),
});

// The optional second model's review. target: a finding's name, or "<list>:<position>".
const judge = z.object({
  model: z.string(),
  status: z.enum(["ok", "failed"]),
  verdicts: z.array(z.object({ target: z.string(), verdict: z.enum(["agree", "disagree", "unsure"]), why: z.string() })),
});

const insights = z.object({
  summary: nullable(z.string()),
  reason: z.string(),
  outcome: nullable(z.string()),
  next_steps: z.array(z.string()),
  caller_sentiment: z.object({
    start: z.number(),
    end: z.number(),
    overall: z.number(),
    trajectory: z.string(),
  }),
  caller_tone: z.object({ dominant: z.string(), distribution: z.record(z.string(), z.number()) }),
  agent_tone: z.object({ dominant: z.string() }),
  tone_text_mismatches: z.array(
    z.object({ t: z.number(), text: z.string(), text_label: z.string(), tone: z.string() }),
  ),
  key_moments: z.array(z.object({ t: z.number(), type: z.string(), note: z.string() })),
  turns: z.array(liveTurn.omit({ turn_id: true })),
  findings: findings.nullish(), // null or absent: analysed before findings existed
  // Absent when the judge is off. As with quality, a bad block must not cost the rest of the call.
  judge: judge.optional().catch(undefined),
});

const traceRecord = z.object({
  step: z.union([stepName, z.enum(["transcription", "tone", "judge"])]),
  attempt: z.number(),
  model: z.string(),
  prompt: nullable(z.array(z.record(z.string(), z.string()))),
  reply: nullable(z.string()),
  parsed: nullable(z.record(z.string(), z.unknown())),
  started_at: z.string(),
  duration_ms: z.number(),
  prompt_tokens: nullable(z.number()),
  reply_tokens: nullable(z.number()),
  quote_checks: z.array(
    z.object({ turn: z.string(), words: z.string(), ok: z.boolean(), why: nullable(z.string()) }),
  ),
  counts: z.record(z.string(), z.number()),
  error: nullable(z.string()),
});
const trace = z.object({
  call_uuid: z.string(),
  started_at: z.string(),
  result: z.enum(["ready", "failed"]),
  records: z.array(traceRecord),
});
const traceResponse = z.object({ trace: nullable(trace), failed_trace: nullable(trace) });

const count = z.object({ key: z.string(), count: z.number(), unsupported: z.number() });
const dashboard = z.object({
  calls: z.number(),
  needs_review: z.number(),
  resolved_share: nullable(z.number()),
  outcomes_known: z.number(),
  average_sentiment: nullable(z.number()),
  sentiment_calls: z.number(),
  not_categorised: z.number(),
  unknown_outcomes: z.number(),
  reasons: z.array(count),
  outcomes: z.array(count),
  sentiment_by_day: z.array(z.object({ day: z.string(), average: z.number(), calls: z.number() })),
  scorecard: z.array(
    z.object({
      item: z.string(),
      label: z.string(),
      passed: z.number(),
      missed: z.number(),
      unsupported: z.number(),
      rate: nullable(z.number()),
    }),
  ),
});

// FreeSWITCH rtp_audio_in_* stats of one leg; null when unavailable.
const rtpStats = nullable(
  z.object({ stats: z.record(z.string(), z.number()), answered_s: z.number(), flaws_verified: z.boolean() }),
);
const channelQuality = z.object({
  speech_s: z.number(),
  speech_level_dbfs: nullable(z.number()),
  peak_dbfs: nullable(z.number()),
  noise_floor_dbfs: nullable(z.number()),
  clipped_samples: z.number(),
  clipped_share: nullable(z.number()),
  flags: z.array(z.string()),
});
const quality = z.object({
  network: z.object({ caller: rtpStats, agent: rtpStats }),
  audio: nullable(
    z.object({
      caller: channelQuality,
      agent: channelQuality,
      long_silences: z.array(z.object({ t: z.number(), len_s: z.number() })),
      long_silence_s: z.number(),
      talk_over_count: z.number(),
      talk_over_s: z.number(),
    }),
  ),
});

const callDetail = z.object({
  call: callItem,
  insights: nullable(insights),
  live_turns: z.array(liveTurn),
  summary: nullable(z.string()),
  // Bad quality data must not cost the rest of the call: it becomes "unavailable".
  quality: nullable(quality).catch(null),
});

const scenario = z.object({
  id: z.string().regex(/^[a-z0-9-]+$/),
  title: z.string(),
  description: z.string(),
  expected: z.object({ outcome: z.string(), trajectory: z.string() }),
});

const envelope = { call_uuid: z.string(), at: z.string() };
const liveEvent = z.discriminatedUnion("type", [
  z.object({
    ...envelope,
    type: z.literal("call_started"),
    data: z.object({ source: z.string(), caller: z.string(), callee: z.string(), started_at: z.string() }),
  }),
  z.object({
    ...envelope,
    type: z.literal("utterance"),
    data: z.object({ turn_id: turnId, speaker, t: z.number(), end: z.number(), text: z.string() }),
  }),
  z.object({
    ...envelope,
    type: z.literal("turn_scored"),
    data: z.object({
      turn_id: turnId,
      sentiment: z.number(),
      label: z.string(),
      tone: z.string(),
      tone_conf: z.number(),
    }),
  }),
  z.object({ ...envelope, type: z.literal("summary_updated"), data: z.object({ summary: z.string() }) }),
  z.object({
    ...envelope,
    type: z.literal("call_ended"),
    data: z.object({ ended_at: z.string(), duration_s: z.number() }),
  }),
  z.object({ ...envelope, type: z.literal("insights_ready"), data: z.object({}) }),
  z.object({ ...envelope, type: z.literal("insights_failed"), data: z.object({ reason: z.string() }) }),
]);

export type CallItem = z.infer<typeof callItem>;
export type Turn = z.infer<typeof liveTurn>;
export type Insights = z.infer<typeof insights>;
export type CallDetail = z.infer<typeof callDetail>;
export type StepName = z.infer<typeof stepName>;
export type Quote = z.infer<typeof quote>;
export type Judge = z.infer<typeof judge>;
export type Findings = z.infer<typeof findings>;
export type Trace = z.infer<typeof trace>;
export type TraceRecord = z.infer<typeof traceRecord>;
export type TraceResponse = z.infer<typeof traceResponse>;
export type Dashboard = z.infer<typeof dashboard>;
export type CallFilter = {
  needs_review?: true;
  reason?: string;
  outcome?: string;
  day?: string;
  scorecard_missed?: string;
};
export type Quality = z.infer<typeof quality>;
export type ChannelQuality = z.infer<typeof channelQuality>;
export type Scenario = z.infer<typeof scenario>;
export type LiveEvent = z.infer<typeof liveEvent>;

export const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

export function parseEvent(raw: unknown): LiveEvent | null {
  if (typeof raw !== "string") return null;
  try {
    return liveEvent.safeParse(JSON.parse(raw)).data ?? null;
  } catch {
    return null;
  }
}

export class ApiError extends Error {
  constructor(readonly status: number) {
    super(`request failed (${status})`);
  }
}

let csrfToken = "";
let onLoggedOut = () => {};

export function setLoggedOutHandler(handler: () => void) {
  onLoggedOut = handler;
}

// auto: the page asked by itself (event, reconnect, redirect), so the api must not extend the session.
async function send(method: "GET" | "POST", url: string, body?: object, auto = false): Promise<Response> {
  const headers: Record<string, string> = {};
  if (auto) headers["X-Auto-Request"] = "1";
  if (method !== "GET") headers["X-CSRF-Token"] = csrfToken;
  if (body) headers["Content-Type"] = "application/json";
  const response = await fetch(url, {
    method,
    headers,
    credentials: "same-origin",
    ...(body && { body: JSON.stringify(body) }),
  });
  if (response.status === 401 && url !== "/api/auth/login") onLoggedOut();
  if (!response.ok) throw new ApiError(response.status);
  return response;
}

async function get<T>(url: string, schema: z.ZodType<T>, auto: boolean): Promise<T> {
  return schema.parse(await (await send("GET", url, undefined, auto)).json());
}

const csrf = z.object({ csrf_token: z.string() });
const started = z.object({ call_uuid: z.string().regex(UUID) });

export const api = {
  async session(auto = false) {
    csrfToken = (await get("/api/auth/session", csrf, auto)).csrf_token;
  },
  async login(password: string) {
    csrfToken = csrf.parse(await (await send("POST", "/api/auth/login", { password })).json()).csrf_token;
  },
  async logout() {
    await send("POST", "/api/auth/logout");
    csrfToken = "";
  },
  calls(limit: number, auto: boolean, filter: CallFilter & { source?: string } = {}) {
    const query = new URLSearchParams({ limit: String(limit) });
    for (const [key, value] of Object.entries(filter)) query.set(key, String(value));
    return get(`/api/calls?${query.toString()}`, z.array(callItem), auto);
  },
  call: (uuid: string, auto: boolean) => get(`/api/calls/${uuid}`, callDetail, auto),
  trace: (uuid: string, auto: boolean) => get(`/api/calls/${uuid}/trace`, traceResponse, auto),
  dashboard: (auto: boolean) => get("/api/dashboard", dashboard, auto),
  audioUrl: (uuid: string) => `/api/calls/${uuid}/audio`,
  scenarios: (auto: boolean) => get("/api/scenarios", z.array(scenario), auto),
  async run(id: string) {
    return started.parse(await (await send("POST", `/api/scenarios/${id}/run`)).json()).call_uuid;
  },
};
