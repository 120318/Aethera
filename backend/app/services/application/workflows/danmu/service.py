import asyncio
import logging
from datetime import datetime
from pathlib import Path
import time

from app.core.action_context import action_context, get_current_action_id
from app.schemas.config import DanmuAddonConfig
from app.schemas.media_id import MediaID
from app.schemas.exception import InvalidRequestException, MediaNotFoundException, ResourceNotFoundException
from app.schemas.domain.action import (
    ActionActor,
    ActionKind,
    ActionRecord,
    ActionSource,
    ActionStatus,
    ActionTargetType,
    ActionTrigger,
)
from app.schemas.domain.action_meta import DanmuGenerateQueuedActionMeta
from app.schemas.domain.addon_events import DanmuGenerationBatchResult, DanmuGenerationOutcome, ImportedMediaFile, MediaImportCompletedEventMeta
from app.schemas.domain.event import Event, EventActor, EventType
from app.schemas.domain.library import LibraryFile, LibraryFileArtifact, LibraryFileArtifactStatus
from app.schemas.domain.media import MediaFullInfo
from app.services.audit.action_catalog import ACTION_NAME_DANMU_GENERATE
from app.services.audit.action_service import action_service
from app.services.audit.workflow_event_emitters import emit_danmu_generate_event
from app.services.config.settings_service import settings_service
from app.services.application.workflows.danmu.artifact_commit import danmu_artifact_committer
from app.services.application.workflows.danmu.backfill_policy import (
    absolute_episode_number,
    episode_number_for_file,
    existing_refresh_comment_count,
    is_recent_import_candidate,
    season_number_for_file,
    should_backfill_video,
)
from app.services.application.workflows.danmu.event_summary import emit_generation_summary
from app.services.application.workflows.danmu.source_resolver import danmu_source_resolver
from app.services.domain.library.file_version import library_file_version
from app.services.application.workflows.scoped_seasons import (
    event_season_number,
    library_file_season_number,
    library_files_season_number,
    positive_season_number,
)
from app.services.integration.danmu.models import DanmuFetchInput
from app.services.integration.danmu.service import danmu_provider_service
from app.services.application.workflows.media_server_sync import refresh_media_server
from app.utils.library_paths import build_library_file_path

logger = logging.getLogger("app.application.danmu")
DANMU_GENERATION_TIMEOUT_SECONDS = 900


class DanmuApplicationService:
    def __init__(self) -> None:
        self._last_full_backfill_at: float | None = None

    @staticmethod
    def _require_enabled(config: DanmuAddonConfig) -> None:
        if not config.enabled or not config.directory_ids:
            raise InvalidRequestException("backendErrors.addonDisabled", params={"addon_id": "danmu"})

    def config(self) -> DanmuAddonConfig:
        return settings_service.get_addons_config().danmu

    async def can_generate_for_media(self, media_id: MediaID, *, season_number: int | None = None) -> bool:
        config = self.config()
        if not config.enabled or not config.directory_ids:
            return False
        resolved_season_number = positive_season_number(season_number)
        if media_id.media_type.value == "tv" and resolved_season_number is None:
            return False
        media = await danmu_source_resolver.media_with_fetchable_source(
            media_id,
            season_number=resolved_season_number,
            config=config,
        )
        return bool(media and danmu_source_resolver.has_fetchable_vendor(media, config))

    async def handle_event(self, event: Event) -> DanmuGenerationBatchResult:
        if event.type != EventType.MEDIA_IMPORT_COMPLETED:
            return DanmuGenerationBatchResult()
        config = self.config()
        if not config.enabled or not config.directory_ids:
            return DanmuGenerationBatchResult()
        try:
            meta = MediaImportCompletedEventMeta.model_validate_json(event.meta)
        except ValueError as exc:
            logger.warning("Danmu skipped: invalid media import meta event=%s error=%s", event.id, exc)
            return DanmuGenerationBatchResult()
        if not meta.media_id:
            return DanmuGenerationBatchResult()
        if meta.directory_id not in config.directory_ids:
            return DanmuGenerationBatchResult()
        from app.services.domain.library.service import library_service

        library_files = await library_service.get_files_by_task(meta.task_id)
        season_number = event_season_number(event, meta.media_id) if meta.media_id.media_type.value == "tv" else None
        if meta.media_id.media_type.value == "tv" and season_number is None:
            season_number = library_files_season_number(library_files)
        if meta.media_id.media_type.value == "tv" and season_number is None:
            logger.warning("Danmu skipped: missing season media=%s", meta.media_id)
            return DanmuGenerationBatchResult()
        media = await danmu_source_resolver.media_with_fetchable_source(
            meta.media_id,
            season_number=season_number,
            config=config,
        )
        if not media:
            logger.warning("Danmu skipped: media info unavailable media=%s", meta.media_id)
            return DanmuGenerationBatchResult()
        library_files_by_path = {
            str(build_library_file_path(library_file.path, library_file.file_name)): library_file
            for library_file in library_files
            if library_file.id
        }
        imported_files = meta.imported_files or [
            ImportedMediaFile(destination_path=meta.file_path, episode_number=None)
        ]
        outcomes: list[DanmuGenerationOutcome] = []
        for imported_file in imported_files:
            video_path = Path(imported_file.destination_path)
            if not imported_file.destination_path:
                continue
            library_file = library_files_by_path.get(str(video_path))
            if library_file is None:
                logger.warning("Danmu skipped: imported library file unavailable path=%s", video_path)
                continue
            outcomes.append(
                await self._generate_for_video(
                    media,
                    video_path,
                    imported_file.episode_number,
                    trigger=ActionTrigger.event,
                    event=event,
                    config=config,
                    library_file=library_file,
                )
            )
        emit_generation_summary(media, outcomes, correlation_id=event.id)
        return DanmuGenerationBatchResult.from_outcomes(outcomes)

    async def run_backfill(self) -> None:
        config = self.config()
        if not config.enabled or not config.backfill_enabled or not config.directory_ids:
            return

        from app.services.domain.library.service import library_service

        all_files = await library_service.list_files()
        now = time.monotonic()
        run_full_sweep = (
            self._last_full_backfill_at is None
            or (now - self._last_full_backfill_at) >= config.backfill_interval_seconds
        )
        files = (
            all_files
            if run_full_sweep
            else [library_file for library_file in all_files if is_recent_import_candidate(library_file)]
        )
        if files:
            await self._run_scheduled_sweep(files, config)
        if run_full_sweep:
            self._last_full_backfill_at = time.monotonic()

    async def _run_scheduled_sweep(
        self,
        files: list[LibraryFile],
        config: DanmuAddonConfig,
    ) -> None:
        from app.services.domain.library.service import library_service

        artifacts_by_file_id: dict[str, list[LibraryFileArtifact]] = {}
        artifacts = await library_service.get_artifacts_by_file_ids([library_file.id for library_file in files])
        for artifact in artifacts:
            artifacts_by_file_id.setdefault(artifact.library_file_id, []).append(artifact)
        media_cache: dict[str, MediaFullInfo | None] = {}
        outcomes_by_media: dict[str, list[DanmuGenerationOutcome]] = {}
        for library_file in files:
            if not library_service.is_primary_file(library_file):
                continue
            if library_file.directory_id not in config.directory_ids:
                continue
            video_path = build_library_file_path(library_file.path, library_file.file_name)
            if not video_path.exists():
                continue
            season_number = library_file_season_number(library_file) if library_file.media_id.media_type.value == "tv" else None
            media_key = f"{library_file.media_id}:season={season_number or ''}"
            if media_key not in media_cache:
                media_cache[media_key] = await danmu_source_resolver.media_with_fetchable_source(
                    library_file.media_id,
                    season_number=season_number,
                    config=config,
                )
            media = media_cache[media_key]
            if not media or not danmu_source_resolver.has_fetchable_vendor(media, config):
                continue
            if not self._should_backfill_video(
                media,
                library_file,
                video_path,
                config,
                artifacts=artifacts_by_file_id.get(library_file.id, []),
            ):
                continue
            had_existing_sidecars = existing_refresh_comment_count(video_path, config, ActionTrigger.scheduler) is not None
            outcome = await self._generate_for_video(
                media,
                video_path,
                episode_number_for_file(library_file),
                trigger=ActionTrigger.scheduler,
                event=None,
                config=config,
                library_file=library_file,
            )
            if not had_existing_sidecars:
                outcomes_by_media.setdefault(media_key, []).append(outcome)
        for media_key, outcomes in outcomes_by_media.items():
            media = media_cache[media_key]
            if media:
                emit_generation_summary(media, outcomes)

    async def run_for_task(self, task_id: str) -> int:
        config = self.config()
        self._require_enabled(config)

        from app.services.domain.library.service import library_service

        library_files = await library_service.get_files_by_task(task_id)
        return await self.run_for_library_files(library_files, task_id=task_id)

    async def run_for_library_files(self, library_files: list[LibraryFile], *, task_id: str | None = None) -> int:
        config = self.config()
        self._require_enabled(config)

        from app.services.domain.library.service import library_service

        primary_files = [
            library_file
            for library_file in library_files
            if library_service.is_primary_file(library_file) and library_service.file_exists(library_file)
        ]
        if not primary_files:
            raise ResourceNotFoundException("backendErrors.resourceFileNotFound")

        season_number = library_files_season_number(primary_files) if primary_files[0].media_id.media_type.value == "tv" else None
        media = await danmu_source_resolver.media_with_fetchable_source(
            primary_files[0].media_id,
            season_number=season_number,
            config=config,
        )
        if not media:
            raise MediaNotFoundException()
        if not danmu_source_resolver.has_fetchable_vendor(media, config):
            raise InvalidRequestException("backendErrors.danmuSourceUnavailable")

        generated = 0
        outcomes: list[DanmuGenerationOutcome] = []
        for library_file in primary_files:
            video_path = build_library_file_path(library_file.path, library_file.file_name)
            if library_file.directory_id not in config.directory_ids:
                continue
            outcome = await self._generate_for_video(
                media,
                video_path,
                episode_number_for_file(library_file),
                trigger=ActionTrigger.manual,
                event=None,
                config=config,
                task_id=task_id or library_file.task_id,
                library_file=library_file,
            )
            outcomes.append(outcome)
            if outcome.status == ActionStatus.completed:
                generated += 1
        emit_generation_summary(media, outcomes, actor=EventActor.user)
        if generated == 0:
            raise InvalidRequestException("backendErrors.danmuGenerationEmpty")
        return generated

    async def can_run_for_library_files(self, library_files: list[LibraryFile], *, media: MediaFullInfo | None = None) -> bool:
        config = self.config()
        if not config.enabled or not config.directory_ids:
            return False

        from app.services.domain.library.service import library_service

        primary_files = [
            library_file
            for library_file in library_files
            if library_service.is_primary_file(library_file) and library_service.file_exists(library_file)
        ]
        if not primary_files:
            return False

        season_number = library_files_season_number(primary_files) if primary_files[0].media_id.media_type.value == "tv" else None
        resolved_media = media or await danmu_source_resolver.media_with_fetchable_source(
            primary_files[0].media_id,
            season_number=season_number,
            config=config,
        )
        if not resolved_media or not danmu_source_resolver.has_fetchable_vendor(resolved_media, config):
            return False

        return any(library_file.directory_id in config.directory_ids for library_file in primary_files)

    async def _generate_for_video(
        self,
        media: MediaFullInfo,
        video_path: Path,
        episode_number: int | None,
        *,
        trigger: ActionTrigger,
        event: Event | None,
        config: DanmuAddonConfig,
        task_id: str | None = None,
        library_file: LibraryFile,
    ) -> DanmuGenerationOutcome:
        action_id, owns_action = self._resolve_generation_action(
            event=event,
            trigger=trigger,
            media=media,
            video_path=str(video_path),
            episode_number=episode_number,
            task_id=task_id,
        )
        if not danmu_source_resolver.has_fetchable_vendor(media, config):
            if owns_action:
                action_service.mark_skipped(action_id, message_params={"reason": "no_source"})
            return DanmuGenerationOutcome(
                status=ActionStatus.skipped,
                video_path=str(video_path),
                episode_number=episode_number,
                action_id=action_id,
                task_id=task_id or (event.task_id if event else None),
            )
        if owns_action:
            action_service.mark_running(action_id, started_at=datetime.now())
        event_task_id = task_id or (event.task_id if event else None)
        initial_version = library_file_version(library_file)
        existing_comment_count = existing_refresh_comment_count(video_path, config, trigger)
        try:
            await danmu_artifact_committer.mark_status(
                library_file,
                initial_version,
                config,
                LibraryFileArtifactStatus.pending,
            )
            async with asyncio.timeout(DANMU_GENERATION_TIMEOUT_SECONDS):
                with action_context(action_id):
                    result = await danmu_provider_service.fetch(
                        media.vendors,
                        DanmuFetchInput(
                            media_type=media.media_type,
                            episode_number=episode_number,
                            absolute_episode_number=absolute_episode_number(
                                media,
                                season_number_for_file(library_file),
                                episode_number,
                            ),
                            episode_count=media.episodes_count,
                            title=media.title,
                            season_number=season_number_for_file(library_file),
                        ),
                        config.providers,
                    )
                    if existing_comment_count is not None and (not result or len(result.comments) <= existing_comment_count):
                        return await self._preserve_existing_refresh(
                            library_file, initial_version, config,
                            video_path=video_path, episode_number=episode_number,
                            action_id=action_id, owns_action=owns_action, task_id=event_task_id,
                            reason="unchanged", provider=result.provider if result else None,
                        )
                    if not result or not result.comments:
                        await danmu_artifact_committer.mark_status(
                            library_file, initial_version, config,
                            LibraryFileArtifactStatus.skipped, last_error="no_danmu", ignore_stale=True,
                        )
                        if owns_action:
                            action_service.mark_skipped(action_id, message_params={"reason": "no_danmu"})
                        logger.info("Danmu skipped: no comments returned path=%s", video_path)
                        return DanmuGenerationOutcome(
                            status=ActionStatus.skipped, video_path=str(video_path),
                            episode_number=episode_number, action_id=action_id,
                            task_id=event_task_id, provider=result.provider if result else None,
                        )
                    commit = await danmu_artifact_committer.commit(
                        library_file,
                        initial_version,
                        result,
                        config,
                        preserve_existing_on_refresh=existing_comment_count is not None,
                    )
                    if commit.duration_mismatch or commit.preserved_existing:
                        reason = "duration_mismatch" if commit.duration_mismatch else "unchanged"
                        if owns_action:
                            action_service.mark_skipped(action_id, message_params={"reason": reason})
                        return DanmuGenerationOutcome(
                            status=ActionStatus.skipped, video_path=str(commit.video_path),
                            episode_number=episode_number, action_id=action_id,
                            task_id=event_task_id, provider=result.provider,
                        )
                    logger.info(
                        "Danmu generated: provider=%s path=%s xml=%s ass=%s",
                        result.provider,
                        commit.video_path,
                        commit.xml_path,
                        commit.ass_path,
                    )
                    await self._refresh_media_server(media, commit.video_path)
                    outcome = DanmuGenerationOutcome(
                        status=ActionStatus.completed,
                        video_path=str(commit.video_path),
                        episode_number=episode_number,
                        action_id=action_id,
                        task_id=event_task_id,
                        provider=result.provider,
                        xml_path=str(commit.xml_path) if commit.xml_path else None,
                        ass_path=str(commit.ass_path) if commit.ass_path else None,
                    )
            if owns_action:
                action_service.mark_completed(action_id)
            return outcome
        except TimeoutError:
            error = f"danmu generation timed out after {DANMU_GENERATION_TIMEOUT_SECONDS} seconds"
            logger.warning("Danmu generation timed out: path=%s", video_path)
            if existing_comment_count is not None:
                return await self._preserve_existing_refresh(
                    library_file, initial_version, config,
                    video_path=video_path, episode_number=episode_number,
                    action_id=action_id, owns_action=owns_action, task_id=event_task_id, reason="refresh_deferred",
                )
            await danmu_artifact_committer.mark_status(
                library_file,
                initial_version,
                config,
                LibraryFileArtifactStatus.failed,
                last_error=error,
                ignore_stale=True,
            )
            if owns_action:
                action_service.mark_failed(action_id, error=error)
            return DanmuGenerationOutcome(
                status=ActionStatus.failed,
                video_path=str(video_path),
                episode_number=episode_number,
                action_id=action_id,
                task_id=event_task_id,
                error=error,
            )
        except asyncio.CancelledError:
            logger.warning("Danmu generation cancelled: path=%s", video_path)
            if existing_comment_count is not None:
                await danmu_artifact_committer.mark_status(
                    library_file, initial_version, config, LibraryFileArtifactStatus.succeeded, ignore_stale=True,
                )
                if owns_action:
                    action_service.mark_failed(action_id, error="cancelled")
                raise
            await danmu_artifact_committer.mark_status(
                library_file,
                initial_version,
                config,
                LibraryFileArtifactStatus.failed,
                last_error="cancelled",
                ignore_stale=True,
            )
            if owns_action:
                action_service.mark_failed(action_id, error="cancelled")
            emit_danmu_generate_event(
                EventType.DANMU_GENERATE_FAILED,
                media,
                video_path,
                episode_number,
                action_id,
                event_task_id,
                error="cancelled",
                actor=EventActor.user if trigger == ActionTrigger.manual else EventActor.system,
                correlation_id=event.id if event else None,
            )
            raise
        except Exception as exc:
            logger.exception("Danmu generation failed: path=%s", video_path)
            if existing_comment_count is not None:
                return await self._preserve_existing_refresh(
                    library_file, initial_version, config,
                    video_path=video_path, episode_number=episode_number,
                    action_id=action_id, owns_action=owns_action, task_id=event_task_id, reason="refresh_deferred",
                )
            await danmu_artifact_committer.mark_status(
                library_file,
                initial_version,
                config,
                LibraryFileArtifactStatus.failed,
                last_error=str(exc),
                ignore_stale=True,
            )
            if owns_action:
                action_service.mark_failed(action_id, error=str(exc))
            return DanmuGenerationOutcome(
                status=ActionStatus.failed,
                video_path=str(video_path),
                episode_number=episode_number,
                action_id=action_id,
                task_id=event_task_id,
                error=str(exc),
            )

    @staticmethod
    async def _preserve_existing_refresh(
        library_file: LibraryFile, initial_version, config: DanmuAddonConfig, *,
        video_path: Path, episode_number: int | None, action_id: str,
        owns_action: bool, task_id: str | None, reason: str, provider: str | None = None,
    ) -> DanmuGenerationOutcome:
        await danmu_artifact_committer.mark_status(
            library_file, initial_version, config, LibraryFileArtifactStatus.succeeded, ignore_stale=True,
        )
        if owns_action:
            action_service.mark_skipped(action_id, message_params={"reason": reason})
        return DanmuGenerationOutcome(
            status=ActionStatus.skipped, video_path=str(video_path), episode_number=episode_number,
            action_id=action_id, task_id=task_id, provider=provider,
        )

    def _should_backfill_video(
        self, media: MediaFullInfo, library_file: LibraryFile, video_path: Path,
        config: DanmuAddonConfig, *, artifacts: list[LibraryFileArtifact] | None = None,
    ) -> bool:
        return should_backfill_video(media, library_file, video_path, config, artifacts=artifacts)

    async def _refresh_media_server(self, media: MediaFullInfo, video_path: Path) -> None:
        try:
            await refresh_media_server(media, str(video_path))
        except Exception as exc:
            logger.warning("Danmu media server refresh failed: media=%s path=%s error=%s", media.media_id, video_path, exc)

    def _resolve_generation_action(
        self,
        *,
        event: Event | None,
        trigger: ActionTrigger,
        media: MediaFullInfo,
        video_path: str,
        episode_number: int | None,
        task_id: str | None = None,
    ) -> tuple[str, bool]:
        current_action_id = get_current_action_id()
        if trigger == ActionTrigger.manual and current_action_id:
            return current_action_id, False
        return self._create_action(
            event=event,
            trigger=trigger,
            media=media,
            video_path=video_path,
            episode_number=episode_number,
            task_id=task_id,
        ).id, True

    def _create_action(
        self,
        *,
        event: Event | None,
        trigger: ActionTrigger,
        media: MediaFullInfo,
        video_path: str,
        episode_number: int | None,
        task_id: str | None = None,
    ) -> ActionRecord:
        return action_service.create_action(
            kind=ActionKind.addon,
            action_name=ACTION_NAME_DANMU_GENERATE,
            status=ActionStatus.queued,
            actor=ActionActor.system,
            trigger=trigger,
            source=ActionSource.addon,
            target_type=ActionTargetType.danmu_sidecar,
            target_id=video_path,
            media=media,
            task_id=task_id or (event.task_id if event else None),
            subscription_id=event.subscription_id if event else None,
            correlation_id=event.correlation_id if event else None,
            meta=DanmuGenerateQueuedActionMeta(
                video_path=video_path,
                episode_number=episode_number,
                trigger_event_type=event.type if event else None,
                trigger_event_id=event.id if event else None,
            ),
        )


danmu_application_service = DanmuApplicationService()
