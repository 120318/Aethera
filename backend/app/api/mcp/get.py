from __future__ import annotations

from fastapi import APIRouter, Response

router = APIRouter(include_in_schema=False)


@router.get("/mcp")
async def mcp_get() -> Response:
    return Response(status_code=405, headers={"Allow": "POST, DELETE"})
