import { useCallback, useEffect, useState } from "react";
import { Link } from "react-router";
import { api, type CallFilter, type CallItem } from "../api";
import { InProgress, SentimentChip, ToneTag } from "../components/Chips";
import { clock, label, sourceName, when } from "../format";
import styles from "../styles.module.css";
import { useLatest } from "../useLatest";
import { useLive } from "../useLive";

const STATUS = { in_progress: null, processing: "Analyzing…", ready: "-", failed: "Analysis failed" };

type Props = {
  filter: CallFilter;
  /** Draws nothing, but keeps listening for the first call. */
  hidden: boolean;
  /** Rows may have changed; this list owns the page's one live socket. */
  onChange: () => void;
};

export default function CallsList({ filter, hidden, onChange }: Props) {
  const query = JSON.stringify(filter);
  // Rows are kept with their filter, so those of the last one never show under the next.
  const [found, setFound] = useState<{ query: string; calls: CallItem[] } | null>(null);
  const [error, setError] = useState("");
  const calls = found?.query === query ? found.calls : null;

  const latest = useLatest();
  const load = useCallback(
    (auto: boolean) => {
      latest(
        api.calls(100, auto, JSON.parse(query) as CallFilter),
        (rows) => {
          setError("");
          setFound({ query, calls: rows });
        },
        () => {
          setError("Could not load calls.");
        },
      );
    },
    [latest, query],
  );
  useEffect(() => {
    load(false);
  }, [load]);
  // Only events that change a row.
  useLive(
    (event) => {
      if (["utterance", "turn_scored", "summary_updated"].includes(event.type)) return;
      load(true);
      onChange();
    },
    () => {
      load(true);
      onChange();
    },
  );

  if (hidden) return null;

  return (
    <>
      <h2>Calls</h2>
      {error && <p role="alert">{error}</p>}
      {!error && !calls && <p>Loading…</p>}
      {calls?.length === 0 && (
        <p>{query === "{}" ? "No calls yet. Run a scenario or dial in with a softphone." : "No calls match this filter."}</p>
      )}
      {!!calls?.length && (
        <div className={styles.scroll}>
          <table>
            <caption className={styles.hidden}>Calls, newest first</caption>
            <thead>
              <tr>
                {["Time", "Source", "Duration", "Outcome", "Reason", "Review", "Sentiment", "Caller tone", "Summary"].map((h) => (
                  <th key={h} scope="col">
                    {h}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {calls.map((c) => (
                <tr key={c.uuid}>
                  <td>
                    <Link to={`/${c.status === "in_progress" ? "live" : "calls"}/${encodeURIComponent(c.uuid)}`}>
                      {when(c.started_at)}
                    </Link>{" "}
                    {c.status === "in_progress" && <InProgress />}
                  </td>
                  <td>{sourceName(c.source)}</td>
                  <td>{clock(c.duration)}</td>
                  <td>{c.outcome ?? STATUS[c.status]}</td>
                  <td>{c.reason_category ? label(c.reason_category) : "-"}</td>
                  <td>{c.needs_review === null ? "-" : c.needs_review ? "Needs review" : "No"}</td>
                  <td>
                    <SentimentChip value={c.overall_sentiment} />
                  </td>
                  <td>
                    <ToneTag tone={c.dominant_tone} />
                  </td>
                  <td>{c.summary_short || "-"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </>
  );
}
