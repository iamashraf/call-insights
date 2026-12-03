import { useCallback, useEffect, useState } from "react";
import { Link } from "react-router";
import { api, type CallItem } from "../api";
import { InProgress, SentimentChip, ToneTag } from "../components/Chips";
import { clock, sourceName, useTitle, when } from "../format";
import styles from "../styles.module.css";
import { useLatest } from "../useLatest";
import { useLive } from "../useLive";

const STATUS = { in_progress: null, processing: "Analyzing…", ready: "-", failed: "Analysis failed" };

export default function CallsList() {
  const [calls, setCalls] = useState<CallItem[] | null>(null);
  const [error, setError] = useState("");
  useTitle("Calls");

  const latest = useLatest();
  const load = useCallback(
    (auto: boolean) => {
      latest(
        api.calls(100, auto),
        (found) => {
          setError("");
          setCalls(found);
        },
        () => {
          setError("Could not load calls.");
        },
      );
    },
    [latest],
  );
  useEffect(() => {
    load(false);
  }, [load]);
  // Only events that change a row.
  useLive(
    (event) => {
      if (!["utterance", "turn_scored", "summary_updated"].includes(event.type)) load(true);
    },
    () => {
      load(true);
    },
  );

  return (
    <>
      <h1>Calls</h1>
      {error && <p role="alert">{error}</p>}
      {calls?.length === 0 && <p>No calls yet. Run a scenario or dial in with a softphone.</p>}
      {!!calls?.length && (
        <div className={styles.scroll}>
          <table>
            <caption className={styles.hidden}>Calls, newest first</caption>
            <thead>
              <tr>
                {["Time", "Source", "Duration", "Outcome", "Sentiment", "Caller tone", "Summary"].map((h) => (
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
                  <td>
                    <SentimentChip value={c.overall_sentiment} />
                  </td>
                  <td>
                    <ToneTag tone={c.dominant_tone} />
                  </td>
                  <td>{c.summary_short}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </>
  );
}
