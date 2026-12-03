import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { describe, expect, it, vi } from "vitest";
import nginxConf from "../nginx.conf?raw";
import { App } from "../src/App";
import { call, detail, fakeApi, FakeSocket, UUID, type Request } from "./fakes";

const SESSION = { "GET /api/auth/session": { csrf_token: "tok" } };
const LIST = "GET /api/calls?limit=100";
const ONE = `GET /api/calls/${UUID}`;

const open = (url: string) =>
  render(
    <MemoryRouter initialEntries={[url]}>
      <App />
    </MemoryRouter>,
  );

const auto = (seen: Request[], url: string) =>
  seen.filter((r) => r.url === url).map((r) => r.headers["X-Auto-Request"] === "1");

function deferred() {
  let resolve: (value: unknown) => void = () => {};
  const promise = new Promise((r) => {
    resolve = r;
  });
  return { promise, resolve };
}

const unscored = { turn_id: 1, speaker: "caller", t: 1, end: 2, text: "hello there" };
const scores = { turn_id: 1, sentiment: 0.5, label: "positive", tone: "happy", tone_conf: 0.9 };

describe("automatic requests are marked", () => {
  it("marks refetches caused by events and reconnects, not what the user opened", async () => {
    const seen = fakeApi({ ...SESSION, [LIST]: [call()] });
    open("/");
    await screen.findByText("Refund issued.");
    expect(auto(seen, "/api/calls?limit=100")).toEqual([false]);
    FakeSocket.event("insights_ready", {});
    act(() => FakeSocket.last.onopen?.());
    await waitFor(() => {
      expect(auto(seen, "/api/calls?limit=100")).toEqual([false, true, true]);
    });
    vi.useFakeTimers();
    act(() => FakeSocket.last.onclose?.());
    await act(() => vi.advanceTimersByTimeAsync(1100));
    expect(auto(seen, "/api/auth/session")).toEqual([false, true]);
  });

  it("marks the load after the page moves itself to the final view", async () => {
    const routes: Record<string, unknown> = {
      ...SESSION,
      [ONE]: detail({ insights: null }, { status: "in_progress" }),
    };
    const seen = fakeApi(routes);
    open(`/live/${UUID}`);
    await screen.findByRole("heading", { name: "Call in progress" });
    routes[ONE] = detail();
    FakeSocket.event("insights_ready", {});
    await screen.findByRole("heading", { name: "Call detail" });
    await screen.findByText("Caller was charged twice.");
    await waitFor(() => {
      expect(auto(seen, `/api/calls/${UUID}`).length).toBeGreaterThanOrEqual(3);
    });
    expect(auto(seen, `/api/calls/${UUID}`).slice(1)).not.toContain(false);
  });
});

describe("late and repeated data", () => {
  it("ignores a list response older than one already shown", async () => {
    const slow = deferred();
    const routes: Record<string, unknown> = { ...SESSION, [LIST]: slow.promise };
    const seen = fakeApi(routes);
    open("/");
    await waitFor(() => {
      expect(auto(seen, "/api/calls?limit=100").length).toBe(1);
    });
    routes[LIST] = [call()];
    FakeSocket.event("insights_ready", {});
    await screen.findByText("Refund issued.");
    await act(async () => {
      slow.resolve([call({ status: "in_progress", summary_short: "old" })]);
      await slow.promise;
      await new Promise((r) => setTimeout(r, 20));
    });
    expect(screen.queryByText("old")).toBeNull();
  });

  it("does not let a stale fetch move a call backwards", async () => {
    const routes: Record<string, unknown> = { ...SESSION, [ONE]: detail() };
    const seen = fakeApi(routes);
    open(`/calls/${UUID}`);
    await screen.findByText("Caller was charged twice.");
    routes[ONE] = detail({ insights: null }, { status: "processing", outcome: null });
    FakeSocket.event("call_ended", { ended_at: "x", duration_s: 1 });
    await waitFor(() => {
      expect(auto(seen, `/api/calls/${UUID}`).length).toBe(2);
    });
    await act(() => new Promise((r) => setTimeout(r, 20)));
    expect(screen.getByText("Caller was charged twice.")).toBeTruthy();
    expect(screen.queryByText(/Analyzing/)).toBeNull();
  });

  it("keeps the scores of a redelivered utterance", async () => {
    fakeApi(SESSION);
    open(`/live/${UUID}`);
    await screen.findByText(/Waiting for the call/);
    FakeSocket.event("utterance", unscored);
    FakeSocket.event("turn_scored", scores);
    FakeSocket.event("utterance", unscored);
    expect(screen.getByText("Positive")).toBeTruthy();
    FakeSocket.event("utterance", { ...unscored, text: "other words" });
    expect(screen.queryByText("Positive")).toBeNull();
  });

  it("reloads the recording when the call's status changes", async () => {
    const routes: Record<string, unknown> = {
      ...SESSION,
      [ONE]: detail({ insights: null }, { status: "processing" }),
    };
    fakeApi(routes);
    open(`/calls/${UUID}`);
    await screen.findByText(/Analyzing/);
    const before = document.querySelector("audio");
    routes[ONE] = detail();
    FakeSocket.event("insights_ready", {});
    await screen.findByText("Caller was charged twice.");
    expect(document.querySelector("audio")).not.toBe(before);
  });
});

describe("logout", () => {
  it("says so when logging out fails", async () => {
    fakeApi({ ...SESSION, [LIST]: [], "POST /api/auth/logout": [500, {}] });
    open("/");
    await userEvent.click(await screen.findByRole("button", { name: "Log out" }));
    expect((await screen.findByRole("alert")).textContent).toMatch(/still logged in/i);
    expect(screen.queryByLabelText("Password")).toBeNull();
  });
});

describe("nginx.conf (static check; behaviour is tested in tests/e2e/test_ui_proxy.sh)", () => {
  it("sets the security headers on error responses too", () => {
    const block = (name: string) => /\{[\s\S]*?\n {8}\}/.exec(nginxConf.slice(nginxConf.indexOf(name)))?.[0] ?? "";
    expect(nginxConf).toMatch(/error_page [\d ]*\b502\b[\d ]* \/_error;/);
    const errors = block("location = /_error");
    expect(errors).toContain("Cache-Control no-store always");
    for (const location of [block("location / "), errors])
      for (const header of [
        "Strict-Transport-Security",
        "Content-Security-Policy",
        "X-Content-Type-Options",
        "X-Frame-Options",
        "Referrer-Policy",
      ])
        expect(location).toMatch(new RegExp(`add_header ${header} .* always;`));
  });
});
