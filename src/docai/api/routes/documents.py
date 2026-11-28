"""Document submission, job polling and the human review queue."""

from __future__ import annotations

import base64
import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

import anyio
from fastapi import (
    APIRouter,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)
from pydantic import ValidationError
from sqlalchemy import and_, delete, func, or_, select, tuple_
from sqlalchemy.exc import IntegrityError

from docai.api.deps import (
    ApiKeyDep,
    SessionDep,
    SettingsDep,
    StandardKeyDep,
    StorageDep,
    VisitorDep,
)
from docai.core.logging import get_logger
from docai.core.retention import maybe_purge
from docai.core.spend import (
    BudgetExhausted,
    QuotaExceeded,
    check_budget,
    check_quotas,
    hash_ip,
    start_of_day,
)
from docai.db.models import Document, Job, JobStatus, Review, ReviewDecision
from docai.pipeline import confidence, validators
from docai.pipeline.preprocess import (
    PreprocessError,
    cpu_limiter,
    inspect_upload,
    sniff_media_type,
)
from docai.schemas.api import JobList, JobOut, ReviewIn
from docai.schemas.documents import SCHEMAS, DocType
from docai.storage import ObjectNotFound
from docai.webhooks import delivery
from docai.webhooks.urls import UnsafeWebhookURL, check_url_syntax

router = APIRouter(prefix="/v1", tags=["documents"])
log = get_logger(__name__)


async def _read_limited(upload: UploadFile, max_bytes: int) -> bytes:
    chunks, size = [], 0
    while chunk := await upload.read(1024 * 1024):
        size += len(chunk)
        if size > max_bytes:
            raise HTTPException(
                status.HTTP_413_CONTENT_TOO_LARGE, f"file exceeds {max_bytes // 2**20} MB"
            )
        chunks.append(chunk)
    return b"".join(chunks)


async def _get_job(
    session: SessionDep,
    api_key_id: uuid.UUID,
    job_id: uuid.UUID,
    *,
    lock: bool = False,
    visitor_id: str | None = None,
    demo: bool = False,
    fresh: bool = False,
) -> Job:
    q = select(Job).where(Job.id == job_id, Job.api_key_id == api_key_id)
    if demo:  # the demo proxy may only touch the calling visitor's own jobs
        q = q.where(Job.visitor_id == (visitor_id or "-"))
    if fresh:  # re-read rows another session changed (e.g. after inline processing)
        q = q.execution_options(populate_existing=True)
    if lock:  # serialise concurrent writers (e.g. two reviewers) on this job row
        q = q.with_for_update(of=Job)
    job = (await session.execute(q)).scalar_one_or_none()
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
    return job


@router.post(
    "/documents",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=JobOut,
    summary="Submit a document for extraction",
    responses={
        200: {"description": "Idempotent replay: the job created by an earlier identical request"},
        409: {"description": "Idempotency-Key reused with a different request"},
        413: {"description": "File too large"},
        415: {"description": "Unsupported file type"},
    },
)
async def submit_document(
    request: Request,
    response: Response,
    api_key: ApiKeyDep,
    session: SessionDep,
    storage: StorageDep,
    settings: SettingsDep,
    visitor: VisitorDep,
    file: Annotated[UploadFile, File(description="PDF or image (PNG/JPEG/WEBP/GIF/TIFF/BMP)")],
    doc_type: Annotated[
        DocType | None, Form(description="Skip classification and use this type")
    ] = None,
    webhook_url: Annotated[
        str | None, Form(description="Receives signed job.* events for this job")
    ] = None,
    idempotency_key: Annotated[str | None, Header(max_length=255)] = None,
    x_docai_client_ip: Annotated[str | None, Header(max_length=64)] = None,
    x_docai_sample: Annotated[str | None, Header(max_length=64)] = None,
) -> JobOut:
    demo = api_key.kind == "demo"
    if demo:
        if not visitor:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "X-DocAI-Visitor is required")
        if webhook_url:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "webhooks are not available here")
    is_sample = demo and bool(x_docai_sample)
    await maybe_purge(request.app.state.sessionmaker, storage, settings.retention_hours)

    data = await _read_limited(file, settings.max_upload_mb * 2**20)
    if sniff_media_type(data) is None:
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "unsupported file type")
    try:  # header-only image checks + PDF page count, off the event loop
        media_type, pages = await anyio.to_thread.run_sync(
            lambda: inspect_upload(data, settings.max_pdf_pages, settings.max_image_pixels),
            limiter=cpu_limiter(settings.preprocess_concurrency),
        )
    except PreprocessError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    if webhook_url:
        try:
            check_url_syntax(webhook_url, settings.webhook_allow_private_hosts)
        except UnsafeWebhookURL as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    sha = hashlib.sha256(data).hexdigest()
    request_hash = hashlib.sha256(
        f"{sha}|{doc_type.value if doc_type else ''}|{webhook_url or ''}".encode()
    ).hexdigest()

    if idempotency_key:
        existing = await _find_idempotent(session, api_key.id, idempotency_key)
        if existing is not None:
            return _replay(existing, request_hash, response)

    cached = None
    if is_sample and settings.dedupe_samples:
        cached = await _cached_sample_result(session, sha, doc_type)
    ip_hash = hash_ip(x_docai_client_ip, api_key.key_hash) if x_docai_client_ip else None
    if cached is None:
        try:
            await check_budget(
                session, settings.daily_budget_usd, settings.budget_in_flight_estimate_usd
            )
            if demo:
                await check_quotas(
                    session,
                    visitor_id=visitor,
                    ip_hash=ip_hash,
                    per_visitor=settings.demo_docs_per_visitor_per_day,
                    per_ip=settings.demo_docs_per_ip_per_day,
                )
        except BudgetExhausted as exc:
            retry = int((start_of_day() + timedelta(days=1) - datetime.now(UTC)).total_seconds())
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE, str(exc), headers={"Retry-After": str(retry)}
            ) from exc
        except QuotaExceeded as exc:
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, str(exc)) from exc

    doc_id = uuid.uuid4()
    storage_key = f"{api_key.id}/{doc_id}/original"
    await storage.put(storage_key, data, media_type)
    document = Document(
        id=doc_id,
        api_key_id=api_key.id,
        filename=(file.filename or "upload")[:255],
        content_type=media_type,
        size_bytes=len(data),
        sha256=sha,
        storage_key=storage_key,
        page_count=pages,
        # Only the first, paid run of a sample is kept as the cache source.
        is_sample=is_sample and cached is None,
    )
    job = Job(
        api_key_id=api_key.id,
        document=document,
        doc_type_hint=doc_type.value if doc_type else None,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
        webhook_url=webhook_url,
        max_attempts=settings.job_max_attempts,
        visitor_id=visitor if demo else None,
        client_ip_hash=ip_hash,
        reviews=[],
    )
    if cached is not None:  # copy the finished result: no LLM call, no cost
        job.status = cached.status
        job.doc_type = cached.doc_type
        job.result = {**(cached.result or {}), "cached_from": str(cached.id)}
        job.validation = cached.validation
        job.confidence = cached.confidence
        job.llm_usage = {**(cached.llm_usage or {}), "cost_usd": 0.0, "cached": True}
        job.cached_from = cached.id
        job.completed_at = datetime.now(UTC) if cached.status == JobStatus.completed else None
    session.add_all([document, job])
    try:
        await session.commit()
    except IntegrityError:
        # Lost a race with a concurrent request using the same Idempotency-Key.
        await session.rollback()
        await storage.delete(storage_key)
        existing = await _find_idempotent(session, api_key.id, idempotency_key or "")
        if existing is None:
            raise
        return _replay(existing, request_hash, response)
    await session.refresh(job)
    return JobOut.from_job(job)


async def _cached_sample_result(
    session: SessionDep, sha: str, doc_type: DocType | None
) -> Job | None:
    """A finished result for the same synthetic sample (same bytes, same type hint)."""
    q = (
        select(Job)
        .join(Document, Document.id == Job.document_id)
        .where(
            Document.is_sample.is_(True),
            Document.sha256 == sha,
            Job.status.in_([JobStatus.completed, JobStatus.needs_review]),
            Job.cached_from.is_(None),
        )
        .order_by(Job.created_at)
        .limit(1)
    )
    q = q.where(Job.doc_type_hint == doc_type.value if doc_type else Job.doc_type_hint.is_(None))
    return (await session.execute(q)).scalar_one_or_none()


async def _find_idempotent(session: SessionDep, api_key_id: uuid.UUID, key: str) -> Job | None:
    return (
        await session.execute(
            select(Job).where(Job.api_key_id == api_key_id, Job.idempotency_key == key)
        )
    ).scalar_one_or_none()


def _replay(job: Job, request_hash: str, response: Response) -> JobOut:
    if job.request_hash != request_hash:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Idempotency-Key was already used with a different request"
        )
    response.status_code = status.HTTP_200_OK
    response.headers["Idempotent-Replayed"] = "true"
    return JobOut.from_job(job)


@router.get("/jobs/{job_id}", response_model=JobOut, summary="Get a job (poll for status)")
async def get_job(
    job_id: uuid.UUID, api_key: ApiKeyDep, session: SessionDep, visitor: VisitorDep
) -> JobOut:
    job = await _get_job(
        session, api_key.id, job_id, visitor_id=visitor, demo=api_key.kind == "demo"
    )
    return JobOut.from_job(job)


@router.delete(
    "/jobs/{job_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a job, its document, reviews, webhook deliveries and stored file",
)
async def delete_job(
    job_id: uuid.UUID,
    api_key: ApiKeyDep,
    session: SessionDep,
    storage: StorageDep,
    visitor: VisitorDep,
) -> Response:
    job = await _get_job(
        session, api_key.id, job_id, visitor_id=visitor, demo=api_key.kind == "demo"
    )
    key, document_id = job.document.storage_key, job.document_id
    await session.execute(delete(Document).where(Document.id == document_id))  # cascades
    await session.commit()
    try:
        await storage.delete(key)
    except Exception:
        log.exception("storage.delete_failed", storage_key=key)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _encode_cursor(job: Job) -> str:
    return base64.urlsafe_b64encode(f"{job.created_at.isoformat()}|{job.id}".encode()).decode()


def _decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        ts, jid = base64.urlsafe_b64decode(cursor.encode()).decode().split("|")
        when = datetime.fromisoformat(ts)
        if when.tzinfo is None:  # comparing naive with aware timestamps would raise (500)
            raise ValueError("cursor timestamp must include a timezone")
        return when, uuid.UUID(jid)
    except (ValueError, UnicodeDecodeError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid cursor") from exc


@router.get("/jobs", response_model=JobList, summary="List jobs, newest first")
async def list_jobs(
    api_key: StandardKeyDep,
    session: SessionDep,
    status_: Annotated[JobStatus | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: str | None = None,
) -> JobList:
    q = select(Job).where(Job.api_key_id == api_key.id)
    if status_ is not None:
        q = q.where(Job.status == status_)
    if cursor:
        ts, jid = _decode_cursor(cursor)
        q = q.where(or_(Job.created_at < ts, and_(Job.created_at == ts, Job.id < jid)))
    jobs = list(
        (await session.execute(q.order_by(Job.created_at.desc(), Job.id.desc()).limit(limit + 1)))
        .scalars()
        .all()
    )
    more = len(jobs) > limit
    jobs = jobs[:limit]
    return JobList(
        items=[JobOut.from_job(j) for j in jobs],
        next_cursor=_encode_cursor(jobs[-1]) if more and jobs else None,
    )


@router.get(
    "/jobs/{job_id}/document",
    summary="Download the original uploaded file",
    response_class=Response,
    responses={200: {"content": {"application/pdf": {}, "image/*": {}}}},
)
async def get_job_document(
    job_id: uuid.UUID,
    api_key: ApiKeyDep,
    session: SessionDep,
    storage: StorageDep,
    visitor: VisitorDep,
) -> Response:
    job = await _get_job(
        session, api_key.id, job_id, visitor_id=visitor, demo=api_key.kind == "demo"
    )
    try:
        data = await storage.get(job.document.storage_key)
    except ObjectNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "document content missing") from exc
    return Response(
        data,
        media_type=job.document.content_type,
        headers={"Cache-Control": "private, max-age=300", "X-Content-Type-Options": "nosniff"},
    )


# ------------------------------------------------------------------ review queue

review_router = APIRouter(prefix="/v1/review", tags=["review"])


@review_router.get("", response_model=JobList, summary="Jobs waiting for human review")
async def review_queue(
    api_key: StandardKeyDep,
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: str | None = None,
) -> JobList:
    """Lowest confidence first (unscored first), then oldest. Keyset-paginated."""
    conf = func.coalesce(Job.confidence, -1.0)
    q = select(Job).where(Job.api_key_id == api_key.id, Job.status == JobStatus.needs_review)
    if cursor:
        c, ts, jid = _decode_review_cursor(cursor)
        q = q.where(tuple_(conf, Job.created_at, Job.id) > tuple_(c, ts, jid))
    rows = list(
        (await session.execute(q.order_by(conf, Job.created_at, Job.id).limit(limit + 1)))
        .scalars()
        .all()
    )
    more = len(rows) > limit
    rows = rows[:limit]
    next_cursor = None
    if more and rows:
        last = rows[-1]
        raw = f"{last.confidence if last.confidence is not None else -1.0}|"
        raw += f"{last.created_at.isoformat()}|{last.id}"
        next_cursor = base64.urlsafe_b64encode(raw.encode()).decode()
    return JobList(items=[JobOut.from_job(j) for j in rows], next_cursor=next_cursor)


def _decode_review_cursor(cursor: str) -> tuple[float, datetime, uuid.UUID]:
    try:
        c, ts, jid = base64.urlsafe_b64decode(cursor.encode()).decode().split("|")
        when = datetime.fromisoformat(ts)
        if when.tzinfo is None:
            raise ValueError("cursor timestamp must include a timezone")
        return float(c), when, uuid.UUID(jid)
    except (ValueError, UnicodeDecodeError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid cursor") from exc


@review_router.post("/{job_id}", response_model=JobOut, summary="Approve, correct or reject")
async def submit_review(
    job_id: uuid.UUID,
    body: ReviewIn,
    api_key: StandardKeyDep,
    session: SessionDep,
    settings: SettingsDep,
) -> JobOut:
    job = await _get_job(session, api_key.id, job_id, lock=True)
    if job.status != JobStatus.needs_review:
        raise HTTPException(status.HTTP_409_CONFLICT, f"job is {job.status.value}, not in review")
    result: dict[str, Any] = dict(job.result or {})
    original = result.get("data")
    now = datetime.now(UTC)

    if body.decision == ReviewDecision.correct:
        if body.corrected_data is None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "corrected_data is required")
        doc_type = body.doc_type or DocType(job.doc_type or DocType.generic_form)
        try:
            data = SCHEMAS[doc_type].model_validate(body.corrected_data).model_dump(mode="json")
        except ValidationError as exc:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT, exc.errors(include_url=False)
            ) from exc
        issues = validators.validate(doc_type, data)
        errors = [i.model_dump() for i in issues if i.severity == "error"]
        if errors:
            # A correction must produce data that passes the business rules; otherwise the
            # reviewer should fix it further, approve the original as-is, or reject.
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                {"message": "corrected_data still fails validation", "issues": errors},
            )
        report = confidence.score(doc_type, data, 1.0, [], issues, settings.review_threshold)
        result.update(doc_type=doc_type.value, data=data, uncertain_fields=[])
        # Human-verified: score is 1.0 in both places so they never disagree.
        result["confidence"] = {
            **report.model_dump(),
            "score": 1.0,
            "needs_review": False,
            "reasons": ["corrected by a human reviewer"],
        }
        job.doc_type = doc_type.value
        job.validation = [i.model_dump() for i in issues]
        job.confidence = 1.0
        job.status = JobStatus.completed
    elif body.decision == ReviewDecision.approve:
        job.status = JobStatus.completed
    else:
        job.status = JobStatus.failed
        job.error = "rejected by reviewer" + (f": {body.comment}" if body.comment else "")

    result["reviewed"] = {"decision": body.decision.value, "reviewer": body.reviewer}
    job.result = result
    job.completed_at = now
    review = Review(
        job_id=job.id,
        decision=body.decision,
        reviewer=body.reviewer,
        original_data=original,
        corrected_data=result.get("data") if body.decision == ReviewDecision.correct else None,
        comment=body.comment,
    )
    session.add(review)
    delivery.enqueue(session, job, "job.reviewed")
    await session.commit()
    await session.refresh(job, attribute_names=["updated_at", "reviews"])
    return JobOut.from_job(job)
