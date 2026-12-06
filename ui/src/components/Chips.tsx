import type { ReactNode } from "react";
import type { Judge } from "../api";
import { toneColor } from "../format";
import styles from "../styles.module.css";

const VERDICTS = {
  agree: ["Judge agrees", styles.positive],
  disagree: ["Judge disagrees", styles.negative],
  unsure: ["Judge unsure", styles.neutral],
} as const;

/** The judge's verdict on one target, or nothing. children: what was judged, when it is not shown nearby. */
export function Verdict({ judge, target, children }: { judge: Judge | undefined; target: string; children?: ReactNode }) {
  const found = judge?.status === "ok" ? judge.verdicts.find((v) => v.target === target) : undefined;
  if (!found) return null;
  const [words, style] = VERDICTS[found.verdict];
  return (
    <p className={styles.note}>
      {children} <span className={`${styles.chip} ${style}`}>{words}</span>
      {found.verdict !== "agree" && ` ${found.why}`}
    </p>
  );
}

export function SentimentChip({ value }: { value: number | null }) {
  if (value === null) return null;
  const [name, style] =
    value > 0.2
      ? ["Positive", styles.positive]
      : value < -0.2
        ? ["Negative", styles.negative]
        : ["Neutral", styles.neutral];
  return (
    <span className={`${styles.chip} ${style}`} title={`Sentiment ${value.toFixed(2)}`}>
      {name}
    </span>
  );
}

export function ToneTag({ tone }: { tone: string | null }) {
  if (!tone) return null;
  return (
    <span className={styles.tone}>
      <span className={styles.dot} style={{ background: toneColor(tone) }} aria-hidden="true" />
      {tone}
    </span>
  );
}

export function InProgress() {
  return <span className={`${styles.chip} ${styles.inProgress}`}>In progress</span>;
}
