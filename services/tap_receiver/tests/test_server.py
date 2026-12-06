import asyncio
import json
import ssl
import threading
import time
import wave
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
import trustme
from insights.storage import LocalStorage, call_prefix
from tap_fakes import UUID, frame, start_msg
from tap_receiver.live import LiveAnalyzer, LiveCall
from tap_receiver.protocol import parse_frame
from tap_receiver.server import TapServer
from tap_receiver.session import CallSession
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidMessage, InvalidStatus

TOKEN = "t0ken-for-tests"
PREFIX = f"2026/12/02/{UUID}"
CA = trustme.CA()


def server_ssl() -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    CA.issue_cert("localhost").configure_cert(ctx)
    CA.configure_trust(ctx)
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


def client_ssl(name: str | None = "freeswitch", cn: str | None = None) -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    CA.configure_trust(ctx)
    if name:
        CA.issue_cert(name, common_name=cn or name).configure_cert(ctx)  # as pki/issue.sh
    return ctx


Dial = Callable[..., Any]


def run(storage: LocalStorage, scenario: Callable[[Dial, TapServer], Awaitable[None]], **kw: Any) -> None:
    async def main() -> None:
        tap = TapServer(storage, call_prefix, TOKEN, **{"resume_grace": 0.2, "start_timeout": 5, **kw})
        server = await tap.serve("localhost", 0, server_ssl())
        port = server.sockets[0].getsockname()[1]

        def dial(
            token: str | None = TOKEN,
            name: str | None = "freeswitch",
            path: str = "/tap",
            subprotocols: list[str] | None = None,
            cn: str | None = None,
        ) -> connect:
            return connect(
                f"wss://localhost:{port}{path}",
                ssl=client_ssl(name, cn),
                subprotocols=["audio-tap.v1"] if subprotocols is None else subprotocols,  # type: ignore[arg-type,list-item]
                additional_headers={"Authorization": f"Bearer {token}"} if token else {},
            )

        try:
            async with asyncio.timeout(60):  # a backstop: until() names what it waited for
                await scenario(dial, tap)
        finally:
            await tap.close()

    asyncio.run(main())


def stats(storage: LocalStorage) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(storage.path(f"{PREFIX}/tap-stats.json").read_bytes())
    return data


def frames_in_wav(storage: LocalStorage) -> int:
    with wave.open(str(storage.path(f"{PREFIX}/tap-stereo.wav"))) as w:
        return int(w.getnframes()) // 320


async def until(cond: Callable[[], bool], what: str, within: float = 20) -> None:
    deadline = asyncio.get_running_loop().time() + within
    while not cond():  # noqa: ASYNC110 - polling test state
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(f"timed out after {within} s waiting for {what}")
        await asyncio.sleep(0.01)


def finalized(storage: LocalStorage, prefix: str = PREFIX) -> bool:
    """The final tap-stats.json. finalize writes it with next_seq null before publishing the audio."""
    path = storage.path(f"{prefix}/tap-stats.json")
    return path.exists() and json.loads(path.read_bytes())["next_seq"] is not None


def done(storage: LocalStorage) -> bool:
    return finalized(storage)


async def on_disk(storage: LocalStorage, frames: int) -> None:
    part = storage.path(f"{PREFIX}/.tap-stereo.wav.part")
    what = f"{frames} frames written to the .part file"
    await until(lambda: part.is_file() and part.stat().st_size == 44 + frames * 1280, what)


async def send(ws: ClientConnection, *seqs: int) -> None:
    for i in seqs:
        await ws.send(frame(i))


async def closed(ws: ClientConnection) -> int:
    with pytest.raises(ConnectionClosed):
        await ws.recv()
    assert ws.close_code is not None
    return ws.close_code


def test_call_end_to_end(storage: LocalStorage) -> None:
    async def scenario(dial: Dial, tap: TapServer) -> None:
        async with dial() as ws:
            assert ws.subprotocol == "audio-tap.v1"
            assert ws.response is not None
            assert "Sec-WebSocket-Extensions" not in ws.response.headers  # no compression
            await ws.send(start_msg())
            await send(ws, 0, 1)
            await ws.send('{"type":"event","event":"dtmf","ts_ms":40,"digit":"5","duration_ms":160}')
            await ws.send('{"type":"stop","reason":"hangup","frames_sent":2,"frames_dropped":0}')
            await until(lambda: done(storage), "final tap-stats.json")
        assert frames_in_wav(storage) == 2
        assert stats(storage)["complete"] is True

    run(storage, scenario)


@pytest.mark.parametrize(
    ("kw", "status"),
    [
        ({"token": None}, 401),
        ({"token": "wrong"}, 401),
        ({"token": TOKEN + "x"}, 401),
        ({"name": "api"}, 403),
        ({"cn": "api"}, 403),  # SAN matches, CN does not
        ({"name": "api", "cn": "freeswitch"}, 403),
        ({"path": "/other"}, 404),
        ({"subprotocols": []}, 400),
        ({"subprotocols": ["chat"]}, 400),
    ],
)
def test_handshake_refused(storage: LocalStorage, kw: dict[str, Any], status: int) -> None:
    async def scenario(dial: Dial, tap: TapServer) -> None:
        with pytest.raises(InvalidStatus) as e:
            async with dial(**kw):
                pass
        assert e.value.response.status_code == status

    run(storage, scenario)


def test_no_client_certificate_refused(storage: LocalStorage) -> None:
    async def scenario(dial: Dial, tap: TapServer) -> None:
        with pytest.raises((OSError, InvalidMessage)):  # the TLS handshake fails; never an upgrade
            async with dial(name=None):
                pytest.fail("connected without a client certificate")

    run(storage, scenario)


@pytest.mark.parametrize("first", [frame(0), '{"type":"stop","reason":"x"}', "junk", start_msg(version=9)])
def test_first_message_must_be_valid_start(storage: LocalStorage, first: str | bytes) -> None:
    async def scenario(dial: Dial, tap: TapServer) -> None:
        async with dial() as ws:
            await ws.send(first)
            assert await closed(ws) == 1008
        assert not storage.path(PREFIX).exists()

    run(storage, scenario)


def test_start_timeout(storage: LocalStorage) -> None:
    async def scenario(dial: Dial, tap: TapServer) -> None:
        async with dial() as ws:
            assert await closed(ws) == 1008

    run(storage, scenario, start_timeout=0.5)


@pytest.mark.parametrize("bad", [b"junk", frame(1, flags=4), "junk", start_msg(), b"x" * 70000])
def test_bad_input_mid_call_closes_and_keeps_audio(storage: LocalStorage, bad: str | bytes) -> None:
    async def scenario(dial: Dial, tap: TapServer) -> None:
        async with dial() as ws:
            await ws.send(start_msg())
            await send(ws, 0)
            await ws.send(bad)
            assert await closed(ws) in (1008, 1009)
        await until(lambda: done(storage), "final tap-stats.json")
        assert frames_in_wav(storage) == 1
        assert stats(storage)["complete"] is False

    run(storage, scenario)


def test_resume_after_disconnect(storage: LocalStorage) -> None:
    async def scenario(dial: Dial, tap: TapServer) -> None:
        async with dial() as ws:
            await ws.send(start_msg())
            await send(ws, 0, 1)
        assert not done(storage)
        async with dial() as ws:
            await ws.send(start_msg(resumed=True, last_seq=1))
            await send(ws, 4)
            await ws.send('{"type":"stop","reason":"hangup"}')
            await until(lambda: done(storage), "final tap-stats.json")
        assert frames_in_wav(storage) == 5
        assert stats(storage) == {
            "frames_received": 3,
            "frames_missing": 2,
            "reconnects": 1,
            "gaps": [{"at_ms": 40, "len_ms": 40}],
            "complete": True,
            "next_seq": 5,
        }

    run(storage, scenario, resume_grace=5)


def test_resumed_start_takes_over_half_open_connection(storage: LocalStorage) -> None:
    async def scenario(dial: Dial, tap: TapServer) -> None:
        async with dial() as old, dial() as new:
            await old.send(start_msg())
            await send(old, 0)
            await on_disk(storage, 1)
            await new.send(start_msg(resumed=True, last_seq=0))
            await closed(old)
            await send(new, 1)
            await new.send('{"type":"stop","reason":"hangup"}')
            await until(lambda: done(storage), "final tap-stats.json")
        assert frames_in_wav(storage) == 2

    run(storage, scenario)


def test_fresh_start_cannot_overwrite_live_call(storage: LocalStorage) -> None:
    async def scenario(dial: Dial, tap: TapServer) -> None:
        async with dial() as first, dial() as second:
            await first.send(start_msg())
            await send(first, 0)
            await on_disk(storage, 1)
            await second.send(start_msg())
            assert await closed(second) == 1008
            await send(first, 1)
            await first.send('{"type":"stop","reason":"hangup"}')
            await until(lambda: done(storage), "final tap-stats.json")
        assert frames_in_wav(storage) == 2

    run(storage, scenario)


def test_storage_failure_closes_only_that_tap(storage: LocalStorage) -> None:
    real = storage.path

    def broken(key: str) -> Any:
        raise OSError("disk full")

    async def scenario(dial: Dial, tap: TapServer) -> None:
        storage.path = broken  # type: ignore[method-assign]
        async with dial() as ws:
            await ws.send(start_msg())
            assert await closed(ws) == 1011
        storage.path = real  # type: ignore[method-assign]
        async with dial() as ws:
            await ws.send(start_msg())
            await ws.send('{"type":"stop","reason":"hangup"}')
            await until(lambda: done(storage), "final tap-stats.json")

    run(storage, scenario)


def test_shutdown_finalizes_live_calls(storage: LocalStorage) -> None:
    async def scenario(dial: Dial, tap: TapServer) -> None:
        async with dial() as ws:
            await ws.send(start_msg())
            await send(ws, 0)
            await on_disk(storage, 1)
            await tap.close()
        assert frames_in_wav(storage) == 1
        assert stats(storage)["complete"] is False

    run(storage, scenario, resume_grace=60)


class HungCall:
    def __init__(self) -> None:
        self.fed = 0
        self.closed = False

    def feed(self, offset: int, pcm: bytes) -> None:
        self.fed += 1
        raise RuntimeError("analysis broke")

    def close(self) -> None:
        self.closed = True


def test_analysis_errors_do_not_touch_audio(storage: LocalStorage) -> None:
    call = HungCall()

    async def scenario(dial: Dial, tap: TapServer) -> None:
        async with dial() as ws:
            await ws.send(start_msg())
            await send(ws, 0, 1, 2)
            await ws.send('{"type":"stop","reason":"hangup"}')
            await until(lambda: done(storage), "final tap-stats.json")
        assert frames_in_wav(storage) == 3
        assert call.fed == 3 and call.closed

    run(storage, scenario, analyzer=lambda uuid: call)


def test_hung_live_pipeline_leaves_wav_complete(storage: LocalStorage) -> None:
    async def hang(*args: Any) -> Any:
        await asyncio.Event().wait()

    class Segmenter:
        def feed(self, pcm16k: bytes) -> list[tuple[float, bytes]]:
            return [(0.0, pcm16k)]

        def flush(self) -> list[tuple[float, bytes]]:
            return []

    analyzer = LiveAnalyzer(
        Segmenter,
        hang,
        hang,
        hang,
        str,
        hang,
        queue_frames=5,
        utterance_queue=1,
        drain_timeout=0.1,
        stage_timeout=60,
    )
    calls: list[LiveCall] = []

    def start(uuid: str) -> LiveCall | None:
        call = analyzer.start(uuid)
        assert call
        calls.append(call)
        return call

    async def scenario(dial: Dial, tap: TapServer) -> None:
        async with dial() as ws:
            await ws.send(start_msg())
            await send(ws, *range(500))
            await ws.send('{"type":"stop","reason":"hangup"}')
            await until(lambda: done(storage), "final tap-stats.json")
        assert frames_in_wav(storage) == 500
        await calls[0].wait()
        assert analyzer.active == 0

    run(storage, scenario, analyzer=start)


def test_pause_events_and_unknown_messages(storage: LocalStorage) -> None:
    async def scenario(dial: Dial, tap: TapServer) -> None:
        async with dial() as ws:
            await ws.send(start_msg())
            await send(ws, 0)
            await ws.send('{"type":"event","event":"pause","ts_ms":20}')
            await ws.send('{"type":"later","x":1}')
            await ws.send('{"type":"event","event":"resume","ts_ms":1020}')
            await ws.send(frame(1, ts=1020, flags=1))  # the first frame after a resume has the gap flag
            await ws.send('{"type":"stop","reason":"hangup"}')
            await until(lambda: done(storage), "final tap-stats.json")
        assert stats(storage)["frames_missing"] == 0
        assert frames_in_wav(storage) == 52

    run(storage, scenario)


def test_shutdown_saves_audio_before_waiting_for_peers(storage: LocalStorage) -> None:
    async def scenario(dial: Dial, tap: TapServer) -> None:
        async with dial() as ws:
            await ws.send(start_msg())
            await send(ws, 0)
            await on_disk(storage, 1)
            assert tap._server
            released = asyncio.Event()
            real = tap._server.wait_closed

            async def slow_peer() -> None:
                await released.wait()
                await real()

            tap._server.wait_closed = slow_peer  # type: ignore[method-assign]
            closing = asyncio.create_task(tap.close())
            try:
                await until(lambda: done(storage), "audio saved while a peer is still open")
                assert not closing.done()
            finally:
                released.set()
            await closing

    run(storage, scenario, resume_grace=60)


OTHER = "7f1c2b3a-1111-4222-8333-944455556666"


@pytest.mark.parametrize("slow", ["finalize", "_reload", "write"])
def test_slow_disk_work_does_not_stall_other_taps(
    storage: LocalStorage, monkeypatch: pytest.MonkeyPatch, slow: str
) -> None:
    release, entered = threading.Event(), threading.Event()
    stalled: list[bool] = []
    real = getattr(CallSession, slow)

    def blocking(self: CallSession, *args: Any) -> Any:
        if UUID in str(self._wav_path):
            entered.set()
            stalled.append(not release.wait(2))  # True: nothing else ran to release us
        return real(self, *args)

    monkeypatch.setattr(CallSession, slow, blocking)
    if slow == "_reload":
        first = CallSession(storage, PREFIX)
        first.finalize(complete=False)

    async def scenario(dial: Dial, tap: TapServer) -> None:
        async with dial() as a, dial() as b:
            await a.send(start_msg(resumed=slow == "_reload"))
            if slow == "write":
                await send(a, 0)
            await a.send('{"type":"stop","reason":"hangup"}')
            await until(entered.is_set, "the blocked disk call to start")
            await b.send(start_msg(call_uuid=OTHER))
            await send(b, 0)
            await b.send('{"type":"stop","reason":"hangup"}')
            await until(lambda: finalized(storage, f"2026/12/02/{OTHER}"), "the other tap finalized")
            release.set()
            await until(lambda: len(stalled) == 1, "the blocked disk call to return")

    run(storage, scenario)
    assert stalled == [False]


def test_late_resume_waits_for_the_finalize_in_progress(
    storage: LocalStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = CallSession.finalize
    finalizing = threading.Event()

    def slow(self: CallSession, complete: bool) -> None:
        finalizing.set()
        time.sleep(0.2)
        real(self, complete)

    monkeypatch.setattr(CallSession, "finalize", slow)

    async def scenario(dial: Dial, tap: TapServer) -> None:
        async with dial() as ws:
            await ws.send(start_msg())
            await send(ws, 0)
        await until(finalizing.is_set, "the grace to expire and finalize to start")
        async with dial() as ws:
            await ws.send(start_msg(resumed=True, last_seq=0))
            await send(ws, 1)
            await ws.send('{"type":"stop","reason":"hangup"}')
            await until(
                lambda: done(storage) and stats(storage)["complete"] is True, "complete final tap-stats.json"
            )
        assert frames_in_wav(storage) == 2

    run(storage, scenario, resume_grace=0.05)


def test_finalize_waits_for_the_frame_being_written(
    storage: LocalStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    release, entered = threading.Event(), threading.Event()
    real = CallSession.write

    def blocking(self: CallSession, frame: Any) -> int | None:
        entered.set()
        release.wait(2)
        return real(self, frame)

    monkeypatch.setattr(CallSession, "write", blocking)

    async def scenario(dial: Dial, tap: TapServer) -> None:
        async with dial() as ws:
            await ws.send(start_msg())
            await send(ws, 0)
            await until(entered.is_set, "the blocked disk call to start")
            closing = asyncio.create_task(tap.close())
            await asyncio.sleep(0.1)
            overtaken = done(storage)
            release.set()
            await closing
        assert not overtaken
        assert frames_in_wav(storage) == 1

    run(storage, scenario)


def test_recover_publishes_what_a_crash_left(storage: LocalStorage) -> None:
    CallSession(storage, PREFIX).write(parse_frame(frame(0)))

    async def main() -> None:
        await TapServer(storage, call_prefix, TOKEN).recover(storage.root)

    asyncio.run(main())
    assert frames_in_wav(storage) == 1 and stats(storage)["complete"] is False


def stop(sent: object, dropped: object, reason: str = "hangup") -> str:
    return json.dumps({"type": "stop", "reason": reason, "frames_sent": sent, "frames_dropped": dropped})


def test_stop_with_a_lost_tail_counts_it_as_missing(storage: LocalStorage) -> None:
    async def scenario(dial: Dial, tap: TapServer) -> None:
        async with dial() as ws:
            await ws.send(start_msg())
            await send(ws, *range(10))
            await ws.send(stop(10, 5))  # the 1 s drain at stop left 5 queued
            await until(lambda: done(storage), "final tap-stats.json")
        assert frames_in_wav(storage) == 10
        expected = {"frames_received": 10, "frames_missing": 5, "gaps": [{"at_ms": 200, "len_ms": 100}]}
        assert stats(storage) | expected | {"complete": True} == stats(storage)

    run(storage, scenario)


def test_frames_lost_on_a_dead_connection_count_at_a_stop_with_no_frames(storage: LocalStorage) -> None:
    async def scenario(dial: Dial, tap: TapServer) -> None:
        async with dial() as ws:
            await ws.send(start_msg())
            await send(ws, *range(10))
        await on_disk(storage, 10)  # a takeover drops frames the old connection has not read
        # the module wrote 10..14 to the dead connection; 15..19 were still queued at stop
        async with dial() as ws:
            await ws.send(start_msg(resumed=True, last_seq=14))
            await ws.send(stop(15, 5))
            await until(lambda: done(storage), "final tap-stats.json")
        assert frames_in_wav(storage) == 10
        expected = {"frames_received": 10, "frames_missing": 10, "gaps": [{"at_ms": 200, "len_ms": 200}]}
        assert stats(storage) | expected | {"reconnects": 1, "complete": True} == stats(storage)

    run(storage, scenario, resume_grace=5)


@pytest.mark.parametrize(
    ("sent", "dropped"),
    [
        (10, 5),  # the 5 dropped mid-call are the seq hole already counted: not counted twice
        ("x", 5),  # unknown counts: the stop is trusted as before
        (None, None),
        (-1, 0),
        (2, 0),  # fewer than arrived: nothing to add
    ],
)
def test_stop_counts_add_nothing_when_no_tail_is_lost(
    storage: LocalStorage, sent: object, dropped: object
) -> None:
    async def scenario(dial: Dial, tap: TapServer) -> None:
        async with dial() as ws:
            await ws.send(start_msg())
            await send(ws, 0, 1, 2, 3, 4, 10, 11, 12, 13, 14)
            await ws.send(stop(sent, dropped))
            await until(lambda: done(storage), "final tap-stats.json")
        assert stats(storage)["frames_missing"] == 5
        assert stats(storage)["complete"] is True

    run(storage, scenario)


@pytest.mark.parametrize("reason", ["hangup", "api", "server", "shutdown", "custom.reason"])
def test_stop_reason_is_not_consulted_only_the_counts(storage: LocalStorage, reason: str) -> None:
    """Every stop drains up to 1 s and counts the rest as dropped (module README, "Stop")."""

    async def scenario(dial: Dial, tap: TapServer) -> None:
        async with dial() as ws:
            await ws.send(start_msg())
            await send(ws, *range(5))
            await ws.send(stop(5, 0, reason))
            await until(lambda: done(storage), "final tap-stats.json")
        assert stats(storage)["frames_missing"] == 0
        assert stats(storage)["complete"] is True

    run(storage, scenario)


def test_gap_flag_frames_are_accepted(storage: LocalStorage) -> None:
    async def scenario(dial: Dial, tap: TapServer) -> None:
        async with dial() as ws:
            await ws.send(start_msg())
            await send(ws, 0)
            await ws.send(frame(5, flags=1))  # after an overrun
        await on_disk(storage, 6)  # before the takeover
        async with dial() as ws:
            await ws.send(start_msg(resumed=True, last_seq=5))
            await ws.send(frame(6, flags=1))  # first frame after a reconnect
            await ws.send(stop(3, 4))  # seqs 1..4 were the overrun
            await until(lambda: done(storage), "final tap-stats.json")
        assert stats(storage) | {"frames_received": 3, "frames_missing": 4, "complete": True} == stats(
            storage
        )

    run(storage, scenario, resume_grace=5)


@pytest.mark.parametrize("grace_expired", [False, True])
def test_resume_with_null_last_seq(storage: LocalStorage, grace_expired: bool) -> None:
    """No frame reached the first connection, so the resumed start has last_seq null."""

    async def scenario(dial: Dial, tap: TapServer) -> None:
        async with dial() as ws:
            await ws.send(start_msg())
        if grace_expired:
            await until(lambda: done(storage), "final tap-stats.json")
        async with dial() as ws:
            await ws.send(start_msg(resumed=True, last_seq=None))
            await ws.send(frame(0, flags=1))
            await send(ws, 1, 2)
            await ws.send(stop(3, 0))
            await until(
                lambda: done(storage) and stats(storage)["complete"] is True, "complete final tap-stats.json"
            )
        assert frames_in_wav(storage) == 3
        assert stats(storage) | {"frames_received": 3, "frames_missing": 0, "reconnects": 1} == stats(storage)

    run(storage, scenario, resume_grace=0.2 if grace_expired else 5)


def test_events_other_than_pause_change_nothing(storage: LocalStorage) -> None:
    async def scenario(dial: Dial, tap: TapServer) -> None:
        async with dial() as ws:
            await ws.send(start_msg())
            await send(ws, 0)
            for event in ("hold", "unhold", "mute", "unmute", "anything"):
                await ws.send(json.dumps({"type": "event", "event": event, "ts_ms": 20}))
            await ws.send('{"type":"event","event":"hold","ts_ms":null}')
            await ws.send('{"type":"event","event":"dtmf","ts_ms":20,"digit":"5","duration_ms":160}')
            await send(ws, 1)  # still open: the frame is written
            await ws.send(stop(2, 0))
            await until(lambda: done(storage), "final tap-stats.json")
        assert frames_in_wav(storage) == 2
        assert stats(storage) | {"frames_missing": 0, "gaps": [], "complete": True} == stats(storage)

    run(storage, scenario)


def test_sip_hold_time_is_absent_from_the_tap(storage: LocalStorage) -> None:
    """Pins today's behaviour, not a decision.

    During SIP hold FreeSWITCH gives the tap no audio, ts_ms stops and hold and unhold can carry the
    same ts_ms (module LIMITS.md). With no seq hole and no ts jump the receiver writes nothing for the
    held time, so tap-stereo.wav is shorter than the call by the hold. Whether baseline-stereo.wav also
    skips it is unverified (needs a real held call); nothing here says which one is right.
    """

    async def scenario(dial: Dial, tap: TapServer) -> None:
        async with dial() as ws:
            await ws.send(start_msg())
            await send(ws, *range(50))
            await ws.send('{"type":"event","event":"hold","ts_ms":1000}')
            await ws.send('{"type":"event","event":"unhold","ts_ms":1000}')
            await send(ws, *range(50, 100))  # ts 1000..1980: the held wall time does not show
            await ws.send(stop(100, 0))
            await until(lambda: done(storage), "final tap-stats.json")
        assert frames_in_wav(storage) == 100
        assert stats(storage) | {"frames_missing": 0, "gaps": [], "complete": True} == stats(storage)

    run(storage, scenario)


def test_resume_replayed_after_grace_is_not_loss(storage: LocalStorage) -> None:
    """Unreachable while esl-filter blocks pause.

    The reopened session has no pause, so the replayed resume is ignored. The saved next_seq shows
    no seq hole, so the 60 s ts jump is silence, not loss. Stats without next_seq (older files, or
    after a crash) still take it from ts_ms as about 3000 lost frames.
    """

    async def scenario(dial: Dial, tap: TapServer) -> None:
        async with dial() as ws:
            await ws.send(start_msg())
            await send(ws, 0)
            await ws.send('{"type":"event","event":"pause","ts_ms":20}')
        await until(lambda: done(storage), "final tap-stats.json")
        async with dial() as ws:
            await ws.send(start_msg(resumed=True, last_seq=0))
            await ws.send('{"type":"event","event":"resume","ts_ms":60020}')  # replayed after start
            await ws.send(frame(1, ts=60020, flags=1))
            await ws.send(stop(2, 0))
            await until(
                lambda: done(storage) and stats(storage)["complete"] is True, "complete final tap-stats.json"
            )
        assert stats(storage)["frames_missing"] == 0

    run(storage, scenario)


def test_receiver_restart_then_stop_with_no_frame_counts_the_lost_frames(storage: LocalStorage) -> None:
    async def before(dial: Dial, tap: TapServer) -> None:
        async with dial() as ws:
            await ws.send(start_msg())
            await send(ws, *range(5))
            await on_disk(storage, 5)
            await tap.close()

    async def after(dial: Dial, tap: TapServer) -> None:
        async with dial() as ws:
            await ws.send(start_msg(resumed=True, last_seq=7))  # 5..7 went to the dying receiver
            await ws.send(stop(8, 0))
            await until(
                lambda: done(storage) and stats(storage)["complete"] is True, "complete final tap-stats.json"
            )

    run(storage, before)
    run(storage, after)
    assert stats(storage) | {"frames_received": 5, "frames_missing": 3, "reconnects": 1} == stats(storage)


def test_receiver_restart_mid_call(storage: LocalStorage) -> None:
    async def before(dial: Dial, tap: TapServer) -> None:
        async with dial() as ws:
            await ws.send(start_msg())
            await send(ws, *range(5))
            await on_disk(storage, 5)
            await tap.close()  # the receiver stops; the call goes on
        assert stats(storage)["complete"] is False

    async def after(dial: Dial, tap: TapServer) -> None:
        async with dial() as ws:
            # frames 5..7 went to the dying receiver and are not resent
            await ws.send(start_msg(resumed=True, last_seq=7))
            await ws.send(frame(8, flags=1))
            await send(ws, 9)
            await ws.send(stop(10, 0))
            await until(
                lambda: done(storage) and stats(storage)["complete"] is True, "complete final tap-stats.json"
            )

    run(storage, before)
    run(storage, after)
    assert frames_in_wav(storage) == 10
    assert stats(storage) == {
        "frames_received": 7,
        "frames_missing": 3,
        "reconnects": 1,
        "gaps": [{"at_ms": 100, "len_ms": 60}],
        "complete": True,
        "next_seq": 10,
    }
