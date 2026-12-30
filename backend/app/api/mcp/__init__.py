from __future__ import annotations

from fastapi import APIRouter

from app.api.mcp.delete import router as delete_router
from app.api.mcp.get import router as get_router
from app.api.mcp.post import router as post_router

mcp_router = APIRouter(include_in_schema=False)
mcp_router.include_router(post_router)
mcp_router.include_router(get_router)
mcp_router.include_router(delete_router)

__all__ = ["mcp_router"]
