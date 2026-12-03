import { useState, type SyntheticEvent } from "react";
import { api, ApiError } from "../api";
import { useTitle } from "../format";
import styles from "../styles.module.css";

export default function Login({ onLogin }: { onLogin: () => void }) {
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");
  useTitle("Log in");

  const submit = (event: SyntheticEvent) => {
    event.preventDefault();
    api.login(password).then(onLogin, (reason: unknown) => {
      const status = reason instanceof ApiError ? reason.status : 0;
      setError(
        status === 429
          ? "Too many attempts. Wait a minute and try again."
          : status === 401
            ? "Wrong password."
            : "Could not log in.",
      );
    });
  };

  return (
    <main className={styles.main}>
      <h1>Call Insights</h1>
      <form className={styles.card} onSubmit={submit}>
        <label htmlFor="password">Password</label>
        <input
          id="password"
          type="password"
          autoComplete="current-password"
          required
          maxLength={256}
          value={password}
          onChange={(e) => { setPassword(e.target.value); }}
        />
        <button type="submit">Log in</button>
        {error && <p role="alert">{error}</p>}
      </form>
    </main>
  );
}
