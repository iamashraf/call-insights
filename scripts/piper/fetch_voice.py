"""Downloads the Piper voice at build time and checks it against pinned sha256 sums."""

import hashlib
import os
import urllib.request

BASE = "https://huggingface.co/rhasspy/piper-voices/resolve/v1.0.0/en/en_US/norman/medium"
WANT = {
    "en_US-norman-medium.onnx": "b9739443232a80a59c7d18810dd856899bf16a7964725f5ab81ea49b1351cb71",
    "en_US-norman-medium.onnx.json": "6c2db7f558a4a8deb9fe822583c1c5105f6c4e834dd0f9de8ad17a888ee9fe1d",
}

os.makedirs("/voices", exist_ok=True)
for name, sha in WANT.items():
    with urllib.request.urlopen(f"{BASE}/{name}") as r:  # noqa: S310 - fixed https URL
        data = r.read()
    if hashlib.sha256(data).hexdigest() != sha:
        raise SystemExit(f"checksum mismatch for {name}")
    with open(f"/voices/{name}", "wb") as f:
        f.write(data)
