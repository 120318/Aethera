from __future__ import annotations

import json
from pathlib import Path
import sys
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.main import app
from app.schemas.config import BrowseSource, DanmuAddonConfig
from app.schemas.domain.action import ActionActor, ActionKind, ActionRecord, ActionSource, ActionStatus, ActionTargetType, ActionTrigger
from app.schemas.domain.download import TaskContext, TaskData, TaskStatus
from app.schemas.domain.media import MediaFullInfo, MediaIdentity
from app.schemas.domain.media_types import MediaType
from app.schemas.domain.library import (
    LibraryFile,
    LibraryFileArtifact,
    LibraryFileArtifactStatus,
    LibraryFileArtifactType,
)
from app.schemas.domain.media_subscription_state import MediaSubscriptionStateView
from app.schemas.domain.resource_attributes import ResourceAttributes
from app.schemas.media_id import MediaID
from app.services.platform.mcp_auth_service import ENV_MCP_OPERATE_TOKENS, ENV_MCP_READ_TOKENS


def _rpc(client: TestClient, payload: dict[str, object], token: str | None = None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return client.post("/mcp", json=payload, headers=headers)


def test_mcp_disabled_without_configured_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV_MCP_READ_TOKENS, raising=False)
    monkeypatch.delenv(ENV_MCP_OPERATE_TOKENS, raising=False)
    client = TestClient(app)

    res = _rpc(client, {"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert res.status_code == 503


def test_mcp_auth_protocol_and_scope_enforcement(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_MCP_READ_TOKENS, "read-secret-token")
    monkeypatch.setenv(ENV_MCP_OPERATE_TOKENS, "operate-secret-token")
    client = TestClient(app)

    # Missing or wrong token -> 401
    assert _rpc(client, {"jsonrpc": "2.0", "id": 1, "method": "ping"}).status_code == 401
    assert _rpc(client, {"jsonrpc": "2.0", "id": 1, "method": "ping"}, token="wrong").status_code == 401

    # Transport verbs
    assert client.get("/mcp").status_code == 405
    assert client.delete("/mcp").status_code == 204

    # Initialize with nested client capabilities + notification + ping
    init_res = _rpc(
        client,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {"roots": {"listChanged": True}, "sampling": {}},
                "clientInfo": {"name": "test-client", "version": "1.0.0"},
            },
        },
        token="read-secret-token",
    )
    assert init_res.status_code == 200
    init_body = init_res.json()
    assert init_body["result"]["protocolVersion"] == "2025-03-26"
    assert init_body["result"]["serverInfo"]["name"] == "aethera"

    notif_res = _rpc(
        client,
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        token="read-secret-token",
    )
    assert notif_res.status_code == 202

    ping_res = _rpc(client, {"jsonrpc": "2.0", "id": 2, "method": "ping"}, token="read-secret-token")
    assert ping_res.status_code == 200
    assert ping_res.json() == {"jsonrpc": "2.0", "id": 2, "result": {}}

    # Batching (2025-03-26): mixed batch returns array; notification-only batch returns 202
    batch_res = client.post(
        "/mcp",
        json=[
            {"jsonrpc": "2.0", "id": 21, "method": "ping"},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
        ],
        headers={"Authorization": "Bearer read-secret-token"},
    )
    assert batch_res.status_code == 200
    assert batch_res.json() == [{"jsonrpc": "2.0", "id": 21, "result": {}}]

    notif_batch_res = client.post(
        "/mcp",
        json=[{"jsonrpc": "2.0", "method": "notifications/initialized"}],
        headers={"Authorization": "Bearer read-secret-token"},
    )
    assert notif_batch_res.status_code == 202

    # Read scope sees only read tools (with string media_id schema) and cannot call operate tools
    read_tools = _rpc(client, {"jsonrpc": "2.0", "id": 3, "method": "tools/list"}, token="read-secret-token").json()
    read_names = [tool["name"] for tool in read_tools["result"]["tools"]]
    assert "get_media_status" in read_names
    assert "generate_danmu" not in read_names
    assert len(read_names) == 8
    status_tool = next(tool for tool in read_tools["result"]["tools"] if tool["name"] == "get_media_status")
    assert status_tool["inputSchema"]["properties"]["media_id"]["type"] == "string"

    forbidden = _rpc(
        client,
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "trigger_scheduler_job", "arguments": {"job_id": "danmu.backfill"}},
        },
        token="read-secret-token",
    ).json()
    assert forbidden["error"]["code"] == -32003

    # Operate scope sees all 13 tools
    op_tools = _rpc(client, {"jsonrpc": "2.0", "id": 5, "method": "tools/list"}, token="operate-secret-token").json()
    assert len(op_tools["result"]["tools"]) == 13


def test_mcp_read_and_operate_tool_handlers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_MCP_READ_TOKENS, "read-secret-token")
    monkeypatch.setenv(ENV_MCP_OPERATE_TOKENS, "operate-secret-token")
    client = TestClient(app)

    # 1. get_danmu_config
    cfg = DanmuAddonConfig(enabled=True, providers=["iqiyi", "mgtv"], directory_ids=["dir-1"])
    with patch("app.services.application.workflows.mcp.handlers.danmu_application_service.config", return_value=cfg):
        res = _rpc(
            client,
            {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "get_danmu_config", "arguments": {}}},
            token="read-secret-token",
        ).json()
    parsed = json.loads(res["result"]["content"][0]["text"])
    assert parsed["enabled"] is True
    assert parsed["providers"] == ["iqiyi", "mgtv"]

    # 2. get_media_status aggregates subscription, library files, artifacts, and tasks
    media_id = MediaID.model_validate("tmdb:tv:286160")
    file_e08 = LibraryFile(
        id="file-e08",
        task_id="task-e08",
        directory_id="dir-1",
        media_id=media_id,
        path="tv/Show/Season 01",
        file_name="Show - S01E08.mkv",
        file_size=2048,
        created_at=1798625137.0,
        resource_attributes=ResourceAttributes(seasons=[1], episodes=[8]),
    )
    art_e08 = LibraryFileArtifact(
        id="art-e08",
        library_file_id="file-e08",
        artifact_type=LibraryFileArtifactType.danmu_xml,
        expected_path="/data/library/tv/Show/Season 01/Show - S01E08.xml",
        status=LibraryFileArtifactStatus.skipped,
        last_error="no_danmu",
        created_at=1798625137.0,
        updated_at=1798626763.0,
    )
    art_sub = LibraryFileArtifact(
        id="art-sub",
        library_file_id="file-e08",
        artifact_type="subtitle",
        expected_path="/data/library/tv/Show/Season 01/Show - S01E08.zh.srt",
        status=LibraryFileArtifactStatus.succeeded,
        created_at=1798625137.0,
        updated_at=1798626764.0,
    )
    sub_view = MediaSubscriptionStateView(
        media_id=media_id,
        season_number=1,
        active=True,
        followed=True,
        sub_id="sub-1",
    )
    with (
        patch("app.services.application.workflows.mcp.handlers.subscription_query_service.get_current", new=AsyncMock(return_value=sub_view)),
        patch("app.services.application.workflows.mcp.handlers.library_service.get_files_by_media", new=AsyncMock(return_value=[file_e08])),
        patch("app.services.application.workflows.mcp.handlers.library_service.is_primary_file", return_value=True),
        patch("app.services.application.workflows.mcp.handlers.library_service.get_artifacts_by_file_ids", new=AsyncMock(return_value=[art_e08, art_sub])),
        patch("app.services.application.workflows.mcp.handlers.library_service.build_file_exists_map", return_value={"file-e08": True}),
        patch("app.services.application.workflows.mcp.handlers.download_service.list_media_tasks_for_overview", new=AsyncMock(return_value=[])),
    ):
        status_res = _rpc(
            client,
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {"name": "get_media_status", "arguments": {"media_id": "tmdb:tv:286160", "season_number": 1}},
            },
            token="read-secret-token",
        ).json()
    status_data = json.loads(status_res["result"]["content"][0]["text"])
    assert status_data["subscription_active"] is True
    assert status_data["file_count"] == 1
    assert status_data["files"][0]["episode_number"] == 8
    assert status_data["files"][0]["artifacts"][0]["last_error"] == "no_danmu"

    # 3. generate_danmu filters by episode_numbers including multi-episode files
    file_e07_e08 = file_e08.model_copy(
        update={
            "id": "file-e07-e08",
            "file_name": "Show - S01E07-E08.mkv",
            "resource_attributes": ResourceAttributes(seasons=[1], episodes=[7, 8]),
        }
    )
    file_e06 = file_e08.model_copy(
        update={
            "id": "file-e06",
            "file_name": "Show - S01E06.mkv",
            "resource_attributes": ResourceAttributes(seasons=[1], episodes=[6]),
        }
    )
    run_danmu_mock = AsyncMock(return_value=1)
    with (
        patch("app.services.application.workflows.mcp.handlers.library_service.get_files_by_media", new=AsyncMock(return_value=[file_e06, file_e07_e08])),
        patch("app.services.application.workflows.mcp.handlers.library_service.is_primary_file", return_value=True),
        patch("app.services.application.workflows.mcp.handlers.danmu_application_service.run_for_library_files", run_danmu_mock),
    ):
        gen_res = _rpc(
            client,
            {
                "jsonrpc": "2.0",
                "id": 12,
                "method": "tools/call",
                "params": {
                    "name": "generate_danmu",
                    "arguments": {"media_id": "tmdb:tv:286160", "season_number": 1, "episode_numbers": [8]},
                },
            },
            token="operate-secret-token",
        ).json()
    gen_data = json.loads(gen_res["result"]["content"][0]["text"])
    assert gen_data["matched_file_count"] == 1
    assert gen_data["generated_count"] == 1
    assert [f.id for f in run_danmu_mock.await_args.args[0]] == ["file-e07-e08"]

    # 4. trigger_scheduler_job
    trigger_mock = AsyncMock()
    with patch("app.services.application.workflows.mcp.handlers.scheduler_runtime_service.trigger_job", trigger_mock):
        trig_res = _rpc(
            client,
            {
                "jsonrpc": "2.0",
                "id": 13,
                "method": "tools/call",
                "params": {"name": "trigger_scheduler_job", "arguments": {"job_id": "danmu.backfill"}},
            },
            token="operate-secret-token",
        ).json()
    assert json.loads(trig_res["result"]["content"][0]["text"]) == {"job_id": "danmu.backfill", "triggered": True}
    trigger_mock.assert_awaited_once_with("danmu.backfill")

    # 5. Unknown method -> -32601, invalid tool arguments -> -32602, missing jsonrpc -> -32600
    unknown_res = _rpc(client, {"jsonrpc": "2.0", "id": 14, "method": "foo/bar"}, token="read-secret-token").json()
    assert unknown_res["error"]["code"] == -32601

    bad_args = _rpc(
        client,
        {"jsonrpc": "2.0", "id": 15, "method": "tools/call", "params": {"name": "search_media", "arguments": {}}},
        token="read-secret-token",
    ).json()
    assert bad_args["error"]["code"] == -32602

    bad_envelope = _rpc(client, {"id": 16, "method": "ping"}, token="read-secret-token").json()
    assert bad_envelope["error"]["code"] == -32600

    # 6. TV get_media_status without season_number returns error instead of silently defaulting to season 1
    missing_season = _rpc(
        client,
        {
            "jsonrpc": "2.0",
            "id": 17,
            "method": "tools/call",
            "params": {"name": "get_media_status", "arguments": {"media_id": "tmdb:tv:286160"}},
        },
        token="read-secret-token",
    ).json()
    assert missing_season["result"]["isError"] is True
    assert json.loads(missing_season["result"]["content"][0]["text"])["error"] == "backendErrors.seasonRequired"

    # 7. Enum values and string artifact types (such as 'subtitle') serialized cleanly
    assert status_data["files"][0]["artifacts"][0]["artifact_type"] == "danmu_xml"
    assert status_data["files"][0]["artifacts"][0]["status"] == "skipped"
    assert status_data["files"][0]["artifacts"][1]["artifact_type"] == "subtitle"
    assert status_data["files"][0]["artifacts"][1]["status"] == "succeeded"

    # 8. list_active_tasks filters active statuses and filters season_number before applying limit
    media_info = MediaFullInfo(media_id=media_id, title="Show", year=2026, media_type=MediaType.tv)
    task_s1 = TaskData(
        id="task-s1",
        media_id=media_id,
        torrent_hash="hash-s1",
        status=TaskStatus.DOWNLOADING,
        progress=0.5,
        context=TaskContext(
            download_url="https://example.com/s1.torrent",
            media=media_info,
            directory_id="dir-1",
            title="Show S01",
            resource_title="Show S01E01",
            season=1,
        ),
    )
    task_s2 = TaskData(
        id="task-s2",
        media_id=media_id,
        torrent_hash="hash-s2",
        status=TaskStatus.TRANSFERRING,
        progress=1.0,
        context=TaskContext(
            download_url="https://example.com/s2.torrent",
            media=media_info,
            directory_id="dir-1",
            title="Show S02",
            resource_title="Show S02E01",
            season=2,
        ),
    )
    list_tasks_mock = AsyncMock(return_value=[task_s1, task_s2])
    with (
        patch("app.services.application.workflows.mcp.handlers.download_service.list_media_tasks_for_overview", list_tasks_mock),
        patch(
            "app.services.application.workflows.mcp.handlers.download_service.resolve_task_episode_coverage",
            side_effect=lambda task: (1 if task.id == "task-s1" else 2, [1]),
        ),
    ):
        tasks_res = _rpc(
            client,
            {
                "jsonrpc": "2.0",
                "id": 18,
                "method": "tools/call",
                "params": {
                    "name": "list_active_tasks",
                    "arguments": {"media_id": "tmdb:tv:286160", "season_number": 2, "limit": 1},
                },
            },
            token="read-secret-token",
        ).json()
    tasks_data = json.loads(tasks_res["result"]["content"][0]["text"])
    assert len(tasks_data) == 1
    assert tasks_data[0]["task_id"] == "task-s2"
    assert tasks_data[0]["season_number"] == 2
    assert tasks_data[0]["status"] == "transferring"
    called_statuses = list_tasks_mock.await_args.kwargs["status"]
    assert TaskStatus.COMPLETED not in called_statuses
    assert TaskStatus.DOWNLOADING in called_statuses

    # 9. search_media forces TMDB source so results include canonical media_id
    search_mock = AsyncMock(return_value=[])
    with patch("app.services.application.workflows.mcp.handlers.media_service.search", search_mock):
        _rpc(
            client,
            {"jsonrpc": "2.0", "id": 19, "method": "tools/call", "params": {"name": "search_media", "arguments": {"query": "Show"}}},
            token="read-secret-token",
        )
    assert search_mock.await_args.kwargs["source"] == BrowseSource.tmdb

    # 10. TV generate_danmu without season_number returns seasonRequired error
    gen_no_season = _rpc(
        client,
        {
            "jsonrpc": "2.0",
            "id": 20,
            "method": "tools/call",
            "params": {"name": "generate_danmu", "arguments": {"media_id": "tmdb:tv:286160"}},
        },
        token="operate-secret-token",
    ).json()
    assert gen_no_season["result"]["isError"] is True
    assert json.loads(gen_no_season["result"]["content"][0]["text"])["error"] == "backendErrors.seasonRequired"

    # 11. set_subscription_state fills omitted boolean fields from existing state
    set_state_mock = AsyncMock(
        return_value=type("Change", (), {"view": sub_view.model_copy(update={"active": False, "followed": True})})()
    )
    with (
        patch("app.services.application.workflows.mcp.handlers.subscription_query_service.get_state", new=AsyncMock(return_value=sub_view)),
        patch("app.services.application.workflows.mcp.handlers.subscription_command_service.set_subscription_state", set_state_mock),
    ):
        sub_res = _rpc(
            client,
            {
                "jsonrpc": "2.0",
                "id": 22,
                "method": "tools/call",
                "params": {
                    "name": "set_subscription_state",
                    "arguments": {"media_id": "tmdb:tv:286160", "season_number": 1, "active": False},
                },
            },
            token="operate-secret-token",
        ).json()
    assert sub_res["result"]["isError"] is False
    sent_cmd = set_state_mock.await_args.args[1]
    assert sent_cmd.active is False
    assert sent_cmd.followed is True

    # 12. list_recent_actions uses action_names/statuses and filters season_number before applying limit
    action_s1 = ActionRecord(
        id="act-s1",
        ts=100.0,
        kind=ActionKind.addon,
        action_name="danmu.generate",
        status=ActionStatus.skipped,
        actor=ActionActor.system,
        trigger=ActionTrigger.scheduler,
        source=ActionSource.addon,
        target_type=ActionTargetType.danmu_sidecar,
        target_id="/s1.mkv",
        media=MediaIdentity(media_id=media_id, title="Show", year=2026, media_type=MediaType.tv, season_number=1),
    )
    action_s2 = action_s1.model_copy(
        update={
            "id": "act-s2",
            "target_id": "/s2.mkv",
            "media": MediaIdentity(media_id=media_id, title="Show", year=2026, media_type=MediaType.tv, season_number=2),
        }
    )
    with patch(
        "app.services.application.workflows.mcp.handlers.action_service.list_actions",
        autospec=True,
        return_value=(2, [action_s1, action_s2]),
    ) as list_actions_mock:
        actions_res = _rpc(
            client,
            {
                "jsonrpc": "2.0",
                "id": 23,
                "method": "tools/call",
                "params": {
                    "name": "list_recent_actions",
                    "arguments": {
                        "media_id": "tmdb:tv:286160",
                        "season_number": 2,
                        "action_name": "danmu.generate",
                        "status": "skipped",
                        "limit": 1,
                    },
                },
            },
            token="read-secret-token",
        ).json()
    assert actions_res["result"]["isError"] is False
    actions_data = json.loads(actions_res["result"]["content"][0]["text"])
    assert [item["id"] for item in actions_data] == ["act-s2"]
    assert list_actions_mock.call_args.kwargs["action_names"] == ["danmu.generate"]
