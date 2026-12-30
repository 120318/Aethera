from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import json
import logging

from pydantic import BaseModel, ValidationError

from app.schemas.exception import AppException
from app.schemas.runtime.mcp import (
    EmptyToolInput,
    FillMissingSubtitlesToolInput,
    GenerateDanmuToolInput,
    ListActiveTasksToolInput,
    ListRecentActionsToolInput,
    ListRecentEventsToolInput,
    McpInitializeParams,
    McpInitializeResult,
    McpRpcEnvelope,
    McpTextContent,
    McpToolAnnotations,
    McpToolCallParams,
    McpToolCallResult,
    MediaStatusToolInput,
    RunSubscriptionToolInput,
    SearchMediaToolInput,
    SetSubscriptionStateToolInput,
    TriggerSchedulerJobToolInput,
)
from app.services.application.workflows.mcp.handlers import (
    handle_fill_missing_subtitles,
    handle_generate_danmu,
    handle_get_danmu_config,
    handle_get_media_status,
    handle_list_active_tasks,
    handle_list_recent_actions,
    handle_list_recent_events,
    handle_list_scheduler_jobs,
    handle_list_subscriptions,
    handle_run_subscription,
    handle_search_media,
    handle_set_subscription_state,
    handle_trigger_scheduler_job,
)
from app.services.platform.mcp_auth_service import McpPrincipal, McpScope

logger = logging.getLogger("app.application.mcp")

SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2025-03-26"


@dataclass(frozen=True)
class McpToolSpec:
    name: str
    description: str
    scope: McpScope
    input_model: type[BaseModel]
    annotations: McpToolAnnotations
    handler: Callable[[str], Awaitable[str]]


TOOL_SPECS: tuple[McpToolSpec, ...] = (
    McpToolSpec(
        name="search_media",
        description="Search movies and TV shows by title or keyword to resolve canonical media_id values.",
        scope=McpScope.read,
        input_model=SearchMediaToolInput,
        annotations=McpToolAnnotations(title="Search Media", readOnlyHint=True, idempotentHint=True),
        handler=handle_search_media,
    ),
    McpToolSpec(
        name="get_media_status",
        description="Inspect subscription state, imported library files, danmu/subtitle artifact statuses, and tasks for a media item.",
        scope=McpScope.read,
        input_model=MediaStatusToolInput,
        annotations=McpToolAnnotations(title="Get Media Status", readOnlyHint=True, idempotentHint=True),
        handler=handle_get_media_status,
    ),
    McpToolSpec(
        name="list_subscriptions",
        description="List currently active media subscriptions.",
        scope=McpScope.read,
        input_model=EmptyToolInput,
        annotations=McpToolAnnotations(title="List Subscriptions", readOnlyHint=True, idempotentHint=True),
        handler=handle_list_subscriptions,
    ),
    McpToolSpec(
        name="list_active_tasks",
        description="List download and transfer tasks, optionally filtered by media_id.",
        scope=McpScope.read,
        input_model=ListActiveTasksToolInput,
        annotations=McpToolAnnotations(title="List Active Tasks", readOnlyHint=True, idempotentHint=True),
        handler=handle_list_active_tasks,
    ),
    McpToolSpec(
        name="list_scheduler_jobs",
        description="List registered scheduler jobs, intervals, and next/last run status.",
        scope=McpScope.read,
        input_model=EmptyToolInput,
        annotations=McpToolAnnotations(title="List Scheduler Jobs", readOnlyHint=True, idempotentHint=True),
        handler=handle_list_scheduler_jobs,
    ),
    McpToolSpec(
        name="list_recent_actions",
        description="Query recent action records (such as danmu.generate) to diagnose skips or failures.",
        scope=McpScope.read,
        input_model=ListRecentActionsToolInput,
        annotations=McpToolAnnotations(title="List Recent Actions", readOnlyHint=True, idempotentHint=True),
        handler=handle_list_recent_actions,
    ),
    McpToolSpec(
        name="list_recent_events",
        description="Query recent system events, optionally filtered by media_id or keyword.",
        scope=McpScope.read,
        input_model=ListRecentEventsToolInput,
        annotations=McpToolAnnotations(title="List Recent Events", readOnlyHint=True, idempotentHint=True),
        handler=handle_list_recent_events,
    ),
    McpToolSpec(
        name="get_danmu_config",
        description="Read sanitized danmu addon configuration (enabled flag, providers, backfill interval) without secrets.",
        scope=McpScope.read,
        input_model=EmptyToolInput,
        annotations=McpToolAnnotations(title="Get Danmu Config", readOnlyHint=True, idempotentHint=True),
        handler=handle_get_danmu_config,
    ),
    McpToolSpec(
        name="set_subscription_state",
        description="Update subscription active/followed state for a movie or TV season.",
        scope=McpScope.operate,
        input_model=SetSubscriptionStateToolInput,
        annotations=McpToolAnnotations(title="Set Subscription State", readOnlyHint=False, idempotentHint=True),
        handler=handle_set_subscription_state,
    ),
    McpToolSpec(
        name="run_subscription",
        description="Immediately run a single subscription check by sub_id.",
        scope=McpScope.operate,
        input_model=RunSubscriptionToolInput,
        annotations=McpToolAnnotations(title="Run Subscription", readOnlyHint=False),
        handler=handle_run_subscription,
    ),
    McpToolSpec(
        name="generate_danmu",
        description="Generate or refresh danmu sidecars for a media item (optionally limited to specific episode_numbers).",
        scope=McpScope.operate,
        input_model=GenerateDanmuToolInput,
        annotations=McpToolAnnotations(title="Generate Danmu", readOnlyHint=False),
        handler=handle_generate_danmu,
    ),
    McpToolSpec(
        name="fill_missing_subtitles",
        description="Search and install missing subtitles for a media item or TV season.",
        scope=McpScope.operate,
        input_model=FillMissingSubtitlesToolInput,
        annotations=McpToolAnnotations(title="Fill Missing Subtitles", readOnlyHint=False),
        handler=handle_fill_missing_subtitles,
    ),
    McpToolSpec(
        name="trigger_scheduler_job",
        description="Trigger a registered scheduler job immediately by job_id (for example danmu.backfill).",
        scope=McpScope.operate,
        input_model=TriggerSchedulerJobToolInput,
        annotations=McpToolAnnotations(title="Trigger Scheduler Job", readOnlyHint=False),
        handler=handle_trigger_scheduler_job,
    ),
)

TOOL_SPEC_MAP: dict[str, McpToolSpec] = {spec.name: spec for spec in TOOL_SPECS}


class McpApplicationService:
    @staticmethod
    def _error_response(request_id: str | None, code: int, message: str) -> str:
        payload = {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": code, "message": message},
        }
        return json.dumps(payload, ensure_ascii=False)

    @staticmethod
    def _success_response(request_id: str | None, result_json: str) -> str:
        return json.dumps(
            {"jsonrpc": "2.0", "id": request_id, "result": json.loads(result_json)},
            ensure_ascii=False,
        )

    @staticmethod
    def _serialize_tool(spec: McpToolSpec) -> str:
        return json.dumps(
            {
                "name": spec.name,
                "description": spec.description,
                "inputSchema": spec.input_model.model_json_schema(),
                "annotations": spec.annotations.model_dump(mode="json"),
            },
            ensure_ascii=False,
        )

    def _list_tools_json(self, principal: McpPrincipal) -> str:
        tools = [
            json.loads(self._serialize_tool(spec))
            for spec in TOOL_SPECS
            if principal.allows(spec.scope)
        ]
        return json.dumps({"tools": tools}, ensure_ascii=False)

    async def _call_tool(self, principal: McpPrincipal, tool_name: str, arguments_json: str) -> tuple[int | None, str]:
        spec = TOOL_SPEC_MAP.get(tool_name)
        if spec is None:
            return -32602, f"Unknown tool: {tool_name}"
        if not principal.allows(spec.scope):
            return -32003, f"Tool '{tool_name}' requires '{spec.scope.value}' scope"
        try:
            text_output = await spec.handler(arguments_json)
            result = McpToolCallResult(content=[McpTextContent(text=text_output)], isError=False)
            return None, result.model_dump_json()
        except ValidationError as exc:
            return -32602, f"Invalid tool arguments: {exc}"
        except AppException as exc:
            result = McpToolCallResult(
                content=[McpTextContent(text=json.dumps({"error": exc.message_key, "code": exc.code}, ensure_ascii=False))],
                isError=True,
            )
            return None, result.model_dump_json()
        except Exception as exc:
            logger.exception("MCP tool execution failed: tool=%s", tool_name)
            result = McpToolCallResult(
                content=[McpTextContent(text=json.dumps({"error": str(exc)}, ensure_ascii=False))],
                isError=True,
            )
            return None, result.model_dump_json()

    async def handle_rpc_json(self, principal: McpPrincipal, raw_body: bytes) -> str | None:
        try:
            raw_text = raw_body.decode("utf-8")
            parsed_body = json.loads(raw_text)
        except (UnicodeDecodeError, json.JSONDecodeError):
            return self._error_response(None, -32700, "Parse error: invalid JSON")

        if type(parsed_body) is list:
            if not parsed_body:
                return self._error_response(None, -32600, "Invalid Request: empty batch")
            responses: list[str] = []
            for item in parsed_body:
                item_response = await self._handle_single_rpc(principal, json.dumps(item, ensure_ascii=False))
                if item_response is not None:
                    responses.append(item_response)
            if not responses:
                return None
            return json.dumps([json.loads(resp) for resp in responses], ensure_ascii=False)

        return await self._handle_single_rpc(principal, raw_text)

    async def _handle_single_rpc(self, principal: McpPrincipal, raw_text: str) -> str | None:
        try:
            envelope = McpRpcEnvelope.model_validate_json(raw_text)
        except ValidationError as exc:
            return self._error_response(None, -32600, f"Invalid Request: {exc}")

        # JSON-RPC notifications have no id and expect HTTP 202 with empty body.
        if "id" not in envelope.model_fields_set or envelope.method.startswith("notifications/"):
            return None

        raw_id = envelope.id
        extra_map = envelope.model_extra or {}
        raw_params = extra_map["params"] if "params" in extra_map else None
        params_map = {} if raw_params is None else raw_params

        if envelope.method == "initialize":
            try:
                init_params = McpInitializeParams.model_validate(params_map)
            except ValidationError as exc:
                return self._error_response(raw_id, -32602, f"Invalid params: {exc}")
            requested_version = init_params.protocolVersion
            negotiated = (
                requested_version
                if requested_version in SUPPORTED_PROTOCOL_VERSIONS
                else DEFAULT_PROTOCOL_VERSION
            )
            return self._success_response(raw_id, McpInitializeResult(protocolVersion=negotiated).model_dump_json())

        if envelope.method == "ping":
            return self._success_response(raw_id, "{}")

        if envelope.method == "tools/list":
            return self._success_response(raw_id, self._list_tools_json(principal))

        if envelope.method == "tools/call":
            try:
                call_params = McpToolCallParams.model_validate(params_map)
            except ValidationError as exc:
                return self._error_response(raw_id, -32602, f"Invalid params: {exc}")
            err_code, payload_json = await self._call_tool(
                principal,
                call_params.name,
                json.dumps(call_params.arguments, ensure_ascii=False),
            )
            if err_code is not None:
                return self._error_response(raw_id, err_code, payload_json)
            return self._success_response(raw_id, payload_json)

        return self._error_response(raw_id, -32601, f"Method not found: {envelope.method}")


mcp_application_service = McpApplicationService()
