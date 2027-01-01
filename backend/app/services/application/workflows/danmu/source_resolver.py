import re

from app.schemas.config import DanmuAddonConfig
from app.schemas.domain.media import MediaFullInfo
from app.schemas.domain.vendor import Vendor
from app.schemas.media_id import MediaID
from app.services.application.workflows.scoped_seasons import positive_season_number
from app.services.domain.media import media_service
from app.services.integration.danmu.service import danmu_provider_service
from app.services.platform.cache_service import cache_service

_FALLBACK_VENDOR_CACHE_TTL_SECONDS = 21600
_YEAR_RE = re.compile(r"(19|20)\d{2}")


class DanmuSourceResolver:
    def has_fetchable_vendor(self, media: MediaFullInfo, config: DanmuAddonConfig) -> bool:
        return danmu_provider_service.has_fetchable_vendor(media.vendors, config.providers)

    async def media_with_fetchable_source(
        self,
        media_id: MediaID,
        *,
        season_number: int | None,
        config: DanmuAddonConfig,
    ) -> MediaFullInfo | None:
        resolved_season = positive_season_number(season_number) if media_id.media_type.value == "tv" else None
        if media_id.media_type.value == "tv" and resolved_season is None:
            return None

        media = await media_service.info(media_id, season_number=resolved_season)
        if not media or self.has_fetchable_vendor(media, config):
            return media

        fallback_vendors = await self._resolve_cached_fallback_vendors(
            media,
            season_number=resolved_season,
            config=config,
        )
        if not fallback_vendors:
            return media
        return media.model_copy(update={"vendors": [*media.vendors, *fallback_vendors]})

    async def _resolve_cached_fallback_vendors(
        self,
        media: MediaFullInfo,
        *,
        season_number: int | None,
        config: DanmuAddonConfig,
    ) -> list[Vendor]:
        schedule_platforms = media.schedule.platforms if media.schedule else None
        provider_ids = danmu_provider_service.fallback_provider_ids(
            media.vendors,
            schedule_platforms,
            config.providers,
        )
        if not provider_ids:
            return []
        resolved_all: list[Vendor] = []
        search_year = self._resolve_search_year(media, season_number)
        for provider_id in provider_ids:
            cache_key = f"{provider_id}:{media.media_id}:{season_number or 0}"
            cached = await cache_service.read("danmu", "fallback_vendors", cache_key)
            if type(cached) is list:
                resolved_all.extend(Vendor.model_validate(item) for item in cached if type(item) is dict)
                continue

            resolved = await danmu_provider_service.resolve_fallback_vendors(
                title=media.title,
                year=search_year,
                media_type=media.media_type,
                season_number=season_number,
                enabled_provider_ids=[provider_id],
            )
            if resolved is None:
                continue
            await cache_service.set(
                "danmu",
                "fallback_vendors",
                cache_key,
                [vendor.model_dump(mode="json") for vendor in resolved],
                _FALLBACK_VENDOR_CACHE_TTL_SECONDS,
            )
            resolved_all.extend(resolved)
        return resolved_all

    @staticmethod
    def _resolve_search_year(media: MediaFullInfo, season_number: int | None) -> int | None:
        if season_number is not None:
            for season in media.seasons or []:
                if season.season_number == season_number and season.air_date:
                    match = _YEAR_RE.search(season.air_date)
                    if match:
                        return int(match.group(0))
            if season_number > 1:
                return None
        return media.year


danmu_source_resolver = DanmuSourceResolver()
