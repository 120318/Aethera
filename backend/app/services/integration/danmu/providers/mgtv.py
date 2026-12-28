from __future__ import annotations

import hashlib
import logging
import re
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.schemas.domain.media_types import MediaType
from app.schemas.domain.vendor import Vendor
from app.services.integration.danmu.base import BaseDanmuProvider
from app.services.integration.danmu.episode_matching import danmu_episode_matcher
from app.services.integration.danmu.models import DanmuComment, DanmuEpisodeCandidate, DanmuFetchInput, DanmuFetchResult
from app.services.integration.danmu.utils import first_query_value, parse_mgtv_json, parse_query_from_deeplink, vendor_text

logger = logging.getLogger("app.integration.danmu")

_MGTV_SEARCH_SIGN_SALT = "xHAa3YZflWLogZUOzl"
_MGTV_ENCODE_URI_SAFE = ":/?&=@!$'()*+,;#"
_MGTV_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.mgtv.com/",
}
_MGTV_SEARCH_HEADERS = {
    **_MGTV_HEADERS,
    "Referer": "https://so.mgtv.com/",
}
_MGTV_TMDB_NETWORK_ID = "1631"
_NON_WORD_RE = re.compile(r"[\s\W_]+")
_HTML_TAG_RE = re.compile(r"<[^>]+>")


class _MgtvSearchDescEntry(BaseModel):
    model_config = ConfigDict(extra="ignore")

    label: str = ""
    text: str = ""


class _MgtvSearchSourceEntry(BaseModel):
    model_config = ConfigDict(extra="ignore")

    source: str = ""
    name: str = ""
    url: str = ""


class _MgtvSearchItemData(BaseModel):
    model_config = ConfigDict(extra="ignore", coerce_numbers_to_str=True)

    title: str = ""
    hitTitle: str = ""
    year: str = ""
    desc: list[_MgtvSearchDescEntry] = Field(default_factory=list)
    sourceList: list[_MgtvSearchSourceEntry] = Field(default_factory=list)


class _MgtvSearchBlock(BaseModel):
    model_config = ConfigDict(extra="ignore")

    type: str = ""
    data: _MgtvSearchItemData | None = None


class _MgtvSearchPayloadData(BaseModel):
    model_config = ConfigDict(extra="ignore")

    contents: list[_MgtvSearchBlock] = Field(default_factory=list)


class _MgtvSearchResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    code: int = 0
    data: _MgtvSearchPayloadData | None = None


class _MgtvEpisodeItem(BaseModel):
    model_config = ConfigDict(extra="ignore", coerce_numbers_to_str=True)

    video_id: str = ""
    t1: str = ""
    t2: str = ""
    time: str = ""
    isIntact: str = ""


class _MgtvEpisodeListData(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    total_page: int = 1
    items: list[_MgtvEpisodeItem] = Field(default_factory=list, alias="list")


class _MgtvEpisodeListResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    code: int = 0
    data: _MgtvEpisodeListData | None = None


class MgtvDanmuProvider(BaseDanmuProvider):
    provider_id = "mgtv"
    _episode_page_size = 50
    _max_episode_pages = 20
    _max_barrage_segments = 240

    @staticmethod
    def matches_platform_hint(*values: str | None) -> bool:
        for value in values:
            normalized = vendor_text(value)
            if not normalized:
                continue
            if normalized == _MGTV_TMDB_NETWORK_ID or "mgtv" in normalized or "芒果" in normalized or "mango tv" in normalized:
                return True
        return False

    def supports(self, vendor: Vendor) -> bool:
        return self.matches_platform_hint(vendor.id, vendor.name, vendor.url)

    def can_fetch(self, vendor: Vendor) -> bool:
        cid, _ = self._extract_ids(vendor)
        return self.supports(vendor) and bool(cid)

    async def search_vendor(
        self,
        *,
        title: str,
        year: int | None = None,
        media_type: MediaType | None = None,
        season_number: int | None = None,
    ) -> Vendor | None:
        cleaned_title = (title or "").strip()
        if not cleaned_title:
            return None

        query_title = cleaned_title
        if season_number and season_number > 1 and str(season_number) not in cleaned_title:
            query_title = f"{cleaned_title} 第{season_number}季"

        params = self._build_search_params(query_title)
        async with httpx.AsyncClient(timeout=10.0, headers=_MGTV_SEARCH_HEADERS) as client:
            response = await client.get("https://mobileso.bz.mgtv.com/pc/search/v2", params=params)
            response.raise_for_status()
            raw_payload = response.json()

        parsed = self._parse_search_response(raw_payload)
        if not parsed or parsed.code != 200 or not parsed.data:
            return None
        return self._select_search_vendor(
            parsed.data.contents,
            target_title=cleaned_title,
            year=year,
            media_type=media_type,
            season_number=season_number,
        )

    async def fetch(self, vendor: Vendor, request: DanmuFetchInput) -> DanmuFetchResult | None:
        cid, fallback_vid = self._extract_ids(vendor)
        if not cid:
            return None

        async with httpx.AsyncClient(timeout=15.0, headers=_MGTV_HEADERS) as client:
            if not request.episode_number:
                if request.media_type != MediaType.movie:
                    return None
                target_vid = fallback_vid
                source_duration: float | None = None
                if not target_vid:
                    first_page, _ = await self._fetch_episode_page(client, cid, 1)
                    regular = [item for item in first_page if not item.excluded and item.external_id]
                    if not regular:
                        return None
                    target_vid = regular[0].external_id
                    source_duration = regular[0].duration_seconds
                comments = await self._fetch_barrage_segments(
                    client,
                    cid=cid,
                    vid=target_vid,
                    duration_seconds=source_duration,
                )
                return DanmuFetchResult(
                    provider=self.provider_id,
                    comments=comments,
                    source_id=target_vid,
                    source_duration_seconds=source_duration or self._comments_duration_seconds(comments),
                )

            accumulated, total_pages = await self._fetch_episode_page(client, cid, 1)
            match = danmu_episode_matcher.select(
                accumulated,
                request.episode_number,
                absolute_episode_number=request.absolute_episode_number,
            )
            if not match.candidate:
                async for page_candidates in self._iter_remaining_episode_pages(client, cid, total_pages):
                    accumulated.extend(page_candidates)
                    match = danmu_episode_matcher.select(
                        accumulated,
                        request.episode_number,
                        absolute_episode_number=request.absolute_episode_number,
                    )
                    if match.candidate:
                        break
            target = match.candidate
            if not target or not target.external_id:
                return None

            comments = await self._fetch_barrage_segments(
                client,
                cid=cid,
                vid=target.external_id,
                duration_seconds=target.duration_seconds,
            )
            return DanmuFetchResult(
                provider=self.provider_id,
                comments=comments,
                source_id=target.external_id,
                source_duration_seconds=target.duration_seconds or self._comments_duration_seconds(comments),
            )

    def _extract_ids(self, vendor: Vendor) -> tuple[str | None, str | None]:
        url = vendor.url or ""
        match = re.search(r"mgtv\.com/b/(\d+)/(\d+)", url)
        if match:
            return match.group(1), match.group(2)
        match = re.search(r"mgtv\.com/(?:h|b)/(\d+)", url)
        if match:
            return match.group(1), None
        query = parse_query_from_deeplink(url)
        cid = first_query_value(query, "collection_id") or first_query_value(query, "clip_id") or first_query_value(query, "cid")
        vid = first_query_value(query, "video_id") or first_query_value(query, "vid")
        return (cid if cid and cid.isdigit() else None), (vid if vid and vid.isdigit() else None)

    @staticmethod
    def _build_search_params(query: str) -> dict[str, str]:
        params = {
            "allowedRC": "1",
            "src": "mgtv",
            "did": str(uuid.uuid4()),
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "signVersion": "1",
            "signNonce": uuid.uuid4().hex,
            "q": query,
            "pn": "1",
            "pc": "10",
            "corr": "1",
            "_support": "10000000",
        }
        filtered = {k: v for k, v in params.items() if v.strip()}
        qs_for_sign = "&".join(
            f"{quote(k, safe=_MGTV_ENCODE_URI_SAFE)}={quote(filtered[k], safe=_MGTV_ENCODE_URI_SAFE)}"
            for k in sorted(filtered.keys())
        )
        params["signature"] = hashlib.md5(
            f"{_MGTV_SEARCH_SIGN_SALT}{qs_for_sign}{_MGTV_SEARCH_SIGN_SALT}".encode("utf-8")
        ).hexdigest()
        return params

    @staticmethod
    def _parse_search_response(raw_payload) -> _MgtvSearchResponse | None:
        if type(raw_payload) is not dict:
            return None
        payload_mapping: dict = raw_payload
        raw_data = payload_mapping.get("data")
        if type(raw_data) is not dict:
            return _MgtvSearchResponse(code=int(payload_mapping.get("code") or 0), data=None)
        data_mapping: dict = raw_data
        blocks: list[_MgtvSearchBlock] = []
        for entry in data_mapping.get("contents") or []:
            if type(entry) is not dict:
                continue
            entry_mapping: dict = entry
            block_type = str(entry_mapping.get("type") or "")
            block_data = entry_mapping.get("data")
            if type(block_data) is not dict:
                continue
            try:
                parsed_data = _MgtvSearchItemData.model_validate(block_data)
            except ValidationError:
                continue
            blocks.append(_MgtvSearchBlock(type=block_type, data=parsed_data))
        return _MgtvSearchResponse(
            code=int(payload_mapping.get("code") or 0),
            data=_MgtvSearchPayloadData(contents=blocks),
        )

    def _select_search_vendor(
        self,
        contents: list[_MgtvSearchBlock],
        *,
        target_title: str,
        year: int | None,
        media_type: MediaType | None,
        season_number: int | None,
    ) -> Vendor | None:
        normalized_target = self._normalize_title(target_title)
        if not normalized_target:
            return None

        for block in contents:
            block_type = block.type.lower()
            if block_type not in {"serial", "movie", "media"}:
                continue
            data = block.data
            if data is None:
                continue

            raw_title = (data.title or _HTML_TAG_RE.sub("", data.hitTitle)).strip()
            if not self._matches_title(raw_title, normalized_target, season_number=season_number):
                continue

            if not self._matches_media_type(data, media_type):
                continue

            candidate_year = self._parse_year(data.year)
            if year and candidate_year and abs(candidate_year - year) > 1:
                continue

            vendor = self._extract_imgo_vendor(data)
            if vendor:
                return vendor
        return None

    @staticmethod
    def _normalize_title(value: str) -> str:
        return _NON_WORD_RE.sub("", value.strip().lower())

    def _matches_title(self, candidate_title: str, normalized_target: str, *, season_number: int | None) -> bool:
        normalized_candidate = self._normalize_title(candidate_title)
        if not normalized_candidate:
            return False
        if normalized_candidate == normalized_target:
            return season_number in (None, 1)
        if season_number and season_number > 1:
            expected_variants = {
                f"{normalized_target}{season_number}",
                f"{normalized_target}第{season_number}季",
            }
            return normalized_candidate in expected_variants
        return False

    @staticmethod
    def _matches_media_type(data: _MgtvSearchItemData, media_type: MediaType | None) -> bool:
        if media_type is None:
            return True
        type_label = ""
        for entry in data.desc:
            if entry.label == "类型":
                type_label = entry.text
                break
        if not type_label:
            return True
        is_movie = "电影" in type_label
        return is_movie if media_type == MediaType.movie else not is_movie

    @staticmethod
    def _parse_year(value: str) -> int | None:
        match = re.search(r"(19|20)\d{2}", value.strip())
        return int(match.group(0)) if match else None

    @staticmethod
    def _extract_imgo_vendor(data: _MgtvSearchItemData) -> Vendor | None:
        for source in data.sourceList:
            url = source.url.strip()
            source_key = source.source.strip().lower()
            name = source.name.strip()
            if source_key != "imgo" and "mgtv.com" not in url and "芒果" not in name:
                continue
            if url.startswith("//"):
                url = f"https:{url}"
            match = re.search(r"mgtv\.com/b/(\d+)/(\d+)", url)
            if match:
                cid, vid = match.group(1), match.group(2)
                return Vendor(id="mgtv", name="芒果TV", url=f"https://www.mgtv.com/b/{cid}/{vid}.html")
            match = re.search(r"mgtv\.com/(?:h|b)/(\d+)", url)
            if match:
                cid = match.group(1)
                return Vendor(id="mgtv", name="芒果TV", url=f"https://www.mgtv.com/h/{cid}.html")
        return None

    async def _fetch_episode_page(
        self,
        client: httpx.AsyncClient,
        cid: str,
        page: int,
    ) -> tuple[list[DanmuEpisodeCandidate], int]:
        response = await client.get(
            "https://pcweb.api.mgtv.com/episode/list",
            params={
                "collection_id": cid,
                "page": page,
                "size": self._episode_page_size,
                "_support": "10000000",
            },
        )
        response.raise_for_status()
        parsed = _MgtvEpisodeListResponse.model_validate(response.json())
        if not parsed.data:
            return [], 1
        return self._episode_candidates(parsed.data.items), max(parsed.data.total_page, 1)

    async def _iter_remaining_episode_pages(
        self,
        client: httpx.AsyncClient,
        cid: str,
        total_pages: int,
    ) -> AsyncIterator[list[DanmuEpisodeCandidate]]:
        limit = min(total_pages, self._max_episode_pages)
        for page in range(2, limit + 1):
            candidates, _ = await self._fetch_episode_page(client, cid, page)
            if not candidates:
                break
            yield candidates

    def _episode_candidates(self, items: list[_MgtvEpisodeItem]) -> list[DanmuEpisodeCandidate]:
        candidates: list[DanmuEpisodeCandidate] = []
        for item in items:
            vid = item.video_id.strip()
            t1 = item.t1.strip()
            t2 = item.t2.strip()
            is_intact = item.isIntact == "1"
            episode_number = int(t1) if t1.isdecimal() and int(t1) > 0 else None
            candidates.append(
                DanmuEpisodeCandidate(
                    external_id=vid,
                    titles=[value for value in (t1, t2) if value],
                    episode_number=episode_number,
                    duration_seconds=self._catalog_duration_seconds(item.time),
                    excluded=not is_intact,
                )
            )
        return candidates

    @staticmethod
    def _catalog_duration_seconds(duration: str) -> float | None:
        match = re.fullmatch(r"(?:([0-9]{1,3}):)?([0-5]?[0-9]):([0-5][0-9])", duration.strip())
        if not match:
            return None
        hours, minutes, seconds = (int(part or 0) for part in match.groups())
        total = hours * 3600 + minutes * 60 + seconds
        return float(total) if total > 0 else None

    async def _fetch_barrage_segments(
        self,
        client: httpx.AsyncClient,
        *,
        cid: str,
        vid: str,
        duration_seconds: float | None = None,
    ) -> list[DanmuComment]:
        comments: list[DanmuComment] = []
        cursor_ms = 0
        max_cursor_ms = int((duration_seconds + 60) * 1000) if duration_seconds else None

        for _ in range(self._max_barrage_segments):
            if max_cursor_ms is not None and cursor_ms > max_cursor_ms:
                break
            response = await client.get(
                "https://galaxy.bz.mgtv.com/rdbarrage",
                params={
                    "version": "3.0.0",
                    "vid": vid,
                    "abroad": "0",
                    "pid": "",
                    "os": "",
                    "uuid": "",
                    "deviceid": "",
                    "cid": cid,
                    "ticket": "",
                    "time": str(cursor_ms),
                    "mac": "",
                    "platform": "0",
                },
            )
            if response.status_code == 404:
                break
            response.raise_for_status()
            parsed, next_ms = parse_mgtv_json(response.content)
            comments.extend(parsed)
            if next_ms is None or next_ms <= cursor_ms:
                break
            cursor_ms = next_ms

        return comments

    @staticmethod
    def _comments_duration_seconds(comments: list[DanmuComment]) -> float | None:
        return max((float(comment.time_seconds) for comment in comments), default=0.0) or None
