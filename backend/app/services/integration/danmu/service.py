from __future__ import annotations

import logging

from app.schemas.domain.media_types import MediaType
from app.schemas.domain.schedule import SchedulePlatform
from app.schemas.domain.vendor import Vendor
from app.services.integration.danmu.base import BaseDanmuProvider
from app.services.integration.danmu.models import DanmuFetchInput, DanmuFetchResult
from app.services.integration.danmu.providers import (
    BilibiliDanmuProvider,
    IqiyiDanmuProvider,
    MgtvDanmuProvider,
    QQDanmuProvider,
    YoukuDanmuProvider,
)

logger = logging.getLogger("app.integration.danmu")


class DanmuProviderService:
    def __init__(self) -> None:
        self._mgtv_provider = MgtvDanmuProvider()
        self._providers: list[BaseDanmuProvider] = [
            IqiyiDanmuProvider(),
            BilibiliDanmuProvider(),
            YoukuDanmuProvider(),
            QQDanmuProvider(),
            self._mgtv_provider,
        ]

    def has_fetchable_vendor(self, vendors: list[Vendor], enabled_provider_ids: list[str]) -> bool:
        enabled = set(enabled_provider_ids)
        return any(
            provider.provider_id in enabled and provider.can_fetch(vendor)
            for vendor in vendors
            for provider in self._providers
        )

    def has_mgtv_platform_hint(
        self,
        vendors: list[Vendor],
        schedule_platforms: list[SchedulePlatform] | None = None,
    ) -> bool:
        for vendor in vendors or []:
            if self._mgtv_provider.matches_platform_hint(vendor.id, vendor.name, vendor.url):
                return True
        for platform in schedule_platforms or []:
            if self._mgtv_provider.matches_platform_hint(platform.id, platform.name, platform.url):
                return True
        return False

    async def resolve_fallback_vendors(
        self,
        *,
        title: str,
        year: int | None,
        media_type: MediaType | None,
        season_number: int | None,
        enabled_provider_ids: list[str],
    ) -> list[Vendor] | None:
        if self._mgtv_provider.provider_id not in set(enabled_provider_ids):
            return []
        try:
            vendor = await self._mgtv_provider.search_vendor(
                title=title,
                year=year,
                media_type=media_type,
                season_number=season_number,
            )
        except Exception as exc:
            logger.warning("Danmu fallback search failed: provider=mgtv title=%s error=%s", title, exc)
            return None
        return [vendor] if vendor else []

    async def fetch(
        self,
        vendors: list[Vendor],
        request: DanmuFetchInput,
        enabled_provider_ids: list[str],
    ) -> DanmuFetchResult | None:
        enabled = set(enabled_provider_ids)
        for vendor in vendors:
            for provider in self._providers:
                if provider.provider_id not in enabled or not provider.supports(vendor):
                    continue
                try:
                    result = await provider.fetch(vendor, request)
                except Exception as exc:
                    logger.warning("Danmu provider failed: provider=%s error=%s", provider.provider_id, exc)
                    continue
                if result and result.comments:
                    return result
        return None


danmu_provider_service = DanmuProviderService()
