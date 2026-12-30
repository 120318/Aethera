from __future__ import annotations

from enum import Enum
import hashlib
import hmac
import os

from fastapi import Request
from pydantic import BaseModel

ENV_MCP_READ_TOKENS = "AETHERA_MCP_READ_TOKENS"
ENV_MCP_OPERATE_TOKENS = "AETHERA_MCP_OPERATE_TOKENS"


class McpScope(str, Enum):
    read = "read"
    operate = "operate"


class McpPrincipal(BaseModel):
    scope: McpScope
    token_fingerprint: str

    def allows(self, required_scope: McpScope) -> bool:
        if required_scope == McpScope.read:
            return True
        return self.scope == McpScope.operate


def _parse_token_list(raw_value: str) -> tuple[str, ...]:
    tokens: list[str] = []
    for item in raw_value.split(","):
        cleaned = item.strip()
        if cleaned:
            tokens.append(cleaned)
    return tuple(tokens)


def _token_fingerprint(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:12]


class McpAuthService:
    @staticmethod
    def _configured_tokens() -> tuple[tuple[str, ...], tuple[str, ...]]:
        read_tokens = _parse_token_list(os.getenv(ENV_MCP_READ_TOKENS, ""))
        operate_tokens = _parse_token_list(os.getenv(ENV_MCP_OPERATE_TOKENS, ""))
        return read_tokens, operate_tokens

    def is_configured(self) -> bool:
        read_tokens, operate_tokens = self._configured_tokens()
        return bool(read_tokens or operate_tokens)

    @staticmethod
    def extract_bearer_token(request: Request) -> str | None:
        header = request.headers.get("authorization")
        if not header:
            return None
        parts = header.split(" ", 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return None
        token = parts[1].strip()
        return token or None

    def authenticate_token(self, token: str | None) -> McpPrincipal | None:
        if not token:
            return None
        read_tokens, operate_tokens = self._configured_tokens()
        for candidate in operate_tokens:
            if hmac.compare_digest(token, candidate):
                return McpPrincipal(scope=McpScope.operate, token_fingerprint=_token_fingerprint(token))
        for candidate in read_tokens:
            if hmac.compare_digest(token, candidate):
                return McpPrincipal(scope=McpScope.read, token_fingerprint=_token_fingerprint(token))
        return None

    def authenticate_request(self, request: Request) -> McpPrincipal | None:
        return self.authenticate_token(self.extract_bearer_token(request))


mcp_auth_service = McpAuthService()
