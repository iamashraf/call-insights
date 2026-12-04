import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "../src/App";
import { detail, fakeApi, UUID } from "./fakes";

const SESSION = { "GET /api/auth/session": { csrf_token: "tok" } };
const ONE = `GET /api/calls/${UUID}`;
const TRACE = `GET /api/calls/${UUID}/trace`;

const line = (t: number, speaker: string, text: string) => ({
  t,
  end: t + 2,
  speaker,
  text,
  sentiment: -0.4,
  label: "negative",
  tone: "neutral",
  tone_conf: 0.7,
});
const turns = [
  line(0, "caller", "I was charged twice this month."),
  line(5, "agent", "Let me look."),
  line(12.5, "caller", "So you can't tell me when I'll get it back?"),
  line(20, "agent", "Not today, I'm afraid."),
] as const;

const findings = (over: object = {}) => ({
  reason: { evidence: "quoted", quotes: [{ turn: 0, words: "charged twice" }], category: "billing", text: "Charged twice" },
  outcome: {
    evidence: "quoted",
    quotes: [
      { turn: 3, words: "Not today" },
      { turn: 2, words: "when I'll get it back" },
    ],
    value: "unresolved",
  },
  next_steps: [{ evidence: "unsupported", quotes: [], text: "Call back tomorrow" }],
  key_moments: [{ evidence: "quoted", quotes: [{ turn: 1, words: "look" }], t: 5, type: "frustration", note: "Voice raised" }],
  scorecard: [
    { evidence: "failed", quotes: [], item: "identity_checked", answer: null },
    { evidence: "not_applicable", quotes: [], item: "empathy_shown", answer: "not_applicable" },
  ],
  failed_steps: ["scorecard"],
  needs_review: ["outcome_unresolved"],
  ...over,
});

const report = (over: object = {}, findingsOver: object = {}) =>
  detail({
    insights: {
      ...(detail().insights as object),
      summary: "Caller was charged twice and got no date.",
      outcome: "unresolved",
      key_moments: [{ t: 5, type: "frustration", note: "Voice raised" }],
      turns,
      findings: findings(findingsOver),
      ...over,
    },
  });

const record = (over: object = {}) => ({
  step: "outcome",
  attempt: 1,
  model: "llama3.1:8b",
  prompt: [{ role: "user", content: "Judge the outcome. <script>alert(1)</script>" }],
  reply: '{"outcome": "unresolved"} <img src=x onerror=alert(3)>',
  parsed: null,
  started_at: "2026-12-02T10:02:00Z",
  duration_ms: 2400,
  prompt_tokens: 812,
  reply_tokens: 40,
  quote_checks: [{ turn: "7", words: "Not today", ok: false, why: "turn 7 does not exist" }],
  counts: {},
  error: "quote check failed",
  ...over,
});

const trace = (records: object[], started_at = "2026-12-02T10:02:00Z") => ({
  call_uuid: UUID,
  started_at,
  result: "ready",
  records,
});

const TRACED = {
  trace: trace([
    record(),
    record({ attempt: 2, error: null, quote_checks: [{ turn: "3", words: "Not today", ok: true, why: null }] }),
    record({ step: "reason", error: null, quote_checks: [] }),
  ]),
  failed_trace: null,
};

const open = () =>
  render(
    <MemoryRouter initialEntries={[`/calls/${UUID}`]}>
      <App />
    </MemoryRouter>,
  );

const finding = (name: RegExp) => screen.findByRole("button", { name });
const turnItem = (text: string) => screen.getByText(text).closest("li") as HTMLElement;

let play: ReturnType<typeof vi.fn>;
let scrolled: Element[];
beforeEach(() => {
  play = vi.spyOn(HTMLMediaElement.prototype, "play").mockResolvedValue();
  scrolled = [];
  // jsdom has no layout, so no scrollIntoView.
  Element.prototype.scrollIntoView = function (this: Element) {
    scrolled.push(this);
  };
});

describe("call report", () => {
  it("highlights the quoted lines and shows how it decided", async () => {
    fakeApi({ ...SESSION, [ONE]: report(), [TRACE]: TRACED });
    open();
    expect(screen.queryByRole("heading", { name: "How it decided" })).toBeNull();
    await userEvent.click(await finding(/^Outcome/));
    expect(turnItem(turns[2].text).getAttribute("aria-current")).toBe("true");
    expect(turnItem(turns[3].text).getAttribute("aria-current")).toBe("true");
    expect(turnItem(turns[0].text).getAttribute("aria-current")).toBeNull();
    expect(within(turnItem(turns[2].text)).getByText("Quoted line")).toBeTruthy();
    expect((await finding(/^Outcome/)).getAttribute("aria-pressed")).toBe("true");

    const how = (await screen.findByRole("heading", { name: "How it decided" })).closest("section") as HTMLElement;
    expect(within(how).getAllByRole("heading", { name: /^Attempt \d/ }).map((h) => h.textContent)).toEqual([
      "Attempt 1",
      "Attempt 2",
    ]);
    expect(within(how).getByText(/quote check failed/)).toBeTruthy();
    expect(within(how).getByText(/turn 7 does not exist/)).toBeTruthy();
    expect(within(how).getAllByText(/812 prompt tokens/).length).toBe(2);
    // Prompts and replies are untrusted: text only.
    expect(within(how).getAllByText(/<img src=x onerror=alert\(3\)>/).length).toBe(2);
    expect(document.querySelector("main script, main img")).toBeNull();

    await userEvent.click(await finding(/^Reason/));
    expect(within(how).getAllByRole("heading", { name: /^Attempt \d/ }).length).toBe(1);
    expect(turnItem(turns[2].text).getAttribute("aria-current")).toBeNull();
  });

  it("plays from the first quoted line", async () => {
    fakeApi({ ...SESSION, [ONE]: report(), [TRACE]: TRACED });
    open();
    await userEvent.click(await finding(/^Outcome/));
    expect(document.querySelector("audio")?.currentTime).toBeCloseTo(turns[2].t);
    expect(play).toHaveBeenCalled();
    expect(scrolled).toEqual([turnItem(turns[2].text)]);
  });

  it("marks unsupported and failed findings differently", async () => {
    fakeApi({ ...SESSION, [ONE]: report(), [TRACE]: TRACED });
    open();
    const evidence = async (name: RegExp) => (await finding(name)).textContent;
    expect(await evidence(/^Outcome/)).toMatch(/Quoted from the call/);
    expect(await evidence(/^Next step/)).toMatch(/No supporting line found/);
    expect(await evidence(/^Identity checked/)).toMatch(/Step failed/);
    expect(await evidence(/^Empathy shown/)).toMatch(/Not applicable/);
    // A class per kind, so the look (border and marker, not only colour) differs.
    const kinds = new Set(
      [/^Outcome/, /^Next step/, /^Identity checked/].map((n) => screen.getByRole("button", { name: n }).className),
    );
    expect(kinds.size).toBe(3);
  });

  it("shows a failed list step as one failed row that opens its trace", async () => {
    const failedLists = { next_steps: [], key_moments: [], failed_steps: ["next_steps", "key_moments"] };
    const records = [record({ step: "next_steps", error: "reply was not JSON" })];
    fakeApi({ ...SESSION, [ONE]: report({}, failedLists), [TRACE]: { trace: trace(records), failed_trace: null } });
    open();
    expect((await finding(/^Key moments/)).textContent).toMatch(/Step failed/);
    const steps = await finding(/^Next steps/);
    expect(steps.textContent).toMatch(/Step failed/);
    await userEvent.click(steps);
    const how = (await screen.findByRole("heading", { name: "How it decided" })).closest("section") as HTMLElement;
    expect(within(how).getByText(/reply was not JSON/)).toBeTruthy();
  });

  it("says quoted from the call, never verified", async () => {
    fakeApi({ ...SESSION, [ONE]: report(), [TRACE]: TRACED });
    open();
    await userEvent.click(await finding(/^Outcome/));
    await screen.findByRole("heading", { name: "How it decided" });
    expect(screen.getAllByText(/Quoted from the call/).length).toBeGreaterThan(0);
    expect(screen.queryByText(/verified/i)).toBeNull();
  });

  it("shows a failed summary and an unknown outcome", async () => {
    const failed = { outcome: { evidence: "failed", quotes: [], value: null }, failed_steps: ["summary", "outcome"] };
    fakeApi({ ...SESSION, [ONE]: report({ summary: null, outcome: null }, failed), [TRACE]: TRACED });
    open();
    const summary = (await screen.findByRole("heading", { name: "The model's summary" })).closest("section") as HTMLElement;
    expect(within(summary).getByText("The summary step failed.")).toBeTruthy();
    const outcome = await finding(/^Outcome/);
    expect(outcome.textContent).toMatch(/Unknown/);
    expect(outcome.textContent).toMatch(/Step failed/);
  });

  it("opens a call analysed before this change", async () => {
    const seen = fakeApi({ ...SESSION, [ONE]: detail(), [TRACE]: TRACED });
    open();
    await screen.findByText("Not categorised (analysed before this change)");
    expect(screen.getByText(/duplicate charge/)).toBeTruthy();
    expect(screen.getByText(/refund posts in 5 to 7 days/)).toBeTruthy();
    expect(screen.queryByRole("heading", { name: "How it decided" })).toBeNull();
    expect(screen.queryByRole("button", { name: /^Outcome/ })).toBeNull();
    await new Promise((r) => setTimeout(r, 20));
    expect(seen.some((r) => r.url.endsWith("/trace"))).toBe(false);
  });

  it("shows the failed trace on a failed call", async () => {
    const failedTrace = {
      ...trace([record({ step: "transcription", error: "asr timed out", prompt: null, reply: null })]),
      result: "failed",
    };
    fakeApi({
      ...SESSION,
      [ONE]: detail({ insights: null, live_turns: [] }, { status: "failed" }),
      [TRACE]: { trace: null, failed_trace: failedTrace },
    });
    open();
    const why = (await screen.findByRole("heading", { name: "Why the analysis failed" })).closest("section") as HTMLElement;
    expect(within(why).getByText(/asr timed out/)).toBeTruthy();
  });

  it("shows why the latest analysis failed while the old results still show", async () => {
    const failedTrace = {
      ...trace([record({ step: "sentiment", error: "model unreachable" })], "2026-12-03T09:00:00Z"),
      result: "failed",
    };
    fakeApi({ ...SESSION, [ONE]: report(), [TRACE]: { ...TRACED, failed_trace: failedTrace } });
    open();
    const why = (await screen.findByRole("heading", { name: "Why the latest analysis failed" })).closest(
      "section",
    ) as HTMLElement;
    expect(within(why).getByText(/model unreachable/)).toBeTruthy();
    expect(screen.getByText("Caller was charged twice and got no date.")).toBeTruthy();
  });

  it("works from the keyboard", async () => {
    fakeApi({ ...SESSION, [ONE]: report(), [TRACE]: TRACED });
    open();
    const outcome = await finding(/^Outcome/);
    const user = userEvent.setup();
    for (let i = 0; i < 30 && document.activeElement !== outcome; i++) await user.tab();
    expect(document.activeElement).toBe(outcome);
    await user.keyboard("{Enter}");
    await screen.findByRole("heading", { name: "How it decided" });
    expect(turnItem(turns[2].text).getAttribute("aria-current")).toBe("true");
  });

  it("keeps the page when the trace cannot be loaded", async () => {
    fakeApi({ ...SESSION, [ONE]: report(), [TRACE]: [500, {}] });
    open();
    await userEvent.click(await finding(/^Outcome/));
    await waitFor(() => {
      expect(screen.getByText("The trace could not be loaded.")).toBeTruthy();
    });
    expect(screen.queryByRole("alert")).toBeNull();
  });
});
