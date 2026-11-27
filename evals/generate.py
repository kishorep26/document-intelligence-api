"""Render the synthetic dataset to evals/dataset/ (files + labels.jsonl).

python -m evals.generate
"""

from __future__ import annotations

import json
from pathlib import Path

from evals.synth import build_dataset

OUT = Path(__file__).parent / "dataset"


def main() -> None:
    OUT.mkdir(exist_ok=True)
    samples = build_dataset()
    with (OUT / "labels.jsonl").open("w") as f:
        for s in samples:
            (OUT / s.filename).write_bytes(s.render())
            f.write(
                json.dumps(
                    {
                        "id": s.id,
                        "file": s.filename,
                        "doc_type": s.doc_type.value,
                        "tags": s.tags,
                        "truth": s.truth,
                    },
                    sort_keys=True,
                )
                + "\n"
            )
    print(f"wrote {len(samples)} documents + labels.jsonl to {OUT}")


if __name__ == "__main__":
    main()
