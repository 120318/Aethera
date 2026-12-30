from __future__ import annotations

from fastapi import APIRouter, Response

router = APIRouter(include_in_schema=False)


@router.delete("/mcp")
async def mcp_delete() -> Response:
    return Response(status_code=204)
