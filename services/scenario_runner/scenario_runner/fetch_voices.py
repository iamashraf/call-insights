"""Downloads the scenario voices at image build time and checks them against pinned sha256 sums."""

import hashlib
import sys
import urllib.request
from pathlib import Path

# The commit `main` pointed at on 2026-12-03 (what piper.download_voices fetched).
BASE = "https://huggingface.co/rhasspy/piper-voices/resolve/670c4b326e8dfbdbbe6c14a9c5f56d4bb93dcd05/en/en_US"
WANT = {
    "en_US-joe-medium.onnx": "abf4b998e34045cbd00eaf050de2de620f81ded6eb8b85a24b022a1c2b3f08d2",
    "en_US-joe-medium.onnx.json": "9b91a652090ffa8a49e36569afa9acc8ead2b3a22a950e8e6ca11914f3e85d56",
    "en_US-kristin-medium.onnx": "5849957f929cbf720c258f8458692d6103fff2f0e3d3b19c8259474bb06a18d4",
    "en_US-kristin-medium.onnx.json": "5681426d4aead22195de70531eeeeddb46493cfaffc5764b2ea3db73428b651c",
    "en_US-john-medium.onnx": "789c6c875726e627ddee93d51d8727859abe9c091c3d141591f4b83c2072e988",
    "en_US-john-medium.onnx.json": "af60f177b6b550f3d7a302720c0fb89e7f94a82b5dca464775ef63b1c69ba09a",
    "en_US-norman-medium.onnx": "b9739443232a80a59c7d18810dd856899bf16a7964725f5ab81ea49b1351cb71",
    "en_US-norman-medium.onnx.json": "6c2db7f558a4a8deb9fe822583c1c5105f6c4e834dd0f9de8ad17a888ee9fe1d",
}


def fetch(dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    for name, sha in WANT.items():
        speaker = name.split("-")[1]
        with urllib.request.urlopen(f"{BASE}/{speaker}/medium/{name}") as r:  # noqa: S310 - fixed https URL
            data = r.read()
        if hashlib.sha256(data).hexdigest() != sha:
            raise SystemExit(f"checksum mismatch for {name}")
        (dest / name).write_bytes(data)


if __name__ == "__main__":
    fetch(Path(sys.argv[1]))
