from __future__ import annotations

from dataclasses import dataclass
import re
from urllib.parse import parse_qs
from uuid import uuid4

import httpx

from app.schemas.domain.vendor import Vendor
from app.schemas.domain.media_types import MediaType
from app.services.integration.danmu.base import BaseDanmuProvider
from app.services.integration.danmu.episode_matching import danmu_episode_matcher
from app.services.integration.danmu.models import DanmuEpisodeCandidate, DanmuEpisodeMatch, DanmuFetchInput, DanmuFetchResult
from app.services.integration.danmu.providers.qq_search import matches_qq_platform_hint, search_qq_vendor
from app.services.integration.danmu.utils import first_query_value, parse_qq_json, parse_query_from_deeplink, vendor_text
from app.utils.title_parser import parse_tv_title


@dataclass(frozen=True)
class _QQSegment:
    path: str
    start_seconds: float = 0.0


class QQDanmuProvider(BaseDanmuProvider):
    provider_id = "qq"
    _vector_page_url = "https://pbaccess.video.qq.com/trpc.vector_layout.page_view.PageService/getPage"

    def supports(self, vendor: Vendor) -> bool:
        return self.matches_platform_hint(vendor.id, vendor.name, vendor.url)

    @staticmethod
    def matches_platform_hint(
        vendor_id: str | None,
        vendor_name: str | None,
        vendor_url: str | None,
    ) -> bool:
        return matches_qq_platform_hint(vendor_id, vendor_name, vendor_url)

    async def search_vendor(
        self,
        *,
        title: str,
        year: int | None,
        media_type: MediaType | None,
        season_number: int | None,
    ) -> Vendor | None:
        return await search_qq_vendor(
            title=title,
            year=year,
            media_type=media_type,
            season_number=season_number,
        )

    def can_fetch(self, vendor: Vendor) -> bool:
        cid, _ = self._extract_ids(vendor)
        return self.supports(vendor) and bool(cid)

    async def fetch(self, vendor: Vendor, request: DanmuFetchInput) -> DanmuFetchResult | None:
        cid, fallback_vid = self._extract_ids(vendor)
        if not cid:
            return None
        async with httpx.AsyncClient(timeout=15.0) as client:
            if not request.episode_number:
                if request.media_type != MediaType.movie:
                    return None
                vid = fallback_vid or await self._resolve_movie_vid(client, cid)
            else:
                vid = await self._resolve_episode_vid(
                    client,
                    cid,
                    int(request.episode_number),
                    fallback_vid,
                    absolute_episode_number=request.absolute_episode_number,
                    season_number=request.season_number,
                    season_linked=(
                        request.season_number is not None
                        and vendor.source_season_number == request.season_number
                    ),
                )
            if not vid:
                return None
            base_response = await client.get(f"https://dm.video.qq.com/barrage/base/{vid}")
            base_response.raise_for_status()
            base_mapping: dict = base_response.json()
            comments = []
            segments = self._segments(base_mapping)
            for segment in segments:
                segment_response = await client.get(f"https://dm.video.qq.com/barrage/segment/{vid}/{segment.path}")
                segment_response.raise_for_status()
                comments.extend(parse_qq_json(segment_response.content))
            return DanmuFetchResult(
                provider=self.provider_id,
                comments=comments,
                source_id=vid,
                source_duration_seconds=self._segments_duration_seconds(segments),
            )

    def _extract_ids(self, vendor: Vendor) -> tuple[str | None, str | None]:
        query = parse_query_from_deeplink(vendor.url or "")
        if vendor.url:
            query.update(parse_query_from_deeplink(vendor.url))
        cid = first_query_value(query, "cid")
        vid = first_query_value(query, "vid")
        if cid:
            return cid, vid
        match = re.search(r"/x/cover/([^/?#]+)/([^/?#]+)\.html", vendor.url or "")
        if match:
            return match.group(1), match.group(2)
        match = re.search(r"/x/cover/([^/?#]+?)(?:\.html)?(?:/|\?|#|$)", vendor.url or "")
        if match:
            return match.group(1), vid
        return None, vid

    async def _resolve_episode_vid(
        self,
        client: httpx.AsyncClient,
        cid: str,
        episode_number: int,
        fallback_vid: str | None,
        *,
        absolute_episode_number: int | None = None,
        season_number: int | None = None,
        season_linked: bool = False,
    ) -> str | None:
        check_linked_catalog = bool(season_linked and season_number and season_number > 1)
        if check_linked_catalog:
            match = await self._resolve_linked_catalog_episode(
                client, cid, episode_number, fallback_vid, season_number=season_number,
                absolute_episode_number=absolute_episode_number,
            )
            if match is not None:
                return match.candidate.external_id if match.candidate else None

        items = await self._fetch_legacy_page_items(client, cid)

        legacy_episode_numbers = self._episode_number_candidates(
            episode_number,
            absolute_episode_number=absolute_episode_number,
            season_number=season_number,
        )
        if season_number and season_number > 1:
            legacy_episode_numbers = (
                [int(absolute_episode_number)]
                if absolute_episode_number and absolute_episode_number != episode_number
                else []
            )
        legacy_candidates = self._episode_candidates(items, cid, allow_unscoped_numbered=True)
        legacy_match = danmu_episode_matcher.select(legacy_candidates, episode_number)
        if legacy_match.uses_issue_order:
            if not season_number or season_number <= 1:
                if legacy_match.candidate:
                    return legacy_match.candidate.external_id
            legacy_episode_numbers = []
        for candidate_episode_number in legacy_episode_numbers:
            match = danmu_episode_matcher.select(legacy_candidates, candidate_episode_number)
            if match.candidate:
                return match.candidate.external_id
        if check_linked_catalog:
            return None
        vector_match = await self._resolve_episode_vid_from_vector_page(
            client,
            cid,
            episode_number,
            fallback_vid,
            absolute_episode_number=absolute_episode_number,
            season_number=season_number,
        )
        if vector_match.candidate or vector_match.uses_issue_order or legacy_match.uses_issue_order:
            return vector_match.candidate.external_id if vector_match.candidate else None
        if not season_number or season_number <= 1:
            cover_vid = await self._resolve_episode_vid_from_cover_page(
                client,
                cid,
                episode_number,
                fallback_vid,
                absolute_episode_number=absolute_episode_number,
                season_number=season_number,
            )
            if cover_vid:
                return cover_vid
        return None

    async def _resolve_episode_vid_from_vector_page(
        self,
        client: httpx.AsyncClient,
        cid: str,
        episode_number: int,
        fallback_vid: str | None,
        *,
        absolute_episode_number: int | None = None,
        season_number: int | None = None,
    ) -> DanmuEpisodeMatch:
        try:
            page_data = await self._fetch_vector_page(client, cid, fallback_vid)
            requested_cid = self._season_cid(page_data, season_number)
            if season_number and season_number > 1 and not requested_cid:
                return DanmuEpisodeMatch()
            if requested_cid and requested_cid != cid:
                page_data = await self._fetch_vector_page(client, requested_cid, None)
            else:
                requested_cid = cid
        except (httpx.HTTPError, ValueError, TypeError):
            return DanmuEpisodeMatch()

        candidates = self._collect_card_params(page_data)
        return danmu_episode_matcher.select(
            self._episode_candidates(candidates, requested_cid),
            episode_number,
            absolute_episode_number=absolute_episode_number,
        )

    def _episode_candidates(
        self,
        items: list,
        cid: str | None = None,
        *,
        allow_unscoped_numbered: bool = False,
    ) -> list[DanmuEpisodeCandidate]:
        episodes: list[DanmuEpisodeCandidate] = []
        for item_map in items:
            item_cid = str(item_map.get("cid") or "")
            if cid is not None and item_cid != cid and (item_cid or not allow_unscoped_numbered):
                continue
            duration = self._candidate_duration_seconds(item_map)
            candidate = DanmuEpisodeCandidate(
                external_id=str(item_map.get("vid") or ""),
                titles=[str(item_map.get(key) or "") for key in (
                    "title", "play_title", "union_title", "c_title_output", "unionTitle", "playTitle", "htmlTitle",
                    "videoSubTitle", "video_subtitle",
                )],
                duration_seconds=duration,
                excluded=str(item_map.get("is_trailer") or "") == "1" or (duration is not None and duration < 600),
            )
            if cid is not None and not item_cid and danmu_episode_matcher.has_issue_label(candidate):
                continue
            episodes.append(candidate)
        return episodes

    async def _fetch_vector_page(
        self,
        client: httpx.AsyncClient,
        cid: str,
        vid: str | None,
    ):
        guid = str(uuid4())
        response = await client.post(
            self._vector_page_url,
            params={
                "video_appid": "3000010",
                "vversion_platform": "2",
                "vversion_name": "8.5.96",
                "vdevice_guid": guid,
            },
            json={
                "page_params": {
                    "ad_wechat_authorization_status": "0",
                    "req_from": "web_vsite",
                    "ad_exp_ids": "",
                    "pc_sdk_version": "",
                    "pc_oaid": "",
                    "new_mark_label_enabled": "1",
                    "pc_device_info": "",
                    "support_pc_yyb_mobile_app_engine": "0",
                    "pc_wegame_version": "",
                    "cid": cid,
                    "history_vid": "",
                    "vid": vid or "",
                    "is_pc_new_detail_page": "1",
                    "is_from_web_flyflow": "0",
                    "lid": "",
                },
                "page_bypass_params": {
                    "params": {"caller_id": "3000010", "platform_id": "2"},
                    "scene": "desk_detail",
                    "app_version": "",
                    "abtest_bypass_id": guid,
                },
                "page_context": {},
            },
        )
        response.raise_for_status()
        payload_mapping: dict = response.json()
        if type(payload_mapping) is not dict or payload_mapping.get("ret") != 0:
            return {}
        data_mapping = payload_mapping.get("data")
        return data_mapping if type(data_mapping) is dict else {}

    async def _resolve_linked_catalog_episode(
        self,
        client: httpx.AsyncClient,
        cid: str,
        episode_number: int,
        fallback_vid: str | None,
        *,
        season_number: int | None,
        absolute_episode_number: int | None,
    ) -> DanmuEpisodeMatch | None:
        # Missing season evidence or a missing numbered episode allows the legacy lookup.
        try:
            page_data = await self._fetch_vector_page(client, cid, fallback_vid)
        except (httpx.HTTPError, ValueError, TypeError):
            return None
        numbered_tabs = {
            (parse_tv_title(title)[1], tab_cid)
            for title, tab_cid in self._season_tabs(page_data)
        }
        linked_labels = {number for number, tab_cid in numbered_tabs if tab_cid == cid}
        if linked_labels - {None, season_number} or any(
            number == season_number and tab_cid != cid
            for number, tab_cid in numbered_tabs
        ):
            return DanmuEpisodeMatch()
        if not linked_labels:
            return None
        match = danmu_episode_matcher.select(
            self._episode_candidates(self._collect_card_params(page_data), cid),
            episode_number,
            absolute_episode_number=absolute_episode_number if season_number in linked_labels else None,
        )
        return match if match.candidate or match.uses_issue_order else None

    def _season_tabs(self, payload) -> list[tuple[str, str]]:
        tabs = []
        for params_mapping in self._collect_card_params(payload):
            card_mapping: dict = params_mapping
            title = str(card_mapping.get("title") or "").strip()
            query = parse_qs(str(card_mapping.get("page_context") or ""))
            cid = first_query_value(query, "cid")
            if title and cid:
                tabs.append((title, cid))
        return tabs

    def _season_cid(self, payload, season_number: int | None) -> str | None:
        if not season_number:
            return None
        expected_title = f"第{season_number}季"
        return next((cid for title, cid in self._season_tabs(payload) if title == expected_title), None)

    def _collect_card_params(self, payload) -> list:
        result = []
        if type(payload) is dict:
            payload_mapping: dict = payload
            params_mapping = payload_mapping.get("params")
            if type(params_mapping) is dict:
                result.append(params_mapping)
            for value in payload_mapping.values():
                result.extend(self._collect_card_params(value))
        elif type(payload) is list:
            for value in payload:
                result.extend(self._collect_card_params(value))
        return result

    def _episode_number_candidates(
        self,
        episode_number: int,
        *,
        absolute_episode_number: int | None,
        season_number: int | None,
    ) -> list[int]:
        candidates: list[int] = []
        if season_number and season_number > 1 and absolute_episode_number and absolute_episode_number != episode_number:
            candidates.append(int(absolute_episode_number))
        candidates.append(int(episode_number))
        return candidates

    def _segment_paths(self, base_mapping) -> list[str]:
        return [segment.path for segment in self._segments(base_mapping)]

    def _segments(self, base_mapping) -> list[_QQSegment]:
        segments_mapping: dict = base_mapping.get("segment_index") or {}
        segments: list[_QQSegment] = []
        for key, segment in segments_mapping.items():
            segment_path = ""
            start_milliseconds = self._segment_start_milliseconds(key)
            if type(segment) is dict:
                segment_mapping: dict = segment
                segment_path = str(segment_mapping.get("segment_name") or "")
                start_milliseconds = self._segment_start_milliseconds(
                    segment_mapping.get("segment_start") or start_milliseconds
                )
            elif segment:
                segment_path = str(segment)
            if segment_path:
                segments.append(_QQSegment(path=segment_path, start_seconds=start_milliseconds / 1000))
        return segments

    def _segment_start_milliseconds(self, value) -> int:
        try:
            return max(int(value or 0), 0)
        except (TypeError, ValueError):
            return 0

    def _segments_duration_seconds(self, segments: list[_QQSegment]) -> float | None:
        duration = 0.0
        for segment in segments:
            duration = max(duration, segment.start_seconds + self._segment_path_duration_seconds(segment.path))
        return duration or None

    def _segment_path_duration_seconds(self, path: str) -> float:
        match = re.search(r"/(\d+)/(\d+)$", path or "")
        if not match:
            return 30.0
        try:
            start_ms = int(match.group(1))
            end_ms = int(match.group(2))
        except ValueError:
            return 30.0
        return max((end_ms - start_ms) / 1000, 0.0) or 30.0

    async def _resolve_episode_vid_from_cover_page(
        self,
        client: httpx.AsyncClient,
        cid: str,
        episode_number: int,
        fallback_vid: str | None,
        *,
        absolute_episode_number: int | None = None,
        season_number: int | None = None,
    ) -> str | None:
        if not fallback_vid or episode_number < 1:
            return None
        response = await client.get(
            f"https://v.qq.com/x/cover/{cid}/{fallback_vid}.html",
            headers={"User-Agent": "Mozilla/5.0"},
        )
        response.raise_for_status()
        video_ids = self._extract_video_ids(response.text)
        items = []
        for video_id in video_ids:
            try:
                candidate = await self._fetch_video_page_candidate(client, cid, video_id)
            except (httpx.HTTPError, ValueError, TypeError):
                continue
            candidate["vid"] = video_id
            items.append(candidate)
            match = danmu_episode_matcher.select(
                self._episode_candidates(items), episode_number,
                absolute_episode_number=absolute_episode_number,
            )
            if match.candidate and not match.uses_issue_order:
                return match.candidate.external_id
        match = danmu_episode_matcher.select(
            self._episode_candidates(items),
            episode_number,
            absolute_episode_number=absolute_episode_number,
        )
        return match.candidate.external_id if match.candidate else None

    def _extract_video_ids(self, html: str) -> list[str]:
        match = re.search(r"video_ids:\[(?P<values>.*?)\]", html or "")
        if not match:
            return []
        return re.findall(r'"([^"]+)"', match.group("values"))

    async def _fetch_video_page_candidate(self, client: httpx.AsyncClient, cid: str, video_id: str) -> dict[str, str]:
        response = await client.get(
            f"https://v.qq.com/x/cover/{cid}/{video_id}.html",
            headers={"User-Agent": "Mozilla/5.0"},
        )
        response.raise_for_status()
        return self._extract_video_page_candidate(response.text)

    def _extract_video_page_candidate(self, html: str) -> dict[str, str]:
        current_match = re.search(r"currentVideo:\{(?P<body>.*?),nextVideo", html or "")
        body = current_match.group("body") if current_match else ""
        candidate: dict[str, str] = {}
        for key in ("title", "videoSubTitle", "unionTitle", "playTitle", "duration"):
            value_match = re.search(rf'{key}:"(?P<value>.*?)"', body)
            if value_match:
                candidate[key] = value_match.group("value")
        title_match = re.search(r"<title>(?P<value>.*?)</title>", html or "")
        if title_match:
            candidate["htmlTitle"] = title_match.group("value")
        return candidate

    def _candidate_duration_seconds(self, candidate: dict[str, str]) -> int | None:
        raw_value = candidate.get("duration")
        if raw_value is None or str(raw_value).strip() == "":
            return None
        value = str(raw_value).strip()
        if value.isdigit():
            return int(value)
        parts = value.split(":")
        try:
            if len(parts) == 2:
                return int(parts[0]) * 60 + int(parts[1])
            if len(parts) == 3:
                return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
        except ValueError:
            return None
        return None

    async def _fetch_legacy_page_items(self, client: httpx.AsyncClient, cid: str) -> list:
        payload = {
            "has_cache": 1,
            "page_params": {
                "page_type": "detail_operation",
                "page_id": "vsite_episode_list",
                "id_type": "1",
                "page_size": "100",
                "cid": cid,
                "lid": "0",
                "req_from": "web_mobile",
            },
        }
        cookies = {
            "pgv_pvid": "40b67e3b06027f3d",
            "video_platform": "2",
            "vversion_name": "8.2.95",
            "video_bucketid": "4",
            "video_omgid": "0a1ff6bc9407c0b1cff86ee5d359614d",
        }
        try:
            response = await client.post(
                "https://pbaccess.video.qq.com/trpc.universal_backend_service.page_server_rpc.PageServer/GetPageData",
                params={"video_appid": "3000010", "vplatform": "2"},
                json=payload,
                cookies=cookies,
            )
            response.raise_for_status()
            return self._collect_item_params(response.json())
        except (httpx.HTTPError, ValueError, TypeError):
            return []

    async def _resolve_movie_vid(self, client: httpx.AsyncClient, cid: str) -> str | None:
        items = await self._fetch_legacy_page_items(client, cid)
        candidates = self._episode_candidates(items, cid, allow_unscoped_numbered=True)
        selected = self._select_movie_candidate(candidates)
        if selected:
            return selected.external_id
        return None

    @staticmethod
    def _select_movie_candidate(candidates: list[DanmuEpisodeCandidate]) -> DanmuEpisodeCandidate | None:
        eligible = [candidate for candidate in candidates if candidate.external_id and not candidate.excluded]
        if not eligible:
            return None
        with_duration = [candidate for candidate in eligible if candidate.duration_seconds and candidate.duration_seconds > 0]
        if with_duration:
            return max(with_duration, key=lambda candidate: candidate.duration_seconds or 0.0)
        return eligible[0]

    def _collect_item_params(self, payload) -> list:
        result = []
        if type(payload) is dict:
            payload_mapping: dict = payload
            item_params = payload_mapping.get("item_params")
            if type(item_params) is dict:
                result.append(item_params)
            for value in payload_mapping.values():
                result.extend(self._collect_item_params(value))
        elif type(payload) is list:
            for value in payload:
                result.extend(self._collect_item_params(value))
        return result
