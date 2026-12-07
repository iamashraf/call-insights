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

export type Selected = { key: string; step: StepName; quotes: Quote[]; quoted: boolean; results: string } | null;

type Props = { detail: CallDetail; insights: Insights; trace: TraceResponse | "error" | null };

function Decided({ step, trace, turns }: { step: StepName; trace: Props["trace"]; turns: Insights["turns"] }) {
  let body;
  if (trace === null) body = <p>Loading the trace…</p>;
  else if (trace === "error") body = <p>The trace could not be loaded.</p>;
  else if (!trace.trace) body = <p>No trace for this analysis.</p>;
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
  const results = useMemo(
    () => JSON.stringify(insights, (key, value: unknown) => (key === "judge" || key === "needs_review" ? undefined : value)),
    [insights],
  );
  const selected = chosen?.results === results ? chosen : null;
  const audio = useRef<HTMLAudioElement>(null);
  const { findings, turns, judge } = insights;
  const failed = trace !== null && trace !== "error" ? trace.failed_trace : null;
  const select = (key: string, step: StepName, { evidence, quotes }: Finding) => {
    setChosen({ key, step, quotes, quoted: evidence === "quoted", results });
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
              <p className={styles.note} role="status">
                {judge.status === "pending"
                  ? "Judge is reviewing…"
                  : `${judge.status === "failed" ? "Judge failed" : "Verdicts by judge model"}: ${judge.model}`}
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
          <QualityPanel quality={detail.quality} source={detail.call.source} />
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
