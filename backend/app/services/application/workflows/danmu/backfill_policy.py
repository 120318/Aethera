from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
import time

from app.schemas.config import DanmuAddonConfig
from app.schemas.domain.action import ActionTrigger
from app.schemas.domain.library import LibraryFile, LibraryFileArtifact, LibraryFileArtifactStatus
from app.schemas.domain.media import MediaFullInfo
from app.schemas.domain.media_types import MediaType
from app.services.application.workflows.danmu.sidecar_outputs import (
    count_xml_comments,
    danmu_output_conflicts,
    expected_sidecar_paths,
)

FRESH_DANMU_REFRESH_WINDOW_DAYS = 3
FRESH_DANMU_REFRESH_WINDOW_SECONDS = 48 * 3600
FRESH_DANMU_REFRESH_INTERVAL_SECONDS = 900
FRESH_DANMU_MIN_COOLDOWN_SECONDS = 600


def is_recently_watchable(media: MediaFullInfo, library_file: LibraryFile, recent_days: int) -> bool:
    cutoff = date.today() - timedelta(days=max(1, int(recent_days)))
    today = date.today()
    return any(cutoff <= item <= today for item in watchable_dates(media, library_file))


def is_recent_import_candidate(
    library_file: LibraryFile,
    *,
    now_ts: float | None = None,
) -> bool:
    current_ts = time.time() if now_ts is None else now_ts
    created_at = float(library_file.created_at or 0.0)
    return created_at > 0 and (current_ts - created_at) <= FRESH_DANMU_REFRESH_WINDOW_SECONDS


def is_within_fresh_refresh_window(
    media: MediaFullInfo,
    library_file: LibraryFile,
    *,
    now_ts: float | None = None,
) -> bool:
    if not is_recent_import_candidate(library_file, now_ts=now_ts):
        return False
    return is_recently_watchable(media, library_file, FRESH_DANMU_REFRESH_WINDOW_DAYS)


def existing_refresh_comment_count(
    video_path: Path,
    config: DanmuAddonConfig,
    trigger: ActionTrigger,
) -> int | None:
    if trigger != ActionTrigger.scheduler:
        return None
    xml_path, *ass_paths = expected_sidecar_paths(video_path, config)
    if danmu_output_conflicts(xml_path):
        return None
    expected_paths = [xml_path, *(path for path in ass_paths if not danmu_output_conflicts(path))]
    if not all(path.exists() for path in expected_paths):
        return None
    return count_xml_comments(xml_path)


def should_backfill_video(
    media: MediaFullInfo,
    library_file: LibraryFile,
    video_path: Path,
    config: DanmuAddonConfig,
    *,
    artifacts: list[LibraryFileArtifact] | None = None,
) -> bool:
    xml_path, *ass_paths = expected_sidecar_paths(video_path, config)
    if danmu_output_conflicts(xml_path):
        return False
    expected_paths = [xml_path, *(path for path in ass_paths if not danmu_output_conflicts(path))]
    artifact_list = artifacts or []
    fresh_window = is_within_fresh_refresh_window(media, library_file)
    if all(path.exists() for path in expected_paths):
        return fresh_window and not _is_within_refresh_cooldown(xml_path, artifact_list, config)
    if _has_skipped_artifacts_for_expected_paths(expected_paths, artifact_list):
        if not fresh_window or _is_within_refresh_cooldown(xml_path, artifact_list, config):
            return False
        return _are_skipped_artifacts_retryable_no_danmu(expected_paths, artifact_list)
    return is_recently_watchable(media, library_file, config.backfill_recent_days)


def _refresh_cooldown_seconds(config: DanmuAddonConfig) -> int:
    return min(max(int(config.backfill_interval_seconds) // 2, 60), FRESH_DANMU_MIN_COOLDOWN_SECONDS)


def _is_within_refresh_cooldown(
    xml_path: Path,
    artifacts: list[LibraryFileArtifact],
    config: DanmuAddonConfig,
    *,
    now_ts: float | None = None,
) -> bool:
    current_ts = time.time() if now_ts is None else now_ts
    cooldown = _refresh_cooldown_seconds(config)
    timestamps = [
        float(artifact.updated_at)
        for artifact in artifacts
        if artifact.expected_path == str(xml_path) and artifact.updated_at
    ]
    if xml_path.is_file():
        try:
            timestamps.append(float(xml_path.stat().st_mtime))
        except OSError:
            pass
    if not timestamps:
        return False
    return (current_ts - max(timestamps)) < cooldown


def _has_skipped_artifacts_for_expected_paths(
    expected_paths: list[Path],
    artifacts: list[LibraryFileArtifact],
) -> bool:
    artifacts_mapping = {artifact.expected_path: artifact for artifact in artifacts}
    return all(
        (artifact := artifacts_mapping.get(str(path))) is not None
        and artifact.status == LibraryFileArtifactStatus.skipped
        for path in expected_paths
    )


def _are_skipped_artifacts_retryable_no_danmu(
    expected_paths: list[Path],
    artifacts: list[LibraryFileArtifact],
) -> bool:
    artifacts_mapping = {artifact.expected_path: artifact for artifact in artifacts}
    return all(
        (artifact := artifacts_mapping.get(str(path))) is not None
        and artifact.status == LibraryFileArtifactStatus.skipped
        and artifact.last_error == "no_danmu"
        for path in expected_paths
    )


def watchable_dates(media: MediaFullInfo, library_file: LibraryFile) -> list[date]:
    raw_dates: list[str] = []
    if media.media_type == MediaType.movie:
        raw_dates.extend(
            date_value
            for date_value in [
                media.digital_release_date,
                media.theatrical_release_date,
                media.release_date,
            ]
            if date_value
        )
    else:
        episode_number = episode_number_for_file(library_file)
        season_number = season_number_for_file(library_file)
        for airing in media.airings:
            if airing.kind != "tv_episode_air":
                continue
            if episode_number is not None and airing.episode_number != episode_number:
                continue
            if season_number is not None and airing.season_number != season_number:
                continue
            raw_dates.append(airing.date)
        if media.latest_aired_episode and media.latest_aired_episode.air_date:
            raw_dates.append(media.latest_aired_episode.air_date)
        raw_dates.extend(date_value for date_value in [media.first_air_date, media.release_date] if date_value)
    return [parsed for value in raw_dates if (parsed := parse_date(value))]


def parse_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def episode_number_for_file(library_file: LibraryFile) -> int | None:
    attrs = library_file.resource_attributes
    episodes = list(attrs.episodes or []) if attrs else []
    return int(episodes[0]) if len(episodes) == 1 else None


def season_number_for_file(library_file: LibraryFile) -> int | None:
    attrs = library_file.resource_attributes
    seasons = list(attrs.seasons or []) if attrs else []
    return int(seasons[0]) if len(seasons) == 1 else None


def absolute_episode_number(
    media: MediaFullInfo,
    season_number: int | None,
    episode_number: int | None,
) -> int | None:
    if not season_number or not episode_number or season_number <= 1:
        return episode_number
    previous_count = 0
    for season in sorted(media.seasons, key=lambda item: int(item.season_number or 0)):
        current_season = int(item_num) if (item_num := season.season_number) else 0
        if current_season <= 0 or current_season >= season_number:
            continue
        count = season.episode_count_override or season.episode_count
        if not count or int(count) <= 0:
            return episode_number
        previous_count += int(count)
    return previous_count + int(episode_number) if previous_count else episode_number
