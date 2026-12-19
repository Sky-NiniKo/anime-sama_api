"""Live test: find_site_url must resolve the current Anime-Sama site.

The domain moves from time to time (e.g. the .to -> .tv transfer page),
so this test does not hard-code the expected domain. It checks that the
resolved URL is a usable site root: no transfer page, and a real search
returns the expected catalogue.
"""

import pytest

from anime_sama_api.top_level import AnimeSama, find_site_url

pytest_plugins = ("pytest_asyncio",)
pytestmark = pytest.mark.live


@pytest.mark.asyncio(loop_scope="session")
async def test_find_site_url_resolves_current_site():
    url = await find_site_url()

    assert url is not None
    assert "transfert" not in url
    assert url.endswith("/")

    results = await AnimeSama(url).search("one piece")
    assert any(catalogue.url.endswith("/catalogue/one-piece/") for catalogue in results)
