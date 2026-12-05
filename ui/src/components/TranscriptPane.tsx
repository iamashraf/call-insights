// The finished call's transcript and player. Turns of the selected finding carry aria-current and a
// marker in words, not only a colour: "Quoted line" only when the quote checked out.
import { type RefObject, useState } from "react";
import { api, type Insights } from "../api";
import { clock } from "../format";
import styles from "../styles.module.css";
import { seek } from "./CallView";
import { SentimentChip, ToneTag } from "./Chips";

type Props = {
  uuid: string;
  turns: Insights["turns"];
  highlighted: Set<number>;
  quoted: boolean; // false: the model named these turns but its words are not in them
  audioRef: RefObject<HTMLAudioElement | null>;
};

export const turnId = (i: number) => `turn-${String(i)}`;

export default function TranscriptPane({ uuid, turns, highlighted, quoted, audioRef }: Props) {
  const [missing, setMissing] = useState(false);
  return (
    <section className={`${styles.card} ${styles.pane}`} aria-labelledby="transcript">
      <h2 id="transcript">Transcript</h2>
      <audio
        ref={audioRef}
        controls
        preload="metadata"
        src={api.audioUrl(uuid)}
        aria-label="Call recording"
        onError={() => { setMissing(true); }}
      >
        Your browser cannot play audio.
      </audio>
      {missing && <p role="status">The recording is not available.</p>}
      <ol className={styles.transcript}>
        {turns.map((turn, i) => (
          <li
            key={i}
            id={turnId(i)}
            className={turn.speaker === "caller" ? styles.caller : styles.agent}
            aria-current={highlighted.has(i) ? "true" : undefined}
            data-quoted={highlighted.has(i) ? String(quoted) : undefined}
          >
            {highlighted.has(i) && (
              <strong className={styles.marker}>{quoted ? "Quoted line" : "Line the model named (words not found)"}</strong>
            )}
            <div>
              <strong>{turn.speaker === "caller" ? "Caller" : "Agent"}</strong> {clock(turn.t)}{" "}
              <SentimentChip value={turn.sentiment} /> <ToneTag tone={turn.tone} />
            </div>
            <p>{turn.text}</p>
            <button type="button" onClick={() => { seek(audioRef.current, turn.t); }}>
              Play from {clock(turn.t)}
            </button>
          </li>
        ))}
      </ol>
      {turns.length === 0 && <p>Nothing transcribed.</p>}
    </section>
  );
}
