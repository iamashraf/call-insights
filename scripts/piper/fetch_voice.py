"""Downloads the Piper voice at build time and checks it against pinned sha256 sums."""

import hashlib
import os
import urllib.request

BASE = "https://huggingface.co/rhasspy/piper-voices/resolve/v1.0.0/en/en_US/amy/medium"
WANT = {
    "en_US-amy-medium.onnx": "b3a6e47b57b8c7fbe6a0ce2518161a50f59a9cdd8a50835c02cb02bdd6206c18",
    "en_US-amy-medium.onnx.json": "95a23eb4d42909d38df73bb9ac7f45f597dbfcde2d1bf9526fdeaf5466977d77",
}

os.makedirs("/voices", exist_ok=True)
for name, sha in WANT.items():
    with urllib.request.urlopen(f"{BASE}/{name}") as r:  # noqa: S310 - fixed https URL
        data = r.read()
    if hashlib.sha256(data).hexdigest() != sha:
        raise SystemExit(f"checksum mismatch for {name}")
    with open(f"/voices/{name}", "wb") as f:
        f.write(data)
