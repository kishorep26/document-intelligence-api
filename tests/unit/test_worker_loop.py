from __future__ import annotations

from typing import Any

from docai.core.config import Settings
from docai.llm.fake import FakeProvider
from docai.storage import LocalStorage
from docai.worker.runner import Worker


async def test_backoff_does_not_overflow_after_many_failures(tmp_path: Any) -> None:
    """Regression: 2**failures overflowed float conversion after ~1024 consecutive errors."""
    worker = Worker(Settings(), None, LocalStorage(tmp_path), FakeProvider())  # type: ignore[arg-type]
    delays: list[float] = []
    calls = 0

    async def no_sleep(seconds: float | None = None) -> None:
        delays.append(seconds or 0.0)

    async def step() -> bool:
        nonlocal calls
        calls += 1
        if calls > 1500:
            worker.stop()
        raise RuntimeError("database down")

    worker._sleep = no_sleep  # type: ignore[method-assign]
    await worker._guarded("test", step)
    assert calls > 1500
    assert max(delays) == 30.0
