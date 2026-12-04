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

const QUALITY = {
  network: {
    caller: { in_media_packet_count: 3240, in_flaw_total: 7, in_jitter_loss_rate: 0.01, in_mos: 4.48,
      in_jitter_max_variance: 12.53, in_mean_interval: 20.01 },
    agent: null,
  },
  audio: {
    caller: channel({ flags: ["low_level", "clipping"], speech_level_dbfs: -38.2, clipped_share: 0.0042 }),
    agent: channel({ flags: ["no_signal"], speech_s: 0, speech_level_dbfs: null, peak_dbfs: null,
      noise_floor_dbfs: null, clipped_share: null }),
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
  it("shows each measure per leg and channel, with flags and units", async () => {
    fakeApi({ ...SESSION, [ONE]: detail({ quality: QUALITY }) });
    open(`/calls/${UUID}`);
    const q = await panel();
    expect(row(q, "FreeSWITCH MOS estimate")).toEqual(["4.48", "unavailable"]);
    expect(row(q, "Packets received")).toEqual(["3240", "unavailable"]);
    expect(row(q, "Packet loss")).toEqual(["1%", "unavailable"]);
    expect(row(q, "Speech level")).toEqual(["-38.2 dBFS (below -36 dBFS)", "no signal"]);
    expect(row(q, "Clipping")).toEqual(["0.42% of speech (over 0.1%)", "no signal"]);
    expect(row(q, "Noise floor")).toEqual(["-61.5 dBFS", "no signal"]);
    expect(within(q).getByText(/1 long silence \(5 s or more\), 7.5 s in all: at 1:03/)).toBeTruthy();
    expect(within(q).getByText(/2 talk-overs \(1 s or more\), 3.4 s in all/)).toBeTruthy();
  });

  it("does not show a loss rate FreeSWITCH rounded to 0.00 as no loss", async () => {
    const network = { caller: { ...QUALITY.network.caller, in_jitter_loss_rate: 0 }, agent: null };
    fakeApi({ ...SESSION, [ONE]: detail({ quality: { ...QUALITY, network } }) });
    open(`/calls/${UUID}`);
    expect(row(await panel(), "Packet loss")).toEqual(["under 0.5%", "unavailable"]);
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
    const bad = { ...QUALITY, network: { caller: { in_mos: "4.5<script>" }, agent: null } };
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
