import { useCallback, useEffect, useRef, useState } from "react";
import { useLocation, useNavigate, useParams } from "react-router";
import { api, ApiError, UUID, type CallDetail, type LiveEvent, type TraceResponse } from "../api";
import CallReport from "../components/CallReport";
import CallView from "../components/CallView";
import { FailedTrace } from "../components/HowItDecided";
import { useTitle } from "../format";
import { applyEvent, blank, merge } from "../liveCall";
import { useLive } from "../useLive";
import NotFound from "./NotFound";

function Call({ uuid, live }: { uuid: string; live: boolean }) {
  const [detail, setDetail] = useState<CallDetail | null>(null);
  const [error, setError] = useState("");
  const [trace, setTrace] = useState<TraceResponse | "error" | null>(null);
  const traceRequest = useRef(0);
  const navigate = useNavigate();
  // Set when the page moved here by itself, so that load does not count as the user's.
  const arrived = (useLocation().state as { auto?: boolean } | null)?.auto === true;

  const load = useCallback((auto: boolean) => {
    api.call(uuid, auto).then(
      (fetched) => {
        setError("");
        setDetail((current) => merge(current, fetched));
        // Any finished call may have a trace or a failed one, also when analysed before findings existed.
        if (fetched.call.status === "ready" || fetched.call.status === "failed") {
          // Only the latest request counts: an older answer may arrive after it.
          const request = ++traceRequest.current;
          api.trace(uuid, auto).then(
            (answer) => { if (request === traceRequest.current) setTrace(answer); },
            () => { if (request === traceRequest.current) setTrace("error"); },
          );
        }
      },
      (reason: unknown) => {
        // A call that was just started is not known yet; its events fill the page.
        if (live && reason instanceof ApiError && reason.status === 404) return;
        setError("Could not load this call.");
      },
    );
  }, [uuid, live]);
  useEffect(() => {
    load(arrived);
  }, [load, arrived]);

  useLive((event: LiveEvent) => {
    if (event.call_uuid !== uuid) return;
    if (live) setDetail((current) => applyEvent(current ?? blank(uuid), event));
    const finished = event.type === "insights_ready" || event.type === "insights_failed";
    if (finished || (!live && event.type !== "utterance")) load(true);
  }, () => {
    load(true);
  });

  const status = detail?.call.status;
  useEffect(() => {
    // Final results are in: switch to the detail view.
    if (live && (status === "ready" || status === "failed")) void navigate(`/calls/${uuid}`, { replace: true, state: { auto: true } });
  }, [live, status, uuid, navigate]);

  // Without results the trace matters only when it explains a failure.
  const failedTrace = trace === "error" ? (status === "failed" ? trace : null) : (trace?.failed_trace ?? null);
  const title = status === "in_progress" ? "Call in progress" : "Call detail";
  useTitle(title);
  return (
    <>
      <h1>{title}</h1>
      {error && <p role="alert">{error}</p>}
      {detail?.insights ? (
        <CallReport detail={detail} insights={detail.insights} trace={trace} />
      ) : detail ? (
        <>
          <CallView detail={detail} />
          {failedTrace && <FailedTrace trace={failedTrace} latest={false} />}
        </>
      ) : (
        !error && <p>{live ? "Waiting for the call…" : "Loading…"}</p>
      )}
    </>
  );
}

export default function CallPage({ live = false }: { live?: boolean }) {
  const { uuid = "" } = useParams();
  // The id goes into request paths, so nothing but a uuid gets through.
  if (!UUID.test(uuid)) return <NotFound />;
  return <Call key={`${uuid}-${String(live)}`} uuid={uuid} live={live} />;
}
