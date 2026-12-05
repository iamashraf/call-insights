import json
from typing import Any

import pytest

UUID = "0b6f9a52-1111-4222-8333-444455556666"


def detail(env: Any) -> Any:
    r = env.public.get(f"/api/calls/{env.UUID}")
    assert r.status_code == 200, r.text
    return r.json()


def utterance(env: Any, turn_id: object = 1, text: str = "hello") -> int:
    data = {"turn_id": turn_id, "speaker": "caller", "t": 1.5, "end": 2.5, "text": text}
    return int(env.event("utterance", data))


def test_lifecycle_from_events_to_ready(env: Any) -> None:
    env.login()
    env.start()
    assert utterance(env, text="card 4111111111111111 <script>x</script>") == 204
    scored = {"turn_id": 1, "sentiment": -0.5, "label": "negative", "tone": "angry", "tone_conf": 0.8}
    assert env.event("turn_scored", scored) == 204
    assert env.event("summary_updated", {"summary": "so far"}) == 204

    d = detail(env)
    assert d["call"] == {
        "uuid": env.UUID, "source": "softphone", "caller": "1000", "callee": "2000",
        "started_at": "2026-12-02T10:00:00Z", "duration": None, "status": "in_progress",
        "outcome": None, "overall_sentiment": None, "dominant_tone": None, "summary_short": None,
        "reason_category": None, "needs_review": None, "analysis_version": None,
    }  # fmt: skip
    assert d["insights"] is None and d["summary"] == "so far"
    assert d["live_turns"] == [
        {"turn_id": "1", "t": 1.5, "end": 2.5, "speaker": "caller",
         "text": "card [CARD] <script>x</script>", "sentiment": -0.5, "label": "negative",
         "tone": "angry", "tone_conf": 0.8}
    ]  # fmt: skip

    env.end()
    assert detail(env)["call"]["status"] == "processing"
    env.storage.put(f"{env.PREFIX}/insights.json", json.dumps({"summary": "final"}).encode())
    assert env.put() == 204
    assert env.event("insights_ready", {}) == 204
    d = detail(env)
    assert d["call"]["status"] == "ready" and d["call"]["duration"] == 60
    assert d["call"]["outcome"] == "resolved" and d["insights"] == {"summary": "final"}


def test_late_events_never_regress_a_finished_call(env: Any) -> None:
    env.login()
    env.start()
    assert env.put() == 204
    env.start()
    env.end()
    assert env.event("insights_failed", {"reason": "rerun"}) == 204
    assert detail(env)["call"]["status"] == "ready"


def test_failed_status_then_recovery(env: Any) -> None:
    env.login()
    env.start()
    env.end()
    env.event("insights_failed", {"reason": "bad llm output"})
    assert detail(env)["call"]["status"] == "failed"
    env.put()
    assert detail(env)["call"]["status"] == "ready"


def test_utterance_before_call_started_is_kept(env: Any) -> None:
    env.login()
    assert utterance(env, "a-1") == 204
    env.start()
    d = detail(env)
    assert d["call"]["source"] == "softphone" and len(d["live_turns"]) == 1


def test_put_for_unknown_call_is_filled_from_metadata(env: Any) -> None:
    env.login()
    meta = {
        "source": "scenario:billing-dispute", "caller": "1001", "callee": "5000",
        "started_at": "2026-12-02T09:00:00Z", "ended_at": "2026-12-02T09:02:00Z", "duration_s": 120,
    }  # fmt: skip
    env.storage.put(f"{env.PREFIX}/metadata.json", json.dumps(meta).encode())
    assert env.put() == 204
    call = detail(env)["call"]
    assert (call["source"], call["duration"], call["status"]) == ("scenario:billing-dispute", 120, "ready")
    assert detail(env)["insights"] is None  # no insights.json: not an error


def test_list_filters_orders_and_limits(env: Any) -> None:
    env.login()
    env.start()
    other = env.UUID.replace("0b6f9a52", "ffffffff")
    data = {"source": "scenario:x", "caller": "1", "callee": "2", "started_at": "2026-12-02T11:00:00+00:00"}
    env.event("call_started", data, uuid=other)

    def uuids(query: str = "") -> list[str]:
        return [c["uuid"] for c in env.public.get(f"/api/calls{query}").json()]

    assert uuids() == [other, env.UUID]
    assert uuids("?limit=1") == [other]
    assert uuids("?source=softphone") == [env.UUID]
    assert env.public.get("/api/calls?limit=100000").status_code == 422


def test_hostile_internal_input_is_rejected(env: Any) -> None:
    assert env.event("call_ended", {"ended_at": "x", "duration_s": -1}) == 422
    assert env.event("nonsense", {}) == 422
    assert env.event("insights_ready", {}, uuid="../../etc/passwd") == 422
    assert utterance(env, text="a" * 20_000) == 422
    other = env.UUID.replace("0b", "ff")
    for prefix in ("../..", "/etc", f"{env.PREFIX}/../..", f"2026/12/02/{other}"):
        assert env.put(storage_prefix=prefix) == 422, prefix
    assert env.put(outcome="great") == 422
    assert env.put(overall_sentiment=7) == 422


def test_redelivered_utterance_keeps_its_scores(env: Any) -> None:
    env.login()
    env.start()
    scored = {"turn_id": 1, "sentiment": -0.5, "label": "negative", "tone": "angry", "tone_conf": 0.8}
    assert utterance(env) == 204
    assert env.event("turn_scored", scored) == 204
    assert utterance(env) == 204
    assert detail(env)["live_turns"][0]["sentiment"] == -0.5
    # The same id with other words is another turn: the old scores do not belong to it.
    assert utterance(env, text="something else") == 204
    assert detail(env)["live_turns"][0]["sentiment"] is None


@pytest.mark.parametrize("peer", ["rec-controller", "tap-receiver", "insights-worker", "stranger"])
def test_each_internal_client_may_send_only_its_own(env: Any, peer: str) -> None:
    env.login()
    data: dict[str, dict[str, object]] = {
        "call_started": {"source": "softphone", "caller": "1", "callee": "2",
                         "started_at": "2026-12-02T10:00:00Z"},
        "call_ended": {"ended_at": "2026-12-02T10:01:00Z", "duration_s": 60},
        "utterance": {"turn_id": 1, "speaker": "caller", "t": 0, "end": 1, "text": "x"},
        "turn_scored": {"turn_id": 1, "sentiment": 0, "label": "n", "tone": "n", "tone_conf": 1},
        "summary_updated": {"summary": "x"},
        "insights_ready": {},
        "insights_failed": {"reason": "x"},
    }  # fmt: skip
    allowed = {
        "rec-controller": {"call_started", "call_ended"},
        "tap-receiver": {"utterance", "turn_scored", "summary_updated"},
        "insights-worker": {"insights_ready", "insights_failed"},
    }.get(peer, set())
    for type_, body in data.items():
        assert env.event(type_, body, peer=peer) == (204 if type_ in allowed else 403), type_
    assert env.put(peer=peer) == (204 if peer == "insights-worker" else 403)


def test_internal_requests_without_a_verified_name_are_refused(env: Any) -> None:
    body = {"type": "insights_ready", "call_uuid": env.UUID, "at": "2026-12-02T10:00:00Z", "data": {}}
    assert env.internal.post("/internal/events", json=body).status_code == 403


def test_unknown_or_malformed_uuid(env: Any) -> None:
    env.login()
    assert env.public.get(f"/api/calls/{env.UUID}").status_code == 404
    assert env.public.get(f"/api/calls/{env.UUID}/audio").status_code == 404
    assert env.public.get("/api/calls/not-a-uuid").status_code == 422


def test_audio_streams_with_ranges(env: Any) -> None:
    env.login()
    env.start()
    env.storage.put(f"{env.PREFIX}/baseline-stereo.wav", bytes(range(100)))
    url = f"/api/calls/{env.UUID}/audio"
    assert env.public.get(url).status_code == 404  # still in progress
    env.end()

    r = env.public.get(url)
    assert r.status_code == 200 and r.content == bytes(range(100))
    assert r.headers["content-type"] == "audio/wav" and r.headers["accept-ranges"] == "bytes"
    r = env.public.get(url, headers={"Range": "bytes=10-19"})
    assert r.status_code == 206 and r.content == bytes(range(10, 20))
    assert r.headers["content-range"] == "bytes 10-19/100"
    assert env.public.get(url, headers={"Range": "bytes=500-"}).status_code == 416


@pytest.mark.parametrize("finish", ["insights_ready", "insights_failed"])
def test_audio_falls_back_to_tap_file_only_once_processing_is_over(env: Any, finish: str) -> None:
    env.login()
    env.start()
    env.end()
    env.storage.put(f"{env.PREFIX}/tap-stereo.wav", b"tap")
    url = f"/api/calls/{env.UUID}/audio"
    assert env.public.get(url).status_code == 404  # the tap file may still be being written
    env.event(finish, {} if finish == "insights_ready" else {"reason": "x"})
    assert env.public.get(url).content == b"tap"


def test_scenarios_listing_and_unknown_run(env: Any) -> None:
    csrf = env.login()
    (env.scenarios / "broken.yaml").write_text(": : :")
    assert env.public.get("/api/scenarios").json() == [
        {"id": "billing-dispute", "title": "Double charge", "description": "A story",
         "expected": {"outcome": "resolved", "trajectory": "improved"}}
    ]  # fmt: skip
    r = env.public.post("/api/scenarios/other/run", headers={"Origin": env.ORIGIN, "X-CSRF-Token": csrf})
    assert r.status_code == 404 and env.ran == []


def test_quality_is_unavailable_until_its_files_exist(env: Any) -> None:
    env.login()
    env.start()
    assert detail(env)["quality"] == {"network": {"caller": None, "agent": None}, "audio": None}
    env.storage.put(f"{env.PREFIX}/rtp-caller.json", b'{"in_mos": 4.2}')
    env.storage.put(f"{env.PREFIX}/quality.json", b'{"talk_over_count": 1}')
    env.end()
    assert detail(env)["quality"] == {
        "network": {"caller": {"in_mos": 4.2}, "agent": None},
        "audio": {"talk_over_count": 1},
    }


def test_unreadable_quality_files_do_not_hide_the_rest(env: Any) -> None:
    env.login()
    env.start()
    env.storage.put(f"{env.PREFIX}/rtp-caller.json", b"{not json")
    env.storage.put(f"{env.PREFIX}/rtp-agent.json", b'{"in_mos": 3.1}')
    env.storage.put(f"{env.PREFIX}/quality.json", b"\xff")
    env.storage.put(f"{env.PREFIX}/insights.json", json.dumps({"summary": "final"}).encode())
    assert env.put() == 204
    d = detail(env)
    assert d["quality"] == {"network": {"caller": None, "agent": {"in_mos": 3.1}}, "audio": None}
    assert d["insights"] == {"summary": "final"}


V2 = {
    "analysis_version": 2, "reason_category": "billing", "reason_evidence": "quoted",
    "outcome_evidence": "quoted", "needs_review": ["sentiment_worsened"], "trajectory": "worsened",
    "scorecard": {"identity_checked": {"answer": "not_found", "evidence": "not_found"},
                  "empathy_shown": {"answer": "yes", "evidence": "quoted"}},
}  # fmt: skip


def test_put_stores_new_fields_and_a_rerun_overwrites_all_of_them(env: Any) -> None:
    env.login()
    env.start()
    assert env.put(**V2) == 204
    row = env.store.get(env.UUID)
    assert json.loads(row.review_reasons) == ["sentiment_worsened"]
    assert json.loads(row.scorecard) == V2["scorecard"]
    assert (row.reason_evidence, row.outcome_evidence, row.trajectory) == ("quoted", "quoted", "worsened")
    call = detail(env)["call"]
    assert (call["reason_category"], call["needs_review"], call["analysis_version"]) == ("billing", True, 2)
    assert env.put(**{**V2, "needs_review": []}) == 204
    assert detail(env)["call"]["needs_review"] is False
    assert env.put() == 204  # an older worker: nothing stale stays
    row = env.store.get(env.UUID)
    assert (row.reason_category, row.needs_review, row.review_reasons, row.scorecard) == (None,) * 4


def test_put_without_new_fields_still_works(env: Any) -> None:
    env.login()
    env.start()
    assert env.put() == 204
    call = detail(env)["call"]
    assert (call["status"], call["analysis_version"], call["needs_review"]) == ("ready", 1, None)


@pytest.mark.parametrize(
    "bad",
    [
        {"analysis_version": 3},
        {"reason_category": "weather"},
        {"reason_evidence": "verified"},
        {"outcome_evidence": "verified"},
        {"needs_review": ["bored"]},
        {"needs_review": ["sentiment_worsened"] * 8},
        {"scorecard": {"Bad Id": {"answer": "yes", "evidence": "quoted"}}},
        {"scorecard": {"a" * 41: {"answer": "yes", "evidence": "quoted"}}},
        {"scorecard": {f"item_{chr(97 + i)}": {"answer": None, "evidence": "failed"} for i in range(21)}},
        {"scorecard": {"identity_checked": {"answer": "maybe", "evidence": "quoted"}}},
        {"scorecard": {"identity_checked": {"answer": "yes"}}},
        {"trajectory": "sideways"},
    ],
)
def test_out_of_bounds_new_put_fields_are_422(env: Any, bad: dict[str, Any]) -> None:
    assert env.put(**bad) == 422


def test_calls_filter_by_reason_review_day_and_scorecard(env: Any) -> None:
    env.login()
    env.start()
    assert env.put(**V2) == 204
    other = env.UUID.replace("0b6f9a52", "ffffffff")
    data = {"source": "softphone", "caller": "1", "callee": "2", "started_at": "2026-12-03T00:00:00Z"}
    env.event("call_started", data, uuid=other)

    def uuids(query: str) -> list[str]:
        r = env.public.get(f"/api/calls?{query}")
        assert r.status_code == 200, r.text
        return [c["uuid"] for c in r.json()]

    assert uuids("reason=billing&limit=1") == [env.UUID]  # filtered first, then limited
    assert uuids("reason=fraud") == []
    assert uuids("needs_review=true") == [env.UUID]
    assert uuids("needs_review=false") == []
    assert uuids("outcome=resolved") == [env.UUID]
    assert uuids("day=2026-12-02") == [env.UUID]
    # The day filter lists what the day chart counts: `other` has no sentiment yet.
    assert uuids("day=2026-12-03") == []
    assert uuids("scorecard_missed=identity_checked") == [env.UUID]
    assert uuids("scorecard_missed=empathy_shown") == []
    assert uuids("reason=billing&day=2026-12-03") == []
    assert uuids("source=softphone&needs_review=true") == [env.UUID]


@pytest.mark.parametrize(
    "query",
    ["reason=nope", "outcome=great", "day=yesterday", "needs_review=maybe", "day=2026-13-01",
     "scorecard_missed=nope", "scorecard_missed=", "scorecard_missed=a%22%29%20OR%201%3D1--"],
)  # fmt: skip
def test_bad_filter_values_are_422(env: Any, query: str) -> None:
    env.login()
    r = env.public.get(f"/api/calls?{query}")
    assert r.status_code == 422, query
    assert "OR 1=1" not in r.text


def trace_file(started_at: str, result: str = "ready") -> bytes:
    return json.dumps({"call_uuid": UUID, "started_at": started_at, "result": result, "records": []}).encode()


def test_trace_needs_a_session_and_returns_both_files(env: Any) -> None:
    url = f"/api/calls/{env.UUID}/trace"
    assert env.public.get(url).status_code == 401
    assert env.public.get("/api/calls/not-a-uuid/trace").status_code == 401
    env.login()
    assert env.public.get(url).status_code == 404  # unknown call
    assert env.public.get("/api/calls/not-a-uuid/trace").status_code == 422
    assert env.public.get("/api/calls/..%2F..%2Fetc/trace").status_code in (404, 422)
    env.start()
    assert env.public.get(url).json() == {"trace": None, "failed_trace": None}
    env.storage.put(f"{env.PREFIX}/trace-failed.json", trace_file("2026-12-02T10:05:00Z", "failed"))
    body = env.public.get(url).json()  # only the failed one
    assert body["trace"] is None and body["failed_trace"]["result"] == "failed"
    env.storage.put(f"{env.PREFIX}/trace.json", trace_file("2026-12-02T10:00:00Z"))
    body = env.public.get(url).json()  # a failed rerun, newer than the results
    assert body["trace"] == json.loads(trace_file("2026-12-02T10:00:00Z"))
    assert body["failed_trace"]["started_at"] == "2026-12-02T10:05:00Z"


@pytest.mark.parametrize("later", ["2026-12-02T10:05:00.500000Z", "2026-12-02T10:05:00Z"])
def test_a_failed_trace_that_is_not_newer_is_left_out(env: Any, later: str) -> None:
    env.login()
    env.start()
    # As strings "...00Z" sorts after "...00.5Z": the times must be compared as times.
    env.storage.put(f"{env.PREFIX}/trace-failed.json", trace_file("2026-12-02T10:05:00Z", "failed"))
    env.storage.put(f"{env.PREFIX}/trace.json", trace_file(later))
    body = env.public.get(f"/api/calls/{env.UUID}/trace").json()
    assert body["trace"] is not None and body["failed_trace"] is None


def test_unreadable_trace_is_none_and_logged_by_name_only(env: Any, caplog: Any) -> None:
    env.login()
    env.start()
    env.storage.put(f"{env.PREFIX}/trace.json", b'{"records": "secret words"}')
    assert env.public.get(f"/api/calls/{env.UUID}/trace").json() == {"trace": None, "failed_trace": None}
    assert "trace.json unreadable" in caplog.text and "secret words" not in caplog.text
