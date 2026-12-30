from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.schemas.config import DanmuAddonConfig
from app.schemas.domain.media import MediaFullInfo, MediaSeasonInfo
from app.schemas.domain.media_types import MediaType
from app.schemas.domain.vendor import Vendor
from app.schemas.media_id import MediaID
from app.services.application.workflows.danmu.source_resolver import DanmuSourceResolver
from app.services.integration.danmu.models import DanmuFetchInput
from app.services.integration.danmu.providers.mgtv import MgtvDanmuProvider
from app.services.integration.danmu.utils import parse_mgtv_json


class _FakeResponse:
    def __init__(self, payload: dict, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code
        self.content = json.dumps(payload).encode("utf-8")

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self) -> dict:
        return self._payload


def test_parse_mgtv_json_extracts_time_color_and_mode() -> None:
    payload = json.dumps(
        {
            "status": 0,
            "data": {
                "next": 60000,
                "items": [
                    {
                        "content": "人间美顺，万物长生",
                        "time": 1250,
                        "v2_position": 1,
                        "v2_color": {"color_left": {"r": 255, "g": 0, "b": 128}},
                    },
                    {"content": "  ", "time": 2000},
                    {"content": "普通滚动弹幕", "time": 3500},
                ],
            },
        }
    ).encode("utf-8")

    comments, next_ms = parse_mgtv_json(payload)

    assert next_ms == 60000
    assert len(comments) == 2
    assert comments[0].text == "人间美顺，万物长生"
    assert comments[0].time_seconds == pytest.approx(1.25)
    assert comments[0].mode == "top"
    assert comments[0].color == "ff0080"
    assert comments[1].mode == "scroll"
    assert comments[1].color == "ffffff"


def test_mgtv_provider_supports_and_extracts_ids() -> None:
    provider = MgtvDanmuProvider()

    vendor = Vendor(id="mgtv", name="芒果TV", url="https://www.mgtv.com/b/801520/24925629.html?fpa=se")
    assert provider.supports(vendor) is True
    assert provider.can_fetch(vendor) is True
    assert provider._extract_ids(vendor) == ("801520", "24925629")

    album_vendor = Vendor(id="mgtv", name="芒果TV", url="https://www.mgtv.com/h/801520.html")
    assert provider.can_fetch(album_vendor) is True
    assert provider._extract_ids(album_vendor) == ("801520", None)

    other = Vendor(id="iqiyi", name="爱奇艺", url="https://www.iqiyi.com/v_abc.html")
    assert provider.supports(other) is False
    assert provider.can_fetch(other) is False


def test_mgtv_select_search_vendor_filters_imgo_title_type_and_year() -> None:
    provider = MgtvDanmuProvider()
    parsed = provider._parse_search_response(
        {
            "code": 200,
            "data": {
                "contents": [
                    {
                        "type": "serial",
                        "data": {
                            "title": "美顺与长生",
                            "year": "2026",
                            "desc": [{"label": "类型", "text": "电视剧"}],
                            "sourceList": [
                                {"source": "imgo", "name": "芒果TV", "url": "//www.mgtv.com/b/801520/24925629.html?fpa=se"}
                            ],
                        },
                    }
                ]
            },
        }
    )
    assert parsed is not None and parsed.data is not None
    contents = parsed.data.contents

    vendor = provider._select_search_vendor(
        contents,
        target_title="美顺与长生",
        year=2026,
        media_type=MediaType.tv,
        season_number=1,
    )
    assert vendor is not None
    assert vendor.id == "mgtv"
    assert vendor.url == "https://www.mgtv.com/b/801520/24925629.html"

    # Year mismatch rejected
    assert (
        provider._select_search_vendor(
            contents,
            target_title="美顺与长生",
            year=2020,
            media_type=MediaType.tv,
            season_number=1,
        )
        is None
    )

    # Media type mismatch rejected
    assert (
        provider._select_search_vendor(
            contents,
            target_title="美顺与长生",
            year=2026,
            media_type=MediaType.movie,
            season_number=None,
        )
        is None
    )


@pytest.mark.asyncio
async def test_mgtv_fetch_filters_trailers_and_paginates_barrage() -> None:
    provider = MgtvDanmuProvider()
    vendor = Vendor(id="mgtv", name="芒果TV", url="https://www.mgtv.com/b/801520/24925629.html")

    async def fake_get(url: str, params: dict | None = None):
        params = params or {}
        if "episode/list" in url:
            return _FakeResponse(
                {
                    "code": 200,
                    "data": {
                        "total_page": 1,
                        "list": [
                            {"t1": "1", "t2": "美顺与长生初见", "video_id": "24931282", "time": "48:07", "isIntact": "1"},
                            {"t1": "2", "t2": "预告", "video_id": "24926522", "time": "01:30", "isIntact": "3"},
                            {"t1": "2", "t2": "正片第二集", "video_id": "24925587", "time": "48:36", "isIntact": "1"},
                        ],
                    },
                }
            )
        if "rdbarrage" in url:
            if params.get("time") == "0":
                return _FakeResponse(
                    {
                        "status": 0,
                        "data": {
                            "next": 60000,
                            "items": [{"content": "第一段", "time": 500}],
                        },
                    }
                )
            return _FakeResponse(
                {
                    "status": 0,
                    "data": {
                        "next": 0,
                        "items": [{"content": "第二段", "time": 65000}],
                    },
                }
            )
        raise AssertionError(f"Unexpected URL: {url}")

    fake_client = AsyncMock()
    fake_client.get.side_effect = fake_get
    fake_client.__aenter__.return_value = fake_client
    fake_client.__aexit__.return_value = None

    with patch("app.services.integration.danmu.providers.mgtv.httpx.AsyncClient", return_value=fake_client):
        result = await provider.fetch(
            vendor,
            DanmuFetchInput(media_type=MediaType.tv, episode_number=2, title="美顺与长生", season_number=1),
        )

    assert result is not None
    assert result.provider == "mgtv"
    assert result.source_id == "24925587"
    assert result.source_duration_seconds == pytest.approx(48 * 60 + 36)
    assert [c.text for c in result.comments] == ["第一段", "第二段"]


@pytest.mark.asyncio
async def test_source_resolver_falls_back_to_mgtv_search_when_mgtv_hint_present() -> None:
    resolver = DanmuSourceResolver()
    media = MediaFullInfo(
        media_id=MediaID.parse("tmdb:tv:286160"),
        title="美顺与长生",
        year=2026,
        media_type=MediaType.tv,
        vendors=[
            Vendor(id="1631", name="芒果TV", url="https://www.mgtv.com/", vtype="schedule"),
        ],
    )
    config = DanmuAddonConfig(enabled=True, providers=["iqiyi", "mgtv"])
    mgtv_vendor = Vendor(id="mgtv", name="芒果TV", url="https://www.mgtv.com/b/801520/24925629.html")

    with (
        patch("app.services.application.workflows.danmu.source_resolver.media_service.info", new=AsyncMock(return_value=media)),
        patch("app.services.application.workflows.danmu.source_resolver.cache_service.read", new=AsyncMock(return_value=None)),
        patch("app.services.application.workflows.danmu.source_resolver.cache_service.set", new=AsyncMock()) as cache_set,
        patch(
            "app.services.application.workflows.danmu.source_resolver.danmu_provider_service.resolve_fallback_vendors",
            new=AsyncMock(return_value=[mgtv_vendor]),
        ),
    ):
        resolved = await resolver.media_with_fetchable_source(media.media_id, season_number=1, config=config)

    assert resolved is not None
    assert resolver.has_fetchable_vendor(resolved, config) is True
    assert any(v.id == "mgtv" for v in resolved.vendors)
    cache_set.assert_awaited_once()


@pytest.mark.asyncio
async def test_source_resolver_skips_mgtv_search_without_mgtv_platform_hint() -> None:
    resolver = DanmuSourceResolver()
    media = MediaFullInfo(
        media_id=MediaID.parse("tmdb:tv:999999"),
        title="无芒果标识的剧",
        year=2026,
        media_type=MediaType.tv,
        vendors=[Vendor(id="miguvideo", name="咪咕视频", url="https://m.miguvideo.com/detail.html")],
    )
    config = DanmuAddonConfig(enabled=True, providers=["iqiyi", "mgtv"])
    fallback_mock = AsyncMock(return_value=[])

    with (
        patch("app.services.application.workflows.danmu.source_resolver.media_service.info", new=AsyncMock(return_value=media)),
        patch("app.services.application.workflows.danmu.source_resolver.danmu_provider_service.resolve_fallback_vendors", new=fallback_mock),
    ):
        resolved = await resolver.media_with_fetchable_source(media.media_id, season_number=1, config=config)

    assert resolved is not None
    assert resolver.has_fetchable_vendor(resolved, config) is False
    fallback_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_mgtv_fetch_keeps_none_duration_when_catalog_omits_duration() -> None:
    provider = MgtvDanmuProvider()
    vendor = Vendor(id="mgtv", name="芒果TV", url="https://www.mgtv.com/b/801520/24931282.html")

    async def fake_get(url: str, params: dict | None = None):
        if "episode/list" in url:
            return _FakeResponse({"code": 200, "data": {"total_page": 1, "list": []}})
        if "rdbarrage" in url:
            return _FakeResponse(
                {"status": 0, "data": {"next": 0, "items": [{"content": "早段弹幕", "time": 5000}]}}
            )
        raise AssertionError(f"Unexpected URL: {url}")

    fake_client = AsyncMock()
    fake_client.get.side_effect = fake_get
    fake_client.__aenter__.return_value = fake_client
    fake_client.__aexit__.return_value = None

    with patch("app.services.integration.danmu.providers.mgtv.httpx.AsyncClient", return_value=fake_client):
        result = await provider.fetch(
            vendor,
            DanmuFetchInput(media_type=MediaType.movie, title="测试电影"),
        )

    assert result is not None
    assert result.source_id == "24931282"
    assert result.source_duration_seconds is None


@pytest.mark.asyncio
async def test_source_resolver_uses_selected_season_year_and_skips_series_year_for_later_seasons() -> None:
    resolver = DanmuSourceResolver()
    config = DanmuAddonConfig(enabled=True, providers=["mgtv"])
    mgtv_hint = Vendor(id="1631", name="芒果TV", url="https://www.mgtv.com/", vtype="schedule")

    media_with_season_date = MediaFullInfo(
        media_id=MediaID.parse("tmdb:tv:300001"),
        title="多季测试剧",
        year=2022,
        media_type=MediaType.tv,
        vendors=[mgtv_hint],
        seasons=[
            MediaSeasonInfo(season_number=1, air_date="2022-05-01"),
            MediaSeasonInfo(season_number=2, air_date="2025-07-01"),
        ],
    )
    fallback_mock = AsyncMock(return_value=[])
    with (
        patch("app.services.application.workflows.danmu.source_resolver.media_service.info", new=AsyncMock(return_value=media_with_season_date)),
        patch("app.services.application.workflows.danmu.source_resolver.cache_service.read", new=AsyncMock(return_value=None)),
        patch("app.services.application.workflows.danmu.source_resolver.cache_service.set", new=AsyncMock()),
        patch("app.services.application.workflows.danmu.source_resolver.danmu_provider_service.resolve_fallback_vendors", new=fallback_mock),
    ):
        await resolver.media_with_fetchable_source(media_with_season_date.media_id, season_number=2, config=config)
    assert fallback_mock.await_args.kwargs["year"] == 2025

    media_without_season_date = MediaFullInfo(
        media_id=MediaID.parse("tmdb:tv:300002"),
        title="多季测试剧",
        year=2022,
        media_type=MediaType.tv,
        vendors=[mgtv_hint],
        seasons=[MediaSeasonInfo(season_number=1, air_date="2022-05-01")],
    )
    fallback_mock_2 = AsyncMock(return_value=[])
    with (
        patch("app.services.application.workflows.danmu.source_resolver.media_service.info", new=AsyncMock(return_value=media_without_season_date)),
        patch("app.services.application.workflows.danmu.source_resolver.cache_service.read", new=AsyncMock(return_value=None)),
        patch("app.services.application.workflows.danmu.source_resolver.cache_service.set", new=AsyncMock()),
        patch("app.services.application.workflows.danmu.source_resolver.danmu_provider_service.resolve_fallback_vendors", new=fallback_mock_2),
    ):
        await resolver.media_with_fetchable_source(media_without_season_date.media_id, season_number=2, config=config)
    assert fallback_mock_2.await_args.kwargs["year"] is None


@pytest.mark.asyncio
async def test_source_resolver_does_not_cache_transient_search_failure() -> None:
    resolver = DanmuSourceResolver()
    media = MediaFullInfo(
        media_id=MediaID.parse("tmdb:tv:286160"),
        title="美顺与长生",
        year=2026,
        media_type=MediaType.tv,
        vendors=[Vendor(id="1631", name="芒果TV", url="https://www.mgtv.com/", vtype="schedule")],
    )
    config = DanmuAddonConfig(enabled=True, providers=["mgtv"])
    cache_set = AsyncMock()

    with (
        patch("app.services.application.workflows.danmu.source_resolver.media_service.info", new=AsyncMock(return_value=media)),
        patch("app.services.application.workflows.danmu.source_resolver.cache_service.read", new=AsyncMock(return_value=None)),
        patch("app.services.application.workflows.danmu.source_resolver.cache_service.set", new=cache_set),
        patch(
            "app.services.application.workflows.danmu.source_resolver.danmu_provider_service.resolve_fallback_vendors",
            new=AsyncMock(return_value=None),
        ),
    ):
        resolved = await resolver.media_with_fetchable_source(media.media_id, season_number=1, config=config)

    assert resolved is not None
    assert resolver.has_fetchable_vendor(resolved, config) is False
    cache_set.assert_not_awaited()
