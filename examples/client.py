"""Minimal SDK-style client for the DocAI API (only depends on httpx).

    python examples/client.py evals/dataset/invoice_01.pdf

Environment: DOCAI_API_URL (default http://localhost:8000), DOCAI_API_KEY.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import httpx

TERMINAL = {"completed", "failed", "needs_review"}


class DocAIError(RuntimeError):
    pass


class DocAIClient:
    def __init__(self, api_key: str, base_url: str = "http://localhost:8000") -> None:
        self._http = httpx.Client(
            base_url=base_url, headers={"Authorization": f"Bearer {api_key}"}, timeout=30
        )

    def __enter__(self) -> DocAIClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self._http.close()

    def _check(self, r: httpx.Response) -> dict[str, Any]:
        if r.status_code == 429:
            raise DocAIError(f"rate limited; retry after {r.headers.get('Retry-After')}s")
        if r.is_error:
            raise DocAIError(f"{r.status_code}: {r.text}")
        body: dict[str, Any] = r.json()
        return body

    def submit(
        self,
        path: str | Path,
        doc_type: str | None = None,
        webhook_url: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Upload a document. Re-sending with the same idempotency key returns the same job."""
        path = Path(path)
        data = {k: v for k, v in {"doc_type": doc_type, "webhook_url": webhook_url}.items() if v}
        with path.open("rb") as f:
            r = self._http.post(
                "/v1/documents",
                files={"file": (path.name, f)},
                data=data,
                headers={"Idempotency-Key": idempotency_key or str(uuid.uuid4())},
            )
        return self._check(r)

    def job(self, job_id: str) -> dict[str, Any]:
        return self._check(self._http.get(f"/v1/jobs/{job_id}"))

    def wait(self, job_id: str, timeout_s: float = 300, poll_s: float = 1.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout_s
        while True:
            job = self.job(job_id)
            if job["status"] in TERMINAL:
                return job
            if time.monotonic() > deadline:
                raise DocAIError(f"job {job_id} still {job['status']} after {timeout_s}s")
            time.sleep(poll_s)

    def review_queue(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = self._check(self._http.get("/v1/review"))["items"]
        return items

    def review(
        self,
        job_id: str,
        decision: str,
        reviewer: str,
        corrected_data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        body = {"decision": decision, "reviewer": reviewer, "corrected_data": corrected_data}
        return self._check(self._http.post(f"/v1/review/{job_id}", json=body))


def verify_webhook(secret: str, body: bytes, signature_header: str, tolerance_s: int = 300) -> bool:
    """Verify a `DocAI-Signature: t=<unix>,v1=<hex>` header on your webhook receiver."""
    try:
        parts = dict(p.split("=", 1) for p in signature_header.split(","))
        ts = int(parts["t"])
    except (ValueError, KeyError):
        return False
    if abs(time.time() - ts) > tolerance_s:
        return False
    expected = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode(), parts.get("v1", "").encode())


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: python examples/client.py <file>")
    key = os.environ.get("DOCAI_API_KEY", "dai_localdev_demo-key-change-me")
    with DocAIClient(key, os.environ.get("DOCAI_API_URL", "http://localhost:8000")) as client:
        job = client.submit(sys.argv[1])
        print(f"submitted job {job['id']} ({job['status']})")
        job = client.wait(job["id"])
        print(f"status={job['status']} doc_type={job['doc_type']} confidence={job['confidence']}")
        for issue in job["validation"] or []:
            print(f"  [{issue['severity']}] {issue['rule']}: {issue['message']}")
        if job["result"]:
            print(json.dumps(job["result"]["data"], indent=2))
