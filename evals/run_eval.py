"""Run the extraction pipeline over the labelled synthetic dataset and report metrics.

    python -m evals.run_eval --provider fake
    ANTHROPIC_API_KEY=... python -m evals.run_eval --provider anthropic

Reports: classification accuracy, field-level accuracy (overall, per doc type, per input
format), review-routing behaviour, latency p50/p95, tokens and estimated cost. Results are
also written to evals/results/<provider>-<timestamp>.json.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import statistics
import time
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from docai.core.config import Settings
from docai.llm import build_provider
from docai.llm.base import LLMError, RateLimitedError
from docai.pipeline.preprocess import PreprocessError
from docai.pipeline.service import run_pipeline
from evals.scoring import score_fields

HERE = Path(__file__).parent
PLANTED_RULE = {"inconsistent_total": "totals_add_up", "bad_checksum": "aadhaar_checksum"}


def _pct(xs: list[float], q: float) -> float:
    if not xs:
        return 0.0
    xs = sorted(xs)
    return xs[min(len(xs) - 1, round(q * (len(xs) - 1)))]


_sleep = asyncio.sleep  # patched in tests


async def evaluate(
    provider_name: str,
    concurrency: int,
    limit: int | None,
    max_total_wait_s: float = 1800.0,
    seed: int = 0,
) -> dict[str, Any]:
    """Run the dataset through the pipeline.

    Rate limits (HTTP 429) are retried after the provider's retry-after plus 0-30% jitter,
    until the run has spent ``max_total_wait_s`` waiting in total; only then does a document
    count as failed. Waiting time is excluded from per-document latency.
    """
    settings = Settings(llm_provider=provider_name)  # type: ignore[arg-type]
    provider = build_provider(settings)
    labels = [json.loads(x) for x in (HERE / "dataset" / "labels.jsonl").read_text().splitlines()]
    labels = labels[:limit] if limit else labels
    sem = asyncio.Semaphore(concurrency)
    rng = random.Random(seed)
    waits = {"retries": 0, "seconds": 0.0}
    run_started = time.perf_counter()

    async def one(row: dict[str, Any]) -> dict[str, Any]:
        data = (HERE / "dataset" / row["file"]).read_bytes()
        async with sem:  # held while waiting out a rate limit, which also paces the run
            retries = 0
            while True:
                t0 = time.perf_counter()
                try:
                    out = await run_pipeline(provider, data, row["file"], review_threshold=0.8)
                    break
                except RateLimitedError as exc:
                    wait = exc.retry_after_s * rng.uniform(1.0, 1.3)
                    if waits["seconds"] + wait > max_total_wait_s:
                        error: Exception = LLMError(
                            f"rate limited; gave up after {retries} retries "
                            f"(run wait budget {max_total_wait_s:.0f}s used)"
                        )
                    else:
                        retries += 1
                        waits["retries"] += 1
                        waits["seconds"] += wait
                        await _sleep(wait)
                        continue
                except (LLMError, PreprocessError) as exc:
                    error = exc
                return {
                    "id": row["id"],
                    "file": row["file"],
                    "format": row["file"].rsplit(".", 1)[1],
                    "doc_type": row["doc_type"],
                    "tags": row["tags"],
                    "pred_doc_type": None,
                    "field_accuracy": 0.0,
                    "needs_review": False,
                    "issues": [],
                    "rate_limit_retries": retries,
                    "error": str(error),
                }
            wall = (time.perf_counter() - t0) * 1000
        pred_type = out.doc_type.value
        fields = (
            score_fields(out.result["data"], row["truth"])
            if pred_type == row["doc_type"]
            else {k: 0.0 for k in row["truth"]}
        )
        return {
            "id": row["id"],
            "file": row["file"],
            "format": row["file"].rsplit(".", 1)[1],
            "doc_type": row["doc_type"],
            "tags": row["tags"],
            "pred_doc_type": pred_type,
            "field_scores": fields,
            "field_accuracy": sum(fields.values()) / len(fields),
            "confidence": out.confidence.score,
            "needs_review": out.confidence.needs_review,
            "issues": [i.rule for i in out.issues if i.severity == "error"],
            "latency_ms": round(wall, 1),
            "pred": out.result["data"],  # kept for error analysis
            "rate_limit_retries": retries,
            "usage": out.usage.as_dict(),
        }

    rows = await asyncio.gather(*(one(r) for r in labels))
    ok = [r for r in rows if "error" not in r]
    by_type: dict[str, list[float]] = defaultdict(list)
    by_fmt: dict[str, list[float]] = defaultdict(list)
    for r in rows:
        by_type[r["doc_type"]].append(r["field_accuracy"])
        by_fmt[r["format"]].append(r["field_accuracy"])
    costs = [r["usage"]["cost_usd"] for r in ok]
    cost_upper_bound = any(r["usage"].get("cost_is_upper_bound") for r in ok)
    lat = [r["latency_ms"] for r in ok]
    tagged = [r for r in rows if r["tags"]]
    caught = sum(
        r["needs_review"] and all(PLANTED_RULE[t] in r["issues"] for t in r["tags"]) for r in tagged
    )
    summary = {
        "provider": provider_name,
        "model": getattr(provider, "model", provider_name),
        "run_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "documents": len(rows),
        "errors": len(rows) - len(ok),
        "classification_accuracy": round(
            sum(r["pred_doc_type"] == r["doc_type"] for r in rows) / max(1, len(rows)), 3
        ),
        "field_accuracy": (
            round(statistics.mean(r["field_accuracy"] for r in rows), 3) if rows else 0
        ),
        "field_accuracy_by_type": {k: round(statistics.mean(v), 3) for k, v in by_type.items()},
        "field_accuracy_by_format": {k: round(statistics.mean(v), 3) for k, v in by_fmt.items()},
        "routed_to_review": sum(r["needs_review"] for r in ok),
        # Caught = routed to review *and* the specific planted rule fired.
        "planted_errors_caught": f"{caught}/{len(tagged)}",
        "rate_limit_retries": waits["retries"],
        "rate_limit_wait_s": round(waits["seconds"], 1),
        "wall_time_s": round(time.perf_counter() - run_started, 1),
        "latency_ms_p50": round(_pct(lat, 0.5), 1),
        "latency_ms_p95": round(_pct(lat, 0.95), 1),
        "input_tokens": sum(r["usage"]["input_tokens"] for r in ok),
        "output_tokens": sum(r["usage"]["output_tokens"] for r in ok),
        "cache_read_input_tokens": sum(r["usage"]["cache_read_input_tokens"] for r in ok),
        # Unpriced models are charged at the worst-case rate; the flag says so.
        "cost_usd_total": round(sum(costs), 4) if costs else 0.0,
        "cost_usd_per_doc": round(sum(costs) / len(costs), 5) if costs else 0.0,
        "cost_is_upper_bound": cost_upper_bound,
    }
    return {"summary": summary, "rows": rows}


def print_report(result: dict[str, Any]) -> None:
    s = result["summary"]
    print(f"\n## Eval: provider={s['provider']} model={s['model']} ({s['run_at']})\n")
    print("| metric | value |\n|---|---|")
    for k in (
        "documents",
        "errors",
        "classification_accuracy",
        "field_accuracy",
        "routed_to_review",
        "planted_errors_caught",
        "rate_limit_retries",
        "rate_limit_wait_s",
        "wall_time_s",
        "latency_ms_p50",
        "latency_ms_p95",
        "input_tokens",
        "output_tokens",
        "cache_read_input_tokens",
        "cost_usd_total",
        "cost_usd_per_doc",
        "cost_is_upper_bound",
    ):
        print(f"| {k} | {s[k]} |")
    print("\n| doc type | field accuracy |\n|---|---|")
    for k, v in sorted(s["field_accuracy_by_type"].items()):
        print(f"| {k} | {v} |")
    print("\n| input format | field accuracy |\n|---|---|")
    for k, v in sorted(s["field_accuracy_by_format"].items()):
        print(f"| {k} | {v} |")
    print(
        "\n| document | type ok | field acc | conf | review | errors |\n|---|---|---|---|---|---|"
    )
    for r in result["rows"]:
        if "error" in r:
            print(f"| {r['id']} | - | - | - | - | {r['error']} |")
            continue
        print(
            f"| {r['file']} | {'yes' if r['pred_doc_type'] == r['doc_type'] else 'no'} "
            f"| {r['field_accuracy']:.2f} | {r['confidence']:.2f} "
            f"| {'yes' if r['needs_review'] else 'no'} | {', '.join(r['issues']) or '-'} |"
        )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--provider", choices=["fake", "anthropic", "openai_compat"], default="fake")
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument(
        "--max-total-wait", type=float, default=1800.0, help="seconds of rate-limit waiting"
    )
    args = ap.parse_args()
    result = asyncio.run(evaluate(args.provider, args.concurrency, args.limit, args.max_total_wait))
    print_report(result)
    model = str(result["summary"]["model"]).replace("/", "_")
    out = HERE / "results" / f"{args.provider}-{model}-{datetime.now(UTC):%Y%m%dT%H%M%SZ}.json"
    out.write_text(json.dumps(result, indent=2))
    print(f"\nfull results: {out.relative_to(HERE.parent)}")


if __name__ == "__main__":
    main()
