import { render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { describe, expect, it } from "vitest";
import { App } from "../src/App";
import { detail, fakeApi, FakeSocket, UUID } from "./fakes";

const SESSION = { "GET /api/auth/session": { csrf_token: "tok" } };
const ONE = `GET /api/calls/${UUID}`;

const open = (url: string) =>
  render(
    <MemoryRouter initialEntries={[url]}>
      <App />
    </MemoryRouter>,
  );

const channel = (over: object = {}) => ({
  speech_s: 31.2,
  speech_level_dbfs: -24.3,
  peak_dbfs: -3.1,
  noise_floor_dbfs: -61.5,
  clipped_samples: 0,
  clipped_share: 0,
  flags: [],
  ...over,
});

const STATS = { in_media_packet_count: 3240, in_flaw_total: 7, in_jitter_loss_rate: 0.01, in_mos: 4.48,
  in_jitter_max_variance: 12.53, in_mean_interval: 20.01 };
const leg = (over: object = {}, verified = true) => ({
  stats: { ...STATS, ...over },
  answered_s: 65,
  flaws_verified: verified,
});
const NO_SIGNAL = channel({ flags: ["no_signal"], speech_s: 0, speech_level_dbfs: null, peak_dbfs: null,
  noise_floor_dbfs: null, clipped_share: null });

const QUALITY = {
  network: { caller: leg(), agent: null },
  audio: {
    caller: channel({ flags: ["low_level", "clipping"], speech_level_dbfs: -38.2, clipped_share: 0.0042 }),
    agent: channel(),
    long_silences: [{ t: 63, len_s: 7.5 }],
    long_silence_s: 7.5,
    talk_over_count: 2,
    talk_over_s: 3.4,
  },
};

async function panel() {
  return (await screen.findByRole("heading", { name: "Call quality" })).closest("section") as HTMLElement;
}

const row = (scope: HTMLElement, name: string) =>
  within(within(scope).getByRole("rowheader", { name }).closest("tr") as HTMLElement)
    .getAllByRole("cell")
    .map((c) => c.textContent);

describe("call quality", () => {
  it("says why a scripted call has no agent leg", async () => {
    fakeApi({ ...SESSION, [ONE]: detail({ quality: QUALITY }, { source: "scenario:billing-dispute" }) });
    open(`/calls/${UUID}`);
    expect((await panel()).textContent).toContain("Scripted calls have no agent leg");
  });

  it("shows each measure per leg and channel, with flags and units", async () => {
    fakeApi({ ...SESSION, [ONE]: detail({ quality: QUALITY }) });
    open(`/calls/${UUID}`);
    const q = await panel();
    expect(row(q, "FreeSWITCH MOS estimate")).toEqual(["4.48", "unavailable"]);
    expect(row(q, "Packets received")).toEqual(["3240", "unavailable"]);
    expect(row(q, "FreeSWITCH loss estimate")).toEqual(["0.01", "unavailable"]);
    expect(row(q, "Speech level")).toEqual(["-38.2 dBFS (below -36 dBFS)", "-24.3 dBFS"]);
    expect(row(q, "Clipping")).toEqual(["0.42% of speech (over 0.1%)", "0% of speech"]);
    expect(row(q, "Noise floor")).toEqual(["-61.5 dBFS", "-61.5 dBFS"]);
    expect(within(q).getByText(/1 long silence \(5 s or more\), 7.5 s in all: at 1:03/)).toBeTruthy();
    expect(within(q).getByText(/2 talk-overs \(1 s or more\), 3.4 s in all/)).toBeTruthy();
  });

  it("shows FreeSWITCH's loss estimate as reported, making no claim from 0.00", async () => {
    const network = { caller: leg({ in_jitter_loss_rate: 0 }), agent: null };
    fakeApi({ ...SESSION, [ONE]: detail({ quality: { ...QUALITY, network } }) });
    open(`/calls/${UUID}`);
    expect(row(await panel(), "FreeSWITCH loss estimate")).toEqual(["0.00", "unavailable"]);
  });

  it("marks flaws, loss and MOS not checked when they may be FreeSWITCH defaults", async () => {
    const perfect = leg({ in_flaw_total: 0, in_jitter_loss_rate: 0, in_mos: 4.5, in_media_packet_count: 40 }, false);
    fakeApi({ ...SESSION, [ONE]: detail({ quality: { ...QUALITY, network: { caller: perfect, agent: leg() } } }) });
    open(`/calls/${UUID}`);
    const q = await panel();
    expect(row(q, "FreeSWITCH MOS estimate")).toEqual(["not checked", "4.48"]);
    expect(row(q, "Lost or late packets (FreeSWITCH flaws)")).toEqual(["not checked", "7"]);
    expect(row(q, "FreeSWITCH loss estimate")).toEqual(["not checked", "0.01"]);
    expect(row(q, "Packets received")).toEqual(["40", "3240"]);
  });

  it("does not claim silence or talk-over when a channel has no signal", async () => {
    const audio = { ...QUALITY.audio, agent: NO_SIGNAL, long_silences: [], long_silence_s: 0, talk_over_count: 0, talk_over_s: 0 };
    fakeApi({ ...SESSION, [ONE]: detail({ quality: { ...QUALITY, audio } }) });
    open(`/calls/${UUID}`);
    const q = await panel();
    expect(row(q, "Speech level")).toEqual(["-38.2 dBFS (below -36 dBFS)", "no signal"]);
    expect(within(q).getByText("Long silence and talk-over are unavailable: a channel has no signal.")).toBeTruthy();
    expect(q.textContent).not.toMatch(/No long silences|No talk-over/);
  });

  it("says unavailable, never zero or good, when there is no data", async () => {
    const empty = { network: { caller: null, agent: null }, audio: null };
    fakeApi({ ...SESSION, [ONE]: detail({ quality: empty }) });
    open(`/calls/${UUID}`);
    const q = await panel();
    expect(row(q, "FreeSWITCH MOS estimate")).toEqual(["unavailable", "unavailable"]);
    expect(within(q).getByText("Audio measures are unavailable for this call.")).toBeTruthy();
    expect(q.textContent).not.toMatch(/good|excellent|\b0\b/i);
  });

  it("keeps the rest of the call when the quality data is malformed", async () => {
    const bad = { ...QUALITY, network: { caller: leg({ in_mos: "4.5<script>" }), agent: null } };
    fakeApi({ ...SESSION, [ONE]: detail({ quality: bad }) });
    open(`/calls/${UUID}`);
    await screen.findByText("Caller was charged twice.");
    expect(within(await panel()).getByText("Audio measures are unavailable for this call.")).toBeTruthy();
  });

  it("is hidden during the call and appears with the final results", async () => {
    const routes: Record<string, unknown> = {
      ...SESSION,
      [ONE]: detail({ insights: null, quality: { network: { caller: null, agent: null }, audio: null } }, { status: "in_progress" }),
    };
    fakeApi(routes);
    open(`/live/${UUID}`);
    await screen.findByRole("heading", { name: "Call in progress" });
    expect(screen.queryByRole("heading", { name: "Call quality" })).toBeNull();
    routes[ONE] = detail({ quality: QUALITY });
    FakeSocket.event("insights_ready", {});
    expect(row(await panel(), "FreeSWITCH MOS estimate")).toEqual(["4.48", "unavailable"]);
  });
});
