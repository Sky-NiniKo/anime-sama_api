import asyncio
import json
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Generator
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, cast, get_args
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from httpx import AsyncClient, Response
from platformdirs import user_cache_dir

from .catalogue import Catalogue, Type
from .episode import Episode
from .langs import Lang, flagid2lang, flags
from .season import Season
from .site_http import SiteRequestError, error_for_response, get_with_retries
from .utils import filter_literal

logger = logging.getLogger(__name__)


class _CatalogueCardParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.cards: list[dict[str, Any]] = []
        self._card: dict[str, Any] | None = None
        self._div_depth = 0
        self._title_active = False
        self._title_text = ""
        self._badge_active = False
        self._badge_text = ""
        self._info_div_depth: int | None = None
        self._episode_active = False
        self._episode_captured = False
        self._episode_text = ""
        self._time_active = False
        self._time_text = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        classes = (attributes.get("class") or "").split()

        if tag == "div" and self._card is None and "as-carte" in classes:
            self._card = {
                "url": attributes.get("data-url") or "",
                "name": attributes.get("data-nom") or "",
                "image_url": attributes.get("data-img") or "",
                "types": [],
                "languages": [],
                "page_url": "",
                "episode_name": "",
                "raw_date": "",
            }
            self._div_depth = 1
            self._info_div_depth = None
            self._episode_captured = False
            return

        if self._card is None:
            return

        if tag == "div":
            self._div_depth += 1
            if "as-carte-info" in classes:
                self._info_div_depth = self._div_depth
        elif tag == "a" and "as-carte-lien" in classes:
            href = attributes.get("href") or ""
            if href and not self._card["page_url"]:
                self._card["page_url"] = href
        elif tag == "h3":
            self._title_active = True
            self._title_text = ""
        elif tag == "span":
            if any(name.startswith("as-badge") for name in classes):
                self._badge_active = True
                self._badge_text = ""
            elif "as-carte-temps" in classes:
                self._time_active = True
                self._time_text = ""
            elif (
                self._info_div_depth is not None
                and not classes
                and not self._episode_captured
            ):
                self._episode_active = True
                self._episode_text = ""
        elif tag == "img":
            language_name = (attributes.get("title") or "").strip().casefold()
            language_by_name = {
                language.casefold(): language for language in get_args(Lang)
            }
            language = language_by_name.get(language_name)
            if language is None:
                language = next(
                    (
                        value
                        for flag_id, value in flagid2lang.items()
                        if flag_id.casefold() == language_name
                    ),
                    None,
                )
            if language is not None:
                self._card["languages"].append(language)

    def handle_data(self, data: str) -> None:
        if self._title_active:
            self._title_text += data
        if self._badge_active:
            self._badge_text += data
        if self._episode_active:
            self._episode_text += data
        if self._time_active:
            self._time_text += data

    def handle_endtag(self, tag: str) -> None:
        if self._card is None:
            return

        if tag == "h3" and self._title_active:
            if self._title_text.strip():
                self._card["name"] = self._title_text.strip()
            self._title_active = False
        elif tag == "span" and self._badge_active:
            badge = self._badge_text.strip()
            if badge:
                self._card["types"].append(badge)
            self._badge_active = False
        elif tag == "span" and self._time_active:
            self._card["raw_date"] = self._time_text.strip()
            self._time_active = False
        elif tag == "span" and self._episode_active:
            self._card["episode_name"] = self._episode_text.strip()
            self._episode_active = False
            self._episode_captured = True
        elif tag == "div":
            if self._info_div_depth == self._div_depth:
                self._info_div_depth = None
            self._div_depth -= 1
            if self._div_depth == 0:
                if self._card["name"] and self._card["url"]:
                    self.cards.append(self._card)
                else:
                    logger.warning(
                        "Skipping catalogue card without a usable name or "
                        "link (name=%r, data-url=%r)",
                        self._card["name"] or None,
                        self._card["url"] or None,
                    )
                self._card = None


def _paris_now() -> datetime:
    """Naive Europe/Paris wall-clock now (the homepage shows Paris times)."""
    try:
        return datetime.now(ZoneInfo("Europe/Paris")).replace(tzinfo=None)
    except ZoneInfoNotFoundError:  # tzdata may be absent on Windows
        return datetime.now()


# "Avant-hier" is kept as a defensive fallback alongside the legacy
# absolute formats below.
_RELATIVE_DAY_OFFSETS = {"aujourd'hui": 0, "hier": 1, "avant-hier": 2}
_RELATIVE_DATE_RE = re.compile(
    r"(Aujourd'hui|Hier|Avant-hier) · (\d{1,2}):(\d{2})", re.IGNORECASE
)
_SHORT_DATE_RE = re.compile(r"(\d{1,2})/(\d{1,2}) · (\d{1,2}):(\d{2})")


def _parse_release_datetime(raw_date: str, now: datetime) -> datetime | None:
    # The parser already decodes entities (convert_charrefs=True); unescape
    # again so this helper stays correct on raw text too.
    text = " ".join(unescape(raw_date).replace("’", "'").split())

    relative = _RELATIVE_DATE_RE.fullmatch(text)
    if relative:
        day_offset = _RELATIVE_DAY_OFFSETS[relative.group(1).casefold()]
        try:
            release_time = time(int(relative.group(2)), int(relative.group(3)))
        except ValueError:
            return None
        return datetime.combine(now.date() - timedelta(days=day_offset), release_time)

    try:
        return datetime.strptime(text, "%d/%m/%Y %H:%M")  # legacy format
    except ValueError:
        pass

    short = _SHORT_DATE_RE.fullmatch(text)  # defensive fallback
    if short:
        day, month, hour, minute = (int(group) for group in short.groups())
        try:
            parsed = datetime(now.year, month, day, hour, minute)
        except ValueError:
            return None
        if parsed > now:
            try:
                parsed = parsed.replace(year=now.year - 1)
            except ValueError:
                return None
        return parsed

    return None


_ANCHOR_RE = re.compile(
    r"<a\b[^>]*\bhref\s*=\s*[\"']([^\"']+)[\"'][^>]*>(.*?)</a\s*>",
    re.IGNORECASE | re.DOTALL,
)
_TAG_RE = re.compile(r"<[^>]+>")
_META_REFRESH_RE = re.compile(
    r"<meta\b[^>]*http-equiv\s*=\s*[\"']?refresh[\"']?[^>]*"
    r"content\s*=\s*[\"'][^\"']*?url\s*=\s*([^\"';\s]+)",
    re.IGNORECASE,
)
_JS_LOCATION_RE = re.compile(
    r"(?:location\.replace|location\.assign)\s*\(\s*[\"']([^\"']+)[\"']\s*\)"
    r"|location\.href\s*=\s*[\"']([^\"']+)[\"']",
    re.IGNORECASE,
)
_JS_URL_VAR_RE = re.compile(
    r"\bvar\s+\w+\s*=\s*[\"'](https?://[^\"']+)[\"']", re.IGNORECASE
)
_TRANSFER_HOST_RE = re.compile(
    r"(?:transfert vers|déménage sur|demenage sur|nouvelle adresse|new address)"
    r"\s+([a-z0-9.-]+\.[a-z]{2,})",
    re.IGNORECASE,
)


def _clean_text(fragment: str) -> str:
    return " ".join(unescape(_TAG_RE.sub(" ", fragment)).split()).casefold()


def _origin(url: str) -> str | None:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    return f"{parsed.scheme}://{parsed.netloc}/"


def _is_transfer_page(text: str, url: str) -> bool:
    low = text.casefold()
    return (
        "transfert" in urlparse(url).path.casefold()
        or "transfert vers" in low
        or "déménage sur" in low
        or "demenage sur" in low
    )


def _is_maintenance_page(text: str) -> bool:
    low = text.casefold()
    return "maintenance" in low or "temporairement indisponible" in low


def _is_homepage(text: str, url: str) -> bool:
    low = text.casefold()
    return (
        "anime-sama" in low
        and "/catalogue/" in low
        and not _is_transfer_page(text, url)
        and not _is_maintenance_page(text)
    )


def _next_url(response) -> str | None:
    text = response.text
    current_url = str(response.url)

    # 1. Provider page: the "Accéder à Anime-Sama" link.
    for href, inner in _ANCHOR_RE.findall(text):
        cleaned = _clean_text(inner)
        if "anime-sama" in cleaned and ("accéder" in cleaned or "acceder" in cleaned):
            return urljoin(current_url, unescape(href))

    # 2. HTML meta refresh interstitial.
    meta = _META_REFRESH_RE.search(text)
    if meta:
        return urljoin(current_url, unescape(meta.group(1)))

    # 3. JS transfer page (e.g. .to/transfert/ -> .tv). This is a 200 page,
    #    not an HTTP redirect, so follow_redirects alone cannot cross it.
    #    The browser version also moves localStorage lists; an API client
    #    only needs the destination origin.
    if _is_transfer_page(text, current_url):
        current_host = urlparse(current_url).netloc
        for candidate in _JS_URL_VAR_RE.findall(text):
            if urlparse(candidate).netloc != current_host:
                return candidate
        host = _TRANSFER_HOST_RE.search(text)
        if host:
            return f"https://{host.group(1)}/"

    # 4. Plain JS redirect.
    js = _JS_LOCATION_RE.search(text)
    if js:
        return urljoin(current_url, js.group(1) or js.group(2))

    # 5. Last resort on a transfer page: a link to another anime-sama host.
    if _is_transfer_page(text, current_url):
        current_host = urlparse(current_url).netloc
        for href, _inner in _ANCHOR_RE.findall(text):
            candidate = urljoin(current_url, unescape(href))
            parsed = urlparse(candidate)
            if parsed.netloc != current_host and "anime-sama" in parsed.netloc:
                return candidate

    return None


async def _resolve_site_url_via_provider(
    client: AsyncClient,
    provider_url: str,
    sleep: Callable[[float], Awaitable[None]],
) -> tuple[str | None, bool]:
    """Follow the provider chain; return (origin, maintenance_seen)."""
    visited: set[str] = set()
    url = provider_url
    for _ in range(6):
        if url in visited:
            logger.warning("find_site_url: redirect cycle at %s", url)
            return None, False
        visited.add(url)
        try:
            response = await get_with_retries(
                client, url, follow_redirects=True, sleep=sleep
            )
        except SiteRequestError as exc:
            logger.warning("find_site_url: cannot reach %s (%s)", url, exc)
            return None, False
        if response.is_error or response.is_redirect:
            return None, False

        final_url = str(response.url)
        if final_url != url:
            if final_url in visited:
                logger.warning("find_site_url: redirect cycle at %s", final_url)
                return None, False
            visited.add(final_url)

        if _is_homepage(response.text, final_url):
            return _origin(final_url), False
        if _is_maintenance_page(response.text):
            return None, True

        next_url = _next_url(response)
        if not next_url:
            return None, False
        # The fragment only carries browser localStorage data on the
        # transfer page; the API never needs it.
        next_url = next_url.split("#", 1)[0]
        if next_url == final_url:
            return None, False
        url = next_url
    logger.warning("find_site_url: too many hops from %s", provider_url)
    return None, False


def _site_url_cache_path(cache_path: str | Path | None) -> Path:
    if cache_path is not None:
        return Path(cache_path)
    return Path(user_cache_dir("anime-sama_api")) / "last_site_url.json"


def _read_cached_site_url(cache_path: Path) -> str | None:
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    url = data.get("url")
    if not isinstance(url, str):
        return None
    return _origin(url)


def _write_site_url_cache(cache_path: Path, origin: str) -> None:
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "url": origin,
            "resolved_at": datetime.now(UTC).isoformat(),
        }
        cache_path.write_text(json.dumps(payload), encoding="utf-8")
    except OSError as exc:
        logger.warning("find_site_url: cannot write cache %s (%s)", cache_path, exc)


async def _validated_cached_site_url(
    client: AsyncClient,
    cache_path: Path,
    sleep: Callable[[float], Awaitable[None]],
) -> str | None:
    cached = _read_cached_site_url(cache_path)
    if cached is None:
        return None
    try:
        response = await get_with_retries(
            client, cached, follow_redirects=True, sleep=sleep
        )
    except SiteRequestError as exc:
        logger.warning("find_site_url: cached URL %s unreachable (%s)", cached, exc)
        return None
    if response.is_error or response.is_redirect:
        return None
    final_url = str(response.url)
    if _is_homepage(response.text, final_url):
        origin = _origin(final_url)
        if origin is not None and origin != cached:
            _write_site_url_cache(cache_path, origin)
        return origin
    logger.warning("find_site_url: cached URL %s is no longer the homepage", cached)
    return None


async def find_site_url(
    client: AsyncClient | None = None,
    provider_url: str = "https://anime-sama.pw/",
    *,
    cache_path: str | Path | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> str | None:
    owned_client = client is None
    client = client or AsyncClient()
    try:
        origin, maintenance = await _resolve_site_url_via_provider(
            client, provider_url, sleep
        )
        if maintenance:
            return None
        if origin is not None:
            _write_site_url_cache(_site_url_cache_path(cache_path), origin)
            return origin
        return await _validated_cached_site_url(
            client, _site_url_cache_path(cache_path), sleep
        )
    finally:
        if owned_client:
            await client.aclose()


@dataclass(frozen=True)
class EpisodeRelease:
    page_url: str
    image_url: str
    series_name: str
    types: tuple[Type]
    language: Lang
    episode_name: str
    timestamp: datetime

    def get_real_episodes(self) -> list[Episode]:
        raise NotImplementedError

    @property
    def fancy_name(self) -> str:
        return (
            f"{self.series_name} - {self.episode_name} {flags.get(self.language, '')}"
        )


class AnimeSama:
    def __init__(
        self,
        site_url: str,
        client: AsyncClient | None = None,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.site_url = site_url
        self.client = client or AsyncClient()
        self._sleep = sleep

    async def _get_homepage_section(self, section_name: str, how_many: int = 1) -> str:
        homepage = await get_with_retries(self.client, self.site_url, sleep=self._sleep)

        if homepage.is_error or homepage.is_redirect:
            raise error_for_response(homepage)

        sections = homepage.text.split("<!--")
        for index, section in enumerate(sections):
            comment_end_pos = section.find("-->")
            if section_name in section[:comment_end_pos]:
                return "<!--" + "<!--".join(sections[index : index + how_many])

        return ""

    def _yield_catalogues_from(self, html: str) -> Generator[Catalogue]:
        parser = _CatalogueCardParser()
        parser.feed(html)
        if parser.cards:
            for card in parser.cards:
                url = urljoin(self.site_url, card["url"])

                def not_in_literal(value: Any, url=url) -> None:
                    logger.warning(
                        "Error while parsing '%s'. Please report this with URL: %s",
                        value,
                        url,
                    )

                card_types = cast(
                    set[Type],
                    set(filter_literal(card["types"], Type, not_in_literal)),
                )
                yield Catalogue(
                    url=url,
                    name=card["name"],
                    types=card_types,
                    languages=set(card["languages"]),
                    image_url=card["image_url"],
                    client=self.client,
                    sleep=self._sleep,
                )
            return

        text_without_script = re.sub(r"<script[\W\w]+?</script>", "", html)
        for match in re.finditer(
            rf"href=\"({self.site_url}catalogue/.+)\"[\W\w]+?src=\"(.+?)\"[\W\w]+?<h2.+?>(.*)\n?<[\W\w]+?<p.+?>(.*)\n?<[\W\w]+?<div class=\"genre-tags\">([\W\w]*?)</div[\W\w]+?<p.+?>(.*)\n?<[\W\w]+?<div class=\"lang-flags\">([\W\w]*?)</div",
            text_without_script,
        ):
            (
                url,
                image_url,
                name,
                alternative_names_str,
                genres_str,
                types_str,
                flags_str,
            ) = (unescape(item) for item in match.groups())

            alternative_names = (
                alternative_names_str.split(", ") if alternative_names_str else []
            )

            genres = re.findall(r">(.+?)<", genres_str)
            types = types_str.split(", ") if types_str else []
            flags = re.findall(r"title=\"(.+?)\"", flags_str)

            def not_in_literal(value: Any, url=url) -> None:
                logger.warning(
                    f"Error while parsing '{value}'. \nPlease report this to the developer with URL: {url}"
                )

            types_checked = cast(
                set[Type], set(filter_literal(types, Type, not_in_literal))
            )
            languages = {
                flagid2lang[flag.lower()]
                for flag in flags
                if flag.lower() in flagid2lang
            }

            yield Catalogue(
                url=url,
                name=name,
                alternative_names=alternative_names,
                genres=genres,
                types=types_checked,
                languages=languages,
                image_url=image_url,
                client=self.client,
                sleep=self._sleep,
            )

    def _yield_release_episodes_from(
        self, html: str, now: datetime | None = None
    ) -> Generator[EpisodeRelease]:
        reference = now if now is not None else _paris_now()
        parser = _CatalogueCardParser()
        parser.feed(html)

        for card in parser.cards:
            page_href = card["page_url"]
            episode_name = card["episode_name"]
            languages = card["languages"]
            timestamp = (
                _parse_release_datetime(card["raw_date"], reference)
                if card["raw_date"]
                else None
            )
            if (
                not page_href
                or not episode_name
                or timestamp is None
                or len(languages) != 1
            ):
                logger.warning(
                    "new_episodes: skipping unreadable homepage card '%s'",
                    card["name"] or page_href or "?",
                )
                continue

            page_url = urljoin(self.site_url, page_href)

            def not_in_literal(value: Any, page_url=page_url) -> None:
                logger.warning(
                    f"Error while parsing '{value}'. \nPlease report this to the developer with URL: {page_url} (from homepage)"
                )

            raw_types = card["types"] or ["Anime"]
            types_checked = cast(
                tuple[Type],
                tuple(filter_literal(raw_types, Type, not_in_literal)),
            )

            yield EpisodeRelease(
                page_url=page_url,
                image_url=card["image_url"],
                series_name=card["name"],
                types=types_checked,
                language=languages[0],
                episode_name=episode_name,
                timestamp=timestamp,
            )

    async def _fetch_search_page(self, query: str, page: int | None = None) -> Response:
        params: dict[str, str | int] = {"search": query}
        if page is not None:
            params["page"] = page

        response = await get_with_retries(
            self.client,
            f"{self.site_url}catalogue/",
            params=params,
            sleep=self._sleep,
        )
        if response.is_error or response.is_redirect:
            raise error_for_response(response)
        return response

    async def _fetch_later_search_page(self, query: str, page: int) -> Response | None:
        try:
            return await self._fetch_search_page(query, page)
        except SiteRequestError as exc:
            logger.warning("search: skipping page %s (%s)", page, exc)
            return None

    async def search(self, query: str) -> list[Catalogue]:
        response = await self._fetch_search_page(query)

        pages_regex = re.findall(r"page=(\d+)", response.text)

        last_page = max((int(page) for page in pages_regex), default=1)

        responses: list[Response | None] = [response]
        responses.extend(
            await asyncio.gather(
                *(
                    self._fetch_later_search_page(query, num)
                    for num in range(2, last_page + 1)
                )
            )
        )

        catalogues: list[Catalogue] = []
        for page_response in responses:
            if page_response is None:
                continue

            # catalogues += list(self._yield_catalogues_from(response.text))
            # catalogues = [
            #      *catalogue
            #      for response in response
            #      if not response.is_error
            #      for catalogue in self._yield_catalogues_from(response.text)
            #  ]

            catalogues.extend(self._yield_catalogues_from(page_response.text))

        return catalogues

    async def search_iter(self, query: str) -> AsyncIterator[Catalogue]:
        response = await self._fetch_search_page(query)

        pages_regex = re.findall(r"page=(\d+)", response.text)

        last_page = max((int(page) for page in pages_regex), default=1)

        for catalogue in self._yield_catalogues_from(response.text):
            yield catalogue

        for number in range(2, last_page + 1):
            page_response = await self._fetch_later_search_page(query, number)

            if page_response is None:
                continue

            for catalogue in self._yield_catalogues_from(page_response.text):
                yield catalogue

    async def catalogues_iter(self) -> AsyncIterator[Catalogue]:
        async for catalogue in self.search_iter(""):
            yield catalogue

    async def all_catalogues(self) -> list[Catalogue]:
        return await self.search("")

    async def planning(self) -> list[list[Season]]:
        # Get from homepage, return value should be change
        raise NotImplementedError

    async def new_episodes(self, now: datetime | None = None) -> list[EpisodeRelease]:
        """
        Return the new available episodes on anime-sama using the homepage sorted from oldest to newest.
        """
        section = await self._get_homepage_section("ajouts animes", 4)
        release_episodes = list(self._yield_release_episodes_from(section, now=now))
        return release_episodes[::-1]

    """async def new_scans(self) -> list[Scan]:
        raise NotImplementedError"""

    async def new_content(self) -> list[Catalogue]:
        raise NotImplementedError

    async def classics(self) -> list[Catalogue]:
        raise NotImplementedError

    async def highlights(self) -> list[Catalogue]:
        raise NotImplementedError
