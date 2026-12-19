"""Offline resilience tests for site URL resolution and resilient GETs."""

import inspect
import json

import httpx
import pytest

from anime_sama_api.site_http import SiteRequestError, get_with_retries
from anime_sama_api.top_level import find_site_url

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

    from anime_sama_api import site_http, top_level

    resolution_source = inspect.getsource(top_level.find_site_url) + inspect.getsource(
        top_level._resolve_site_url_via_provider
    )
    assert "anime-sama.tv" not in resolution_source
    assert "anime-sama.tv" not in inspect.getsource(site_http)
