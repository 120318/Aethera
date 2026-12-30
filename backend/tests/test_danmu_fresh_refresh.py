from __future__ import annotations

import asyncio
from datetime import date
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.schemas.config import DanmuAddonConfig
from app.schemas.domain.action import ActionStatus, ActionTrigger
from app.schemas.domain.library import (
    LibraryFile,
    LibraryFileArtifact,
    LibraryFileArtifactStatus,
    LibraryFileArtifactType,
)
from app.schemas.domain.media import MediaFullInfo
from app.schemas.domain.media_types import MediaType
from app.schemas.domain.vendor import Vendor
from app.schemas.media_id import MediaID
from app.services.application.workflows.danmu.artifact_commit import DanmuArtifactCommitResult, DanmuArtifactCommitter
from app.services.domain.library.file_version import library_file_version
from app.services.application.workflows.danmu.formatters import build_xml
from app.services.application.workflows.danmu.service import DanmuApplicationService, DanmuGenerationOutcome
from app.services.application.workflows.danmu.sidecar_outputs import count_xml_comments, sidecar_path
from app.services.integration.danmu.models import DanmuComment, DanmuFetchResult


def _build_recent_tv_media() -> MediaFullInfo:
    return MediaFullInfo(
        media_id=MediaID.parse("tmdb:tv:286160"),
        title="美顺与长生",
        year=2026,
        media_type=MediaType.tv,
        first_air_date=date.today().isoformat(),
        vendors=[Vendor(id="mgtv", name="芒果TV", url="https://www.mgtv.com/b/801520/24925629.html")],
    )


def _build_library_file(root: Path, *, created_at: float) -> LibraryFile:
    return LibraryFile(
        id="file-e05",
        task_id="task-e05",
        directory_id="dir-1",
        media_id=MediaID.parse("tmdb:tv:286160"),
        path=str(root),
        file_name="美顺与长生 - S01E05.mkv",
        file_size=1024,
        created_at=created_at,
    )


def test_fresh_episode_with_existing_xml_is_selected_after_cooldown_and_stopped_after_48h() -> None:
    service = DanmuApplicationService()
    config = DanmuAddonConfig(enabled=True, directory_ids=["dir-1"], backfill_interval_seconds=21600)
    media = _build_recent_tv_media()
    now = time.time()

    with TemporaryDirectory() as tmp_dir:
        root = Path(tmp_dir)
        video_path = root / "美顺与长生 - S01E05.mkv"
        video_path.write_text("video")
        xml_path = sidecar_path(video_path, "xml")
        xml_path.write_text(build_xml([DanmuComment(time_seconds=1.0, text="early")]))

        fresh_file = _build_library_file(root, created_at=now - 6 * 3600)

        # Immediately after writing (mtime = now): still in 10-min cooldown -> False
        assert service._should_backfill_video(media, fresh_file, video_path, config) is False

        # Age file mtime past 10-min cooldown (15 min ago) -> eligible for fresh incremental refresh
        fifteen_minutes_ago = now - 900
        os.utime(xml_path, (fifteen_minutes_ago, fifteen_minutes_ago))
        assert service._should_backfill_video(media, fresh_file, video_path, config) is True

        # File imported more than 48h ago -> no longer refreshed once sidecar exists
        settled_file = _build_library_file(root, created_at=now - 72 * 3600)
        assert service._should_backfill_video(media, settled_file, video_path, config) is False


@pytest.mark.asyncio
async def test_run_backfill_tiers_full_and_fresh_sweeps_and_suppresses_duplicate_notifications() -> None:
    service = DanmuApplicationService()
    config = DanmuAddonConfig(
        enabled=True,
        directory_ids=["dir-1"],
        backfill_enabled=True,
        backfill_interval_seconds=21600,
        providers=["mgtv"],
    )
    media = _build_recent_tv_media()
    now = time.time()

    with TemporaryDirectory() as tmp_dir:
        root = Path(tmp_dir)
        fresh_video = root / "美顺与长生 - S01E05.mkv"
        fresh_video.write_text("video")
        fresh_xml = sidecar_path(fresh_video, "xml")
        fresh_xml.write_text(build_xml([DanmuComment(time_seconds=1.0, text="early")]))
        fifteen_minutes_ago = now - 900
        os.utime(fresh_xml, (fifteen_minutes_ago, fifteen_minutes_ago))

        old_video = root / "美顺与长生 - S01E01.mkv"
        old_video.write_text("video")
        sidecar_path(old_video, "xml").write_text(build_xml([DanmuComment(time_seconds=1.0, text="settled")]))

        fresh_file = _build_library_file(root, created_at=now - 1800)
        old_file = LibraryFile(
            id="file-e01",
            task_id="task-e01",
            directory_id="dir-1",
            media_id=MediaID.parse("tmdb:tv:286160"),
            path=str(root),
            file_name="美顺与长生 - S01E01.mkv",
            file_size=1024,
            created_at=now - 72 * 3600,
        )

        generate_mock = AsyncMock(
            return_value=DanmuGenerationOutcome(
                status=ActionStatus.completed,
                video_path=str(fresh_video),
                episode_number=5,
                action_id="act-fresh",
                provider="mgtv",
            )
        )
        emit_summary_mock = AsyncMock()
        queried_batches: list[list[str]] = []

        async def _fake_get_artifacts(file_ids: list[str]) -> list[LibraryFileArtifact]:
            queried_batches.append(list(file_ids))
            return []

        monotonic_now = [1000.0]

        with (
            patch.object(service, "config", return_value=config),
            patch("app.services.application.workflows.danmu.service.time.monotonic", side_effect=lambda: monotonic_now[0]),
            patch("app.services.domain.library.service.library_service.list_files", new=AsyncMock(return_value=[fresh_file, old_file])),
            patch("app.services.domain.library.service.library_service.is_primary_file", return_value=True),
            patch("app.services.domain.library.service.library_service.get_artifacts_by_file_ids", side_effect=_fake_get_artifacts),
            patch("app.services.application.workflows.danmu.service.danmu_source_resolver.media_with_fetchable_source", new=AsyncMock(return_value=media)),
            patch("app.services.application.workflows.danmu.service.danmu_source_resolver.has_fetchable_vendor", return_value=True),
            patch.object(service, "_generate_for_video", generate_mock),
            patch("app.services.application.workflows.danmu.service.emit_generation_summary", emit_summary_mock),
        ):
            # Tick 1 (startup): full sweep queries both fresh and old files
            await service.run_backfill()
            # Tick 2 (+15 min): fresh-only sweep skips old file in memory
            monotonic_now[0] += 900.0
            await service.run_backfill()
            # Tick 3 (+6h): full sweep runs again
            monotonic_now[0] += 21600.0
            await service.run_backfill()

        assert queried_batches == [["file-e05", "file-e01"], ["file-e05"], ["file-e05", "file-e01"]]
        # Silent incremental refresh of existing sidecar does not emit duplicate summary notifications
        emit_summary_mock.assert_not_called()


def test_fresh_no_danmu_skip_is_retried_while_duration_mismatch_stays_blocked() -> None:
    service = DanmuApplicationService()
    config = DanmuAddonConfig(enabled=True, directory_ids=["dir-1"], backfill_interval_seconds=21600)
    media = _build_recent_tv_media()
    now = time.time()

    with TemporaryDirectory() as tmp_dir:
        root = Path(tmp_dir)
        video_path = root / "美顺与长生 - S01E05.mkv"
        video_path.write_text("video")
        xml_path = sidecar_path(video_path, "xml")
        fresh_file = _build_library_file(root, created_at=now - 6 * 3600)

        no_danmu_artifact = LibraryFileArtifact(
            id="art-1",
            library_file_id=fresh_file.id,
            artifact_type=LibraryFileArtifactType.danmu_xml,
            expected_path=str(xml_path),
            status=LibraryFileArtifactStatus.skipped,
            last_error="no_danmu",
            created_at=now - 6 * 3600,
            updated_at=now - 2 * 3600,
        )
        assert service._should_backfill_video(media, fresh_file, video_path, config, artifacts=[no_danmu_artifact]) is True

        mismatch_artifact = no_danmu_artifact.model_copy(update={"last_error": "duration_mismatch"})
        assert service._should_backfill_video(media, fresh_file, video_path, config, artifacts=[mismatch_artifact]) is False


@pytest.mark.asyncio
async def test_scheduler_refresh_preserves_existing_xml_unless_comment_count_grows() -> None:
    service = DanmuApplicationService()
    config = DanmuAddonConfig(enabled=True, directory_ids=["dir-1"], providers=["mgtv"])
    media = _build_recent_tv_media()
    now = time.time()

    with TemporaryDirectory() as tmp_dir:
        root = Path(tmp_dir)
        video_path = root / "美顺与长生 - S01E05.mkv"
        video_path.write_text("video")
        xml_path = sidecar_path(video_path, "xml")
        initial_comments = [
            DanmuComment(time_seconds=1.0, text="c1"),
            DanmuComment(time_seconds=2.0, text="c2"),
        ]
        xml_path.write_text(build_xml(initial_comments))
        library_file = _build_library_file(root, created_at=now - 6 * 3600)

        # Case 1: fetched count <= existing count -> keep existing XML and mark succeeded, do not commit
        mark_status_mock = AsyncMock()
        commit_mock = AsyncMock()
        refresh_mock = AsyncMock()
        with (
            patch.object(service, "_resolve_generation_action", return_value=("act-1", False)),
            patch("app.services.application.workflows.danmu.service.danmu_artifact_committer.mark_status", mark_status_mock),
            patch("app.services.application.workflows.danmu.service.danmu_artifact_committer.commit", commit_mock),
            patch.object(service, "_refresh_media_server", refresh_mock),
            patch(
                "app.services.application.workflows.danmu.service.danmu_provider_service.fetch",
                new=AsyncMock(return_value=DanmuFetchResult(provider="mgtv", comments=initial_comments[:1], source_id="1")),
            ),
        ):
            outcome = await service._generate_for_video(
                media,
                video_path,
                5,
                trigger=ActionTrigger.scheduler,
                event=None,
                config=config,
                library_file=library_file,
            )

        assert outcome.status == ActionStatus.skipped
        assert count_xml_comments(xml_path) == 2
        commit_mock.assert_not_awaited()
        refresh_mock.assert_not_awaited()
        assert mark_status_mock.await_args_list[-1].args[3] == LibraryFileArtifactStatus.succeeded

        # Case 2: fetched count > existing count -> commit new XML and refresh media server
        richer_comments = [
            *initial_comments,
            DanmuComment(time_seconds=120.0, text="c3"),
            DanmuComment(time_seconds=300.0, text="c4"),
        ]
        commit_mock_2 = AsyncMock(
            return_value=DanmuArtifactCommitResult(video_path=video_path, xml_path=xml_path, ass_path=None)
        )
        refresh_mock_2 = AsyncMock()
        with (
            patch.object(service, "_resolve_generation_action", return_value=("act-2", False)),
            patch("app.services.application.workflows.danmu.service.danmu_artifact_committer.mark_status", AsyncMock()),
            patch("app.services.application.workflows.danmu.service.danmu_artifact_committer.commit", commit_mock_2),
            patch.object(service, "_refresh_media_server", refresh_mock_2),
            patch(
                "app.services.application.workflows.danmu.service.danmu_provider_service.fetch",
                new=AsyncMock(return_value=DanmuFetchResult(provider="mgtv", comments=richer_comments, source_id="1")),
            ),
        ):
            outcome_2 = await service._generate_for_video(
                media,
                video_path,
                5,
                trigger=ActionTrigger.scheduler,
                event=None,
                config=config,
                library_file=library_file,
            )

        assert outcome_2.status == ActionStatus.completed
        commit_mock_2.assert_awaited_once()
        refresh_mock_2.assert_awaited_once()


@pytest.mark.asyncio
async def test_committer_rechecks_count_under_lock_and_preserves_existing_on_duration_mismatch() -> None:
    committer = DanmuArtifactCommitter()
    config = DanmuAddonConfig(enabled=True, directory_ids=["dir-1"], output_ass=False)
    now = time.time()

    with TemporaryDirectory() as tmp_dir:
        root = Path(tmp_dir)
        video_path = root / "美顺与长生 - S01E05.mkv"
        video_path.write_text("video")
        xml_path = sidecar_path(video_path, "xml")
        existing_comments = [DanmuComment(time_seconds=float(i), text=f"c{i}") for i in range(1, 5)]
        xml_path.write_text(build_xml(existing_comments))
        library_file = _build_library_file(root, created_at=now - 1800)
        version = library_file_version(library_file)

        # Case 1: concurrent richer write already put 4 comments on disk; incoming 3 comments must not overwrite
        mark_artifact_mock = AsyncMock()
        with (
            patch("app.services.application.workflows.danmu.artifact_commit.library_service.find_file_by_id", new=AsyncMock(return_value=library_file)),
            patch("app.services.application.workflows.danmu.artifact_commit.library_service.is_primary_file", return_value=True),
            patch("app.services.application.workflows.danmu.artifact_commit.library_service.mark_artifact", mark_artifact_mock),
        ):
            smaller = DanmuFetchResult(provider="mgtv", comments=existing_comments[:3], source_id="1")
            res = await committer.commit(library_file, version, smaller, config, preserve_existing_on_refresh=True)

        assert res.preserved_existing is True
        assert res.duration_mismatch is False
        assert count_xml_comments(xml_path) == 4
        assert mark_artifact_mock.await_args.kwargs["status"] == LibraryFileArtifactStatus.succeeded

        # Case 2: incoming has more comments (6 > 4) but fails duration guard -> keep existing XML & mark succeeded
        mark_artifact_mock_2 = AsyncMock()
        with (
            patch("app.services.application.workflows.danmu.artifact_commit.library_service.find_file_by_id", new=AsyncMock(return_value=library_file)),
            patch("app.services.application.workflows.danmu.artifact_commit.library_service.is_primary_file", return_value=True),
            patch("app.services.application.workflows.danmu.artifact_commit.library_service.mark_artifact", mark_artifact_mock_2),
            patch("app.services.application.workflows.danmu.artifact_commit.danmu_duration_guard.has_duration_mismatch", new=AsyncMock(return_value=True)),
        ):
            larger = DanmuFetchResult(
                provider="mgtv",
                comments=[DanmuComment(time_seconds=float(i), text=f"c{i}") for i in range(1, 7)],
                source_id="1",
            )
            res2 = await committer.commit(library_file, version, larger, config, preserve_existing_on_refresh=True)

        assert res2.preserved_existing is True
        assert res2.duration_mismatch is True
        assert xml_path.is_file()
        assert count_xml_comments(xml_path) == 4
        assert mark_artifact_mock_2.await_args.kwargs["status"] == LibraryFileArtifactStatus.succeeded
        assert mark_artifact_mock_2.await_args.kwargs["last_error"] is None


@pytest.mark.asyncio
async def test_cancelled_refresh_of_existing_sidecar_marks_owned_action_failed() -> None:
    service = DanmuApplicationService()
    config = DanmuAddonConfig(enabled=True, directory_ids=["dir-1"], providers=["mgtv"])
    media = _build_recent_tv_media()
    now = time.time()

    with TemporaryDirectory() as tmp_dir:
        root = Path(tmp_dir)
        video_path = root / "美顺与长生 - S01E05.mkv"
        video_path.write_text("video")
        xml_path = sidecar_path(video_path, "xml")
        xml_path.write_text(build_xml([DanmuComment(time_seconds=1.0, text="c1")]))
        library_file = _build_library_file(root, created_at=now - 1800)

        mark_status_mock = AsyncMock()
        with (
            patch.object(service, "_resolve_generation_action", return_value=("act-cancel", True)),
            patch("app.services.application.workflows.danmu.service.action_service.mark_running"),
            patch("app.services.application.workflows.danmu.service.action_service.mark_failed") as mark_failed_mock,
            patch("app.services.application.workflows.danmu.service.danmu_artifact_committer.mark_status", mark_status_mock),
            patch(
                "app.services.application.workflows.danmu.service.danmu_provider_service.fetch",
                new=AsyncMock(side_effect=asyncio.CancelledError),
            ),
        ):
            with pytest.raises(asyncio.CancelledError):
                await service._generate_for_video(
                    media,
                    video_path,
                    5,
                    trigger=ActionTrigger.scheduler,
                    event=None,
                    config=config,
                    library_file=library_file,
                )

        assert mark_status_mock.await_args_list[-1].args[3] == LibraryFileArtifactStatus.succeeded
        mark_failed_mock.assert_called_once_with("act-cancel", error="cancelled")
