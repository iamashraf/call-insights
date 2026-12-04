import { lazy, Suspense, useEffect, useState } from "react";
import { NavLink, Route, Routes } from "react-router";
import { api, setLoggedOutHandler } from "./api";
import styles from "./styles.module.css";
import Login from "./views/Login";
import NotFound from "./views/NotFound";
import Scenarios from "./views/Scenarios";

// Pages with charts load the chart library only when they are opened.
const CallPage = lazy(() => import("./views/CallPage"));
const Dashboard = lazy(() => import("./views/Dashboard"));

export function App() {
  const [loggedIn, setLoggedIn] = useState<boolean | null>(null);
  const [logoutError, setLogoutError] = useState("");

  useEffect(() => {
    setLoggedOutHandler(() => {
      setLoggedIn(false);
    });
    api.session().then(
      () => {
        setLoggedIn(true);
      },
      () => {
        setLoggedIn(false);
      },
    );
  }, []);

  if (loggedIn === null) return <p>Loading…</p>;
  if (!loggedIn) return <Login onLogin={() => { setLoggedIn(true); }} />;

  const logout = () => {
    setLogoutError("");
    api.logout().then(
      () => {
        setLoggedIn(false);
      },
      () => {
        setLogoutError("Could not log out. You are still logged in.");
      },
    );
  };

  return (
    <>
      <a className={styles.skip} href="#content">
        Skip to content
      </a>
      <header className={styles.header}>
        <nav aria-label="Main">
          <NavLink to="/" end>
            Overview
          </NavLink>
          <NavLink to="/scenarios">Scenarios</NavLink>
        </nav>
        <button type="button" onClick={logout}>
          Log out
        </button>
      </header>
      {logoutError && <p role="alert">{logoutError}</p>}
      <main id="content" className={styles.main}>
        <Suspense fallback={<p>Loading…</p>}>
          <Routes>
            <Route path="/" element={<Dashboard />} />
            <Route path="/calls/:uuid" element={<CallPage />} />
            <Route path="/live/:uuid" element={<CallPage live />} />
            <Route path="/scenarios" element={<Scenarios />} />
            <Route path="*" element={<NotFound />} />
          </Routes>
        </Suspense>
      </main>
    </>
  );
}
