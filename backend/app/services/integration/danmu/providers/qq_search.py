from __future__ import annotations

from dataclasses import dataclass
import re
from uuid import uuid4

import httpx
from pydantic import BaseModel, ConfigDict

from app.schemas.domain.media_types import MediaType
from app.schemas.domain.vendor import Vendor
from app.services.integration.danmu.utils import vendor_text
from app.utils.title_parser import parse_tv_title

_QQ_SEARCH_URL = "https://pbaccess.video.qq.com/trpc.videosearch.mobile_search.MultiTerminalSearch/MbSearch?vplatform=2"
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_NON_WORD_RE = re.compile(r"[\W_]+")
_YEAR_RE = re.compile(r"(19|20)\d{2}")
_MOVIE_VIDEO_TYPES = {1}
_TV_VIDEO_TYPES = {2, 3, 9, 10, 106}


class _QQPlaySite(BaseModel):
    model_config = ConfigDict(extra="ignore")
    enName: str = ""
    uiType: int | None = None


class _QQSearchDoc(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = ""
    dataType: int | None = None


class _QQSearchVideoInfo(BaseModel):
    model_config = ConfigDict(extra="ignore")
    title: str | None = ""
    year: int | None = None
    videoType: int | None = None
    playSites: list[_QQPlaySite] | None = None


class _QQSearchItem(BaseModel):
    model_config = ConfigDict(extra="ignore")
    doc: _QQSearchDoc | None = None
    videoInfo: _QQSearchVideoInfo | None = None


class _QQSearchBox(BaseModel):
    model_config = ConfigDict(extra="ignore")
    itemList: list[_QQSearchItem] | None = None


class _QQSearchData(BaseModel):
    model_config = ConfigDict(extra="ignore")
    areaBoxList: list[_QQSearchBox] | None = None
    normalList: _QQSearchBox | None = None


class _QQSearchResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")
    data: _QQSearchData | None = None


@dataclass(frozen=True)
class _QQSearchCandidate:
    cid: str
    title: str
    year: int | None
    video_type: int | None
    has_main_qq_site: bool


def matches_qq_platform_hint(
    vendor_id: str | None,
    vendor_name: str | None,
    vendor_url: str | None,
) -> bool:
    if (vendor_id or "").strip() == "2007":
        return True
    text = " ".join([vendor_text(vendor_id), vendor_text(vendor_name), vendor_text(vendor_url)])
    return "qq" in text or "tencent" in text or "腾讯" in text


def _clean_title(raw_title: str) -> str:
    return _HTML_TAG_RE.sub("", raw_title or "").strip()


def _parse_year(raw_year: int | None) -> int | None:
    if raw_year is None or raw_year <= 0:
        return None
    match = _YEAR_RE.search(str(raw_year))
    return int(match.group(0)) if match else None


def _matches_media_type(video_type: int | None, media_type: MediaType | None) -> bool:
    if media_type is None or video_type is None:
        return True
    if media_type == MediaType.movie:
        return video_type in _MOVIE_VIDEO_TYPES
    return video_type in _TV_VIDEO_TYPES


def _extract_candidates(payload_json: str) -> list[_QQSearchCandidate]:
    parsed = _QQSearchResponse.model_validate_json(payload_json)
    if parsed.data is None:
        return []
    raw_items: list[_QQSearchItem] = []
    for box in parsed.data.areaBoxList or []:
        raw_items.extend(box.itemList or [])
    if parsed.data.normalList is not None:
        raw_items.extend(parsed.data.normalList.itemList or [])

    candidates: list[_QQSearchCandidate] = []
    seen_cids: set[str] = set()
    for item in raw_items:
        if item.doc is None or item.videoInfo is None:
            continue
        cid = item.doc.id.strip()
        if not cid or cid in seen_cids or item.doc.dataType != 2:
            continue
        title = _clean_title(item.videoInfo.title or "")
        if not title:
            continue
        has_any_qq = False
        has_main_qq = False
        for site in item.videoInfo.playSites or []:
            if site.enName.lower() == "qq":
                has_any_qq = True
                if site.uiType == 1:
                    has_main_qq = True
        if not has_any_qq:
            continue
        seen_cids.add(cid)
        candidates.append(
            _QQSearchCandidate(
                cid=cid,
                title=title,
                year=_parse_year(item.videoInfo.year),
                video_type=item.videoInfo.videoType,
                has_main_qq_site=has_main_qq,
            )
        )
    return candidates


def _normalize_title(value: str) -> str:
    return _NON_WORD_RE.sub("", (value or "").lower())


def _matches_title(candidate_title: str, normalized_target: str, *, season_number: int | None) -> bool:
    normalized_candidate = _normalize_title(candidate_title)
    if not normalized_candidate or not normalized_target:
        return False
    if normalized_candidate == normalized_target:
        return season_number is None or season_number <= 1
    if season_number and season_number >= 1:
        parsed_base, parsed_season = parse_tv_title(candidate_title)
        if parsed_season == season_number and _normalize_title(parsed_base) == normalized_target:
            return True
        return normalized_candidate in {
            f"{normalized_target}{season_number}",
            f"{normalized_target}s{season_number}",
            f"{normalized_target}s{season_number:02d}",
            f"{normalized_target}season{season_number}",
        }
    return False


def _select_best_candidate(
    candidates: list[_QQSearchCandidate],
    *,
    title: str,
    year: int | None,
    media_type: MediaType | None,
    season_number: int | None,
) -> _QQSearchCandidate | None:
    normalized_query = _normalize_title(title)
    if not normalized_query:
        return None
    scored: list[tuple[int, _QQSearchCandidate]] = []
    for candidate in candidates:
        if not _matches_media_type(candidate.video_type, media_type):
            continue
        if not _matches_title(candidate.title, normalized_query, season_number=season_number):
            continue
        if year is not None and candidate.year is not None and abs(candidate.year - year) > 1:
            continue
        score = 0
        if candidate.has_main_qq_site:
            score += 50
        if _normalize_title(candidate.title) == normalized_query:
            score += 30
        if year is not None and candidate.year == year:
            score += 20
        elif candidate.year is not None:
            score += 5
        scored.append((score, candidate))
    if not scored:
        return None
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return scored[0][1]


async def search_qq_vendor(
    *,
    title: str,
    year: int | None,
    media_type: MediaType | None,
    season_number: int | None,
) -> Vendor | None:
    query = (title or "").strip()
    if not query:
        return None
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36",
        "Origin": "https://v.qq.com",
        "Referer": "https://v.qq.com/",
    }
    request_body = {
        "version": "25042201",
        "clientType": 1,
        "filterValue": "",
        "uuid": uuid4().hex,
        "retry": 0,
        "query": query,
        "pagenum": 0,
        "isPrefetch": True,
        "pagesize": 10,
        "queryFrom": 0,
        "searchDatakey": "",
        "transInfo": "",
        "isneedQc": True,
        "preQid": "",
        "adClientInfo": "",
        "extraInfo": {"isNewMarkLabel": "1", "multi_terminal_pc": "1"},
    }
    async with httpx.AsyncClient(timeout=15.0, headers=headers) as client:
        response = await client.post(_QQ_SEARCH_URL, json=request_body)
        response.raise_for_status()
        payload_json = response.text
    candidates = _extract_candidates(payload_json)
    selected = _select_best_candidate(
        candidates,
        title=query,
        year=year,
        media_type=media_type,
        season_number=season_number,
    )
    if selected is None:
        return None
    return Vendor(
        id="qq",
        name="腾讯视频",
        url=f"https://v.qq.com/x/cover/{selected.cid}.html",
        source_season_number=season_number,
    )
