import { useCallback, useEffect, useState, type ReactNode } from "react";
import { Link, useSearchParams } from "react-router";
import { Bar, BarChart, CartesianGrid, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { api, type CallFilter, type Dashboard as Numbers } from "../api";
import { label, useTitle } from "../format";
import styles from "../styles.module.css";
import { useLatest } from "../useLatest";
import CallsList from "./CallsList";

/** The filter lives in the address, so Back works and a filtered view can be linked. Other parameters are ignored. */
function readFilter(params: URLSearchParams): CallFilter {
  const texts = ["reason", "outcome", "day", "scorecard_missed"].flatMap((key) => {
    const value = params.get(key);
    return value ? [[key, value]] : [];
  });
  return {
    ...(params.get("needs_review") === "true" && { needs_review: true }),
    ...(Object.fromEntries(texts) as Omit<CallFilter, "needs_review">),
  };
}

const toQuery = (filter: CallFilter) =>
  new URLSearchParams(Object.entries(filter).map(([key, value]) => [key, String(value)])).toString();

const callCount = (n: number) => `${n} ${n === 1 ? "call" : "calls"}`;
const unsupported = (n: number) => (n ? `, ${n} unsupported` : "");
const total = (rows: { unsupported: number }[]) => rows.reduce((sum, row) => sum + row.unsupported, 0);
const notCategorised = (n: number) => `${n} not categorised (analysed before this change)`;

function describe(filter: CallFilter, data: Numbers | null): string {
  const parts = [
    filter.needs_review && "Needs review",
    filter.reason && `Reason: ${label(filter.reason)}`,
    filter.outcome && `Outcome: ${label(filter.outcome)}`,
    filter.day && `Day: ${filter.day} (UTC)`,
    filter.scorecard_missed &&
      `Scorecard missed: ${data?.scorecard.find((s) => s.item === filter.scorecard_missed)?.label ?? filter.scorecard_missed}`,
  ].filter(Boolean);
  return parts.length ? `Showing: ${parts.join(", ")}` : "Showing all calls.";
}

type Point = { name: string; value: number | null; text: string; filter: CallFilter };
type Pick = { pressed: (filter: CallFilter) => boolean; toggle: (filter: CallFilter) => void };

type ChartProps = Pick & {
  id: string;
  title: string;
  series: string;
  points: Point[];
  notes: string[];
  children: ReactNode;
};

/** The drawing is for the eye and the mouse; the buttons under it carry the same values and filters. */
function Chart({ id, title, points, notes, pressed, toggle, children }: Omit<ChartProps, "series">) {
  return (
    <section className={styles.card} aria-labelledby={id}>
      <h2 id={id}>{title}</h2>
      {points.length === 0 ? (
        <p>Nothing to chart yet.</p>
      ) : (
        <>
          <div aria-hidden="true">
            <ResponsiveContainer width="100%" height={220} initialDimension={{ width: 500, height: 220 }}>
              {children}
            </ResponsiveContainer>
          </div>
          <ul className={styles.picks}>
            {points.map((p) => (
              <li key={p.text}>
                <button type="button" aria-pressed={pressed(p.filter)} onClick={() => { toggle(p.filter); }}>
                  {p.text}
                </button>
              </li>
            ))}
          </ul>
        </>
      )}
      {notes.map((note) => (
        <p key={note} className={styles.note}>
          {note}
        </p>
      ))}
    </section>
  );
}

function Bars({ series, max, ...chart }: Omit<ChartProps, "children"> & { max?: number }) {
  return (
    <Chart {...chart}>
      <BarChart data={chart.points} layout="vertical" accessibilityLayer={false}>
        <CartesianGrid strokeDasharray="3 3" />
        <XAxis type="number" domain={[0, max ?? "auto"]} allowDecimals={false} />
        <YAxis type="category" dataKey="name" width={140} />
        <Tooltip />
        <Bar
          name={series}
          dataKey="value"
          fill="#3d5a99"
          isAnimationActive={false}
          onClick={(_, index) => {
            const point = chart.points.at(index);
            if (point) chart.toggle(point.filter);
          }}
        />
      </BarChart>
    </Chart>
  );
}

function Charts({ data, ...pick }: Pick & { data: Numbers }) {
  const reasons = data.reasons.map((r) => ({
    name: label(r.key),
    value: r.count,
    text: `${label(r.key)}, ${callCount(r.count)}${unsupported(r.unsupported)}`,
    filter: { reason: r.key },
  }));
  const outcomes = data.outcomes.map((o) => ({
    name: label(o.key),
    value: o.count,
    text: `${label(o.key)}, ${callCount(o.count)}${unsupported(o.unsupported)}`,
    filter: { outcome: o.key },
  }));
  // Days are UTC dates from the api, shown as sent so that no time zone can move them.
  const days = data.sentiment_by_day.map((d) => ({
    name: d.day,
    value: d.average,
    text: `${d.day}, ${callCount(d.calls)}, average ${d.average.toFixed(2)}`,
    filter: { day: d.day },
  }));
  const scorecard = data.scorecard.map((s) => {
    const rate = s.rate === null ? null : Math.round(s.rate * 100);
    return {
      name: s.label,
      value: rate,
      text: `${s.label}, ${rate === null ? "no rate" : `${rate}% passed`}, ${s.missed} missed${unsupported(s.unsupported)}`,
      filter: { scorecard_missed: s.item },
    };
  });

  return (
    <div className={styles.charts}>
      <Bars
        {...pick}
        id="reasons"
        title="Why people call"
        series="Calls"
        points={reasons}
        notes={[
          `${total(data.reasons)} unsupported`,
          notCategorised(data.not_categorised),
          "Calls whose reason step failed are left out.",
        ]}
      />
      <Bars
        {...pick}
        id="outcomes"
        title="How calls ended"
        series="Calls"
        points={outcomes}
        notes={[`${total(data.outcomes)} unsupported`, `${data.unknown_outcomes} unknown (step failed)`]}
      />
      <Chart {...pick} id="sentiment" title="Sentiment over time" points={days} notes={[notCategorised(data.not_categorised)]}>
        <LineChart
          data={days}
          margin={{ top: 8, right: 16, bottom: 0, left: -16 }}
          accessibilityLayer={false}
          onClick={({ activeLabel }) => {
            if (activeLabel !== undefined) pick.toggle({ day: String(activeLabel) });
          }}
        >
          <CartesianGrid strokeDasharray="3 3" />
          <XAxis dataKey="name" />
          <YAxis domain={[-1, 1]} ticks={[-1, -0.5, 0, 0.5, 1]} />
          <Tooltip />
          <Line name="Average sentiment" dataKey="value" stroke="#1a1a1a" isAnimationActive={false} />
        </LineChart>
      </Chart>
      <Bars
        {...pick}
        id="scorecard"
        title="Scorecard pass rate"
        series="Passed %"
        max={100}
        points={scorecard}
        notes={[
          `${total(data.scorecard)} unsupported`,
          notCategorised(data.not_categorised),
          "Not applicable and failed answers are left out of the rate. A button lists the calls that missed the item.",
        ]}
      />
    </div>
  );
}

export default function Dashboard() {
  const [data, setData] = useState<Numbers | null>(null);
  const [error, setError] = useState("");
  const [params, setParams] = useSearchParams();
  useTitle("Overview");

  const latest = useLatest();
  const load = useCallback(
    (auto: boolean) => {
      latest(
        api.dashboard(auto),
        (numbers) => {
          setError("");
          setData(numbers);
        },
        () => {
          setError("Could not load the overview.");
        },
      );
    },
    [latest],
  );
  useEffect(() => {
    load(false);
  }, [load]);

  const filter = readFilter(params);
  const query = toQuery(filter);
  const show = (next: CallFilter) => {
    if (toQuery(next) !== query) setParams(toQuery(next));
  };
  const pick: Pick = {
    pressed: (f) => toQuery(f) === query,
    toggle: (f) => {
      show(toQuery(f) === query ? {} : f);
    },
  };
  const empty = data?.calls === 0;
  const resolved: CallFilter = { outcome: "resolved" };
  const review: CallFilter = { needs_review: true };

  return (
    <>
      <h1>Overview</h1>
      {error && <p role="alert">{error}</p>}
      {!data && !error && <p>Loading…</p>}
      {empty && (
        <>
          <p>No calls yet.</p>
          <p>
            <Link to="/scenarios">Run a scenario</Link>
          </p>
        </>
      )}
      {data && !empty && (
        <>
          {/* No filter selects by sentiment, so that count, like the total, shows every call. */}
          <div className={styles.counts}>
            <button type="button" onClick={() => { show({}); }}>
              <b>{data.calls}</b> {data.calls === 1 ? "call" : "calls"}
            </button>
            <button type="button" aria-pressed={pick.pressed(review)} onClick={() => { pick.toggle(review); }}>
              <b>{data.needs_review}</b> need review
            </button>
            <button type="button" aria-pressed={pick.pressed(resolved)} onClick={() => { pick.toggle(resolved); }}>
              <b>{data.resolved_share === null ? "-" : `${Math.round(data.resolved_share * 100)}%`}</b> resolved
            </button>
            <button type="button" onClick={() => { show({}); }}>
              <b>{data.average_sentiment?.toFixed(2) ?? "-"}</b> average sentiment
            </button>
          </div>
          <p className={styles.note}>
            Resolved share is of {data.outcomes_known} with a known outcome. Average sentiment is of {data.sentiment_calls}{" "}
            analysed since this change.
          </p>
          <Charts data={data} {...pick} />
        </>
      )}
      {!empty && (data || query) && (
        <p>
          <span role="status">{describe(filter, data)}</span>{" "}
          {query && (
            <button type="button" onClick={() => { show({}); }}>
              Clear
            </button>
          )}
        </p>
      )}
      <CallsList filter={filter} hidden={empty} onChange={() => { load(true); }} />
    </>
  );
}
