// Each finding is a button that selects its quoted lines. The evidence kind shows as words and a border
// style, never as colour alone. A matching quote shows the words were said, not that they prove the finding.
import type { Findings as FindingsData, Insights, Quote, StepName } from "../api";
import { clock, label } from "../format";
import styles from "../styles.module.css";
import { Verdict } from "./Chips";

type Evidence = FindingsData["outcome"]["evidence"];
const EVIDENCE = new Map<Evidence, [string, string | undefined]>([
  ["quoted", ["Quoted from the call", styles.quoted]],
  ["unsupported", ["No supporting line found", styles.unsupported]],
  ["no_line", ["No line shows this", styles.unsupported]],
  ["not_found", ["Not found", styles.absent]],
  ["not_applicable", ["Not applicable", styles.absent]],
  ["failed", ["Step failed", styles.failed]],
]);

// The labels of insights/analysis.py SCORECARD; an id not listed there reads as itself.
const SCORECARD = new Map([
  ["identity_checked", "Identity checked"],
  ["problem_confirmed", "Problem confirmed"],
  ["next_step_given", "Clear next step given"],
  ["empathy_shown", "Empathy shown"],
]);

// A failed list step leaves its list empty: one row stands for it.
const FAILED = { evidence: "failed" as const, quotes: [] as Quote[] };

export type Finding = { evidence: Evidence; quotes: Quote[] };
type Props = {
  findings: FindingsData;
  judge: Insights["judge"];
  selected: string | null; // the key of the selected row
  onSelect: (key: string, step: StepName, finding: Finding) => void;
};

export default function Findings({ findings, judge, selected, onSelect }: Props) {
  // target: what the judge calls this row; a failed list row has none.
  const item = (key: string, step: StepName, name: string, value: string, f: Finding, target?: string) => {
    const [words, kind] = EVIDENCE.get(f.evidence) ?? [f.evidence, undefined];
    return (
      <li key={key}>
        <button
          type="button"
          className={`${styles.finding} ${kind ?? ""}`}
          aria-pressed={selected === key}
          onClick={() => { onSelect(key, step, f); }}
        >
          <strong>{name}:</strong> {value}
          <span className={styles.evidence}>{words}</span>
        </button>
        {target && <Verdict judge={judge} target={target} />}
      </li>
    );
  };
  const { reason, outcome } = findings;
  const unknown = "Unknown";
  const failed = new Set(findings.failed_steps);
  return (
    <section className={styles.card} aria-labelledby="findings">
      <h2 id="findings">Findings</h2>
      <p className={styles.note}>Select a finding to see its lines in the transcript and how the model decided.</p>
      <ul className={styles.findings}>
        {item("reason", "reason", "Reason", reason.category ? `${label(reason.category)}. ${reason.text}` : unknown, reason, "reason")}
        {item("outcome", "outcome", "Outcome", outcome.value ? label(outcome.value) : unknown, outcome, "outcome")}
        {findings.next_steps.map((f, i) =>
          item(`step-${String(i)}`, "next_steps", "Next step", f.text, f, `next_step:${String(i)}`),
        )}
        {failed.has("next_steps") && item("steps-failed", "next_steps", "Next steps", unknown, FAILED)}
        {findings.key_moments.map((f, i) =>
          item(`moment-${String(i)}`, "key_moments", "Key moment", `${clock(f.t)} ${f.type}: ${f.note}`, f, `key_moment:${String(i)}`),
        )}
        {failed.has("key_moments") && item("moments-failed", "key_moments", "Key moments", unknown, FAILED)}
        {findings.scorecard.map((f, i) =>
          item(`score-${String(i)}`, "scorecard", SCORECARD.get(f.item) ?? label(f.item), f.answer ? label(f.answer) : unknown, f, `scorecard:${String(i)}`),
        )}
      </ul>
    </section>
  );
}

/** Results from before findings existed: plain text, nothing to select. */
export function OldFindings({ insights }: { insights: Insights }) {
  return (
    <section className={styles.card} aria-labelledby="findings">
      <h2 id="findings">Findings</h2>
      <p>Not categorised (analysed before this change)</p>
      <p>
        <strong>Reason:</strong> {insights.reason || "-"}
      </p>
      <p>
        <strong>Outcome:</strong> {insights.outcome ?? "-"}
      </p>
      <h3>Next steps</h3>
      <ul>
        {insights.next_steps.map((step, i) => (
          <li key={i}>{step}</li>
        ))}
      </ul>
    </section>
  );
}
