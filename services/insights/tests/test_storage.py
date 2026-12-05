import os
import threading
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from insights.storage import LocalStorage, call_prefix

UUID = "0b0f2c9e-6a57-4f1e-9c55-1f0a6f0d9a11"


def test_put_get_list(tmp_path: Path) -> None:
    s = LocalStorage(tmp_path)
    s.put("2026/12/02/x/a.json", b"1")
    s.put("2026/12/02/y/b.json", b"2")
    assert s.get("2026/12/02/x/a.json") == b"1"
    assert s.list("2026/12/02/x/") == ["2026/12/02/x/a.json"]
    assert s.list("") == ["2026/12/02/x/a.json", "2026/12/02/y/b.json"]
    assert s.path("2026/12/02/x/a.json") == tmp_path.resolve() / "2026/12/02/x/a.json"


@pytest.mark.parametrize("key", ["", "/etc/passwd", "../x", "a/../../x", "a\\..\\x", "a\0b", "a//b", "./a"])
def test_rejects_traversal(tmp_path: Path, key: str) -> None:
    s = LocalStorage(tmp_path / "root")
    with pytest.raises(ValueError):
        s.put(key, b"x")


def test_rejects_symlink_escape(tmp_path: Path) -> None:
    (tmp_path / "root").mkdir()
    (tmp_path / "root" / "out").symlink_to(tmp_path)
    with pytest.raises(ValueError):
        LocalStorage(tmp_path / "root").put("out/x", b"x")


def test_writer_is_atomic_and_seekable(tmp_path: Path) -> None:
    s = LocalStorage(tmp_path)
    with s.open_writer("c/f.wav") as f:
        f.write(b"0000data")
        f.seek(0)
        f.write(b"RIFF")
        assert not (tmp_path / "c/f.wav").exists()
        assert s.list("") == []
    assert s.get("c/f.wav") == b"RIFFdata"
    assert (tmp_path / "c/f.wav").stat().st_mode & 0o777 == 0o640


def test_writer_explicit_close_commits(tmp_path: Path) -> None:
    s = LocalStorage(tmp_path)
    f = s.open_writer("a")
    f.write(b"x")
    f.close()
    f.close()
    assert s.get("a") == b"x"


def test_writer_discards_on_error(tmp_path: Path) -> None:
    s = LocalStorage(tmp_path)
    s.put("a", b"old")
    with pytest.raises(RuntimeError), s.open_writer("a") as f:
        f.write(b"half")
        raise RuntimeError
    assert s.get("a") == b"old"
    assert [p.name for p in tmp_path.iterdir()] == ["a"]


def test_call_prefix_uses_utc_date() -> None:
    at = datetime(2026, 12, 3, 1, 0, tzinfo=timezone(timedelta(hours=5)))
    assert call_prefix(UUID, at) == f"2026/12/02/{UUID}"


@pytest.mark.parametrize("bad", ["../etc", "abc", UUID + "/x", UUID + "\n"])
def test_call_prefix_rejects_bad_uuid(bad: str) -> None:
    with pytest.raises(ValueError):
        call_prefix(bad, datetime.now(UTC))


def test_call_prefix_rejects_naive_time() -> None:
    with pytest.raises(ValueError):
        call_prefix(UUID, datetime(2026, 12, 2))


def test_get_refuses_a_symlink(tmp_path: Path) -> None:
    s = LocalStorage(tmp_path)
    s.put("c/real", b"x")
    (tmp_path / "c/link").symlink_to(tmp_path / "c/real")
    with pytest.raises(OSError):
        s.get("c/link")


def test_get_refuses_a_fifo_without_blocking(tmp_path: Path) -> None:
    os.mkfifo(tmp_path / "pipe")
    got: list[BaseException] = []

    def read() -> None:
        try:
            LocalStorage(tmp_path).get("pipe")
        except OSError as e:
            got.append(e)

    thread = threading.Thread(target=read, daemon=True)
    thread.start()
    thread.join(2)
    assert not thread.is_alive() and got


def test_find_call(tmp_path: Path) -> None:
    s = LocalStorage(tmp_path)
    assert s.find_call(UUID) is None
    s.put(f"junk/{UUID}/metadata.json", b"")
    s.put(f"2026/12/01/{UUID}/tap-stereo.wav", b"")  # no metadata: not a finished call
    s.put(f"2026/12/02/{UUID}/metadata.json", b"")
    assert s.find_call(UUID) == f"2026/12/02/{UUID}"
    with pytest.raises(ValueError):
        s.find_call("*")
