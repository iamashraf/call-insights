// A finished call with results: findings on the left, transcript and player on the right.
// All text from the api renders as plain text.
import { useMemo, useRef, useState } from "react";
import type { CallDetail, Insights, Quote, StepName, TraceResponse } from "../api";
import { label } from "../format";
import styles from "../styles.module.css";
import { CallHeader, seek, TonePanel } from "./CallView";
import { Verdict } from "./Chips";
import Findings, { type Finding, OldFindings } from "./Findings";
import HowItDecided, { FailedTrace } from "./HowItDecided";
import QualityPanel from "./QualityPanel";
import Timeline from "./Timeline";
import TranscriptPane, { turnId } from "./TranscriptPane";

// results: the insights it was made on, so a rerun with other results drops it.
export type Selected = { key: string; step: StepName; quotes: Quote[]; quoted: boolean; results: string } | null;

/** trace: null while loading, "error" when it could not be loaded. */
type Props = { detail: CallDetail; insights: Insights; trace: TraceResponse | "error" | null };

function Decided({ step, trace, turns }: { step: StepName; trace: Props["trace"]; turns: Insights["turns"] }) {
  let body;
  if (trace === null) body = <p>Loading the trace…</p>;
  else if (trace === "error") body = <p>The trace could not be loaded.</p>;
  else if (!trace.trace) body = <p>No trace for this analysis.</p>;
  // The judge reviews every step in one request, so its record belongs to each.
  else body = <HowItDecided records={trace.trace.records.filter((r) => r.step === step || r.step === "judge")} turns={turns} />;
  return (
    <section className={styles.card} aria-labelledby="how">
      <h2 id="how">How it decided</h2>
      <p>Step: {label(step)}</p>
      {body}
    </section>
  );
}

export default function CallReport({ detail, insights, trace }: Props) {
  const [chosen, setChosen] = useState<Selected>(null);
  // Every fetch brings new objects; only different content counts as new results.
  // The judge reports later: its block and the review reason it may add are not new results.
  const results = useMemo(
    () => JSON.stringify(insights, (key, value: unknown) => (key === "judge" || key === "needs_review" ? undefined : value)),
    [insights],
  );
  const selected = chosen?.results === results ? chosen : null;
  const audio = useRef<HTMLAudioElement>(null);
  const { findings, turns, judge } = insights;
  const failed = trace !== null && trace !== "error" ? trace.failed_trace : null;
  // Done here, not in an effect: a refetch must not replay the audio.
  const select = (key: string, step: StepName, { evidence, quotes }: Finding) => {
    setChosen({ key, step, quotes, quoted: evidence === "quoted", results });
    // quote.turn is an index into turns; one outside them is skipped.
    const first = quotes.map((q) => q.turn).filter((i) => i >= 0 && i < turns.length).sort((a, b) => a - b)[0];
    const turn = first === undefined ? undefined : turns.at(first);
    if (first === undefined || !turn) return;
    document.getElementById(turnId(first))?.scrollIntoView({ block: "nearest" });
    seek(audio.current, turn.t);
  };
  const summary = insights.summary || (findings?.failed_steps.includes("summary") ? "The summary step failed." : "-");

  return (
    <>
      <CallHeader detail={detail} />
      <div className={styles.report}>
        <div>
          {failed && <FailedTrace trace={failed} latest />}
          <section className={styles.card} aria-labelledby="summary">
            <h2 id="summary">The model's summary</h2>
            <p>{summary}</p>
            <Verdict judge={judge} target="summary" />
            {judge && (
              <p className={styles.note}>
                {judge.status === "failed" ? "Judge failed" : "Verdicts by judge model"}: {judge.model}
              </p>
            )}
          </section>
          {findings ? (
            <Findings findings={findings} judge={judge} selected={selected?.key ?? null} onSelect={select} />
          ) : (
            <OldFindings insights={insights} />
          )}
          {findings && selected && <Decided step={selected.step} trace={trace} turns={turns} />}
          <Timeline turns={turns} moments={insights.key_moments} listMoments={!findings}>
            <Verdict judge={judge} target="trajectory">
              Caller mood trend: {label(insights.caller_sentiment.trajectory)}.
            </Verdict>
          </Timeline>
          <TonePanel insights={insights} />
          <QualityPanel quality={detail.quality} />
        </div>
        <TranscriptPane
          uuid={detail.call.uuid}
          turns={turns}
          highlighted={new Set(selected?.quotes.map((q) => q.turn))}
          quoted={selected?.quoted ?? false}
          audioRef={audio}
        />
      </div>
    </>
  );
}
