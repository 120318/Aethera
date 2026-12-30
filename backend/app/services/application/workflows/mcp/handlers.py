from __future__ import annotations

import json

from pydantic import BaseModel

from app.schemas.config import BrowseSource
from app.schemas.domain.action import ActionRecord
from app.schemas.domain.download import TaskData, TaskStatus
from app.schemas.domain.event import Event
from app.schemas.domain.library import LibraryFile, LibraryFileArtifact
from app.schemas.domain.media import MediaTarget
from app.schemas.domain.media_subscription_state import (
    resolve_upgrade_policy_for_mode,
    resolve_view_subscription_mode,
)
from app.schemas.domain.media_types import MediaType
from app.schemas.exception import InvalidRequestException, ResourceNotFoundException
from app.schemas.runtime.mcp import (
    EmptyToolInput,
    FillMissingSubtitlesToolInput,
    GenerateDanmuToolInput,
    ListActiveTasksToolInput,
    ListRecentActionsToolInput,
    ListRecentEventsToolInput,
    McpArtifactStatusItem,
    McpDanmuConfigResult,
    McpGenerateDanmuResult,
    McpLibraryFileStatusItem,
    McpMediaStatusResult,
    McpSubscriptionItem,
    McpTaskSummaryItem,
    McpTriggerJobResult,
    MediaStatusToolInput,
    RunSubscriptionToolInput,
    SearchMediaToolInput,
    SetSubscriptionStateToolInput,
    TriggerSchedulerJobToolInput,
)
from app.schemas.runtime.subscription_lifecycle import SetSubscriptionStateCommand
from app.services.application.workflows.danmu.backfill_policy import (
    episode_number_for_file,
    season_number_for_file,
)
from app.services.application.workflows.danmu.service import danmu_application_service
from app.services.application.workflows.subscription.run import subscription_run_application_service
from app.services.application.workflows.subtitles.service import subtitle_application_service
from app.services.audit.action_service import action_service
from app.services.audit.event_service import event_service
from app.services.domain.download import download_service
from app.services.domain.library.service import library_service
from app.services.domain.media import media_service
from app.services.domain.subscription.command_service import subscription_command_service
from app.services.domain.subscription.query_service import subscription_query_service
from app.services.platform.scheduler_runtime_service import scheduler_runtime_service


def _dump_json(model: BaseModel) -> str:
    return model.model_dump_json(exclude_none=True)


def _dump_list(items: list[BaseModel]) -> str:
    return json.dumps([item.model_dump(mode="json", exclude_none=True) for item in items], ensure_ascii=False)


ACTIVE_TASK_STATUSES: list[TaskStatus] = [
    TaskStatus.PENDING,
    TaskStatus.DOWNLOADING,
    TaskStatus.PAUSED,
    TaskStatus.ERROR,
    TaskStatus.FINISHED,
    TaskStatus.TRANSFERRING,
    TaskStatus.MIGRATING,
]


def _summarize_tasks(
    tasks: list[TaskData],
    *,
    season_number: int | None = None,
    limit: int = 20,
) -> list[McpTaskSummaryItem]:
    items: list[McpTaskSummaryItem] = []
    for task in tasks:
        task_season, _episodes = download_service.resolve_task_episode_coverage(task)
        if season_number is not None and task_season != season_number:
            continue
        items.append(
            McpTaskSummaryItem(
                task_id=task.id,
                media_id=str(task.media_id),
                season_number=task_season,
                title=task.context.resource_title or task.context.title or task.id,
                status=task.status,
                progress=task.progress,
                error_key=task.error_key,
                updated_at=task.updated_at.isoformat(),
            )
        )
        if len(items) >= limit:
            break
    return items


async def handle_search_media(arguments_json: str) -> str:
    payload = SearchMediaToolInput.model_validate_json(arguments_json)
    results = await media_service.search(
        payload.query,
        media_type=payload.media_type,
        start=0,
        limit=payload.limit,
        year=payload.year,
        source=BrowseSource.tmdb,
    )
    return _dump_list(results)


async def handle_get_media_status(arguments_json: str) -> str:
    payload = MediaStatusToolInput.model_validate_json(arguments_json)
    if payload.media_id.media_type == MediaType.tv and payload.season_number is None:
        raise InvalidRequestException("backendErrors.seasonRequired")
    season = payload.season_number if payload.media_id.media_type == MediaType.tv else None
    target = MediaTarget(media_id=payload.media_id, season_number=season)
    sub_view = await subscription_query_service.get_current(target)

    files = await library_service.get_files_by_media(payload.media_id, season=target.season_number)
    primary_files = [item for item in files if library_service.is_primary_file(item)]
    artifacts = await library_service.get_artifacts_by_file_ids([item.id for item in primary_files])
    artifacts_by_file_id: dict[str, list[LibraryFileArtifact]] = {}
    for artifact in artifacts:
        artifacts_by_file_id.setdefault(artifact.library_file_id, []).append(artifact)
    exists_map = library_service.build_file_exists_map(primary_files)

    file_items: list[McpLibraryFileStatusItem] = []
    for item in primary_files:
        file_artifacts = [
            McpArtifactStatusItem(
                artifact_type=art.artifact_type,
                status=art.status,
                last_error=art.last_error,
                updated_at=art.updated_at,
                expected_path=art.expected_path,
            )
            for art in artifacts_by_file_id.get(item.id, [])
        ]
        file_items.append(
            McpLibraryFileStatusItem(
                file_id=item.id,
                file_name=item.file_name,
                episode_number=episode_number_for_file(item),
                season_number=season_number_for_file(item),
                file_exists=exists_map.get(item.id, False),
                created_at=item.created_at,
                artifacts=file_artifacts,
            )
        )

    tasks = await download_service.list_media_tasks_for_overview(media_id=payload.media_id)
    task_items = _summarize_tasks(tasks, season_number=target.season_number, limit=20)

    result = McpMediaStatusResult(
        media_id=str(payload.media_id),
        season_number=target.season_number,
        subscription_active=bool(sub_view.active),
        subscription_followed=bool(sub_view.followed),
        subscription_id=sub_view.sub_id,
        file_count=len(file_items),
        files=file_items,
        tasks=task_items,
    )
    return _dump_json(result)


async def handle_list_subscriptions(arguments_json: str) -> str:
    EmptyToolInput.model_validate_json(arguments_json)
    subscriptions = await subscription_query_service.list_active()
    items = [
        McpSubscriptionItem(
            sub_id=sub.sub_id,
            media_id=str(sub.media_id),
            title=sub.media.title if sub.media else None,
            season_number=sub.season_number,
            active=sub.active,
            followed=sub.followed,
            directory_id=sub.directory_id,
        )
        for sub in subscriptions
    ]
    return _dump_list(items)


async def handle_list_active_tasks(arguments_json: str) -> str:
    payload = ListActiveTasksToolInput.model_validate_json(arguments_json)
    tasks = await download_service.list_media_tasks_for_overview(
        status=ACTIVE_TASK_STATUSES,
        media_id=payload.media_id,
    )
    items = _summarize_tasks(tasks, season_number=payload.season_number, limit=payload.limit)
    return _dump_list(items)


async def handle_list_scheduler_jobs(arguments_json: str) -> str:
    EmptyToolInput.model_validate_json(arguments_json)
    jobs = await scheduler_runtime_service.list_jobs()
    return _dump_json(jobs)


async def handle_list_recent_actions(arguments_json: str) -> str:
    payload = ListRecentActionsToolInput.model_validate_json(arguments_json)
    if payload.season_number is None:
        _total, actions = action_service.list_actions(
            limit=payload.limit,
            offset=0,
            media_id=payload.media_id,
            action_names=[payload.action_name] if payload.action_name else None,
            statuses=[payload.status] if payload.status else None,
        )
        return _dump_list(list(actions))

    matched: list[ActionRecord] = []
    offset = 0
    page_size = 200
    while len(matched) < payload.limit:
        total, page = action_service.list_actions(
            limit=page_size,
            offset=offset,
            media_id=payload.media_id,
            action_names=[payload.action_name] if payload.action_name else None,
            statuses=[payload.status] if payload.status else None,
        )
        if not page:
            break
        for action in page:
            if action.media is not None and action.media.season_number == payload.season_number:
                matched.append(action)
                if len(matched) >= payload.limit:
                    break
        offset += len(page)
        if offset >= total:
            break
    return _dump_list(matched)


async def handle_list_recent_events(arguments_json: str) -> str:
    payload = ListRecentEventsToolInput.model_validate_json(arguments_json)
    _total, events = event_service.list_events(
        limit=payload.limit,
        offset=0,
        media_id=payload.media_id,
        season_number=payload.season_number,
        keyword=payload.keyword,
    )
    items: list[Event] = list(events)
    return _dump_list(items)


async def handle_get_danmu_config(arguments_json: str) -> str:
    EmptyToolInput.model_validate_json(arguments_json)
    cfg = danmu_application_service.config()
    result = McpDanmuConfigResult(
        enabled=cfg.enabled,
        providers=list(cfg.providers),
        directory_ids=list(cfg.directory_ids),
        backfill_enabled=cfg.backfill_enabled,
        backfill_interval_seconds=cfg.backfill_interval_seconds,
        backfill_recent_days=cfg.backfill_recent_days,
        backfill_missing_window_days=cfg.backfill_missing_window_days,
        output_ass=cfg.output_ass,
        duration_tolerance_seconds=cfg.duration_tolerance_seconds,
    )
    return _dump_json(result)


async def handle_set_subscription_state(arguments_json: str) -> str:
    payload = SetSubscriptionStateToolInput.model_validate_json(arguments_json)
    if payload.media_id.media_type == MediaType.tv and payload.season_number is None:
        raise InvalidRequestException("backendErrors.seasonRequired")
    target = MediaTarget(
        media_id=payload.media_id,
        season_number=payload.season_number if payload.media_id.media_type == MediaType.tv else None,
    )
    existing = await subscription_query_service.get_state(target)
    mode = resolve_view_subscription_mode(payload.media_id, existing)
    next_active = payload.active if payload.active is not None else (existing.active if existing else False)
    next_followed = payload.followed if payload.followed is not None else (existing.followed if existing else False)
    change = await subscription_command_service.set_subscription_state(
        target,
        SetSubscriptionStateCommand(
            active=next_active,
            followed=next_followed,
            subscription_mode=mode,
            upgrade_policy=resolve_upgrade_policy_for_mode(
                payload.media_id,
                mode,
                requested_upgrade_policy=None,
                existing_upgrade_policy=existing.upgrade_policy if existing else None,
            ),
            target_filters=existing.target_filters if existing else None,
            target_filter_config_id=existing.target_filter_config_id if existing else None,
        ),
    )
    return _dump_json(change.view)


async def handle_run_subscription(arguments_json: str) -> str:
    payload = RunSubscriptionToolInput.model_validate_json(arguments_json)
    result = await subscription_run_application_service.run_one_by_sub_id(payload.sub_id)
    return _dump_json(result)


def _file_episode_numbers(library_file: LibraryFile) -> set[int]:
    attrs = library_file.resource_attributes
    if not attrs or not attrs.episodes:
        return set()
    return {int(episode) for episode in attrs.episodes}


async def handle_generate_danmu(arguments_json: str) -> str:
    payload = GenerateDanmuToolInput.model_validate_json(arguments_json)
    if payload.media_id.media_type == MediaType.tv and payload.season_number is None:
        raise InvalidRequestException("backendErrors.seasonRequired")
    season = payload.season_number if payload.media_id.media_type == MediaType.tv else None
    files = await library_service.get_files_by_media(payload.media_id, season=season)
    primary_files = [item for item in files if library_service.is_primary_file(item)]
    if payload.episode_numbers:
        wanted = set(payload.episode_numbers)
        primary_files = [item for item in primary_files if _file_episode_numbers(item) & wanted]
    if not primary_files:
        raise ResourceNotFoundException("backendErrors.resourceFileNotFound")
    generated = await danmu_application_service.run_for_library_files(primary_files)
    return _dump_json(
        McpGenerateDanmuResult(
            media_id=str(payload.media_id),
            season_number=payload.season_number,
            matched_file_count=len(primary_files),
            generated_count=generated,
        )
    )


async def handle_fill_missing_subtitles(arguments_json: str) -> str:
    payload = FillMissingSubtitlesToolInput.model_validate_json(arguments_json)
    result = await subtitle_application_service.fill_missing(payload.media_id, season_number=payload.season_number)
    return _dump_json(result)


async def handle_trigger_scheduler_job(arguments_json: str) -> str:
    payload = TriggerSchedulerJobToolInput.model_validate_json(arguments_json)
    await scheduler_runtime_service.trigger_job(payload.job_id)
    return _dump_json(McpTriggerJobResult(job_id=payload.job_id))
