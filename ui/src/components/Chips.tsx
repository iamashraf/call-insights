import { toneColor } from "../format";
import styles from "../styles.module.css";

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
