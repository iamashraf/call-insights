// Network stats per leg and audio measures per channel (docs/QUALITY.md). Missing data says
// "unavailable"; there is no overall score.
import type { ChannelQuality, Quality } from "../api";
import { clock } from "../format";
import styles from "../styles.module.css";

const UNAVAILABLE = "unavailable";
// The thresholds behind each flag, as in insights_worker/quality.py.
const FLAG_NOTE = new Map([
  ["low_level", "below -36 dBFS"],
  ["high_level", "above -16 dBFS"],
  ["noisy", "above -50 dBFS"],
  ["clipping", "over 0.1%"],
]);

const percent = (share: number) => `${String(Number((share * 100).toFixed(2)))}%`;

// Rows marked true can be FreeSWITCH's defaults (0 flaws, MOS 4.5) on a broken stream; they are
// shown only when rec-controller verified them against the answered time.
const NETWORK: [string, string, (v: number) => string, boolean][] = [
  ["Packets received", "in_media_packet_count", String, false],
  ["Lost or late packets (FreeSWITCH flaws)", "in_flaw_total", String, true],
  // A burst-weighted figure, not lost / received, printed with two decimals: shown as reported.
  ["FreeSWITCH loss estimate", "in_jitter_loss_rate", (v) => v.toFixed(2), true],
  ["Jitter variance, largest", "in_jitter_max_variance", (v) => `${String(v)} ms²`, false],
  ["Mean packet interval", "in_mean_interval", (v) => `${String(v)} ms`, false],
  ["FreeSWITCH MOS estimate", "in_mos", String, true],
];

type Measure = (c: ChannelQuality) => [number | null, (v: number) => string, string[]];
const AUDIO: [string, Measure][] = [
  ["Speech level", (c) => [c.speech_level_dbfs, (v) => `${String(v)} dBFS`, ["low_level", "high_level"]]],
  ["Peak level", (c) => [c.peak_dbfs, (v) => `${String(v)} dBFS`, []]],
  ["Noise floor", (c) => [c.noise_floor_dbfs, (v) => `${String(v)} dBFS`, ["noisy"]]],
  ["Clipping", (c) => [c.clipped_share, (v) => `${percent(v)} of speech`, ["clipping"]]],
  ["Speech time", (c) => [c.speech_s, (v) => `${String(v)} s`, []]],
];

function audioCell(c: ChannelQuality | undefined, measure: Measure): string {
  if (!c) return UNAVAILABLE;
  if (c.flags.includes("no_signal")) return "no signal";
  const [value, format, flags] = measure(c);
  if (value === null) return UNAVAILABLE;
  const notes = flags.filter((f) => c.flags.includes(f)).map((f) => FLAG_NOTE.get(f));
  return notes.length ? `${format(value)} (${notes.join(", ")})` : format(value);
}

const plural = (n: number, word: string) => `${String(n)} ${word}${n === 1 ? "" : "s"}`;

export default function QualityPanel({ quality }: { quality: Quality | null }) {
  const legs = [quality?.network.caller, quality?.network.agent];
  const audio = quality?.audio ?? null;
  const noSignal = audio && [audio.caller, audio.agent].some((c) => c.flags.includes("no_signal"));
  return (
    <section className={styles.card} aria-labelledby="quality">
      <h2 id="quality">Call quality</h2>
      <h3>Network: what FreeSWITCH received on each leg</h3>
      <table>
        <thead>
          <tr>
            <th scope="col">Measure</th>
            <th scope="col">Caller leg</th>
            <th scope="col">Agent leg</th>
          </tr>
        </thead>
        <tbody>
          {NETWORK.map(([label, key, format, needsCheck]) => (
            <tr key={key}>
              <th scope="row">{label}</th>
              {legs.map((leg, i) => {
                const value = leg && new Map(Object.entries(leg.stats)).get(key);
                if (value === undefined || value === null) return <td key={i}>{UNAVAILABLE}</td>;
                return <td key={i}>{needsCheck && !leg?.flaws_verified ? "not checked" : format(value)}</td>;
              })}
            </tr>
          ))}
        </tbody>
      </table>

      <h3>Audio: measured from the recording</h3>
      {audio ? (
        <>
          <table>
            <thead>
              <tr>
                <th scope="col">Measure</th>
                <th scope="col">Caller</th>
                <th scope="col">Agent</th>
              </tr>
            </thead>
            <tbody>
              {AUDIO.map(([label, measure]) => (
                <tr key={label}>
                  <th scope="row">{label}</th>
                  <td>{audioCell(audio.caller, measure)}</td>
                  <td>{audioCell(audio.agent, measure)}</td>
                </tr>
              ))}
            </tbody>
          </table>
          {noSignal ? (
            <p>Long silence and talk-over are unavailable: a channel has no signal.</p>
          ) : (
            <>
              <p>
                {audio.long_silences.length
                  ? `${plural(audio.long_silences.length, "long silence")} (5 s or more), ${String(audio.long_silence_s)} s in all: at ${audio.long_silences.map((s) => clock(s.t)).join(", ")}`
                  : "No long silences (5 s or more)."}
              </p>
              <p>
                {audio.talk_over_count
                  ? `${plural(audio.talk_over_count, "talk-over")} (1 s or more), ${String(audio.talk_over_s)} s in all.`
                  : "No talk-over (1 s or more)."}
              </p>
            </>
          )}
        </>
      ) : (
        <p>Audio measures are unavailable for this call.</p>
      )}
    </section>
  );
}
