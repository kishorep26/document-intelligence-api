from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from docai.schemas.documents import REQUIRED_FIELDS, SCHEMAS, DocType

router = APIRouter(prefix="/v1/schemas", tags=["schemas"])


@router.get("", summary="List supported document types")
async def list_schemas() -> dict[str, Any]:
    return {
        "doc_types": [
            {"doc_type": t.value, "required_fields": list(REQUIRED_FIELDS[t])} for t in DocType
        ]
    }


@router.get("/{doc_type}", summary="JSON Schema of result.data for a document type")
async def get_schema(doc_type: DocType) -> dict[str, Any]:
    return SCHEMAS[doc_type].model_json_schema()
