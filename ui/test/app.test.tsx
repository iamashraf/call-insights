import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation } from "react-router";
import { describe, expect, it, vi } from "vitest";
import { App } from "../src/App";
import { call, detail, fakeApi, FakeSocket, insights, turn, UUID } from "./fakes";

const SESSION = { "GET /api/auth/session": { csrf_token: "tok" } };
const LIST = "GET /api/calls?limit=100";
const ONE = `GET /api/calls/${UUID}`;

let path = "";
function Where() {
  path = useLocation().pathname;
  return null;
}

function open(url: string) {
  render(
    <MemoryRouter initialEntries={[url]}>
      <App />
      <Where />
    </MemoryRouter>,
  );
}

describe("login", () => {
  it("asks for a password when there is no session, then shows calls", async () => {
    const routes: Record<string, unknown> = {
      "GET /api/auth/session": [401, {}],
      "POST /api/auth/login": { csrf_token: "tok" },
      [LIST]: [],
    };
    const seen = fakeApi(routes);
    open("/");
    await userEvent.type(await screen.findByLabelText("Password"), "hunter2");
    await userEvent.click(screen.getByRole("button", { name: "Log in" }));
    await screen.findByRole("heading", { name: "Overview" });
    expect(screen.getByRole("link", { name: "Overview" })).toBeTruthy();
    expect(seen.find((r) => r.method === "POST")?.body).toEqual({ password: "hunter2" });
  });

  it("says when the password is wrong or the limit is hit", async () => {
    const routes: Record<string, unknown> = {
      "GET /api/auth/session": [401, {}],
      "POST /api/auth/login": [429, {}],
    };
    fakeApi(routes);
    open("/");
    await userEvent.type(await screen.findByLabelText("Password"), "x");
    await userEvent.click(screen.getByRole("button", { name: "Log in" }));
    expect((await screen.findByRole("alert")).textContent).toMatch(/too many attempts/i);
  });

  it("returns to login when the session expires", async () => {
    fakeApi({ ...SESSION, [LIST]: [401, {}] });
    open("/");
    await screen.findByLabelText("Password");
  });

  it("sends the CSRF token on logout", async () => {
    const seen = fakeApi({ ...SESSION, [LIST]: [], "POST /api/auth/logout": [204, null] });
    open("/");
    await userEvent.click(await screen.findByRole("button", { name: "Log out" }));
    await screen.findByLabelText("Password");
    expect(seen.find((r) => r.url === "/api/auth/logout")?.headers["X-CSRF-Token"]).toBe("tok");
  });
});

describe("calls list", () => {
  it("shows rows and refreshes on events", async () => {
    const routes: Record<string, unknown> = { ...SESSION, [LIST]: [call()] };
    fakeApi(routes);
    open("/");
    const row = (await screen.findByText("Refund issued.")).closest("tr") as HTMLElement;
    for (const text of ["Softphone call", "1:15", "resolved", "Negative", "angry"])
      expect(within(row).getByText(text)).toBeTruthy();
    expect(FakeSocket.last.url).toMatch(/^ws:.*\/api\/live$/);

    routes[LIST] = [call({ status: "in_progress", outcome: null, source: "scenario:ivr-loop", summary_short: null })];
    FakeSocket.event("call_started", { source: "scenario:ivr-loop", caller: "a", callee: "b", started_at: "x" });
    await screen.findByText("In progress");
    expect(screen.getByText("Scenario call: ivr-loop")).toBeTruthy();
    expect(screen.getByRole("link", { name: /2026/ }).getAttribute("href")).toBe(`/live/${UUID}`);
  });

  it("shows a dash for no outcome and no summary, and the reason and review columns", async () => {
    fakeApi({
      ...SESSION,
      [LIST]: [call({ outcome: null, summary_short: "", reason_category: "account_access", needs_review: true })],
    });
    open("/");
    const row = (await screen.findByText("Account access")).closest("tr") as HTMLElement;
    const cells = within(row).getAllByRole("cell").map((c) => c.textContent);
    expect([cells[3], cells[4], cells[5], cells[8]]).toEqual(["-", "Account access", "Needs review", "-"]);
  });

  it("shows an error instead of trusting a malformed response", async () => {
    fakeApi({ ...SESSION, [LIST]: [{ uuid: 5 }] });
    open("/");
    await screen.findByRole("alert");
  });
});

describe("call detail", () => {
  it("renders untrusted text as text only", async () => {
    fakeApi({ ...SESSION, [ONE]: detail() });
    open(`/calls/${UUID}`);
    await screen.findByText("Caller was charged twice.");
    expect(screen.getByText(/<script>alert\(1\)<\/script>/)).toBeTruthy();
    expect(document.querySelector("script, img")).toBeNull();
    for (const text of ["duplicate charge", "refund posts in 5 to 7 days", "Oh great, thanks a lot.", "Raised voice"])
      expect(screen.getByText(new RegExp(text))).toBeTruthy();
  });

  const old = detail().insights as object;
  const failed = { evidence: "failed", quotes: [] };
  const v2 = {
    reason: { ...failed, category: null, text: "" },
    outcome: { ...failed, value: null },
    next_steps: [{ evidence: "quoted", quotes: [{ turn: 0, words: "refund" }], text: "refund" }],
    key_moments: [{ evidence: "unsupported", quotes: [], t: null, type: "confusion", note: "n" }],
    scorecard: [{ ...failed, item: "identity", answer: null }],
    failed_steps: ["summary", "reason", "outcome"],
    needs_review: ["outcome_failed"],
  };

  it.each([
    ["without findings", {}, "-"],
    ["with null findings", { findings: null }, "-"],
    ["with findings", { findings: v2 }, "The summary step failed."],
  ])("opens a call %s, with no summary and no outcome", async (_name, extra, shown) => {
    fakeApi({
      ...SESSION,
      [ONE]: detail(
        { insights: { ...old, summary: null, outcome: null, reason: "", ...extra }, summary: "Running words." },
        { outcome: null },
      ),
    });
    open(`/calls/${UUID}`);
    const summary = (await screen.findByRole("heading", { name: "The model's summary" })).closest("section") as HTMLElement;
    expect(summary.querySelector("p")?.textContent).toBe(shown);
    expect(screen.queryByText("Running words.")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("seeks the audio when a turn is clicked", async () => {
    const play = vi.spyOn(HTMLMediaElement.prototype, "play").mockResolvedValue();
    fakeApi({ ...SESSION, [ONE]: detail() });
    open(`/calls/${UUID}`);
    await userEvent.click(await screen.findByRole("button", { name: /Play from 0:12/ }));
    const audio = document.querySelector("audio");
    expect(audio?.getAttribute("src")).toBe(`/api/calls/${UUID}/audio`);
    expect(audio?.currentTime).toBeCloseTo(12.4);
    expect(play).toHaveBeenCalled();
  });

  it("refetches while the call is being analyzed", async () => {
    const routes: Record<string, unknown> = {
      ...SESSION,
      [ONE]: detail({ insights: null, live_turns: [turn({ text: "live words" })] }, { status: "processing" }),
    };
    fakeApi(routes);
    open(`/calls/${UUID}`);
    await screen.findByText("live words");
    routes[ONE] = detail();
    FakeSocket.event("insights_ready", {});
    await screen.findByText("Caller was charged twice.");
  });

  it("rejects an id that is not a uuid without calling the api", async () => {
    const seen = fakeApi(SESSION);
    open("/calls/..%2F..%2Fauth%2Flogout");
    await screen.findByText("Page not found.");
    expect(seen.map((r) => r.url)).toEqual(["/api/auth/session"]);
  });
});

describe("call in progress", () => {
  it("grows from events, even before the call is known, then switches to the final view", async () => {
    const routes: Record<string, unknown> = { ...SESSION };
    fakeApi(routes);
    open(`/live/${UUID}`);
    await screen.findByText(/Waiting for the call/);
    FakeSocket.event("call_started", { source: "softphone", caller: "1000", callee: "2000", started_at: "2026-12-02T10:00:00Z" });
    FakeSocket.event("utterance", { turn_id: 1, speaker: "caller", t: 1, end: 2, text: "hello there" });
    FakeSocket.event("utterance", { turn_id: 2, speaker: "agent", t: 3, end: 4, text: "other call" }, UUID.replace("0b", "ff"));
    FakeSocket.event("turn_scored", { turn_id: 1, sentiment: 0.5, label: "positive", tone: "happy", tone_conf: 0.9 });
    FakeSocket.event("summary_updated", { summary: "Greeting so far." });
    expect(screen.getByText("hello there")).toBeTruthy();
    expect(screen.queryByText("other call")).toBeNull();
    expect(within(screen.getByText("hello there").closest("li") as HTMLElement).getByText("happy")).toBeTruthy();
    expect(screen.getByText("Greeting so far.")).toBeTruthy();

    FakeSocket.event("call_ended", { ended_at: "2026-12-02T10:01:00Z", duration_s: 60 });
    expect(screen.getByText(/Analyzing/)).toBeTruthy();
    routes[ONE] = detail();
    FakeSocket.event("insights_ready", {});
    await screen.findByText("Caller was charged twice.");
    await waitFor(() => { expect(path).toBe(`/calls/${UUID}`); });
  });

  it("shows the judge verdicts published after the switch to the final view", async () => {
    const routes: Record<string, unknown> = {
      ...SESSION,
      [ONE]: detail({ insights: null }, { status: "processing" }),
    };
    fakeApi(routes);
    open(`/live/${UUID}`);
    await screen.findByText(/Analyzing/);
    routes[ONE] = detail({ insights: { ...insights, judge: { model: "judge-m", status: "pending", verdicts: [] } } });
    FakeSocket.event("insights_ready", {});
    await waitFor(() => { expect(path).toBe(`/calls/${UUID}`); });
    const note = await screen.findByText("Judge is reviewing…");
    act(() => FakeSocket.last.onopen?.());
    const judge = { model: "judge-m", status: "ok", verdicts: [{ target: "summary", verdict: "agree", why: "fits" }] };
    routes[ONE] = detail({ insights: { ...insights, judge } });
    FakeSocket.event("insights_ready", {});
    await screen.findByText("Judge agrees");
    expect(note.textContent).toBe("Verdicts by judge model: judge-m");
    expect(note.getAttribute("role")).toBe("status");
  });

  it("reconnects after the socket drops and ignores junk", async () => {
    fakeApi({ ...SESSION, [ONE]: detail({ insights: null }, { status: "in_progress", duration: null }) });
    open(`/live/${UUID}`);
    await screen.findByRole("heading", { name: "Call in progress" });
    act(() => FakeSocket.last.onmessage?.({ data: "not json" }));
    act(() => FakeSocket.last.onmessage?.({ data: JSON.stringify({ type: "utterance" }) }));
    const first = FakeSocket.last;
    vi.useFakeTimers();
    act(() => first.onclose?.());
    await act(() => vi.advanceTimersByTimeAsync(1100));
    expect(FakeSocket.all.length).toBe(2);
  });
});

describe("scenarios", () => {
  const card = {
    id: "billing-dispute",
    title: "Double charge",
    description: "Angry then calm",
    expected: { outcome: "resolved", trajectory: "improved" },
  };
  const LATEST = "GET /api/calls?limit=1&source=scenario%3Abilling-dispute";

  it("shows expected against actual", async () => {
    fakeApi({
      ...SESSION,
      "GET /api/scenarios": [card],
      [LATEST]: [call()],
      [ONE]: detail({ insights: { ...(detail().insights as object), outcome: "escalated" } }, { outcome: "escalated" }),
    });
    open("/scenarios");
    await screen.findByText("Double charge");
    await waitFor(() => { expect(screen.getByText(/escalated, improved/)).toBeTruthy(); });
    expect(screen.getByText(/resolved, improved/)).toBeTruthy();
    expect(screen.getByText("Differs from expected")).toBeTruthy();
  });

  it("shows a dash for an unknown outcome", async () => {
    fakeApi({
      ...SESSION,
      "GET /api/scenarios": [card],
      [LATEST]: [call()],
      [ONE]: detail({ insights: { ...(detail().insights as object), outcome: null } }),
    });
    open("/scenarios");
    await screen.findByText(/Actual: -, improved/);
  });

  it("runs a scenario and opens the live view", async () => {
    const seen = fakeApi({
      ...SESSION,
      "GET /api/scenarios": [card],
      [LATEST]: [],
      "POST /api/scenarios/billing-dispute/run": { call_uuid: UUID },
    });
    open("/scenarios");
    await userEvent.click(await screen.findByRole("button", { name: "Run Double charge" }));
    await waitFor(() => { expect(path).toBe(`/live/${UUID}`); });
    expect(seen.find((r) => r.method === "POST")?.headers["X-CSRF-Token"]).toBe("tok");
  });
});
