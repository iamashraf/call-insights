import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "../src/App";
import { detail, fakeApi, FakeSocket, UUID } from "./fakes";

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
  // Unsupported, but naming a turn: the words are not in it.
  next_steps: [{ evidence: "unsupported", quotes: [{ turn: 1, words: "we will call back" }], text: "Call back tomorrow" }],
  key_moments: [{ evidence: "quoted", quotes: [{ turn: 1, words: "look" }], t: 5, type: "frustration", note: "Voice raised" }],
  scorecard: [
    { evidence: "failed", quotes: [], item: "identity_checked", answer: null },
    { evidence: "not_applicable", quotes: [], item: "empathy_shown", answer: "not_applicable" },
    { evidence: "quoted", quotes: [{ turn: 3, words: "Not today" }], item: "next_step_given", answer: "yes" },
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
  quote_checks: [{ turn: "t7", words: "Not today", ok: false, why: "no turn has this id" }],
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
    record({ attempt: 2, error: null, quote_checks: [{ turn: "t3", words: "Not today", ok: true, why: null }] }),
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
    // Quote checks name the turn as the transcript does, not by the model's id.
    expect(within(how).getByText(/Quote check, a turn not in this transcript: “Not today” not found \(no turn has this id\)/)).toBeTruthy();
    expect(within(how).getByText(/Quote check, Agent at 0:20: “Not today” found in that turn/)).toBeTruthy();
    expect(how.textContent).not.toMatch(/\bt[37]\b/);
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
    expect(await evidence(/^Next step:/)).toMatch(/No supporting line found/);
    expect(await evidence(/^Identity checked/)).toMatch(/Step failed/);
    expect(await evidence(/^Empathy shown/)).toMatch(/Not applicable/);
    // A class per kind, so the look (border and marker, not only colour) differs.
    const kinds = new Set(
      [/^Outcome/, /^Next step:/, /^Identity checked/].map((n) => screen.getByRole("button", { name: n }).className),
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
    // Unchecked FreeSWITCH flaw counts: the quality panel must not call them "unverified" either.
    const leg = { stats: { in_flaw_total: 7, in_mos: 4.5 }, answered_s: 65, flaws_verified: false };
    const quality = { network: { caller: leg, agent: null }, audio: null };
    fakeApi({ ...SESSION, [ONE]: { ...report(), quality }, [TRACE]: TRACED });
    open();
    await userEvent.click(await finding(/^Outcome/));
    await screen.findByRole("heading", { name: "How it decided" });
    expect(screen.getAllByText(/Quoted from the call/).length).toBeGreaterThan(0);
    expect(screen.getAllByText("not checked").length).toBeGreaterThan(0);
    expect(document.body.textContent).not.toMatch(/verified/i);
  });

  it("marks a line the model named whose words are not in it", async () => {
    fakeApi({ ...SESSION, [ONE]: report(), [TRACE]: TRACED });
    open();
    await userEvent.click(await finding(/^Next step:/));
    const named = turnItem(turns[1].text);
    expect(named.getAttribute("aria-current")).toBe("true");
    expect(within(named).getByText("Line the model named (words not found)")).toBeTruthy();
    expect(within(named).queryByText("Quoted line")).toBeNull();
    await userEvent.click(await finding(/^Outcome/));
    expect(within(turnItem(turns[3].text)).getByText("Quoted line")).toBeTruthy();
  });

  it("labels scorecard items as the scorecard file does", async () => {
    fakeApi({ ...SESSION, [ONE]: report(), [TRACE]: TRACED });
    open();
    expect((await finding(/^Clear next step given:/)).textContent).toMatch(/Yes/);
  });

  it("clears the selection when the analysis is rerun", async () => {
    const routes: Record<string, unknown> = { ...SESSION, [ONE]: report(), [TRACE]: TRACED };
    fakeApi(routes);
    open();
    await userEvent.click(await finding(/^Outcome/));
    await screen.findByRole("heading", { name: "How it decided" });
    routes[ONE] = report({ summary: "A new summary." });
    FakeSocket.event("insights_ready", {});
    await screen.findByText("A new summary.");
    expect(screen.queryByRole("heading", { name: "How it decided" })).toBeNull();
    expect(document.querySelector("[aria-current]")).toBeNull();
    expect((await finding(/^Outcome/)).getAttribute("aria-pressed")).toBe("false");
  });

  it("keeps the selection when the same results are fetched again", async () => {
    const routes: Record<string, unknown> = { ...SESSION, [ONE]: report(), [TRACE]: TRACED };
    const seen = fakeApi(routes);
    open();
    await userEvent.click(await finding(/^Outcome/));
    FakeSocket.event("insights_ready", {});
    await waitFor(() => {
      expect(seen.filter((r) => r.url.endsWith("/trace")).length).toBe(2);
    });
    expect((await finding(/^Outcome/)).getAttribute("aria-pressed")).toBe("true");
  });

  it("shows the error when the latest trace request fails", async () => {
    const routes: Record<string, unknown> = { ...SESSION, [ONE]: report(), [TRACE]: TRACED };
    fakeApi(routes);
    open();
    await userEvent.click(await finding(/^Outcome/));
    await screen.findByText(/quote check failed/);
    routes[TRACE] = [500, {}];
    FakeSocket.event("insights_ready", {});
    await screen.findByText("The trace could not be loaded.");
    expect(screen.queryByText(/quote check failed/)).toBeNull();
  });

  it("ignores a trace response older than the latest", async () => {
    let answer: (value: unknown) => void = () => {};
    const slow = new Promise((r) => {
      answer = r;
    });
    const routes: Record<string, unknown> = { ...SESSION, [ONE]: report(), [TRACE]: slow };
    const seen = fakeApi(routes);
    open();
    await finding(/^Outcome/);
    routes[TRACE] = { trace: trace([record({ error: "the newer trace" })]), failed_trace: null };
    FakeSocket.event("insights_ready", {});
    await waitFor(() => {
      expect(seen.filter((r) => r.url.endsWith("/trace")).length).toBe(2);
    });
    await userEvent.click(await finding(/^Outcome/));
    await screen.findByText(/the newer trace/);
    await act(async () => {
      answer(TRACED);
      await new Promise((r) => setTimeout(r, 20));
    });
    expect(screen.getByText(/the newer trace/)).toBeTruthy();
    expect(screen.queryByText(/quote check failed/)).toBeNull();
  });

  it("says when the recording is missing", async () => {
    fakeApi({ ...SESSION, [ONE]: report(), [TRACE]: TRACED });
    open();
    await finding(/^Outcome/);
    fireEvent.error(document.querySelector("audio") as HTMLAudioElement);
    expect(await screen.findByText("The recording is not available.")).toBeTruthy();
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
    fakeApi({ ...SESSION, [ONE]: detail(), [TRACE]: { trace: null, failed_trace: null } });
    open();
    await screen.findByText("Not categorised (analysed before this change)");
    expect(screen.getByText(/duplicate charge/)).toBeTruthy();
    expect(screen.getByText(/refund posts in 5 to 7 days/)).toBeTruthy();
    expect(screen.queryByRole("heading", { name: "How it decided" })).toBeNull();
    expect(screen.queryByRole("button", { name: /^Outcome/ })).toBeNull();
  });

  it("shows why the rerun of a call analysed before this change failed", async () => {
    const failedTrace = { ...trace([record({ step: "sentiment", error: "model unreachable" })]), result: "failed" };
    fakeApi({ ...SESSION, [ONE]: detail(), [TRACE]: { trace: null, failed_trace: failedTrace } });
    open();
    const why = (await screen.findByRole("heading", { name: "Why the latest analysis failed" })).closest(
      "section",
    ) as HTMLElement;
    expect(within(why).getByText(/model unreachable/)).toBeTruthy();
    expect(screen.getByText("Not categorised (analysed before this change)")).toBeTruthy();
  });

  it("names quote checks of a failed trace without claiming the turn is missing", async () => {
    const checks = [{ turn: "t2", words: "get it back", ok: true, why: null }];
    const failedTrace = {
      ...trace([record({ step: "outcome", error: "model unreachable", quote_checks: checks })], "2026-12-03T09:00:00Z"),
      result: "failed",
    };
    fakeApi({ ...SESSION, [ONE]: report(), [TRACE]: { ...TRACED, failed_trace: failedTrace } });
    open();
    const why = (await screen.findByRole("heading", { name: "Why the latest analysis failed" })).closest(
      "section",
    ) as HTMLElement;
    expect(within(why).getByText(/Quote check, a turn of that run's transcript: “get it back” found in that turn/)).toBeTruthy();
    expect(why.textContent).not.toMatch(/not in this transcript/);
  });

  it("says so when the trace of a failed call cannot be loaded", async () => {
    fakeApi({ ...SESSION, [ONE]: detail({ insights: null }, { status: "failed" }), [TRACE]: [500, {}] });
    open();
    const why = (await screen.findByRole("heading", { name: "Why the analysis failed" })).closest("section") as HTMLElement;
    expect(within(why).getByText("The trace could not be loaded.")).toBeTruthy();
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

const verdict = (target: string, value: string, why = `why ${target}`) => ({ target, verdict: value, why });
const judged = (verdicts: object[], status = "ok") => report({ judge: { model: "gpt-oss:20b", status, verdicts } });
const row = async (name: RegExp) => (await finding(name)).closest("li") as HTMLElement;
const card = async (name: string) => (await screen.findByRole("heading", { name })).closest("section") as HTMLElement;

describe("judge verdicts", () => {
  it("no judge block renders as before", async () => {
    fakeApi({ ...SESSION, [ONE]: report(), [TRACE]: TRACED });
    open();
    await finding(/^Outcome/);
    expect(document.body.textContent).not.toMatch(/judge|mood trend/i);
  });

  it("disagree shows \"Judge disagrees\" and the reason under that finding", async () => {
    const verdicts = [verdict("outcome", "disagree"), verdict("scorecard:2", "unsure")];
    fakeApi({ ...SESSION, [ONE]: judged(verdicts), [TRACE]: TRACED });
    open();
    const outcome = await row(/^Outcome/);
    expect(within(outcome).getByText("Judge disagrees")).toBeTruthy();
    expect(within(outcome).getByText(/why outcome/)).toBeTruthy();
    const third = await row(/^Clear next step given/);
    expect(within(third).getByText("Judge unsure")).toBeTruthy();
    expect(within(third).getByText(/why scorecard:2/)).toBeTruthy();
    expect(screen.getAllByText(/gpt-oss:20b/).length).toBe(1);
  });

  it("agree shows \"Judge agrees\"", async () => {
    const verdicts = ["summary", "trajectory", "next_step:0", "key_moment:0"].map((t) => verdict(t, "agree"));
    fakeApi({ ...SESSION, [ONE]: judged(verdicts), [TRACE]: TRACED });
    open();
    expect(within(await row(/^Next step:/)).getByText("Judge agrees")).toBeTruthy();
    expect(within(await row(/^Key moment:/)).getByText("Judge agrees")).toBeTruthy();
    expect(within(await card("The model's summary")).getByText("Judge agrees")).toBeTruthy();
    const timeline = await card("Sentiment timeline");
    expect(within(timeline).getByText(/Caller mood trend: Improved/)).toBeTruthy();
    expect(within(timeline).getByText("Judge agrees")).toBeTruthy();
    expect(screen.queryByText(/why /)).toBeNull();
  });

  it("item without a verdict shows nothing", async () => {
    fakeApi({ ...SESSION, [ONE]: judged([verdict("outcome", "agree")]), [TRACE]: TRACED });
    open();
    expect((await row(/^Reason/)).textContent).not.toMatch(/Judge/);
    expect((await card("Sentiment timeline")).textContent).not.toMatch(/Judge|mood trend/);
  });

  it("failed judge shows \"Judge failed\" once", async () => {
    fakeApi({ ...SESSION, [ONE]: judged([verdict("outcome", "agree")], "failed"), [TRACE]: TRACED });
    open();
    await finding(/^Outcome/);
    expect(screen.getAllByText(/Judge failed/).length).toBe(1);
    expect(screen.queryByText("Judge agrees")).toBeNull();
  });

  it("judge reason with <script> is shown as text", async () => {
    const why = "<script>alert(4)</script>";
    fakeApi({ ...SESSION, [ONE]: judged([verdict("reason", "disagree", why)]), [TRACE]: TRACED });
    open();
    expect(within(await row(/^Reason/)).getByText(why)).toBeTruthy();
    expect(document.querySelector("main script")).toBeNull();
  });

  it("outcome finding's How it decided includes the judge record", async () => {
    const records = [record(), record({ step: "judge", model: "gpt-oss:20b", error: null, quote_checks: [] })];
    fakeApi({ ...SESSION, [ONE]: judged([]), [TRACE]: { trace: trace(records), failed_trace: null } });
    open();
    await userEvent.click(await finding(/^Outcome/));
    const how = await card("How it decided");
    expect(within(how).getByText(/Judge, gpt-oss:20b/)).toBeTruthy();
    expect(within(how).getByRole("heading", { name: "Judge review, attempt 1" })).toBeTruthy();
  });

  it("keeps the selection when the verdicts arrive", async () => {
    const routes: Record<string, unknown> = { ...SESSION, [ONE]: report(), [TRACE]: TRACED };
    fakeApi(routes);
    open();
    await userEvent.click(await finding(/^Outcome/));
    const verdicts = [verdict("outcome", "disagree")];
    routes[ONE] = report({ judge: { model: "gpt-oss:20b", status: "ok", verdicts } }, { needs_review: ["judge_disagrees"] });
    FakeSocket.event("insights_ready", {});
    await screen.findByText("Judge disagrees");
    expect((await finding(/^Outcome/)).getAttribute("aria-pressed")).toBe("true");
  });
});
