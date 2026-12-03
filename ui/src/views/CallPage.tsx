import { useCallback, useEffect, useState } from "react";
import { useNavigate, useParams } from "react-router";
import { api, ApiError, UUID, type CallDetail, type LiveEvent } from "../api";
import CallView from "../components/CallView";
import { useTitle } from "../format";
import { applyEvent, blank, merge } from "../liveCall";
import { useLive } from "../useLive";
import NotFound from "./NotFound";

function Call({ uuid, live }: { uuid: string; live: boolean }) {
  const [detail, setDetail] = useState<CallDetail | null>(null);
  const [error, setError] = useState("");
  const navigate = useNavigate();

  const load = useCallback(() => {
    api.call(uuid).then(
      (fetched) => {
        setError("");
        setDetail((current) => merge(current, fetched));
      },
      (reason: unknown) => {
        // A call that was just started is not known yet; its events fill the page.
        if (live && reason instanceof ApiError && reason.status === 404) return;
        setError("Could not load this call.");
      },
    );
  }, [uuid, live]);
  useEffect(load, [load]);

  useLive((event: LiveEvent) => {
    if (event.call_uuid !== uuid) return;
    if (live) setDetail((current) => applyEvent(current ?? blank(uuid), event));
    const finished = event.type === "insights_ready" || event.type === "insights_failed";
    if (finished || (!live && event.type !== "utterance")) load();
  }, load);

  const status = detail?.call.status;
  useEffect(() => {
    // Final results are in: switch to the detail view.
    if (live && (status === "ready" || status === "failed")) void navigate(`/calls/${uuid}`, { replace: true });
  }, [live, status, uuid, navigate]);

  const title = status === "in_progress" ? "Call in progress" : "Call detail";
  useTitle(title);
  return (
    <>
      <h1>{title}</h1>
      {error && <p role="alert">{error}</p>}
      {detail ? <CallView detail={detail} /> : !error && <p>{live ? "Waiting for the call…" : "Loading…"}</p>}
    </>
  );
}

export default function CallPage({ live = false }: { live?: boolean }) {
  const { uuid = "" } = useParams();
  // The id goes into request paths, so nothing but a uuid gets through.
  if (!UUID.test(uuid)) return <NotFound />;
  return <Call key={`${uuid}-${String(live)}`} uuid={uuid} live={live} />;
}
