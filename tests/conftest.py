from __future__ import annotations

import pytest
from evals.synth import Sample, build_dataset


@pytest.fixture(scope="session")
def dataset() -> dict[str, Sample]:
    return {s.id: s for s in build_dataset()}
