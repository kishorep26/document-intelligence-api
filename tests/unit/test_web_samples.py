"""The playground's sample files must be byte-identical to the eval dataset."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_web_samples_match_eval_dataset() -> None:
    manifest = (ROOT / "web" / "lib" / "samples.ts").read_text()
    files = re.findall(r'file: "([^"]+)"', manifest)
    assert files
    for name in files:
        web = (ROOT / "web" / "public" / "samples" / name).read_bytes()
        assert web == (ROOT / "evals" / "dataset" / name).read_bytes(), name
