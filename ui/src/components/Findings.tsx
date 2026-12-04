// Each finding is a button that selects its quoted lines. The evidence kind shows as words and a border
// style, never as colour alone. A matching quote shows the words were said, not that they prove the finding.
import type { Findings as FindingsData, Insights, Quote, StepName } from "../api";
import { clock, label } from "../format";
import styles from "../styles.module.css";

type Evidence = FindingsData["outcome"]["evidence"];
const EVIDENCE = new Map<Evidence, [string, string | undefined]>([
  ["quoted", ["Quoted from the call", styles.quoted]],
  ["unsupported", ["No supporting line found", styles.unsupported]],
  ["no_line", ["No line shows this", styles.unsupported]],
  ["not_found", ["Not found", styles.absent]],
  ["not_applicable", ["Not applicable", styles.absent]],
  ["failed", ["Step failed", styles.failed]],
]);

// A failed list step leaves its list empty: one row stands for it. Separate objects, so each has its own pressed state.
const failedRow = () => ({ evidence: "failed" as const, quotes: [] as Quote[] });
const FAILED_STEPS = failedRow();
const FAILED_MOMENTS = failedRow();

type Props = {
  findings: FindingsData;
  selected: Quote[] | null;
  onSelect: (step: StepName, quotes: Quote[]) => void;
};

export default function Findings({ findings, selected, onSelect }: Props) {
  const item = (key: string, step: StepName, name: string, value: string, f: { evidence: Evidence; quotes: Quote[] }) => {
    const [words, kind] = EVIDENCE.get(f.evidence) ?? [f.evidence, undefined];
    return (
      <li key={key}>
        <button
          type="button"
          className={`${styles.finding} ${kind ?? ""}`}
          aria-pressed={selected === f.quotes}
          onClick={() => { onSelect(step, f.quotes); }}
        >
          <strong>{name}:</strong> {value}
          <span className={styles.evidence}>{words}</span>
        </button>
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
        {item("reason", "reason", "Reason", reason.category ? `${label(reason.category)}. ${reason.text}` : unknown, reason)}
        {item("outcome", "outcome", "Outcome", outcome.value ? label(outcome.value) : unknown, outcome)}
        {findings.next_steps.map((f, i) => item(`step-${String(i)}`, "next_steps", "Next step", f.text, f))}
        {failed.has("next_steps") && item("steps-failed", "next_steps", "Next steps", unknown, FAILED_STEPS)}
        {findings.key_moments.map((f, i) =>
          item(`moment-${String(i)}`, "key_moments", "Key moment", `${clock(f.t)} ${f.type}: ${f.note}`, f),
        )}
        {failed.has("key_moments") && item("moments-failed", "key_moments", "Key moments", unknown, FAILED_MOMENTS)}
        {findings.scorecard.map((f, i) =>
          item(`score-${String(i)}`, "scorecard", label(f.item), f.answer ? label(f.answer) : unknown, f),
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
