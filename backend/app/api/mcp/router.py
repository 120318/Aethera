from __future__ import annotations

from fastapi import APIRouter, Request, Response

from app.services.application.workflows.mcp.service import mcp_application_service
from app.services.platform.mcp_auth_service import mcp_auth_service

router = APIRouter(include_in_schema=False)


@router.post("/mcp")
async def mcp_post(request: Request) -> Response:
    if not mcp_auth_service.is_configured():
        return Response(
            content='{"error":"MCP endpoint is disabled; configure AETHERA_MCP_READ_TOKENS or AETHERA_MCP_OPERATE_TOKENS"}',
            status_code=503,
            media_type="application/json",
        )

    principal = mcp_auth_service.authenticate_request(request)
    if principal is None:
        return Response(
            content='{"error":"Unauthorized"}',
            status_code=401,
            media_type="application/json",
            headers={"WWW-Authenticate": "Bearer"},
        )

    raw_body = await request.body()
    response_json = await mcp_application_service.handle_rpc_json(principal, raw_body)
    if response_json is None:
        return Response(status_code=202)
    return Response(content=response_json, status_code=200, media_type="application/json")


@router.get("/mcp")
async def mcp_get() -> Response:
    return Response(status_code=405, headers={"Allow": "POST, DELETE"})


@router.delete("/mcp")
async def mcp_delete() -> Response:
    return Response(status_code=204)
