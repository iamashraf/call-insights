// Shared by the finished call and the call in progress. All text from the api renders as plain text.
import { useRef } from "react";
import { api, type CallDetail, type Insights } from "../api";
import { clock, sourceName, when } from "../format";
import styles from "../styles.module.css";
import { InProgress, SentimentChip, ToneTag } from "./Chips";
import QualityPanel from "./QualityPanel";
import Timeline from "./Timeline";

export function TonePanel({ insights }: { insights: Insights }) {
  return (
    <section className={styles.card} aria-labelledby="tone">
      <h2 id="tone">Caller tone</h2>
      <ul className={styles.bars}>
        {Object.entries(insights.caller_tone.distribution).map(([tone, share]) => (
          <li key={tone}>
            <ToneTag tone={tone} />
            <progress max={1} value={share} aria-label={`${tone} share`} />
            <span>{Math.round(share * 100)}%</span>
          </li>
        ))}
      </ul>
      <h3>Tone and words disagree</h3>
      {insights.tone_text_mismatches.length === 0 ? (
        <p>No mismatches.</p>
      ) : (
        <ul>
          {insights.tone_text_mismatches.map((m) => (
            <li key={m.t}>
              {clock(m.t)} “{m.text}” words {m.text_label}, tone {m.tone}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

/** Facts and status line, shared with CallReport. */
export function CallHeader({ detail }: { detail: CallDetail }) {
  const { call, insights } = detail;
  const running = call.status === "in_progress";
  return (
    <>
      <dl className={styles.facts}>
        <div>
          <dt>Source</dt>
          <dd>{sourceName(call.source)}</dd>
        </div>
        <div>
          <dt>Started</dt>
          <dd>{when(call.started_at)}</dd>
        </div>
        <div>
          <dt>Caller</dt>
          <dd>{call.caller || "-"}</dd>
        </div>
        <div>
          <dt>Duration</dt>
          <dd>{clock(call.duration)}</dd>
        </div>
        <div>
          <dt>Outcome</dt>
          <dd>{insights?.outcome ?? call.outcome ?? "-"}</dd>
        </div>
      </dl>

      <p role="status">
        {running && <InProgress />}
        {call.status === "processing" && "Analyzing the recording…"}
        {call.status === "failed" && "Analysis failed. Showing what was heard during the call."}
      </p>
    </>
  );
}

export function seek(player: HTMLAudioElement | null, t: number) {
  if (!player) return;
  player.currentTime = t;
  player.play().catch(() => {});
}

export default function CallView({ detail }: { detail: CallDetail }) {
  const { call, insights } = detail;
  const audio = useRef<HTMLAudioElement>(null);
  const turns = insights ? insights.turns : detail.live_turns;
  const running = call.status === "in_progress";
  // Final results with an empty summary must not fall back to the running one.
  const summary = insights ? insights.summary || "-" : (detail.summary ?? "No summary yet.");

  return (
    <>
      <CallHeader detail={detail} />

      <section className={styles.card} aria-labelledby="summary">
        <h2 id="summary">{insights ? "Summary" : "Running summary"}</h2>
        <p aria-live="polite">{summary}</p>
        {insights && (
          <>
            <p>
              <strong>Reason:</strong> {insights.reason || "-"}
            </p>
            <h3>Next steps</h3>
            <ul>
              {insights.next_steps.map((step, i) => (
                <li key={i}>{step}</li>
              ))}
            </ul>
          </>
        )}
      </section>

      <Timeline turns={turns} moments={insights?.key_moments ?? []} />
      {insights && <TonePanel insights={insights} />}
      {!running && <QualityPanel quality={detail.quality} />}

      {!running && (
        <section className={styles.card} aria-labelledby="recording">
          <h2 id="recording">Recording</h2>
          {/* A recording that was not there yet is only asked for again by a new element. */}
          <audio key={call.status} ref={audio} controls preload="metadata" src={api.audioUrl(call.uuid)} aria-label="Call recording">
            Your browser cannot play audio.
          </audio>
        </section>
      )}

      <section className={styles.card} aria-labelledby="transcript">
        <h2 id="transcript">Transcript</h2>
        <ol className={styles.transcript} aria-live={running ? "polite" : "off"}>
          {turns.map((turn, i) => (
            <li key={i} className={turn.speaker === "caller" ? styles.caller : styles.agent}>
              <div>
                <strong>{turn.speaker === "caller" ? "Caller" : "Agent"}</strong> {clock(turn.t)}{" "}
                <SentimentChip value={turn.sentiment} /> <ToneTag tone={turn.tone} />
              </div>
              <p>{turn.text}</p>
              {!running && (
                <button type="button" onClick={() => { seek(audio.current, turn.t); }}>
                  Play from {clock(turn.t)}
                </button>
              )}
            </li>
          ))}
        </ol>
        {turns.length === 0 && <p>Nothing transcribed yet.</p>}
      </section>
    </>
  );
}
