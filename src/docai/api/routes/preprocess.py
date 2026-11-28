"""Stateless image tools (ported from the legacy Flask app). Return the processed bytes."""

from __future__ import annotations

from typing import Annotated, Any, Literal

import anyio
from fastapi import APIRouter, File, Form, HTTPException, Response, UploadFile, status

from docai.api.deps import SettingsDep, StandardKeyDep
from docai.api.routes.documents import _read_limited
from docai.pipeline import preprocess
from docai.pipeline.preprocess import MIME, PreprocessError

router = APIRouter(prefix="/v1/preprocess", tags=["preprocess"])
IMAGE_RESPONSE: dict[int | str, dict[str, Any]] = {
    200: {"content": {"image/jpeg": {}, "image/png": {}, "image/webp": {}}}
}


async def _image_bytes(file: UploadFile, max_mb: int) -> bytes:
    data = await _read_limited(file, max_mb * 2**20)
    media = preprocess.sniff_media_type(data)
    if media is None or media == "application/pdf":
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "expected an image")
    return data


def _bad(exc: PreprocessError) -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc))


@router.post("/resize", response_class=Response, responses=IMAGE_RESPONSE, summary="Resize")
async def resize(
    _: StandardKeyDep,
    settings: SettingsDep,
    file: Annotated[UploadFile, File()],
    width: Annotated[int | None, Form(ge=1, le=10000)] = None,
    height: Annotated[int | None, Form(ge=1, le=10000)] = None,
    mode: Annotated[Literal["fit", "exact"], Form()] = "fit",
    format: Annotated[Literal["jpeg", "png", "webp"], Form()] = "jpeg",
) -> Response:
    """`fit` scales to fit inside width x height keeping aspect ratio; `exact` stretches."""
    data = await _image_bytes(file, settings.max_upload_mb)
    try:
        out = await anyio.to_thread.run_sync(
            lambda: preprocess.resize(
                data,
                width,
                height,
                mode,
                format,
                settings.max_image_pixels,
                settings.max_output_pixels,
            ),
            limiter=preprocess.cpu_limiter(settings.preprocess_concurrency),
        )
    except PreprocessError as exc:
        raise _bad(exc) from exc
    return Response(out, media_type=MIME[format])


@router.post("/compress", response_class=Response, responses=IMAGE_RESPONSE, summary="Compress")
async def compress(
    _: StandardKeyDep,
    settings: SettingsDep,
    file: Annotated[UploadFile, File()],
    target_kb: Annotated[int, Form(ge=5, le=20480)],
    format: Annotated[Literal["jpeg", "webp"], Form()] = "jpeg",
) -> Response:
    """Highest quality that fits under `target_kb` (downscales if quality alone is not enough)."""
    data = await _image_bytes(file, settings.max_upload_mb)
    try:
        res = await anyio.to_thread.run_sync(
            lambda: preprocess.compress(data, target_kb, format, settings.max_image_pixels),
            limiter=preprocess.cpu_limiter(settings.preprocess_concurrency),
        )
    except PreprocessError as exc:
        raise _bad(exc) from exc
    return Response(
        res.data,
        media_type=MIME[format],
        headers={
            "X-Original-Bytes": str(len(data)),
            "X-Output-Bytes": str(len(res.data)),
            "X-Quality": str(res.quality),
            "X-Scale": str(res.scale),
            "X-Target-Met": str(res.met_target).lower(),
        },
    )


@router.post("/normalize", response_class=Response, responses=IMAGE_RESPONSE, summary="Normalize")
async def normalize(
    _: StandardKeyDep,
    settings: SettingsDep,
    file: Annotated[UploadFile, File()],
    max_side: Annotated[int, Form(ge=64, le=8000)] = 2000,
    grayscale: Annotated[bool, Form()] = False,
) -> Response:
    """Apply EXIF rotation, flatten transparency, optional grayscale, cap the long side; PNG out."""
    data = await _image_bytes(file, settings.max_upload_mb)
    try:
        out = await anyio.to_thread.run_sync(
            lambda: preprocess.normalize(data, max_side, grayscale, settings.max_image_pixels),
            limiter=preprocess.cpu_limiter(settings.preprocess_concurrency),
        )
    except PreprocessError as exc:
        raise _bad(exc) from exc
    return Response(out, media_type="image/png")
