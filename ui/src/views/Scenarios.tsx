import { useCallback, useEffect, useState } from "react";
import { Link, useNavigate } from "react-router";
import { api, type CallDetail, type Scenario } from "../api";
import { useTitle } from "../format";
import styles from "../styles.module.css";
import { useLive } from "../useLive";

type Card = Scenario & { latest: CallDetail | null };

async function loadCards(): Promise<Card[]> {
  const scenarios = await api.scenarios();
  return Promise.all(
    scenarios.map(async (s) => {
      const [call] = await api.calls(1, `scenario:${s.id}`);
      return { ...s, latest: call ? await api.call(call.uuid) : null };
    }),
  );
}

function Actual({ card }: { card: Card }) {
  const { latest, expected } = card;
  if (!latest) return <p>Not run yet.</p>;
  const link = <Link to={`/calls/${encodeURIComponent(latest.call.uuid)}`}>Latest call</Link>;
  if (!latest.insights) return <p>{link}: no results yet.</p>;
  const { outcome, caller_sentiment } = latest.insights;
  const matches = outcome === expected.outcome && caller_sentiment.trajectory === expected.trajectory;
  return (
    <>
      <p>
        Actual: {outcome}, {caller_sentiment.trajectory}. {link}
      </p>
      <p className={matches ? styles.positive : styles.negative}>
        {matches ? "Matches expected" : "Differs from expected"}
      </p>
    </>
  );
}

export default function Scenarios() {
  const [cards, setCards] = useState<Card[] | null>(null);
  const [running, setRunning] = useState("");
  const [error, setError] = useState("");
  const navigate = useNavigate();
  useTitle("Scenarios");

  const load = useCallback(() => {
    loadCards().then(setCards, () => {
      setError("Could not load scenarios.");
    });
  }, []);
  useEffect(load, [load]);
  useLive((event) => {
    if (event.type === "insights_ready" || event.type === "insights_failed") load();
  });

  const run = (card: Card) => {
    setRunning(card.id);
    setError("");
    api.run(card.id).then(
      (uuid) => void navigate(`/live/${uuid}`),
      () => {
        setRunning("");
        setError(`Could not run ${card.title}.`);
      },
    );
  };

  return (
    <>
      <h1>Scenarios</h1>
      {error && <p role="alert">{error}</p>}
      <ul className={styles.grid}>
        {cards?.map((card) => (
          <li key={card.id} className={styles.card}>
            <h2>{card.title}</h2>
            <p>{card.description}</p>
            <p>
              Expected: {card.expected.outcome}, {card.expected.trajectory}
            </p>
            <Actual card={card} />
            <button type="button" disabled={running !== ""} onClick={() => { run(card); }} aria-label={`Run ${card.title}`}>
              {running === card.id ? "Starting…" : "Run"}
            </button>
          </li>
        ))}
      </ul>
    </>
  );
}
