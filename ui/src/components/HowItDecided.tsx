// One step's trace records. Prompts and replies are untrusted model input and output: text only.
import type { Trace, TraceRecord } from "../api";
import { label } from "../format";
import styles from "../styles.module.css";

const tokens = (r: TraceRecord) =>
  r.prompt_tokens === null && r.reply_tokens === null
    ? "tokens not reported"
    : `${String(r.prompt_tokens ?? "?")} prompt tokens, ${String(r.reply_tokens ?? "?")} reply tokens`;

export default function HowItDecided({ records }: { records: TraceRecord[] }) {
  if (records.length === 0) return <p>No trace records for this step.</p>;
  return (
    <ol className={styles.records}>
      {records.map((r, i) => (
        <li key={i}>
          <h3>Attempt {r.attempt}</h3>
          <p>
            {label(r.step)}, {r.model}, {(r.duration_ms / 1000).toFixed(1)} s, {tokens(r)}
          </p>
          {r.quote_checks.length > 0 && (
            <ul>
              {r.quote_checks.map((c, j) => (
                <li key={j}>
                  Quote check, turn {c.turn}: “{c.words}” {c.ok ? "found in that turn" : "not found"}
                  {c.why && ` (${c.why})`}
                </li>
              ))}
            </ul>
          )}
          {r.error && (
            <p>
              <strong>Error:</strong> {r.error}
            </p>
          )}
          {(r.prompt || r.reply !== null) && (
            <details>
              <summary>Prompt and raw reply</summary>
              {r.prompt?.map((message, j) => (
                <pre key={j}>{Object.entries(message).map(([key, value]) => `${key}: ${value}`).join("\n")}</pre>
              ))}
              {r.reply !== null && <pre>reply: {r.reply}</pre>}
            </details>
          )}
        </li>
      ))}
    </ol>
  );
}

/** A failed analysis: the whole failed trace, every step it reached. */
export function FailedTrace({ trace, latest }: { trace: Trace; latest: boolean }) {
  return (
    <section className={styles.card} aria-labelledby="failed-trace">
      <h2 id="failed-trace">{latest ? "Why the latest analysis failed" : "Why the analysis failed"}</h2>
      {latest && <p>The results below are from the earlier analysis.</p>}
      <HowItDecided records={trace.records} />
    </section>
  );
}
