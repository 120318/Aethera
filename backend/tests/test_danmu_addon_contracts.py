import asyncio
import json
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from app.addons.descriptors import _danmu_jobs, _enqueue_danmu_event, _run_danmu_operation
from app.core.action_context import action_context
from app.schemas.config import AddonsConfig
from app.schemas.domain.addon_events import (
    DanmuGenerationBatchResult,
    DanmuGenerationOutcome,
    ImportedMediaFile,
    MediaImportCompletedEventMeta,
)
from app.schemas.domain.action import ActionStatus, ActionTrigger
from app.schemas.domain.command import AddonRunCommandRecordPayload
from app.schemas.domain.event import Event, EventType
from app.schemas.domain.library import LibraryFile, LibraryFileArtifact, LibraryFileArtifactStatus, LibraryFileArtifactType
from app.schemas.domain.media import MediaFullInfo, MediaTarget
from app.schemas.domain.media_types import MediaType
from app.schemas.domain.vendor import Vendor
from app.schemas.media_id import MediaID
from app.schemas.exception import InvalidRequestException, ResourceNotFoundException
from app.services.application.workflows.danmu.source_resolver import DanmuSourceResolver
from app.services.application.workflows.danmu.service import DanmuApplicationService
from app.services.application.workflows.danmu.duration_guard import danmu_duration_guard
from app.services.application.workflows.danmu.formatters import build_ass, build_xml
from app.services.application.workflows.danmu.sidecar_outputs import expected_sidecar_paths, remove_outputs, sidecar_path, write_outputs
from app.services.integration.danmu.models import DanmuComment, DanmuEpisodeCandidate, DanmuFetchInput, DanmuFetchResult
from app.services.integration.danmu.episode_matching import danmu_episode_matcher
from app.services.integration.danmu.providers.bilibili import BilibiliDanmuProvider
from app.services.integration.danmu.providers.iqiyi import IqiyiDanmuProvider
from app.services.integration.danmu.providers.qq import QQDanmuProvider
from app.services.integration.danmu.providers.youku import YoukuDanmuProvider
from app.services.integration.danmu.service import DanmuProviderService
from app.services.integration.danmu.utils import extract_youku_show_id, parse_bilibili_xml, parse_iqiyi_xml, parse_qq_json


def _qq_candidate_matches(candidate, episode_number):
    item = {**candidate, "vid": "episode"}
    candidates = QQDanmuProvider()._episode_candidates([item])
    return danmu_episode_matcher.select(candidates, episode_number).candidate is not None


class TestDanmuAddonContracts(unittest.TestCase):
    def test_default_config_is_disabled_with_supported_providers(self):
        config = AddonsConfig()

        self.assertFalse(config.danmu.enabled)
        self.assertEqual(["iqiyi", "bilibili", "youku", "qq", "mgtv"], config.danmu.providers)
        self.assertFalse(config.danmu.output_ass)
        self.assertEqual("", config.danmu.ass_suffix)
        self.assertEqual(60, config.danmu.font_size)
        self.assertEqual(80, config.danmu.font_opacity_percent)
        self.assertEqual(20, config.danmu.scroll_duration_seconds)
        self.assertEqual(20, config.danmu.density_percent)
        self.assertEqual("top", config.danmu.display_area)
        self.assertEqual(120, config.danmu.duration_tolerance_seconds)
        self.assertTrue(config.danmu.backfill_enabled)
        self.assertEqual(21600, config.danmu.backfill_interval_seconds)
        self.assertEqual(30, config.danmu.backfill_recent_days)
        self.assertEqual(90, config.danmu.backfill_missing_window_days)

    def test_config_clamps_danmu_visual_settings(self):
        too_small = AddonsConfig.model_validate(
            {"danmu": {"font_size": 1, "font_opacity_percent": 1, "scroll_duration_seconds": 1, "density_percent": 1}}
        )
        too_large = AddonsConfig.model_validate(
            {"danmu": {"font_size": 200, "font_opacity_percent": 200, "scroll_duration_seconds": 90, "density_percent": 200}}
        )

        self.assertEqual(18, too_small.danmu.font_size)
        self.assertEqual(30, too_small.danmu.font_opacity_percent)
        self.assertEqual(5, too_small.danmu.scroll_duration_seconds)
        self.assertEqual(10, too_small.danmu.density_percent)
        self.assertEqual(96, too_large.danmu.font_size)
        self.assertEqual(100, too_large.danmu.font_opacity_percent)
        self.assertEqual(35, too_large.danmu.scroll_duration_seconds)
        self.assertEqual(100, too_large.danmu.density_percent)

    def test_config_clamps_danmu_backfill_settings(self):
        config = AddonsConfig.model_validate(
            {"danmu": {"backfill_interval_seconds": 1, "backfill_recent_days": 0, "backfill_missing_window_days": 0, "duration_tolerance_seconds": -1}}
        )

        self.assertEqual(60, config.danmu.backfill_interval_seconds)
        self.assertEqual(1, config.danmu.backfill_recent_days)
        self.assertEqual(1, config.danmu.backfill_missing_window_days)
        self.assertEqual(0, config.danmu.duration_tolerance_seconds)

    def test_danmu_backfill_job_registered_when_enabled(self):
        config = AddonsConfig.model_validate(
            {
                "danmu": {
                    "enabled": True,
                    "directory_ids": ["dir-1"],
                    "backfill_enabled": True,
                    "backfill_interval_seconds": 600,
                }
            }
        )

        with patch("app.addons.descriptors.danmu_application_service.config", return_value=config.danmu):
            jobs = _danmu_jobs()

        self.assertEqual(1, len(jobs))
        self.assertEqual("danmu.backfill", jobs[0].id)
        self.assertEqual(600, jobs[0].interval_seconds)

        default_config = AddonsConfig.model_validate(
            {
                "danmu": {
                    "enabled": True,
                    "directory_ids": ["dir-1"],
                    "backfill_enabled": True,
                    "backfill_interval_seconds": 21600,
                }
            }
        )
        with patch("app.addons.descriptors.danmu_application_service.config", return_value=default_config.danmu):
            default_jobs = _danmu_jobs()

        self.assertEqual(1, len(default_jobs))
        self.assertEqual("danmu.backfill", default_jobs[0].id)
        self.assertEqual(900, default_jobs[0].interval_seconds)

    def test_danmu_backfill_job_not_registered_when_disabled(self):
        config = AddonsConfig.model_validate(
            {"danmu": {"enabled": True, "backfill_enabled": False}}
        )

        with patch("app.addons.descriptors.danmu_application_service.config", return_value=config.danmu):
            jobs = _danmu_jobs()

        self.assertEqual([], jobs)

    def test_formatters_emit_xml_and_ass(self):
        comments = [DanmuComment(time_seconds=1.5, text="hello <danmu>")]

        xml = build_xml(comments)
        ass = build_ass(comments)

        self.assertIn("hello &lt;danmu&gt;", xml)
        self.assertIn("[Events]", ass)
        self.assertIn("hello <danmu>", ass)

    def test_formatters_use_configured_size_and_speed(self):
        comments = [DanmuComment(time_seconds=1.0, text="hello", color="#ff0000")]

        xml = build_xml(comments)
        ass = build_ass(comments, font_size=60, font_opacity_percent=80, scroll_duration_seconds=20)

        self.assertIn('p="1.000,1,25,16711680,0,0,0,0"', xml)
        self.assertIn("Style: Danmu,Arial,60,&H33FFFFFF,", ass)
        self.assertIn(",1,2,0,7,30,30,30,1", ass)
        self.assertIn("Dialogue: 0,0:00:01.00,0:00:21.00,Danmu", ass)
        self.assertIn(r"\1c&H0000FF&", ass)

    def test_parsers_keep_bilibili_and_iqiyi_colors(self):
        bilibili = parse_bilibili_xml(b'<i><d p="1,1,25,0">black</d><d p="2,1,25,invalid">white</d></i>')
        iqiyi = parse_iqiyi_xml(b"<root><bulletInfo><color>20FFF3</color><content>color</content></bulletInfo></root>")

        self.assertEqual(["000000", "ffffff"], [comment.color for comment in bilibili])
        self.assertEqual("20fff3", iqiyi[0].color)

    def test_iqiyi_parser_keeps_comments_with_invalid_character_references(self):
        payload = (
            b"<root><bulletInfo><content>before&#0;&#xD800;&#x1F600;after</content></bulletInfo>"
            b"<bulletInfo><content>literal &amp;#0;</content></bulletInfo>"
            b"<bulletInfo><content><![CDATA[verbatim &#0;]]></content></bulletInfo></root>"
        )

        comments = parse_iqiyi_xml(payload)

        self.assertEqual(["before😀after", "literal &#0;", "verbatim &#0;"], [comment.text for comment in comments])

    def test_iqiyi_fetch_uses_episode_duration_when_comments_end_early(self):
        provider = IqiyiDanmuProvider()
        vendor = Vendor(id="iqiyi", name="iQIYI", url="https://www.iqiyi.com/v_1lr0jb5ixi8.html")
        request = DanmuFetchInput(media_type=MediaType.tv, episode_number=2)
        base_response = SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {"data": {"albumId": "123", "videoCount": 2}},
        )
        catalog_response = SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {"data": {"epsodelist": [
                {"order": 1, "tvId": "101", "name": "第1集", "duration": "42:00"},
                {"order": 2, "tvId": "102", "name": "第2集", "duration": "47:13"},
            ]}},
        )
        with (
            patch("app.services.integration.danmu.providers.iqiyi.httpx.AsyncClient") as client,
            patch.object(provider, "_fetch_segments", new=AsyncMock(return_value=[
                DanmuComment(time_seconds=2400.0, text="comment"),
            ])),
        ):
            client.return_value.__aenter__.return_value.get = AsyncMock(
                side_effect=[base_response, catalog_response],
            )
            result = asyncio.run(provider.fetch(vendor, request))

        self.assertIsNotNone(result)
        self.assertEqual("102", result.source_id)
        self.assertEqual(2833, result.source_duration_seconds)

    def test_xml_keeps_comments_ass_layout_drops(self):
        comments = [DanmuComment(time_seconds=0, text=f"hello {index}") for index in range(20)]

        xml = build_xml(comments)
        ass = build_ass(comments, font_size=60, density_percent=20)

        self.assertEqual(len(comments), xml.count("<d "))
        self.assertLess(ass.count("Dialogue:"), len(comments))

    def test_layout_density_is_not_a_direct_percentage_count(self):
        comments = [DanmuComment(time_seconds=float(index), text=f"hello {index}") for index in range(10)]

        ass = build_ass(comments, font_size=60, density_percent=50)

        self.assertNotEqual(5, ass.count("Dialogue:"))

    def test_ass_layout_drops_overlapping_same_time_comments(self):
        comments = [DanmuComment(time_seconds=1, text=f"hello {index}") for index in range(20)]

        ass = build_ass(comments, font_size=60, density_percent=100, display_area="top")

        self.assertEqual(6, ass.count("Dialogue:"))

    def test_ass_layout_respects_size_speed_and_display_area_capacity(self):
        comments = [DanmuComment(time_seconds=1, text=f"hello {index}") for index in range(30)]

        top_area = build_ass(comments, font_size=40, density_percent=100, display_area="top")
        full_area = build_ass(comments, font_size=40, density_percent=100, display_area="full")
        larger_font = build_ass(comments, font_size=80, density_percent=100, display_area="top")
        slower_scroll = build_ass(
            [DanmuComment(time_seconds=float(index), text=f"hello {index}") for index in range(30)],
            font_size=60,
            scroll_duration_seconds=35,
            density_percent=20,
            display_area="top",
        )
        faster_scroll = build_ass(
            [DanmuComment(time_seconds=float(index), text=f"hello {index}") for index in range(30)],
            font_size=60,
            scroll_duration_seconds=5,
            density_percent=20,
            display_area="top",
        )

        self.assertGreater(full_area.count("Dialogue:"), top_area.count("Dialogue:"))
        self.assertLess(larger_font.count("Dialogue:"), top_area.count("Dialogue:"))
        self.assertLess(slower_scroll.count("Dialogue:"), faster_scroll.count("Dialogue:"))

    def test_provider_supports_douban_vendor_entries(self):
        self.assertTrue(IqiyiDanmuProvider().supports(Vendor(id="iqiyi", name="Sample", url="http://www.iqiyi.com/v_abc.html")))
        self.assertTrue(BilibiliDanmuProvider().supports(Vendor(id="bilibili", name="Btext", url="https://m.bilibili.com/bangumi/play/ep1")))
        self.assertTrue(YoukuDanmuProvider().supports(Vendor(id="youku", name="Sample", url="http://v.youku.com/v_show/id_abc.html")))
        self.assertTrue(QQDanmuProvider().supports(Vendor(id="qq", name="Sample", url="douban://douban.com/goToWXMiniProgram?path=x?cid=c&vid=v")))

    def test_provider_supports_chinese_only_vendor_names(self):
        self.assertTrue(IqiyiDanmuProvider().supports(Vendor(name="爱奇艺")))
        self.assertTrue(BilibiliDanmuProvider().supports(Vendor(name="哔哩哔哩")))
        self.assertTrue(BilibiliDanmuProvider().supports(Vendor(name="B站")))
        self.assertTrue(YoukuDanmuProvider().supports(Vendor(name="优酷")))
        self.assertTrue(QQDanmuProvider().supports(Vendor(name="腾讯视频")))

    def test_provider_can_fetch_requires_playback_entry(self):
        self.assertTrue(IqiyiDanmuProvider().can_fetch(Vendor(id="iqiyi", name="Sample", url="http://www.iqiyi.com/v_abc.html")))
        self.assertFalse(IqiyiDanmuProvider().can_fetch(Vendor(id="iqiyi", name="Sample", url="https://www.iqiyi.com/")))
        self.assertTrue(BilibiliDanmuProvider().can_fetch(Vendor(id="bilibili", name="Btext", url="https://m.bilibili.com/bangumi/play/ep1")))
        self.assertFalse(BilibiliDanmuProvider().can_fetch(Vendor(id="bilibili", name="Btext", url="https://www.bilibili.com/")))
        self.assertTrue(YoukuDanmuProvider().can_fetch(Vendor(id="youku", name="Sample", url="http://v.youku.com/v_show/id_abc.html")))
        self.assertTrue(
            YoukuDanmuProvider().can_fetch(
                Vendor(
                    id="youku",
                    name="Sample",
                    url="douban://douban.com/goToWXMiniProgram?path=/pages/play/play%3FshowId%3Dshow-1",
                )
            )
        )
        self.assertFalse(YoukuDanmuProvider().can_fetch(Vendor(id="youku", name="Sample", url="https://www.youku.com/")))
        self.assertTrue(
            QQDanmuProvider().can_fetch(
                Vendor(id="qq", name="Sample", url="douban://douban.com/goToWXMiniProgram?path=x?cid=c&vid=v")
            )
        )
        self.assertFalse(QQDanmuProvider().can_fetch(Vendor(id="qq", name="Sample", url="https://v.qq.com/")))

    def test_danmu_service_fetchable_vendor_rejects_platform_homepage(self):
        service = DanmuProviderService()

        self.assertTrue(
            service.has_fetchable_vendor(
                [Vendor(id="youku", name="Sample", url="http://v.youku.com/v_show/id_abc.html")],
                ["youku"],
            )
        )
        self.assertFalse(
            service.has_fetchable_vendor(
                [Vendor(id="youku", name="Sample", url="https://www.youku.com/")],
                ["youku"],
            )
        )

    def test_danmu_source_resolver_does_not_refresh_cached_media_without_fetchable_vendor(self):
        async def run():
            resolver = DanmuSourceResolver()
            media_id = MediaID.parse("tmdb:tv:94997")
            config = AddonsConfig.model_validate({"danmu": {"enabled": True, "directory_ids": ["dir-1"]}}).danmu
            media = MediaFullInfo(
                media_id=media_id,
                provider=media_id.provider,
                media_type=MediaType.tv,
                id=media_id.id,
                title="House of the Dragon",
                year=2022,
                season_number=3,
                vendors=[],
            )

            with (
                patch(
                    "app.services.application.workflows.danmu.source_resolver.media_service.info",
                    new=AsyncMock(return_value=media),
                ) as info_mock,
                patch(
                    "app.services.application.workflows.danmu.source_resolver.media_service.refresh_profile",
                    new=AsyncMock(),
                ) as refresh_mock,
            ):
                resolved = await resolver.media_with_fetchable_source(
                    media_id,
                    season_number=3,
                    config=config,
                )

            self.assertEqual(media, resolved)
            info_mock.assert_awaited_once_with(media_id, season_number=3)
            refresh_mock.assert_not_awaited()

        asyncio.run(run())

    def test_danmu_source_resolver_delegates_cache_miss_refresh_to_media_info(self):
        async def run():
            resolver = DanmuSourceResolver()
            media_id = MediaID.parse("tmdb:tv:94997")
            config = AddonsConfig.model_validate({"danmu": {"enabled": True, "directory_ids": ["dir-1"]}}).danmu

            with (
                patch(
                    "app.services.application.workflows.danmu.source_resolver.media_service.info",
                    new=AsyncMock(return_value=None),
                ) as info_mock,
                patch(
                    "app.services.application.workflows.danmu.source_resolver.media_service.refresh_profile",
                    new=AsyncMock(),
                ) as refresh_mock,
            ):
                resolved = await resolver.media_with_fetchable_source(
                    media_id,
                    season_number=3,
                    config=config,
                )

            self.assertIsNone(resolved)
            info_mock.assert_awaited_once_with(media_id, season_number=3)
            refresh_mock.assert_not_awaited()

        asyncio.run(run())

    def test_provider_entry_id_parsers(self):
        self.assertEqual("1lr0jb5ixi8", IqiyiDanmuProvider()._extract_page_id("http://www.iqiyi.com/v_1lr0jb5ixi8.html"))
        self.assertEqual("3561185", BilibiliDanmuProvider()._extract_ep_id("https://m.bilibili.com/bangumi/play/ep3561185"))
        self.assertEqual(
            "show-1",
            extract_youku_show_id("douban://douban.com/goToWXMiniProgram?path=/pages/play/play%3FshowId%3Dshow-1"),
        )
        self.assertEqual("show-2", extract_youku_show_id("https://v.youku.com/v_nextstage/id_show-2.html"))
        self.assertEqual(
            ("mzc002007tp60ap", "w41025my54z"),
            QQDanmuProvider()._extract_ids(
                Vendor(
                    id="qq",
                    name="Sample",
                    url="douban://douban.com/goToWXMiniProgram?path=preload_play/play/index?cid=mzc002007tp60ap&vid=w41025my54z",
                )
            ),
        )

    def test_qq_segment_paths_support_object_and_string_shapes(self):
        provider = QQDanmuProvider()

        paths = provider._segment_paths(
            {
                "segment_index": {
                    "0": {"segment_start": "0", "segment_name": "t/v1/0/30000"},
                    "30000": "t/v1/30000/60000",
                    "60000": {"segment_start": "60000"},
                }
            }
        )

        self.assertEqual(["t/v1/0/30000", "t/v1/30000/60000"], paths)

    def test_qq_segments_include_start_offset(self):
        provider = QQDanmuProvider()

        segments = provider._segments(
            {
                "segment_index": {
                    "0": {"segment_start": "0", "segment_name": "t/v1/0/30000"},
                    "30000": "t/v1/30000/60000",
                }
            }
        )

        self.assertEqual("t/v1/0/30000", segments[0].path)
        self.assertEqual(0, segments[0].start_seconds)
        self.assertEqual("t/v1/30000/60000", segments[1].path)
        self.assertEqual(30, segments[1].start_seconds)
        self.assertEqual(60, provider._segments_duration_seconds(segments))

    def test_qq_json_parser_uses_absolute_time_offset(self):
        comments = parse_qq_json(b'{"barrage_list":[{"time_offset":32000,"content":"hello"}]}')

        self.assertEqual(32, comments[0].time_seconds)

    def test_qq_json_parser_retains_solid_colors_and_uses_first_gradient_color(self):
        items = [
            {"content": "solid", "content_style": {"color": "009900"}},
            {"content": "gradient", "content_style": '{"color":"ffffff","gradient_colors":["FF53FD","FBF076"]}'},
            {"content": "invalid", "content_style": "broken"},
        ]
        comments = parse_qq_json(json.dumps({"barrage_list": items}).encode())
        self.assertEqual(["009900", "ff53fd", "ffffff"], [comment.color for comment in comments])

    def test_qq_cover_page_video_ids_can_resolve_episode_vid(self):
        provider = QQDanmuProvider()

        self.assertEqual(
            ["vid-1", "vid-2", "vid-3"],
            provider._extract_video_ids('window.__DATA__={coverInfoMap:{x:{video_ids:["vid-1","vid-2","vid-3"]}}}'),
        )

    def test_qq_cover_page_episode_vid_out_of_range_returns_none(self):
        provider = QQDanmuProvider()

        self.assertEqual(
            [],
            provider._extract_video_ids("window.__DATA__={coverInfoMap:{x:{title:\"Show\"}}}"),
        )

    def test_qq_cover_page_candidate_skips_trailers(self):
        provider = QQDanmuProvider()

        self.assertFalse(
            _qq_candidate_matches(
                {
                    "title": "3",
                    "unionTitle": "text_03",
                    "playTitle": "text 03text",
                    "duration": "01:20",
                },
                3,
            )
        )
        self.assertTrue(
            _qq_candidate_matches(
                {
                    "title": "3",
                    "unionTitle": "text_03",
                    "playTitle": "text text03text",
                    "duration": "46:23",
                },
                3,
            )
        )

    def test_qq_candidate_matches_common_chinese_episode_titles(self):
        provider = QQDanmuProvider()

        self.assertTrue(_qq_candidate_matches({"title": "第01集"}, 1))
        self.assertTrue(_qq_candidate_matches({"title": "第1集"}, 1))
        self.assertTrue(_qq_candidate_matches({"title": "第01话"}, 1))

    def test_youku_danmu_parser_uses_text_field_when_content_missing(self):
        class FakeResponse:
            def __init__(self, text: str):
                self.text = text

            def raise_for_status(self):
                return None

        class FakeClient:
            cookies = {"_m_h5_tk": "token_123"}

            async def get(self, *args, **kwargs):
                data_text = kwargs.get("params", {}).get("data", "{}")
                segment = json.loads(data_text).get("mat", 0)
                if segment == 0:
                    return FakeResponse('{"data":{"result":[{"text":"hello","playat":1500}]}}')
                return FakeResponse('{"data":{"result":[]}}')

        provider = YoukuDanmuProvider()

        comments = asyncio.run(provider._fetch_danmu(FakeClient(), "video-1"))

        self.assertEqual("hello", comments[0].text)
        self.assertEqual(1.5, comments[0].time_seconds)

    def test_youku_fetch_danmu_reads_multiple_minute_segments(self):
        class FakeResponse:
            def __init__(self, text: str):
                self.text = text

            def raise_for_status(self):
                return None

        class FakeClient:
            cookies = {"_m_h5_tk": "token_123"}

            async def get(self, *args, **kwargs):
                data_text = kwargs.get("params", {}).get("data", "{}")
                segment = json.loads(data_text).get("mat", 0)
                if segment == 0:
                    return FakeResponse('{"data":{"result":[{"text":"first","playat":1500}]}}')
                if segment == 1:
                    return FakeResponse('{"data":{"result":[{"text":"second","playat":61500}]}}')
                return FakeResponse('{"data":{"result":[]}}')

        provider = YoukuDanmuProvider()

        comments = asyncio.run(provider._fetch_danmu(FakeClient(), "video-1"))

        self.assertEqual(["first", "second"], [comment.text for comment in comments])

    def test_youku_fetch_danmu_reads_after_initial_empty_segments(self):
        class FakeResponse:
            def __init__(self, text: str):
                self.text = text

            def raise_for_status(self):
                return None

        class FakeClient:
            cookies = {"_m_h5_tk": "token_123"}

            def __init__(self):
                self.requested_segments = []

            async def get(self, *args, **kwargs):
                data_text = kwargs.get("params", {}).get("data", "{}")
                segment = json.loads(data_text).get("mat", 0)
                self.requested_segments.append(segment)
                if segment == 6:
                    return FakeResponse('{"data":{"result":[{"text":"late","playat":181500}]}}')
                return FakeResponse('{"data":{"result":[]}}')

        provider = YoukuDanmuProvider()
        provider._max_danmu_segments = 8
        client = FakeClient()

        comments = asyncio.run(provider._fetch_danmu(client, "video-1"))

        self.assertEqual(["late"], [comment.text for comment in comments])
        self.assertEqual(list(range(provider._max_danmu_segments)), sorted(client.requested_segments))

    def test_youku_danmu_parser_reads_nested_result_payload(self):
        provider = YoukuDanmuProvider()
        payload = json.dumps(
            {
                "data": {
                    "result": json.dumps(
                        {"data": {"result": [{"content": "nested", "playat": 2500, "propertis": '{"color":16711680}'}]}},
                        ensure_ascii=False,
                    )
                }
            },
            ensure_ascii=False,
        )

        comments = provider._parse_danmu_payload(payload)

        self.assertEqual("nested", comments[0].text)
        self.assertEqual(2.5, comments[0].time_seconds)
        self.assertEqual("ff0000", comments[0].color)

    def test_qq_episode_vid_falls_back_to_cover_page_video_ids(self):
        class FakeResponse:
            def __init__(self, *, payload=None, text=""):
                self._payload = payload or {}
                self.text = text

            def raise_for_status(self):
                return None

            def json(self):
                return self._payload

        class FakeClient:
            async def post(self, *args, **kwargs):
                return FakeResponse(payload={"ret": 35013, "msg": "unknow error."})

            async def get(self, *args, **kwargs):
                return FakeResponse(text='window.__DATA__={coverInfoMap:{x:{video_ids:["vid-1","vid-2","vid-3"]}}}')

        provider = QQDanmuProvider()

        with patch.object(
            provider,
            "_fetch_video_page_candidate",
            new=AsyncMock(
                side_effect=[
                    {"title": "1", "playTitle": "Show text01text", "duration": "40:00"},
                    {"title": "2", "playTitle": "Show text02text", "duration": "01:00"},
                    {"title": "2", "playTitle": "Show text02text", "duration": "42:00"},
                ]
            ),
        ):
            result = asyncio.run(provider._resolve_episode_vid(FakeClient(), "cid-1", 2, "vid-1"))

        self.assertEqual("vid-3", result)

    def test_qq_legacy_list_skips_same_episode_trailer(self):
        class FakeResponse:
            def raise_for_status(self):
                return None

            def json(self):
                return {"items": [
                    {"item_params": {"vid": "trailer", "title": "第3集预告", "duration": "30"}},
                    {"item_params": {"vid": "episode", "title": "第3集", "duration": "2700"}},
                ]}

        class FakeClient:
            async def post(self, url, *args, **kwargs):
                if "universal_backend_service" in url:
                    return FakeResponse()
                return FakeResponse()

            async def get(self, *args, **kwargs):
                raise AssertionError("legacy list should resolve the episode")

        result = asyncio.run(QQDanmuProvider()._resolve_episode_vid(FakeClient(), "cid", 3, "fallback"))
        self.assertEqual("episode", result)

    def test_qq_episode_vid_prefers_absolute_episode_for_later_seasons(self):
        class FakeResponse:
            def __init__(self, *, payload=None):
                self._payload = payload or {}

            def raise_for_status(self):
                return None

            def json(self):
                return self._payload

        class FakeClient:
            async def post(self, url, *args, **kwargs):
                if "universal_backend_service" in url:
                    return FakeResponse(payload={
                        "items": [
                            {"item_params": {"vid": "season-1-episode-3", "title": "Show_03"}},
                            {"item_params": {"vid": "season-2-episode-3", "title": "Show_29"}},
                        ]
                    })
                return FakeResponse(payload={
                    "ret": 0,
                    "data": {
                        "cards": [{"params": {
                            "vid": "season-2-episode-3",
                            "cid": "cid-1",
                            "title": "Show_29",
                        }}]
                    },
                })

            async def get(self, *args, **kwargs):
                return FakeResponse()

        provider = QQDanmuProvider()

        for season_linked in (False, True):
            result = asyncio.run(
                provider._resolve_episode_vid(
                    FakeClient(),
                    "cid-1",
                    3,
                    "fallback",
                    absolute_episode_number=29,
                    season_number=2,
                    season_linked=season_linked,
                )
            )
            self.assertEqual("season-2-episode-3", result)

    def test_qq_episode_vid_uses_vector_page_season_cid(self):
        class FakeResponse:
            def __init__(self, payload):
                self._payload = payload

            def raise_for_status(self):
                return None

            def json(self):
                return self._payload

        class FakeClient:
            async def post(self, url, *args, **kwargs):
                if "universal_backend_service" in url:
                    return FakeResponse({})
                cid = kwargs["json"]["page_params"]["cid"]
                if cid == "series-cid":
                    return FakeResponse(
                        {
                            "ret": 0,
                            "data": {
                                "cards": [
                                    {
                                        "params": {
                                            "title": "第4季",
                                            "page_context": "cid=season-4-cid&detail_page_type=1",
                                        }
                                    }
                                ]
                            },
                        }
                    )
                return FakeResponse(
                    {
                        "ret": 0,
                        "data": {
                            "cards": [
                                {
                                    "params": {
                                        "vid": "season-4-trailer",
                                        "cid": "season-4-cid",
                                        "title": "1",
                                        "play_title": "Show 第01话",
                                        "is_trailer": "1",
                                    }
                                },
                                {
                                    "params": {
                                        "vid": "season-4-episode-1",
                                        "cid": "season-4-cid",
                                        "title": "1",
                                        "play_title": "Show 第01话",
                                        "is_trailer": "0",
                                    }
                                },
                            ]
                        },
                    }
                )

            async def get(self, *args, **kwargs):
                return FakeResponse({})

        provider = QQDanmuProvider()

        result = asyncio.run(
            provider._resolve_episode_vid(
                FakeClient(),
                "series-cid",
                1,
                "season-1-episode-1",
                absolute_episode_number=79,
                season_number=4,
            )
        )

        self.assertEqual("season-4-episode-1", result)

    def test_qq_vector_prefers_local_episode_number_before_absolute_number(self):
        class FakeResponse:
            def __init__(self, payload):
                self._payload = payload

            def raise_for_status(self):
                return None

            def json(self):
                return self._payload

        class FakeClient:
            async def post(self, url, *args, **kwargs):
                if "universal_backend_service" in url:
                    return FakeResponse({})
                return FakeResponse({
                    "ret": 0,
                    "data": {"cards": [{"params": {
                        "title": "第4季",
                        "page_context": "cid=season-4-cid&detail_page_type=1",
                    }}, {"params": {
                        "vid": "local-episode-1",
                        "cid": "season-4-cid",
                        "title": "第1集",
                    }}, {"params": {
                        "vid": "absolute-episode-7",
                        "cid": "season-4-cid",
                        "title": "第7集",
                    }}]},
                })

            async def get(self, *args, **kwargs):
                return FakeResponse({})

        provider = QQDanmuProvider()
        result = asyncio.run(
            provider._resolve_episode_vid(
                FakeClient(),
                "season-4-cid",
                1,
                "fallback",
                absolute_episode_number=7,
                season_number=4,
            )
        )

        self.assertEqual("local-episode-1", result)

    def test_qq_vector_matches_numeric_title_and_skips_same_cid_features(self):
        class FakeResponse:
            def __init__(self, payload):
                self._payload = payload

            def raise_for_status(self):
                return None

            def json(self):
                return self._payload

        class FakeClient:
            async def post(self, url, *args, **kwargs):
                if "universal_backend_service" in url:
                    return FakeResponse({})
                return FakeResponse({
                    "ret": 0,
                    "data": {"cards": [{"params": {
                        "title": "第4季",
                        "page_context": "cid=season-4-cid&detail_page_type=1",
                    }}, {"params": {
                        "vid": "feature-episode-1",
                        "cid": "season-4-cid",
                        "title": "第1集 花絮",
                        "is_trailer": "0",
                    }}, {"params": {
                        "vid": "episode-1",
                        "cid": "season-4-cid",
                        "title": "1",
                        "union_title": "剧名",
                        "is_trailer": "0",
                    }}]},
                })

            async def get(self, *args, **kwargs):
                return FakeResponse({})

        result = asyncio.run(
            QQDanmuProvider()._resolve_episode_vid(
                FakeClient(),
                "season-4-cid",
                1,
                "fallback",
                season_number=4,
            )
        )

        self.assertEqual("episode-1", result)

    def test_qq_vector_accepts_numeric_duration_in_seconds(self):
        class FakeResponse:
            def __init__(self, payload):
                self._payload = payload

            def raise_for_status(self):
                return None

            def json(self):
                return self._payload

        class FakeClient:
            async def post(self, url, *args, **kwargs):
                if "universal_backend_service" in url:
                    return FakeResponse({})
                return FakeResponse({
                    "ret": 0,
                    "data": {"cards": [{"params": {
                        "title": "第4季",
                        "page_context": "cid=season-4-cid&detail_page_type=1",
                    }}, {"params": {
                        "vid": "episode-1",
                        "cid": "season-4-cid",
                        "title": "第1集",
                        "duration": 2400,
                    }}]},
                })

            async def get(self, *args, **kwargs):
                return FakeResponse({})

        result = asyncio.run(
            QQDanmuProvider()._resolve_episode_vid(
                FakeClient(),
                "season-4-cid",
                1,
                "fallback",
                season_number=4,
            )
        )

        self.assertEqual("episode-1", result)

    def test_qq_unknown_vector_duration_is_not_filtered(self):
        provider = QQDanmuProvider()
        self.assertIsNone(provider._candidate_duration_seconds({"duration": None}))
        self.assertIsNone(provider._candidate_duration_seconds({"duration": "unknown"}))
        self.assertTrue(_qq_candidate_matches({"title": "1", "duration": None}, 1))

    def test_qq_episode_matching_allows_non_padded_underscore_number(self):
        provider = QQDanmuProvider()
        self.assertTrue(_qq_candidate_matches({"title": "Show2_1"}, 1))

    def test_qq_vector_numeric_unicode_title_does_not_raise(self):
        provider = QQDanmuProvider()
        self.assertFalse(_qq_candidate_matches({"title": "①"}, 1))

    def test_qq_episode_vid_does_not_reuse_first_season_fallback(self):
        class FakeResponse:
            text = ""

            def raise_for_status(self):
                return None

            def json(self):
                return {}

        class FakeClient:
            async def post(self, *args, **kwargs):
                return FakeResponse()

            async def get(self, *args, **kwargs):
                return FakeResponse()

        provider = QQDanmuProvider()

        result = asyncio.run(
            provider._resolve_episode_vid(
                FakeClient(),
                "series-cid",
                1,
                "season-1-episode-1",
                absolute_episode_number=79,
                season_number=4,
            )
        )

        self.assertIsNone(result)

    def test_qq_later_season_does_not_use_unverified_cover_fallback(self):
        class FakeResponse:
            text = ""

            def raise_for_status(self):
                return None

            def json(self):
                return {}

        class FakeClient:
            async def post(self, *args, **kwargs):
                return FakeResponse()

        provider = QQDanmuProvider()

        with patch.object(
            provider,
            "_resolve_episode_vid_from_cover_page",
            new=AsyncMock(return_value="season-1-episode-1"),
        ) as cover_mock:
            result = asyncio.run(
                provider._resolve_episode_vid(
                    FakeClient(),
                    "series-cid",
                    1,
                    "season-1-episode-1",
                    absolute_episode_number=79,
                    season_number=4,
                )
            )

        self.assertIsNone(result)
        cover_mock.assert_not_awaited()

    def test_bilibili_movie_can_select_direct_episode_without_episode_number(self):
        provider = BilibiliDanmuProvider()
        request = DanmuFetchInput(media_type=MediaType.movie)

        selected = provider._select_episode([{"id": 3561185, "cid": "cid-1"}], "3561185", request)

        self.assertEqual("cid-1", selected.external_id)

    def test_youku_movie_uses_direct_video_id_without_episode_number(self):
        provider = YoukuDanmuProvider()
        request = DanmuFetchInput(media_type=MediaType.movie)

        with patch.object(provider, "_fetch_danmu", new=AsyncMock(return_value=[DanmuComment(time_seconds=1, text="hello")])):
            result = asyncio.run(provider.fetch(Vendor(url="http://v.youku.com/v_show/id_XNDQ1.html"), request))

        self.assertIsNotNone(result)
        self.assertEqual("XNDQ1", result.source_id)
        self.assertIsNone(result.source_duration_seconds)

    def test_youku_tv_can_fetch_from_show_id_entry(self):
        provider = YoukuDanmuProvider()
        request = DanmuFetchInput(media_type=MediaType.tv, episode_number=2, episode_count=37)
        episode = DanmuEpisodeCandidate(external_id="episode-video-2", duration_seconds=1312.24)

        with (
            patch.object(provider, "_resolve_show_id", new=AsyncMock()) as resolve_show_mock,
            patch.object(provider, "_resolve_episode", new=AsyncMock(return_value=episode)) as resolve_episode_mock,
            patch.object(provider, "_fetch_danmu", new=AsyncMock(return_value=[DanmuComment(time_seconds=1, text="hello")])),
        ):
            result = asyncio.run(
                provider.fetch(
                    Vendor(url="douban://douban.com/goToWXMiniProgram?path=/pages/play/play%3FshowId%3Dshow-1"),
                    request,
                )
            )

        self.assertIsNotNone(result)
        self.assertEqual("episode-video-2", result.source_id)
        self.assertEqual(1312.24, result.source_duration_seconds)
        resolve_show_mock.assert_not_awaited()
        self.assertEqual("show-1", resolve_episode_mock.await_args.args[1])

    def test_youku_episode_selection_allows_partial_airing_list(self):
        class FakeResponse:
            def raise_for_status(self):
                return None

            def json(self):
                return {"videos": [{"id": "episode-video-1", "duration": "1301.24"}, {"id": "episode-video-2", "duration": "1312.24"}]}

        class FakeClient:
            async def get(self, *args, **kwargs):
                return FakeResponse()

        provider = YoukuDanmuProvider()
        request = DanmuFetchInput(media_type=MediaType.tv, episode_number=2, episode_count=37)

        result = asyncio.run(provider._resolve_episode(FakeClient(), "show-1", request))

        self.assertIsNotNone(result)
        self.assertEqual("episode-video-2", result.external_id)
        self.assertEqual(1312.24, result.duration_seconds)

    def test_youku_tv_still_requires_episode_number(self):
        provider = YoukuDanmuProvider()
        request = DanmuFetchInput(media_type=MediaType.tv)

        with patch.object(provider, "_fetch_danmu", new=AsyncMock(return_value=[DanmuComment(time_seconds=1, text="hello")])) as fetch_mock:
            result = asyncio.run(provider.fetch(Vendor(url="http://v.youku.com/v_show/id_XNDQ1.html"), request))

        self.assertIsNone(result)
        fetch_mock.assert_not_awaited()


class TestDanmuApplicationService(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _run_payload(**updates) -> AddonRunCommandRecordPayload:
        values = {
            "addon_id": "danmu",
            "operation_id": "generate",
            "target": MediaTarget(media_id=MediaID.parse("tmdb:movie:1")),
        }
        values.update(updates)
        return AddonRunCommandRecordPayload(**values)

    async def test_run_operation_uses_domain_error_for_missing_event(self):
        with patch("app.addons.descriptors.event_service.get_event", return_value=None):
            with self.assertRaises(ResourceNotFoundException) as context:
                await _run_danmu_operation(self._run_payload(event_id="missing-event"))

        self.assertEqual("backendErrors.eventNotFound", context.exception.message_key)

    async def test_run_operation_uses_domain_error_for_missing_library_file(self):
        with patch("app.addons.descriptors.library_service.find_file_by_id", new=AsyncMock(return_value=None)):
            with self.assertRaises(ResourceNotFoundException) as context:
                await _run_danmu_operation(self._run_payload(file_id="missing-file"))

        self.assertEqual("backendErrors.resourceFileNotFound", context.exception.message_key)

    async def test_run_operation_returns_import_event_generation_counts(self):
        event = Event(id="event-1", type=EventType.MEDIA_IMPORT_COMPLETED)
        with (
            patch("app.addons.descriptors.event_service.get_event", return_value=event),
            patch.object(
                DanmuApplicationService,
                "handle_event",
                new=AsyncMock(
                    return_value=DanmuGenerationBatchResult(
                        completed_count=2,
                        skipped_count=1,
                        failed_count=1,
                    )
                ),
            ),
        ):
            result = await _run_danmu_operation(self._run_payload(event_id=event.id))

        self.assertEqual(2, result.result_count)
        self.assertEqual(1, result.failed_count)

    async def test_run_operation_requires_an_execution_target(self):
        with self.assertRaises(InvalidRequestException) as context:
            await _run_danmu_operation(self._run_payload())

        self.assertEqual("backendErrors.addonTargetRequired", context.exception.message_key)

    async def test_import_event_command_does_not_require_download_task(self):
        media_id = MediaID.parse("tmdb:movie:1")
        event = Event(
            id="event-1",
            type=EventType.MEDIA_IMPORT_COMPLETED,
            meta=MediaImportCompletedEventMeta(
                task_id="deleted-task",
                directory_id="dir-1",
                media_id=media_id,
                file_path="/library/Movie.mkv",
            ).model_dump_json(),
        )

        with patch(
            "app.addons.descriptors.command_service.create_command_with_uniq_key",
            new=AsyncMock(),
        ) as create_mock:
            await _enqueue_danmu_event(event)

        body = create_mock.await_args.args[0]
        self.assertIsNone(body.payload.task_id)
        self.assertEqual(event.id, body.payload.event_id)
        self.assertEqual(media_id, body.payload.target.media_id)

    def _media(
        self,
        *,
        media_id: MediaID | None = None,
        media_type: MediaType = MediaType.movie,
        title: str = "Movie",
        year: int = 2026,
        **updates,
    ) -> MediaFullInfo:
        return MediaFullInfo(
            media_id=media_id or MediaID.parse("tmdb:movie:1"),
            media_type=media_type,
            title=title,
            year=year,
            **updates,
        )

    async def test_duration_mismatch_blocks_danmu_generation(self):
        config = AddonsConfig.model_validate({"danmu": {"duration_tolerance_seconds": 60}}).danmu
        result = DanmuFetchResult(
            provider="qq",
            source_id="vid-1",
            source_duration_seconds=2400,
            comments=[DanmuComment(time_seconds=1, text="hello")],
        )

        with patch.object(danmu_duration_guard, "probe_video_duration_seconds", new=AsyncMock(return_value=2780)):
            self.assertTrue(await danmu_duration_guard.has_duration_mismatch(Path("/library/E01.mkv"), result, config))

    async def test_duration_match_allows_danmu_generation(self):
        config = AddonsConfig.model_validate({"danmu": {"duration_tolerance_seconds": 60}}).danmu
        result = DanmuFetchResult(
            provider="qq",
            source_id="vid-1",
            source_duration_seconds=2730,
            comments=[DanmuComment(time_seconds=1, text="hello")],
        )

        with patch.object(danmu_duration_guard, "probe_video_duration_seconds", new=AsyncMock(return_value=2780)):
            self.assertFalse(await danmu_duration_guard.has_duration_mismatch(Path("/library/E01.mkv"), result, config))

    async def test_duration_check_is_skipped_without_probe_or_source_duration(self):
        config = AddonsConfig.model_validate({"danmu": {"duration_tolerance_seconds": 60}}).danmu
        result = DanmuFetchResult(
            provider="qq",
            source_id="vid-1",
            source_duration_seconds=None,
            comments=[DanmuComment(time_seconds=1, text="hello")],
        )

        with patch.object(danmu_duration_guard, "probe_video_duration_seconds", new=AsyncMock(return_value=2780)):
            self.assertFalse(await danmu_duration_guard.has_duration_mismatch(Path("/library/E01.mkv"), result, config))

    async def test_remove_outputs_deletes_existing_sidecars(self):
        config = AddonsConfig.model_validate({"danmu": {"output_ass": True}}).danmu
        with TemporaryDirectory() as tmp_dir:
            video_path = Path(tmp_dir) / "E01.mkv"
            video_path.write_text("video")
            xml_path = sidecar_path(video_path, "xml")
            ass_path = sidecar_path(video_path, "ass")
            comments = [DanmuComment(time_seconds=0, text="danmu")]
            xml_path.write_text(build_xml(comments))
            ass_path.write_text(build_ass(comments))

            remove_outputs(video_path, config)

            self.assertFalse(xml_path.exists())
            self.assertFalse(ass_path.exists())

    def test_output_paths_and_conflict_preserve_regular_subtitles(self):
        video = Path("Show.E01.mkv")
        self.assertEqual([Path("Show.E01.xml")], expected_sidecar_paths(video, AddonsConfig().danmu))
        config = AddonsConfig.model_validate({"danmu": {"output_xml": False, "output_ass": True}}).danmu
        self.assertEqual(Path("Show.E01.ass"), expected_sidecar_paths(video, config)[1])
        custom = AddonsConfig.model_validate({"danmu": {"output_ass": True, "ass_suffix": ".danmu.zh"}}).danmu
        self.assertEqual(Path("Show.E01.danmu.zh.ass"), expected_sidecar_paths(video, custom)[1])
        with TemporaryDirectory() as tmp_dir:
            video = Path(tmp_dir) / video
            subtitle = video.with_suffix(".ass")
            subtitle.write_text("[Script Info]\nTitle: Regular subtitles")
            result = DanmuFetchResult(provider="test", comments=[DanmuComment(time_seconds=0, text="danmu")])
            xml, ass = write_outputs(video, result, config)
            self.assertEqual(video.with_suffix(".xml"), xml)
            self.assertTrue(xml.is_file())
            self.assertIsNone(ass)
            self.assertIn("Title: Regular subtitles", subtitle.read_text())
            remove_outputs(video, config)
            self.assertTrue(subtitle.is_file())
            self.assertFalse(video.with_suffix(".xml").exists())

    async def test_refresh_media_server_after_sidecar_generation(self):
        service = DanmuApplicationService()
        media_id = MediaID.parse("tmdb:movie:1")
        media = self._media(
            media_id=media_id,
            media_type=MediaType.movie,
            title="Movie",
            year=2026,
        )

        with (
            patch("app.services.application.workflows.danmu.service.refresh_media_server", new=AsyncMock()) as refresh_mock,
        ):
            await service._refresh_media_server(media, Path("/library/Movie/Movie.mkv"))

        refreshed_media = refresh_mock.await_args.args[0]
        self.assertEqual(refreshed_media.media_id, media_id)
        self.assertEqual(refreshed_media.title, "Movie")
        refresh_mock.assert_awaited_once_with(refreshed_media, "/library/Movie/Movie.mkv")

    async def test_refresh_media_server_failure_does_not_raise(self):
        service = DanmuApplicationService()
        media_id = MediaID.parse("tmdb:movie:1")
        media = self._media(
            media_id=media_id,
            media_type=MediaType.movie,
            title="Movie",
            year=2026,
        )

        with patch("app.services.application.workflows.danmu.service.refresh_media_server", new=AsyncMock(side_effect=RuntimeError("boom"))):
            await service._refresh_media_server(media, Path("/library/Movie/Movie.mkv"))

    async def test_manual_generation_reuses_current_command_action(self):
        service = DanmuApplicationService()
        media = self._media()

        with (
            action_context("command-action-1"),
            patch.object(service, "_create_action", return_value=SimpleNamespace(id="addon-action-1")) as create_mock,
        ):
            action_id, owns_action = service._resolve_generation_action(
                event=None,
                trigger=ActionTrigger.manual,
                media=media,
                video_path="/library/Movie/Movie.mkv",
                episode_number=None,
            )

        self.assertEqual("command-action-1", action_id)
        self.assertFalse(owns_action)
        create_mock.assert_not_called()

    async def test_non_command_generation_creates_addon_action(self):
        service = DanmuApplicationService()
        media = self._media()

        with patch.object(service, "_create_action", return_value=SimpleNamespace(id="addon-action-1")) as create_mock:
            action_id, owns_action = service._resolve_generation_action(
                event=None,
                trigger=ActionTrigger.scheduler,
                media=media,
                video_path="/library/Movie/Movie.mkv",
                episode_number=None,
            )

        self.assertEqual("addon-action-1", action_id)
        self.assertTrue(owns_action)
        create_mock.assert_called_once()

    async def test_no_comments_returns_skipped_outcome_without_failure_event(self):
        service = DanmuApplicationService()
        config = AddonsConfig.model_validate({"danmu": {"enabled": True}}).danmu
        media = self._media(
            vendors=[Vendor(id="youku", name="Youku", url="http://v.youku.com/v_show/id_XNDQ1.html")],
        )
        library_file = LibraryFile(
            id="file-1",
            task_id="task-1",
            directory_id="dir-1",
            media_id=media.media_id,
            path="/library",
            file_name="Movie.mkv",
            created_at=1,
        )

        with (
            patch.object(service, "_resolve_generation_action", return_value=("action-1", False)),
            patch(
                "app.services.application.workflows.danmu.service.danmu_artifact_committer.mark_status",
                new=AsyncMock(),
            ),
            patch(
                "app.services.application.workflows.danmu.service.danmu_provider_service.fetch",
                new=AsyncMock(return_value=None),
            ),
            patch("app.services.application.workflows.danmu.service.emit_danmu_generate_event") as emit_mock,
        ):
            outcome = await service._generate_for_video(
                media,
                Path("/library/Movie.mkv"),
                None,
                trigger=ActionTrigger.scheduler,
                event=None,
                config=config,
                library_file=library_file,
            )

        self.assertEqual(ActionStatus.skipped, outcome.status)
        emit_mock.assert_not_called()

    async def test_generation_does_not_write_sidecars_after_library_file_is_deleted(self):
        service = DanmuApplicationService()
        config = AddonsConfig.model_validate(
            {"danmu": {"enabled": True, "output_ass": True}}
        ).danmu
        media = self._media(
            vendors=[Vendor(id="youku", name="Youku", url="http://v.youku.com/v_show/id_XNDQ1.html")],
        )
        result = DanmuFetchResult(
            provider="youku",
            source_id="source-1",
            comments=[DanmuComment(time_seconds=1, text="hello")],
        )

        with TemporaryDirectory() as tmp_dir:
            video_path = Path(tmp_dir) / "Movie.mkv"
            video_path.write_text("video")
            library_file = LibraryFile(
                id="file-1",
                task_id="task-1",
                directory_id="dir-1",
                media_id=media.media_id,
                path=str(video_path.parent),
                file_name=video_path.name,
                file_size=video_path.stat().st_size,
                created_at=1,
            )
            find_file = AsyncMock(side_effect=[library_file, None, None])
            mark_artifact = AsyncMock()

            with (
                patch.object(service, "_resolve_generation_action", return_value=("action-1", False)),
                patch(
                    "app.services.application.workflows.danmu.artifact_commit.library_service.find_file_by_id",
                    find_file,
                ),
                patch(
                    "app.services.application.workflows.danmu.artifact_commit.library_service.mark_artifact",
                    mark_artifact,
                ),
                patch(
                    "app.services.application.workflows.danmu.service.danmu_provider_service.fetch",
                    new=AsyncMock(return_value=result),
                ),
                patch("app.services.application.workflows.danmu.artifact_commit.write_outputs") as write_mock,
            ):
                outcome = await service._generate_for_video(
                    media,
                    video_path,
                    None,
                    trigger=ActionTrigger.manual,
                    event=None,
                    config=config,
                    library_file=library_file,
                )

        self.assertEqual(ActionStatus.failed, outcome.status)
        write_mock.assert_not_called()
        self.assertTrue(mark_artifact.await_args_list)
        self.assertTrue(
            all(call.kwargs["status"] == LibraryFileArtifactStatus.pending for call in mark_artifact.await_args_list)
        )

    async def test_import_event_generation_passes_library_file_for_artifacts(self):
        service = DanmuApplicationService()
        config = AddonsConfig.model_validate({"danmu": {"enabled": True, "directory_ids": ["dir-1"]}}).danmu
        media_id = MediaID.parse("tmdb:movie:1")
        media = self._media(
            media_id=media_id,
            vendors=[Vendor(id="youku", name="Youku", url="http://v.youku.com/v_show/id_XNDQ1.html")],
        )

        with TemporaryDirectory() as tmp_dir:
            video_path = Path(tmp_dir) / "Movie.mkv"
            video_path.write_text("video")
            library_file = LibraryFile(
                id="file-1",
                task_id="task-1",
                directory_id="dir-1",
                media_id=media_id,
                path=str(video_path.parent),
                file_name=video_path.name,
                file_size=1,
                created_at=1,
            )
            event = Event(
                type=EventType.MEDIA_IMPORT_COMPLETED,
                meta=MediaImportCompletedEventMeta(
                    task_id="task-1",
                    directory_id="dir-1",
                    media_id=media_id,
                    file_path=str(video_path),
                    imported_files=[ImportedMediaFile(destination_path=str(video_path), episode_number=None)],
                ).model_dump_json(),
            )

            with (
                patch.object(service, "config", return_value=config),
                patch.object(
                    service,
                    "_generate_for_video",
                    new=AsyncMock(
                        return_value=DanmuGenerationOutcome(
                            status=ActionStatus.skipped,
                            video_path=str(video_path),
                            action_id="action-1",
                            task_id="task-1",
                        )
                    ),
                ) as generate_mock,
                patch(
                    "app.services.application.workflows.danmu.service.danmu_source_resolver.media_with_fetchable_source",
                    new=AsyncMock(return_value=media),
                ),
                patch("app.services.domain.library.service.library_service.get_files_by_task", new=AsyncMock(return_value=[library_file])),
            ):
                result = await service.handle_event(event)

        generate_mock.assert_awaited_once()
        self.assertEqual(library_file, generate_mock.await_args.kwargs["library_file"])
        self.assertEqual(1, result.skipped_count)

    async def test_backfill_policy_generates_when_recent_configured_sidecar_missing(self):
        service = DanmuApplicationService()
        config = AddonsConfig.model_validate({"danmu": {"output_ass": True}}).danmu
        media_id = MediaID.parse("tmdb:movie:1")
        media = self._media(
            media_id=media_id,
            media_type=MediaType.movie,
            title="Movie",
            year=2026,
            release_date=date.today().isoformat(),
        )
        library_file = LibraryFile(
            id="file-1",
            task_id="task-1",
            directory_id="dir-1",
            media_id=media_id,
            path="/library/Movie",
            file_name="Movie.mkv",
            file_size=1,
            created_at=1,
        )
        with TemporaryDirectory() as tmp_dir:
            video_path = Path(tmp_dir) / "Movie.mkv"
            video_path.write_text("video")
            sidecar_path(video_path, "xml").write_text(build_xml([DanmuComment(time_seconds=0, text="danmu")]))

            self.assertTrue(service._should_backfill_video(media, library_file, video_path, config))

    async def test_backfill_policy_ignores_old_missing_sidecars_without_skipped_artifacts(self):
        service = DanmuApplicationService()
        config = AddonsConfig.model_validate({"danmu": {"output_ass": True, "backfill_recent_days": 30}}).danmu
        media_id = MediaID.parse("tmdb:movie:1")
        media = self._media(
            media_id=media_id,
            media_type=MediaType.movie,
            title="Movie",
            year=2026,
            release_date="2020-01-01",
        )
        library_file = LibraryFile(
            id="file-1",
            task_id="task-1",
            directory_id="dir-1",
            media_id=media_id,
            path="/library/Movie",
            file_name="Movie.mkv",
            file_size=1,
            created_at=1,
        )
        with TemporaryDirectory() as tmp_dir:
            video_path = Path(tmp_dir) / "Movie.mkv"
            video_path.write_text("video")

            self.assertFalse(service._should_backfill_video(media, library_file, video_path, config))

    async def test_backfill_policy_ignores_blocked_ass_path_when_xml_was_skipped(self):
        service = DanmuApplicationService()
        config = AddonsConfig.model_validate({"danmu": {"output_ass": True, "backfill_recent_days": 30}}).danmu
        media_id = MediaID.parse("tmdb:movie:1")
        media = self._media(
            media_id=media_id,
            media_type=MediaType.movie,
            title="Movie",
            year=2026,
            release_date=date.today().isoformat(),
        )
        library_file = LibraryFile(
            id="file-1",
            task_id="task-1",
            directory_id="dir-1",
            media_id=media_id,
            path="/library/Movie",
            file_name="Movie.mkv",
            file_size=1,
            created_at=1,
        )
        with TemporaryDirectory() as tmp_dir:
            video_path = Path(tmp_dir) / "Movie.mkv"
            video_path.write_text("video")
            artifacts = [
                LibraryFileArtifact(
                    id="artifact-xml",
                    library_file_id=library_file.id,
                    artifact_type=LibraryFileArtifactType.danmu_xml,
                    expected_path=str(sidecar_path(video_path, "xml")),
                    status=LibraryFileArtifactStatus.skipped,
                    created_at=1,
                    updated_at=1,
                ),
                LibraryFileArtifact(
                    id="artifact-ass",
                    library_file_id=library_file.id,
                    artifact_type=LibraryFileArtifactType.danmu_ass,
                    expected_path=str(sidecar_path(video_path, "ass")),
                    status=LibraryFileArtifactStatus.skipped,
                    created_at=1,
                    updated_at=1,
                ),
            ]

            self.assertFalse(service._should_backfill_video(media, library_file, video_path, config, artifacts=artifacts))
            self.assertTrue(service._should_backfill_video(media, library_file, video_path, config, artifacts=artifacts[:1]))
            video_path.with_suffix(".ass").write_text("[Script Info]\nTitle: Regular subtitles")
            self.assertFalse(service._should_backfill_video(media, library_file, video_path, config, artifacts=artifacts[:1]))
            self.assertTrue(service._should_backfill_video(media, library_file, video_path, config))
            video_path.with_suffix(".xml").write_text("<metadata/>")
            self.assertFalse(service._should_backfill_video(media, library_file, video_path, config))

    async def test_backfill_policy_does_not_refresh_recent_watchable_media_with_existing_sidecars(self):
        service = DanmuApplicationService()
        config = AddonsConfig.model_validate({"danmu": {"output_ass": True, "backfill_recent_days": 30}}).danmu
        media_id = MediaID.parse("tmdb:movie:1")
        media = self._media(
            media_id=media_id,
            media_type=MediaType.movie,
            title="Movie",
            year=2026,
            digital_release_date=date.today().isoformat(),
        )
        library_file = LibraryFile(
            id="file-1",
            task_id="task-1",
            directory_id="dir-1",
            media_id=media_id,
            path="/library/Movie",
            file_name="Movie.mkv",
            file_size=1,
            created_at=1,
        )
        with TemporaryDirectory() as tmp_dir:
            video_path = Path(tmp_dir) / "Movie.mkv"
            video_path.write_text("video")
            comments = [DanmuComment(time_seconds=0, text="danmu")]
            sidecar_path(video_path, "xml").write_text(build_xml(comments))
            sidecar_path(video_path, "ass").write_text(build_ass(comments))

            self.assertFalse(service._should_backfill_video(media, library_file, video_path, config))

    async def test_backfill_reuses_media_info_per_media_id(self):
        service = DanmuApplicationService()
        config = AddonsConfig.model_validate(
            {"danmu": {"enabled": True, "backfill_enabled": True, "directory_ids": ["dir-1"]}}
        ).danmu
        media_id = MediaID.parse("tmdb:movie:1")
        media = self._media(
            media_id=media_id,
            release_date=date.today().isoformat(),
            vendors=[Vendor(id="youku", name="Youku", url="http://v.youku.com/v_show/id_XNDQ1.html")],
        )

        with TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            first = root / "Movie.CD1.mkv"
            second = root / "Movie.CD2.mkv"
            first.write_text("video")
            second.write_text("video")
            files = [
                LibraryFile(
                    id="file-1",
                    task_id="task-1",
                    directory_id="dir-1",
                    media_id=media_id,
                    path=str(root),
                    file_name=first.name,
                    file_size=1,
                    created_at=1,
                ),
                LibraryFile(
                    id="file-2",
                    task_id="task-1",
                    directory_id="dir-1",
                    media_id=media_id,
                    path=str(root),
                    file_name=second.name,
                    file_size=1,
                    created_at=1,
                ),
            ]
            info_mock = AsyncMock(return_value=media)

            with (
                patch.object(service, "config", return_value=config),
                patch.object(
                    service,
                    "_generate_for_video",
                    new=AsyncMock(
                        return_value=DanmuGenerationOutcome(
                            status=ActionStatus.completed,
                            video_path=str(first),
                            action_id="action-1",
                            task_id="task-1",
                        )
                    ),
                ) as generate_mock,
                patch("app.services.application.workflows.danmu.service.danmu_source_resolver.media_with_fetchable_source", info_mock),
                patch("app.services.domain.library.service.library_service.list_files", new=AsyncMock(return_value=files)),
                patch("app.services.domain.library.service.library_service.is_primary_file", return_value=True),
            ):
                await service.run_backfill()

        info_mock.assert_awaited_once_with(media_id, season_number=None, config=config)
        self.assertEqual(2, generate_mock.await_count)
