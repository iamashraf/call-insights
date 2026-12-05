import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation, useNavigate } from "react-router";
import { describe, expect, it, vi } from "vitest";
import { api } from "../src/api";
import { App } from "../src/App";
import { call, dashboard, fakeApi, FakeSocket, UUID } from "./fakes";

const SESSION = { "GET /api/auth/session": { csrf_token: "tok" } };
const LIST = "GET /api/calls?limit=100";
const DASH = "GET /api/dashboard";

let search = "";
let back = () => {};
function Where() {
  search = useLocation().search;
  const navigate = useNavigate();
  back = () => void navigate(-1);
  return null;
}

function open(url = "/") {
  render(
    <MemoryRouter initialEntries={[url]}>
      <App />
      <Where />
    </MemoryRouter>,
  );
}

const button = (name: string | RegExp) => screen.findByRole("button", { name });

// jsdom lays nothing out, so a measured chart is 0 by 0. Without ResizeObserver recharts keeps its initial size.
const drawCharts = () => {
  vi.stubGlobal("ResizeObserver", undefined);
};

describe("overview", () => {
  it("shows the counts", async () => {
    fakeApi({ ...SESSION, [LIST]: [call()] });
    open();
    for (const name of ["24 calls", "5 need review", "71% resolved", "-0.12 average sentiment"])
      expect(await button(name)).toBeTruthy();
  });

  it("shows dashes when there is nothing to average", async () => {
    fakeApi({
      ...SESSION,
      [LIST]: [call()],
      [DASH]: dashboard({ resolved_share: null, average_sentiment: null, reasons: [], sentiment_by_day: [] }),
    });
    open();
    expect(await button("- resolved")).toBeTruthy();
    expect(await button("- average sentiment")).toBeTruthy();
    expect(screen.getAllByText("Nothing to chart yet.")).toHaveLength(2);
  });

  it("filters the list from a chart button, and Back undoes it", async () => {
    const seen = fakeApi({
      ...SESSION,
      [LIST]: [call()],
      [`${LIST}&reason=billing`]: [call({ summary_short: "Billing only." })],
    });
    open();
    await screen.findByText("Refund issued.");
    const billing = await button("Billing, 9 calls, 2 unsupported");
    expect(billing.getAttribute("aria-pressed")).toBe("false");
    await userEvent.click(billing);
    await screen.findByText("Billing only.");
    expect(seen.some((r) => r.url === "/api/calls?limit=100&reason=billing")).toBe(true);
    expect(search).toBe("?reason=billing");
    expect(billing.getAttribute("aria-pressed")).toBe("true");
    expect(screen.getByRole("status").textContent).toContain("Reason: Billing");

    back();
    await screen.findByText("Refund issued.");
    expect(search).toBe("");
  });

  it("works from the keyboard and clears the filter", async () => {
    fakeApi({ ...SESSION, [LIST]: [call()], [`${LIST}&needs_review=true`]: [] });
    open();
    (await button("5 need review")).focus();
    await userEvent.keyboard("{Enter}");
    await screen.findByText("No calls match this filter.");
    expect(search).toBe("?needs_review=true");
    await userEvent.click(screen.getByRole("button", { name: "Clear" }));
    expect(search).toBe("");
    // The button is gone, so focus moves to the line that says what is shown.
    expect(document.activeElement).toBe(screen.getByRole("status"));
    await screen.findByText("Refund issued.");
  });

  it.each([
    ["71% resolved", "?outcome=resolved"],
    ["Resolved, 17 calls", "?outcome=resolved"],
    ["2026-12-02, 3 calls, average -0.25", "?day=2026-12-02"],
    ["Identity checked, 80% passed, 2 missed, 1 unsupported", "?scorecard_missed=identity"],
    ["Empathy shown, no rate, 0 missed", "?scorecard_missed=empathy"],
  ])("%s sets %s, and a second press clears it", async (name, query) => {
    fakeApi({ ...SESSION, [LIST]: [call()] });
    open();
    await userEvent.click(await button(name));
    expect(search).toBe(query);
    await userEvent.click(await button(name));
    expect(search).toBe("");
  });

  it.each(["24 calls", "-0.12 average sentiment"])("%s clears the filter and shows as pressed", async (name) => {
    fakeApi({ ...SESSION, [LIST]: [call()] });
    open("/?reason=billing");
    expect((await button(name)).getAttribute("aria-pressed")).toBe("false");
    await userEvent.click(await button(name));
    expect(search).toBe("");
    expect((await button(name)).getAttribute("aria-pressed")).toBe("true");
  });

  it("opens a linked filter and passes only known parameters to the api", async () => {
    const seen = fakeApi({ ...SESSION });
    open("/?day=2026-12-02&needs_review=false&limit=5&source=x");
    await waitFor(() => {
      expect(seen.some((r) => r.url === "/api/calls?limit=100&day=2026-12-02")).toBe(true);
    });
    await screen.findByText("Could not load calls.");
  });

  it("states what each chart leaves out", async () => {
    fakeApi({ ...SESSION, [LIST]: [call()] });
    open();
    await button("24 calls");
    const chart = (name: string) => within(screen.getByRole("region", { name }));
    expect(chart("Why people call").getByText("2 unsupported")).toBeTruthy();
    expect(chart("Why people call").getByText("3 not categorised (analysed before this change)")).toBeTruthy();
    expect(chart("How calls ended").getByText("1 unknown (step failed)")).toBeTruthy();
    expect(chart("How calls ended").getByText("0 unsupported")).toBeTruthy();
    expect(chart("Sentiment over time").getByText("3 not categorised (analysed before this change)")).toBeTruthy();
    expect(chart("Scorecard pass rate").getByText("1 unsupported")).toBeTruthy();
    expect(chart("Scorecard pass rate").getByText("3 not categorised (analysed before this change)")).toBeTruthy();
  });

  it("filters from a click on a bar", async () => {
    drawCharts();
    fakeApi({ ...SESSION, [LIST]: [call()] });
    open();
    const bar = await waitFor(() => {
      const found = screen.getByRole("region", { name: "Why people call" }).querySelector(".recharts-bar-rectangle path");
      expect(found).toBeTruthy();
      return found as Element;
    });
    await userEvent.click(bar);
    expect(search).toBe("?reason=billing");
  });

  it("filters by the clicked bar when an earlier item has no rate", async () => {
    drawCharts();
    const rows = [...(dashboard().scorecard)].reverse();
    fakeApi({ ...SESSION, [LIST]: [call()], [DASH]: dashboard({ scorecard: rows }) });
    open();
    const bar = await waitFor(() => {
      const found = screen.getByRole("region", { name: "Scorecard pass rate" }).querySelectorAll(".recharts-bar-rectangle path");
      expect(found).toHaveLength(1);
      return found[0] as Element;
    });
    await userEvent.click(bar);
    expect(search).toBe("?scorecard_missed=identity");
  });

  it.each([
    ["in progress", { status: "in_progress", outcome: null }, "In progress", `/live/${UUID}`],
    ["failed", { status: "failed", outcome: null }, "Analysis failed", `/calls/${UUID}`],
  ])("lists a call that is %s when no call has results yet", async (_name, over, text, href) => {
    fakeApi({ ...SESSION, [LIST]: [call(over)], [DASH]: dashboard({ calls: 0 }) });
    open();
    await screen.findByText(text);
    expect(screen.getByRole("link", { name: /2026/ }).getAttribute("href")).toBe(href);
    expect(screen.queryByText("No calls yet.")).toBeNull();
  });

  it("hides the charts from screen readers and keeps them out of the tab order", async () => {
    drawCharts();
    fakeApi({ ...SESSION, [LIST]: [call()] });
    open();
    await button("24 calls");
    await waitFor(() => { expect(document.querySelectorAll(".recharts-wrapper")).toHaveLength(4); });
    const charts = [...document.querySelectorAll(".recharts-wrapper")];
    for (const chart of charts) {
      expect(chart.closest('[aria-hidden="true"]')).toBeTruthy();
      expect(chart.querySelector("[tabindex]:not([tabindex='-1'])")).toBeNull();
      expect(chart.getAttribute("tabindex")).toBeNull();
    }
  });

  it("refreshes numbers and list on events, over one socket", async () => {
    const routes: Record<string, unknown> = { ...SESSION, [LIST]: [], [DASH]: dashboard({ calls: 0 }) };
    const seen = fakeApi(routes);
    open();
    await screen.findByText("No calls yet.");
    expect(screen.getByRole("link", { name: "Run a scenario" }).getAttribute("href")).toBe("/scenarios");
    expect(screen.queryByRole("table")).toBeNull();
    expect(FakeSocket.all).toHaveLength(1);
    routes[LIST] = [call()];
    routes[DASH] = dashboard({ calls: 1 });
    FakeSocket.event("insights_ready", {});
    await button("1 call");
    await screen.findByText("Refund issued.");
    expect(seen.filter((r) => r.url === "/api/dashboard").map((r) => r.headers["X-Auto-Request"])).toEqual([undefined, "1"]);
  });

  it("can still clear a linked filter when the numbers cannot be loaded", async () => {
    fakeApi({ ...SESSION, [DASH]: [500, {}], [LIST]: [call()], [`${LIST}&reason=billing`]: [] });
    open("/?reason=billing");
    await userEvent.click(await button("Clear"));
    await screen.findByText("Refund issued.");
  });

  it("still lists calls when the numbers cannot be loaded", async () => {
    fakeApi({ ...SESSION, [LIST]: [call()], [DASH]: [500, {}] });
    open();
    await screen.findByText("Refund issued.");
    expect((await screen.findByRole("alert")).textContent).toBe("Could not load the overview.");
  });
});

describe("trace", () => {
  it("parses both trace files", async () => {
    const record = {
      step: "outcome",
      attempt: 2,
      model: "m",
      prompt: [{ role: "user", content: "c" }],
      reply: "r",
      parsed: { value: "resolved" },
      started_at: "2026-12-02T10:00:00Z",
      duration_ms: 5,
      prompt_tokens: null,
      reply_tokens: 3,
      quote_checks: [{ turn: "9", words: "w", ok: false, why: "no such turn" }],
      counts: {},
      error: null,
    };
    const trace = { call_uuid: UUID, started_at: "2026-12-02T10:00:00Z", result: "ready", records: [record] };
    fakeApi({ [`GET /api/calls/${UUID}/trace`]: { trace, failed_trace: null } });
    await expect(api.trace(UUID, false)).resolves.toEqual({ trace, failed_trace: null });
  });
});
