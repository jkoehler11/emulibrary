from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Request

from emulibrary.api.common import ctx, ok, require_api

router = APIRouter(prefix="/v1", tags=["layout"], dependencies=[Depends(require_api)])


@router.get("/layout")
def get_layout(request: Request) -> dict[str, Any]:
    context = ctx(request)
    return ok(context.layout(), context=context)


@router.put("/layout")
def set_layout(request: Request, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    context = ctx(request)
    context.guard_writable()
    created = bool(payload.get("create", False))
    result = context.set_layout(payload, create=created)
    return ok(
        result,
        code="LAYOUT_UPDATED",
        message="Directory structure saved.",
        context=context,
    )
