import type { ReactNode } from "react";
import { CartesianGrid, Legend, Line, LineChart, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import type { Insights, Turn } from "../api";
import { clock, TONE_COLORS, toneColor } from "../format";
import styles from "../styles.module.css";
import { ToneTag } from "./Chips";

type Point = { t: number; caller: number | null; agent: number | null; tone: string | null };

function ToneDot({ cx, cy, payload, index }: { cx?: number; cy?: number; payload?: Point; index?: number }) {
  if (cx === undefined || cy === undefined || !payload || payload.caller === null) return <g key={index} />;
  return <circle key={index} cx={cx} cy={cy} r={5} fill={toneColor(payload.tone)} />;
}

// listMoments false: the moments are listed elsewhere (as findings), so only the chart marks them.
type Props = {
  turns: Omit<Turn, "turn_id">[];
  moments: Insights["key_moments"];
  listMoments?: boolean;
  children?: ReactNode; // shown under the heading
};

export default function Timeline({ turns, moments, listMoments = true, children }: Props) {
  const points: Point[] = turns
    .filter((t) => t.sentiment !== null)
    .map((t) => ({
      t: t.t,
      caller: t.speaker === "caller" ? t.sentiment : null,
      agent: t.speaker === "agent" ? t.sentiment : null,
      tone: t.tone,
    }));

  return (
    <section className={styles.card} aria-labelledby="timeline">
      <h2 id="timeline">Sentiment timeline</h2>
      {children}
      {points.length === 0 ? (
        <p>No scored turns yet.</p>
      ) : (
        <>
          {/* The transcript below carries the same values as text. */}
          <div role="img" aria-label="Chart of sentiment over time. Each value is also in the transcript.">
            <ResponsiveContainer width="100%" height={260} initialDimension={{ width: 600, height: 260 }}>
              <LineChart data={points} margin={{ top: 8, right: 16, bottom: 0, left: -16 }} accessibilityLayer={false}>
                <CartesianGrid strokeDasharray="3 3" />
                <XAxis dataKey="t" type="number" domain={[0, "dataMax"]} tickFormatter={clock} />
                <YAxis domain={[-1, 1]} ticks={[-1, -0.5, 0, 0.5, 1]} />
                <Tooltip labelFormatter={(t) => clock(Number(t))} />
                <Legend />
                {moments.map((m) => (
                  <ReferenceLine key={`${m.t}-${m.type}`} x={m.t} stroke="#b45309" strokeDasharray="4 2" />
                ))}
                <Line name="Caller" dataKey="caller" stroke="#1a1a1a" dot={ToneDot} connectNulls isAnimationActive={false} />
                <Line name="Agent" dataKey="agent" stroke="#9e9e9e" strokeDasharray="5 3" connectNulls isAnimationActive={false} />
              </LineChart>
            </ResponsiveContainer>
          </div>
          <p>
            Dot colour is the caller's tone:{" "}
            {[...TONE_COLORS.keys()].map((tone) => (
              <ToneTag key={tone} tone={tone} />
            ))}
          </p>
        </>
      )}
      {listMoments && moments.length > 0 && (
        <>
          <h3>Key moments</h3>
          <ul>
            {moments.map((m) => (
              <li key={`${m.t}-${m.type}`}>
                {clock(m.t)} {m.type}: {m.note}
              </li>
            ))}
          </ul>
        </>
      )}
    </section>
  );
}
