from __future__ import annotations

import json
from pathlib import Path
import sys
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.schemas.config import DanmuAddonConfig
from app.schemas.domain.media import MediaFullInfo
from app.schemas.domain.media_types import MediaType
from app.schemas.domain.vendor import Vendor
from app.schemas.media_id import MediaID
from app.services.application.workflows.danmu.source_resolver import DanmuSourceResolver
from app.services.integration.danmu.providers.qq import QQDanmuProvider
from app.services.integration.danmu.providers.qq_search import _extract_candidates, _select_best_candidate


def test_qq_extract_ids_strips_html_suffix_on_cover_url() -> None:
    provider = QQDanmuProvider()
    assert provider._extract_ids(Vendor(id="qq", name="腾讯视频", url="https://v.qq.com/x/cover/mzc00200n2bornb.html")) == (
        "mzc00200n2bornb",
        None,
    )
    assert provider._extract_ids(Vendor(id="qq", name="腾讯视频", url="https://v.qq.com/x/cover/mzc00200n2bornb/")) == (
        "mzc00200n2bornb",
        None,
    )
    assert provider._extract_ids(Vendor(id="qq", name="腾讯视频", url="https://v.qq.com/x/cover/mzc00200n2bornb?foo=bar")) == (
        "mzc00200n2bornb",
        None,
    )
    assert provider._extract_ids(Vendor(id="qq", name="腾讯视频", url="https://v.qq.com/x/cover/mzc00200n2bornb#section")) == (
        "mzc00200n2bornb",
        None,
    )
    assert provider._extract_ids(
        Vendor(id="qq", name="腾讯视频", url="https://v.qq.com/x/cover/mzc00200n2bornb/f41030hacmv.html")
    ) == ("mzc00200n2bornb", "f41030hacmv")
    assert provider.can_fetch(Vendor(id="2007", name="腾讯视频", url="https://v.qq.com/")) is False
    assert provider.can_fetch(Vendor(id="qq", name="腾讯视频", url="https://v.qq.com/x/cover/mzc00200n2bornb.html")) is True


def test_qq_search_candidate_selection_prefers_main_series_over_previews() -> None:
    payload = {
        "data": {
            "areaBoxList": [
                {
                    "boxId": "MainNeed",
                    "itemList": [
                        {
                            "doc": {"id": "mzc0032nv9de39r", "dataType": 2},
                            "videoInfo": {
                                "title": "<em>芳名三九</em>：超前看",
                                "year": 0,
                                "videoType": 2,
                                "playSites": [{"enName": "qq", "uiType": 2}],
                            },
                        },
                        {
                            "doc": {"id": "mzc00200n2bornb", "dataType": 2},
                            "videoInfo": {
                                "title": "<em>芳名三九</em>",
                                "year": 2027,
                                "videoType": 2,
                                "playSites": [{"enName": "qq", "uiType": 1}],
                            },
                        },
                    ],
                }
            ],
            "normalList": {
                "itemList": [
                    {"doc": {"id": "MainNeed", "dataType": 1}, "videoInfo": None},
                ]
            },
        }
    }
    candidates = _extract_candidates(json.dumps(payload, ensure_ascii=False))
    selected = _select_best_candidate(
        candidates,
        title="芳名三九",
        year=2027,
        media_type=MediaType.tv,
        season_number=1,
    )
    assert selected is not None
    assert selected.cid == "mzc00200n2bornb"

    wrong_type = _select_best_candidate(
        candidates,
        title="芳名三九",
        year=2027,
        media_type=MediaType.movie,
        season_number=None,
    )
    assert wrong_type is None

    # Chinese season suffix (e.g. "第2季" / "第二季")
    s2_payload = {
        "data": {
            "areaBoxList": [
                {
                    "itemList": [
                        {
                            "doc": {"id": "mzc00200season2", "dataType": 2},
                            "videoInfo": {
                                "title": "庆余年 第二季",
                                "year": 2024,
                                "videoType": 2,
                                "playSites": [{"enName": "qq", "uiType": 1}],
                            },
                        }
                    ]
                }
            ]
        }
    }
    s2_selected = _select_best_candidate(
        _extract_candidates(json.dumps(s2_payload, ensure_ascii=False)),
        title="庆余年",
        year=2024,
        media_type=MediaType.tv,
        season_number=2,
    )
    assert s2_selected is not None
    assert s2_selected.cid == "mzc00200season2"

    # Season 1 with explicit "第一季" suffix also matches
    s1_payload = {
        "data": {
            "areaBoxList": [
                {
                    "itemList": [
                        {
                            "doc": {"id": "mzc00200season1", "dataType": 2},
                            "videoInfo": {
                                "title": "庆余年 第一季",
                                "year": 2019,
                                "videoType": 2,
                                "playSites": [{"enName": "qq", "uiType": 1}],
                            },
                        }
                    ]
                }
            ]
        }
    }
    s1_selected = _select_best_candidate(
        _extract_candidates(json.dumps(s1_payload, ensure_ascii=False)),
        title="庆余年",
        year=2019,
        media_type=MediaType.tv,
        season_number=1,
    )
    assert s1_selected is not None
    assert s1_selected.cid == "mzc00200season1"


@pytest.mark.asyncio
async def test_source_resolver_resolves_qq_fallback_from_homepage_placeholder_vendor() -> None:
    resolver = DanmuSourceResolver()
    media_id = MediaID.model_validate("tmdb:tv:294442")
    media = MediaFullInfo(
        media_id=media_id,
        title="芳名三九",
        year=2027,
        media_type=MediaType.tv,
        vendors=[Vendor(id="2007", name="腾讯视频", url="https://v.qq.com/")],
    )
    config = DanmuAddonConfig(enabled=True, providers=["iqiyi", "qq", "mgtv"], directory_ids=["dir-1"])
    resolved_vendor = Vendor(
        id="qq",
        name="腾讯视频",
        url="https://v.qq.com/x/cover/mzc00200n2bornb.html",
        source_season_number=1,
    )

    with (
        patch("app.services.application.workflows.danmu.source_resolver.media_service.info", new=AsyncMock(return_value=media)),
        patch("app.services.application.workflows.danmu.source_resolver.cache_service.read", new=AsyncMock(return_value=None)),
        patch("app.services.application.workflows.danmu.source_resolver.cache_service.set", new=AsyncMock()),
        patch(
            "app.services.application.workflows.danmu.source_resolver.danmu_provider_service.resolve_fallback_vendors",
            new=AsyncMock(return_value=[resolved_vendor]),
        ) as resolve_mock,
    ):
        result = await resolver.media_with_fetchable_source(media_id, season_number=1, config=config)

    assert result is not None
    assert resolver.has_fetchable_vendor(result, config) is True
    assert any(v.url == "https://v.qq.com/x/cover/mzc00200n2bornb.html" for v in result.vendors)
    assert resolve_mock.await_args.kwargs["enabled_provider_ids"] == ["qq"]


@pytest.mark.asyncio
async def test_qq_resolve_movie_vid_selects_feature_film_without_episode_number() -> None:
    provider = QQDanmuProvider()
    items = [
        {"vid": "trailer01", "title": "电影预告", "is_trailer": "1", "duration": "90"},
        {"vid": "extra01", "title": "独家花絮", "is_trailer": "0", "duration": "900"},
        {"vid": "feature01", "title": "某部电影 正片", "is_trailer": "0"},
    ]
    with patch.object(provider, "_fetch_legacy_page_items", new=AsyncMock(return_value=items)):
        vid = await provider._resolve_movie_vid(None, "mzc00200movie")  # type: ignore[arg-type]
    assert vid == "feature01"
