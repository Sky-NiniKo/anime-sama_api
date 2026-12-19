"""Offline resilience tests for site URL resolution and resilient GETs."""

import inspect
import json

import httpx
import pytest

import anime_sama_api
from anime_sama_api import SiteRequestError as ExportedSiteRequestError
from anime_sama_api import site_http, top_level
from anime_sama_api.catalogue import Catalogue
from anime_sama_api.site_http import SiteRequestError, get_with_retries
from anime_sama_api.top_level import AnimeSama, find_site_url

pytest_plugins = ("pytest_asyncio",)


def make_sleep_recorder():
    delays = []

    async def fake_sleep(delay):
        delays.append(delay)

    return delays, fake_sleep


@pytest.mark.asyncio
async def test_get_with_retries_recovers_from_520():
    delays, fake_sleep = make_sleep_recorder()
    requests = []

    def handler(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(520, text="origin error")
        return httpx.Response(200, text="ok")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        response = await get_with_retries(
            client, "https://example.test/page", sleep=fake_sleep
        )

    assert response.status_code == 200
    assert response.text == "ok"
    assert len(requests) == 2
    assert delays == [0.5]


@pytest.mark.asyncio
async def test_get_with_retries_recovers_from_timeout():
    delays, fake_sleep = make_sleep_recorder()
    requests = []

    def handler(request):
        requests.append(request)
        if len(requests) == 1:
            raise httpx.ReadTimeout("timed out", request=request)
        return httpx.Response(200, text="ok")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        response = await get_with_retries(
            client, "https://example.test/page", sleep=fake_sleep
        )

    assert response.status_code == 200
    assert len(requests) == 2
    assert delays == [0.5]


@pytest.mark.asyncio
async def test_get_with_retries_raises_after_persistent_500():
    delays, fake_sleep = make_sleep_recorder()
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(500, text="server error")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(SiteRequestError) as excinfo:
            await get_with_retries(
                client, "https://example.test/page", sleep=fake_sleep
            )

    assert isinstance(excinfo.value, httpx.HTTPError)
    assert "500" in str(excinfo.value)
    assert len(requests) == 3
    assert delays == [0.5, 1.0]


@pytest.mark.asyncio
async def test_get_with_retries_raises_after_persistent_timeout():
    delays, fake_sleep = make_sleep_recorder()
    requests = []

    def handler(request):
        requests.append(request)
        raise httpx.ConnectTimeout("connect timed out", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(SiteRequestError) as excinfo:
            await get_with_retries(
                client, "https://example.test/page", sleep=fake_sleep
            )

    assert excinfo.value.request is not None
    assert str(excinfo.value.request.url) == "https://example.test/page"
    assert len(requests) == 3
    assert delays == [0.5, 1.0]


@pytest.mark.asyncio
async def test_get_with_retries_error_message_names_empty_transport_error():
    _delays, fake_sleep = make_sleep_recorder()

    def handler(request):
        raise httpx.ReadTimeout("", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(SiteRequestError) as excinfo:
            await get_with_retries(
                client, "https://example.test/page", sleep=fake_sleep
            )

    assert "ReadTimeout" in str(excinfo.value)
    assert "()" not in str(excinfo.value)


@pytest.mark.asyncio
async def test_get_with_retries_returns_404_without_retry():
    delays, fake_sleep = make_sleep_recorder()
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(404, text="not found")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        response = await get_with_retries(
            client, "https://example.test/missing", sleep=fake_sleep
        )

    assert response.status_code == 404
    assert len(requests) == 1
    assert delays == []


PROVIDER_PAGE = '<a href="https://anime-sama.to/">Accéder à Anime-Sama</a>'
TRANSFER_PAGE = (
    "<html><body>Transfert vers anime-sama.tv"
    '<script>var destination = "https://anime-sama.tv/";</script>'
    "</body></html>"
)
HOMEPAGE = (
    "<html><head><title>Anime-Sama</title></head>"
    '<body><a href="/catalogue/">Catalogue</a></body></html>'
)
MAINTENANCE_PAGE = (
    "<html><body>Site en maintenance, temporairement indisponible</body></html>"
)


def make_chain_handler(
    *, transfer_failures=0, provider_status=200, provider_page=None, site_page=HOMEPAGE
):
    requests = []
    state = {"transfer_hits": 0}

    def handler(request):
        requests.append(request)
        host = request.url.host
        path = request.url.path
        if host == "anime-sama.pw":
            if provider_status != 200:
                return httpx.Response(provider_status, text="provider down")
            return httpx.Response(200, text=provider_page or PROVIDER_PAGE)
        if host == "anime-sama.to" and path == "/":
            return httpx.Response(
                302, headers={"Location": "https://anime-sama.to/transfert/"}
            )
        if host == "anime-sama.to" and path == "/transfert/":
            state["transfer_hits"] += 1
            if state["transfer_hits"] <= transfer_failures:
                return httpx.Response(520, text="origin error")
            return httpx.Response(200, text=TRANSFER_PAGE)
        if host == "anime-sama.tv":
            return httpx.Response(200, text=site_page)
        return httpx.Response(404, text="unknown host")

    return handler, requests, state


@pytest.mark.asyncio
async def test_find_site_url_recovers_from_520_on_transfer_hop(tmp_path):
    _delays, fake_sleep = make_sleep_recorder()
    handler, _requests, state = make_chain_handler(transfer_failures=1)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        url = await find_site_url(
            client,
            cache_path=tmp_path / "last_site_url.json",
            sleep=fake_sleep,
        )

    assert url == "https://anime-sama.tv/"
    assert state["transfer_hits"] == 2


def write_cache(path, url):
    path.write_text(
        json.dumps({"url": url, "resolved_at": "2026-12-19T12:00:00+00:00"}),
        encoding="utf-8",
    )


@pytest.mark.asyncio
async def test_find_site_url_falls_back_to_valid_cache(tmp_path):
    _delays, fake_sleep = make_sleep_recorder()
    cache_path = tmp_path / "last_site_url.json"
    write_cache(cache_path, "https://anime-sama.tv/")
    handler, requests, _state = make_chain_handler(provider_status=500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        url = await find_site_url(client, cache_path=cache_path, sleep=fake_sleep)

    assert url == "https://anime-sama.tv/"
    # The cached URL must be revalidated before being returned.
    assert any(request.url.host == "anime-sama.tv" for request in requests)


@pytest.mark.asyncio
async def test_find_site_url_returns_none_without_cache(tmp_path):
    _delays, fake_sleep = make_sleep_recorder()
    handler, _requests, _state = make_chain_handler(provider_status=500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        url = await find_site_url(
            client, cache_path=tmp_path / "last_site_url.json", sleep=fake_sleep
        )

    assert url is None


@pytest.mark.asyncio
async def test_find_site_url_writes_cache_after_successful_resolution(tmp_path):
    _delays, fake_sleep = make_sleep_recorder()
    cache_path = tmp_path / "nested" / "last_site_url.json"
    handler, _requests, _state = make_chain_handler()

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        url = await find_site_url(client, cache_path=cache_path, sleep=fake_sleep)

    assert url == "https://anime-sama.tv/"
    data = json.loads(cache_path.read_text(encoding="utf-8"))
    assert data["url"] == "https://anime-sama.tv/"
    assert data["resolved_at"]


@pytest.mark.asyncio
async def test_find_site_url_rejects_cache_pointing_to_non_homepage(tmp_path):
    _delays, fake_sleep = make_sleep_recorder()
    cache_path = tmp_path / "last_site_url.json"
    write_cache(cache_path, "https://anime-sama.tv/")
    handler, _requests, _state = make_chain_handler(
        provider_status=500, site_page="<html><body>parked domain</body></html>"
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        url = await find_site_url(client, cache_path=cache_path, sleep=fake_sleep)

    assert url is None


@pytest.mark.asyncio
async def test_find_site_url_ignores_corrupt_cache(tmp_path):
    _delays, fake_sleep = make_sleep_recorder()
    cache_path = tmp_path / "last_site_url.json"
    cache_path.write_text("{not json", encoding="utf-8")
    handler, _requests, _state = make_chain_handler(provider_status=500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        url = await find_site_url(client, cache_path=cache_path, sleep=fake_sleep)

    assert url is None


@pytest.mark.asyncio
async def test_find_site_url_maintenance_skips_cache_fallback(tmp_path):
    _delays, fake_sleep = make_sleep_recorder()
    cache_path = tmp_path / "last_site_url.json"
    write_cache(cache_path, "https://anime-sama.tv/")
    handler, requests, _state = make_chain_handler(provider_page=MAINTENANCE_PAGE)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        url = await find_site_url(client, cache_path=cache_path, sleep=fake_sleep)

    assert url is None
    assert not any(request.url.host == "anime-sama.tv" for request in requests)


def test_find_site_url_defaults_to_pw_provider_without_hardcoded_tv():
    parameters = inspect.signature(find_site_url).parameters
    assert parameters["provider_url"].default == "https://anime-sama.pw/"

    resolution_source = inspect.getsource(top_level.find_site_url) + inspect.getsource(
        top_level._resolve_site_url_via_provider
    )
    assert "anime-sama.tv" not in resolution_source
    assert "anime-sama.tv" not in inspect.getsource(site_http)


CATALOGUE_URL = "https://example.test/catalogue/test/"
CATALOGUE_HTML = "<html><body>catalogue page</body></html>"


@pytest.mark.asyncio
async def test_catalogue_page_recovers_from_timeout():
    _delays, fake_sleep = make_sleep_recorder()
    requests = []

    def handler(request):
        requests.append(request)
        if len(requests) == 1:
            raise httpx.ReadTimeout("timed out", request=request)
        return httpx.Response(200, text=CATALOGUE_HTML)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        catalogue = Catalogue(CATALOGUE_URL, client=client, sleep=fake_sleep)
        assert await catalogue.page() == CATALOGUE_HTML
        # A successful fetch is cached: no second GET.
        assert await catalogue.page() == CATALOGUE_HTML

    assert len(requests) == 2


@pytest.mark.asyncio
async def test_catalogue_page_remembers_persistent_500():
    _delays, fake_sleep = make_sleep_recorder()
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(500, text="server error")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        catalogue = Catalogue(CATALOGUE_URL, client=client, sleep=fake_sleep)
        with pytest.raises(SiteRequestError) as first:
            await catalogue.page()
        assert "500" in str(first.value)
        assert len(requests) == 3

        # The failure is remembered: later calls raise without a new GET.
        with pytest.raises(SiteRequestError) as second:
            await catalogue.page()
        assert second.value is first.value
        assert len(requests) == 3


@pytest.mark.asyncio
async def test_catalogue_page_404_fails_immediately_and_is_remembered():
    _delays, fake_sleep = make_sleep_recorder()
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(404, text="not found")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        catalogue = Catalogue(CATALOGUE_URL, client=client, sleep=fake_sleep)
        with pytest.raises(SiteRequestError, match="404"):
            await catalogue.page()
        assert len(requests) == 1

        with pytest.raises(SiteRequestError, match="404"):
            await catalogue.page()
        assert len(requests) == 1


@pytest.mark.asyncio
async def test_catalogue_accessors_raise_instead_of_returning_empty_on_failure():
    _delays, fake_sleep = make_sleep_recorder()
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(500, text="server error")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        catalogue = Catalogue(CATALOGUE_URL, client=client, sleep=fake_sleep)
        with pytest.raises(SiteRequestError):
            await catalogue.seasons()
        # Another accessor raises the same remembered error, still no new GET.
        with pytest.raises(SiteRequestError):
            await catalogue.news()

    assert len(requests) == 3


SITE_URL = "https://example.test/"


def search_card_html(slug, name):
    return (
        f'<div class="as-carte" data-url="/catalogue/{slug}/" '
        f'data-nom="{name}" data-img="https://example.test/{slug}.jpg">'
        f"<h3>{name}</h3></div>"
    )


SEARCH_PAGE_1 = (
    "<html><body>"
    + search_card_html("alpha", "Alpha")
    + '<a href="/catalogue/?search=test&page=2">2</a>'
    + "</body></html>"
)
SEARCH_PAGE_2 = "<html><body>" + search_card_html("beta", "Beta") + "</body></html>"


def make_search_handler(*, page1_status=200, page2_outcomes=None):
    """page2_outcomes: list of statuses/exceptions consumed per page-2 hit."""
    requests = []
    state = {"page2_hits": 0}
    outcomes = list(page2_outcomes or [200])

    def handler(request):
        requests.append(request)
        if request.url.params.get("page") == "2":
            state["page2_hits"] += 1
            outcome = outcomes[min(state["page2_hits"] - 1, len(outcomes) - 1)]
            if outcome == "timeout":
                raise httpx.ReadTimeout("timed out", request=request)
            if outcome == 200:
                return httpx.Response(200, text=SEARCH_PAGE_2)
            return httpx.Response(outcome, text="page 2 error")
        if page1_status != 200:
            return httpx.Response(page1_status, text="page 1 error")
        return httpx.Response(200, text=SEARCH_PAGE_1)

    return handler, requests, state


@pytest.mark.asyncio
async def test_search_recovers_from_timeout_on_page_2():
    _delays, fake_sleep = make_sleep_recorder()
    handler, _requests, state = make_search_handler(page2_outcomes=["timeout", 200])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        anime_sama = AnimeSama(SITE_URL, client=client, sleep=fake_sleep)
        results = await anime_sama.search("test")

    assert [catalogue.name for catalogue in results] == ["Alpha", "Beta"]
    assert state["page2_hits"] == 2


@pytest.mark.asyncio
async def test_search_skips_page_2_after_persistent_500(caplog):
    _delays, fake_sleep = make_sleep_recorder()
    handler, _requests, state = make_search_handler(page2_outcomes=[500])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        anime_sama = AnimeSama(SITE_URL, client=client, sleep=fake_sleep)
        with caplog.at_level("WARNING", logger="anime_sama_api.top_level"):
            results = await anime_sama.search("test")

    assert [catalogue.name for catalogue in results] == ["Alpha"]
    assert state["page2_hits"] == 3
    assert any("page 2" in record.message for record in caplog.records)


@pytest.mark.asyncio
async def test_search_raises_clear_error_on_persistent_page_1_500():
    _delays, fake_sleep = make_sleep_recorder()
    handler, requests, _state = make_search_handler(page1_status=500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        anime_sama = AnimeSama(SITE_URL, client=client, sleep=fake_sleep)
        with pytest.raises(SiteRequestError, match="500"):
            await anime_sama.search("test")

    assert len(requests) == 3


@pytest.mark.asyncio
async def test_search_raises_clear_error_on_page_1_404():
    _delays, fake_sleep = make_sleep_recorder()
    handler, requests, _state = make_search_handler(page1_status=404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        anime_sama = AnimeSama(SITE_URL, client=client, sleep=fake_sleep)
        with pytest.raises(SiteRequestError, match="404"):
            await anime_sama.search("test")

    assert len(requests) == 1


@pytest.mark.asyncio
async def test_search_iter_skips_page_2_on_404():
    _delays, fake_sleep = make_sleep_recorder()
    handler, _requests, state = make_search_handler(page2_outcomes=[404])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        anime_sama = AnimeSama(SITE_URL, client=client, sleep=fake_sleep)
        results = [catalogue async for catalogue in anime_sama.search_iter("test")]

    assert [catalogue.name for catalogue in results] == ["Alpha"]
    assert state["page2_hits"] == 1


@pytest.mark.asyncio
async def test_new_episodes_raises_on_persistent_homepage_500():
    _delays, fake_sleep = make_sleep_recorder()
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(500, text="server error")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        anime_sama = AnimeSama(SITE_URL, client=client, sleep=fake_sleep)
        with pytest.raises(SiteRequestError, match="500"):
            await anime_sama.new_episodes()

    assert len(requests) == 3


@pytest.mark.asyncio
async def test_new_episodes_raises_on_homepage_404():
    _delays, fake_sleep = make_sleep_recorder()
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(404, text="not found")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        anime_sama = AnimeSama(SITE_URL, client=client, sleep=fake_sleep)
        with pytest.raises(SiteRequestError, match="404"):
            await anime_sama.new_episodes()

    assert len(requests) == 1


@pytest.mark.asyncio
async def test_new_episodes_returns_empty_when_section_missing():
    _delays, fake_sleep = make_sleep_recorder()

    def handler(request):
        return httpx.Response(200, text="<html><body>no sections here</body></html>")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        anime_sama = AnimeSama(SITE_URL, client=client, sleep=fake_sleep)
        assert await anime_sama.new_episodes() == []


@pytest.mark.asyncio
async def test_get_with_retries_raises_site_error_when_transport_error_has_no_request():
    _delays, fake_sleep = make_sleep_recorder()

    def handler(request):
        raise httpx.HTTPError("boom")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(SiteRequestError, match="boom"):
            await get_with_retries(
                client, "https://example.test/page", sleep=fake_sleep
            )


def test_error_for_response_without_request_does_not_crash():
    error = site_http.error_for_response(httpx.Response(404, text="not found"))

    assert isinstance(error, SiteRequestError)
    assert "404" in str(error)


@pytest.mark.asyncio
async def test_get_with_retries_rejects_zero_attempts():
    _delays, fake_sleep = make_sleep_recorder()

    def handler(request):
        return httpx.Response(200, text="ok")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ValueError, match="attempts"):
            await get_with_retries(
                client, "https://example.test/page", attempts=0, sleep=fake_sleep
            )


@pytest.mark.asyncio
async def test_get_with_retries_backoff_reaches_two_seconds_at_four_attempts():
    delays, fake_sleep = make_sleep_recorder()
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(500, text="server error")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(SiteRequestError, match="500"):
            await get_with_retries(
                client, "https://example.test/page", attempts=4, sleep=fake_sleep
            )

    assert len(requests) == 4
    assert delays == [0.5, 1.0, 2.0]


@pytest.mark.asyncio
async def test_get_with_retries_passes_timeout_to_transport():
    _delays, fake_sleep = make_sleep_recorder()
    timeouts = []

    def handler(request):
        timeouts.append(request.extensions["timeout"])
        return httpx.Response(200, text="ok")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await get_with_retries(client, "https://example.test/page", sleep=fake_sleep)
        await get_with_retries(
            client, "https://example.test/page", timeout=3.5, sleep=fake_sleep
        )

    assert timeouts[0] == {
        "connect": 10.0,
        "read": 10.0,
        "write": 10.0,
        "pool": 10.0,
    }
    assert timeouts[1] == {"connect": 3.5, "read": 3.5, "write": 3.5, "pool": 3.5}


def test_site_request_error_is_exported_from_package():
    assert ExportedSiteRequestError is SiteRequestError
    assert "SiteRequestError" in anime_sama_api.__all__
    assert issubclass(ExportedSiteRequestError, httpx.HTTPError)


def make_redirecting_catalogue_handler():
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path == "/catalogue/test/":
            return httpx.Response(
                301,
                headers={"Location": "https://example.test/catalogue/test-final/"},
                text="redirect-body",
            )
        return httpx.Response(200, text=CATALOGUE_HTML)

    return handler, requests


@pytest.mark.asyncio
async def test_catalogue_page_follows_redirect_when_client_allows():
    _delays, fake_sleep = make_sleep_recorder()
    handler, requests = make_redirecting_catalogue_handler()

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=True
    ) as client:
        catalogue = Catalogue(CATALOGUE_URL, client=client, sleep=fake_sleep)
        assert await catalogue.page() == CATALOGUE_HTML

    assert len(requests) == 2


@pytest.mark.asyncio
async def test_catalogue_page_raises_on_unfollowed_redirect():
    _delays, fake_sleep = make_sleep_recorder()
    handler, requests = make_redirecting_catalogue_handler()

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        catalogue = Catalogue(CATALOGUE_URL, client=client, sleep=fake_sleep)
        with pytest.raises(SiteRequestError, match="301"):
            await catalogue.page()
        # The redirect failure is remembered like any other page failure.
        with pytest.raises(SiteRequestError, match="301"):
            await catalogue.page()

    assert len(requests) == 1


@pytest.mark.asyncio
async def test_search_follows_redirect_when_client_allows():
    _delays, fake_sleep = make_sleep_recorder()

    def handler(request):
        if request.url.path == "/catalogue/":
            return httpx.Response(
                301,
                headers={
                    "Location": "https://example.test/catalogue-moved/?search=test"
                },
                text="redirect-body",
            )
        return httpx.Response(200, text=SEARCH_PAGE_2)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=True
    ) as client:
        anime_sama = AnimeSama(SITE_URL, client=client, sleep=fake_sleep)
        results = await anime_sama.search("test")

    assert [catalogue.name for catalogue in results] == ["Beta"]


@pytest.mark.asyncio
async def test_search_raises_on_unfollowed_redirect_page_1():
    _delays, fake_sleep = make_sleep_recorder()

    def handler(request):
        return httpx.Response(
            301,
            headers={"Location": "https://example.test/catalogue-moved/?search=test"},
            text="redirect-body",
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        anime_sama = AnimeSama(SITE_URL, client=client, sleep=fake_sleep)
        with pytest.raises(SiteRequestError, match="301"):
            await anime_sama.search("test")


@pytest.mark.asyncio
async def test_search_skips_page_2_on_unfollowed_redirect(caplog):
    _delays, fake_sleep = make_sleep_recorder()

    def handler(request):
        if request.url.params.get("page") == "2":
            return httpx.Response(
                301,
                headers={"Location": "https://example.test/catalogue-moved/?page=2"},
                text="redirect-body",
            )
        return httpx.Response(200, text=SEARCH_PAGE_1)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        anime_sama = AnimeSama(SITE_URL, client=client, sleep=fake_sleep)
        with caplog.at_level("WARNING", logger="anime_sama_api.top_level"):
            results = await anime_sama.search("test")

    assert [catalogue.name for catalogue in results] == ["Alpha"]
    assert any("page 2" in record.message for record in caplog.records)


@pytest.mark.asyncio
async def test_new_episodes_raises_on_unfollowed_homepage_redirect():
    _delays, fake_sleep = make_sleep_recorder()

    def handler(request):
        return httpx.Response(
            302,
            headers={"Location": "https://example.test/moved-home/"},
            text="redirect-body",
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        anime_sama = AnimeSama(SITE_URL, client=client, sleep=fake_sleep)
        with pytest.raises(SiteRequestError, match="302"):
            await anime_sama.new_episodes()


@pytest.mark.asyncio
async def test_find_site_url_cache_write_failure_does_not_break_resolution(tmp_path):
    _delays, fake_sleep = make_sleep_recorder()
    blocker = tmp_path / "blocker"
    blocker.write_text("a file where a directory is expected", encoding="utf-8")
    cache_path = blocker / "last_site_url.json"
    handler, _requests, _state = make_chain_handler()

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        url = await find_site_url(client, cache_path=cache_path, sleep=fake_sleep)

    assert url == "https://anime-sama.tv/"
    assert not cache_path.exists()


@pytest.mark.asyncio
async def test_find_site_url_falls_back_to_cache_when_chain_hop_returns_404(tmp_path):
    _delays, fake_sleep = make_sleep_recorder()
    cache_path = tmp_path / "last_site_url.json"
    write_cache(cache_path, "https://anime-sama.tv/")
    requests = []

    def handler(request):
        requests.append(request)
        host = request.url.host
        if host == "anime-sama.pw":
            return httpx.Response(200, text=PROVIDER_PAGE)
        if host == "anime-sama.to":
            return httpx.Response(404, text="gone")
        if host == "anime-sama.tv":
            return httpx.Response(200, text=HOMEPAGE)
        return httpx.Response(404, text="unknown host")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        url = await find_site_url(client, cache_path=cache_path, sleep=fake_sleep)

    assert url == "https://anime-sama.tv/"
    assert any(request.url.host == "anime-sama.tv" for request in requests)


@pytest.mark.asyncio
async def test_find_site_url_rewrites_cache_when_revalidation_redirects(tmp_path):
    _delays, fake_sleep = make_sleep_recorder()
    cache_path = tmp_path / "last_site_url.json"
    write_cache(cache_path, "https://anime-sama.old/")

    def handler(request):
        host = request.url.host
        if host == "anime-sama.pw":
            return httpx.Response(500, text="provider down")
        if host == "anime-sama.old":
            return httpx.Response(302, headers={"Location": "https://anime-sama.tv/"})
        if host == "anime-sama.tv":
            return httpx.Response(200, text=HOMEPAGE)
        return httpx.Response(404, text="unknown host")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        url = await find_site_url(client, cache_path=cache_path, sleep=fake_sleep)

    assert url == "https://anime-sama.tv/"
    data = json.loads(cache_path.read_text(encoding="utf-8"))
    assert data["url"] == "https://anime-sama.tv/"
