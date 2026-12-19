"""Offline new_episodes tests against a recorded as-carte homepage fixture.

The fixture (tests/data/as_carte_homepage.html) holds four cards recorded
from the live homepage on 2026-12-19 18:31 Europe/Paris (decorative SVGs
emptied, inner comments stripped so homepage section slicing behaves as on
the live page); expected values below are the literal readings of that
capture with ``now`` frozen at the capture time.
"""

import logging
from datetime import datetime
from pathlib import Path

import httpx
import pytest

from anime_sama_api.top_level import AnimeSama, find_site_url

pytest_plugins = ("pytest_asyncio",)

SITE_URL = "https://anime-sama.tv/"
FIXTURE_HTML = (Path(__file__).parent / "data" / "as_carte_homepage.html").read_text(
    encoding="utf-8"
)
FROZEN_NOW = datetime(2026, 12, 19, 18, 31)

# Page order (newest first), as recorded.
EXPECTED_PAGE_ORDER = [
    (
        "Magical Explorer",
        "https://anime-sama.tv/catalogue/magical-explorer/saison1/vostfr/",
        "VOSTFR",
        ("Anime",),
        "S1 · Épisode 13",
        datetime(2026, 12, 19, 17, 48),
        "https://raw.githubusercontent.com/Anime-Sama/IMG/img/contenu/magical-explorer.jpg",
    ),
    (
        "The Seven Knights of the Marronnier Kingdom",
        "https://anime-sama.tv/catalogue/the-seven-knights-of-the-marronnier-kingdom/saison1/va/",
        "VASTFR",
        ("Anime",),
        "S1 · Épisode 11",
        datetime(2026, 12, 19, 17, 38),
        "https://raw.githubusercontent.com/Anime-Sama/IMG/img/contenu/the-seven-knights-of-the-marronnier-kingdom.jpg",
    ),
    (
        "Detective Conan",
        "https://anime-sama.tv/catalogue/detective-conan/saison31/vostfr/",
        "VOSTFR",
        ("Anime",),
        "Episode 1224",
        datetime(2026, 12, 19, 12, 44),
        "https://raw.githubusercontent.com/Anime-Sama/IMG/img/contenu/detective-conan.jpg",
    ),
    (
        "Tokyo Revengers",
        "https://anime-sama.tv/catalogue/tokyo-revengers/saison4/vostfr/",
        "VOSTFR",
        ("Anime",),
        "S4 · Épisode 12",
        datetime(2026, 12, 18, 18, 31),
        "https://raw.githubusercontent.com/Anime-Sama/IMG/img/contenu/tokyo-revengers.jpg",
    ),
]


def as_tuples(episodes):
    return [
        (
            episode.series_name,
            episode.page_url,
            episode.language,
            episode.types,
            episode.episode_name,
            episode.timestamp,
            episode.image_url,
        )
        for episode in episodes
    ]


def make_card(
    *,
    slug="vertex-force",
    name="Vertex Force",
    href="/catalogue/vertex-force/saison1/vostfr/",
    language="VOSTFR",
    episode_name="S1 · Épisode 12 [FIN]",
    raw_date="Aujourd&#039;hui · 17:20",
):
    date_span = (
        f'<span class="as-carte-temps">{raw_date}</span>'
        if raw_date is not None
        else ""
    )
    return (
        f'<div class="as-carte as-carte-anime" data-url="/catalogue/{slug}/" '
        f'data-cat="oeuvre" data-nom="{name}" '
        f'data-img="https://raw.githubusercontent.com/Anime-Sama/IMG/img/contenu/{slug}.jpg">'
        f'<a class="as-carte-lien" href="{href}" draggable="false">'
        '<div class="as-carte-badges">'
        '<span class="as-badge as-badge-anime">Anime</span>'
        f'<span class="as-drapeau"><img src="https://cdn.jsdelivr.net/gh/Anime-Sama/IMG@img/autres/flag_jp.png" alt="{language}" title="{language}"></span>'
        "</div>"
        '<div class="as-carte-texte">'
        f'<h3 class="as-carte-titre" title="{name}">{name}</h3>'
        '<div class="as-carte-info">'
        f"<span>{episode_name}</span>"
        f"{date_span}"
        "</div></div></a>"
        '<button class="pf-carte-btn" type="button" title="Actions"></button>'
        "</div>"
    )


def parse_cards(html, now=FROZEN_NOW):
    api = AnimeSama(SITE_URL)
    return list(api._yield_release_episodes_from(html, now=now))


def test_yield_release_episodes_from_recorded_fixture():
    episodes = parse_cards(FIXTURE_HTML)

    assert as_tuples(episodes) == EXPECTED_PAGE_ORDER


@pytest.mark.asyncio
async def test_new_episodes_returns_oldest_first():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, text=FIXTURE_HTML)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        anime_sama = AnimeSama(SITE_URL, client=client)
        episodes = await anime_sama.new_episodes(now=FROZEN_NOW)

    assert as_tuples(episodes) == EXPECTED_PAGE_ORDER[::-1]
    assert [episode.series_name for episode in episodes] == [
        "Tokyo Revengers",
        "Detective Conan",
        "The Seven Knights of the Marronnier Kingdom",
        "Magical Explorer",
    ]
    assert len(requests) == 1


def test_fin_card_keeps_raw_episode_name():
    episodes = parse_cards(make_card())

    assert as_tuples(episodes) == [
        (
            "Vertex Force",
            "https://anime-sama.tv/catalogue/vertex-force/saison1/vostfr/",
            "VOSTFR",
            ("Anime",),
            "S1 · Épisode 12 [FIN]",
            datetime(2026, 12, 19, 17, 20),
            "https://raw.githubusercontent.com/Anime-Sama/IMG/img/contenu/vertex-force.jpg",
        )
    ]


@pytest.mark.parametrize(
    "broken_card",
    [
        make_card(raw_date="Il y a 3 jours"),
        make_card(raw_date=None),
    ],
)
def test_malformed_card_is_skipped_without_crashing(broken_card, caplog):
    valid_card = make_card(
        slug="magical-explorer",
        name="Magical Explorer",
        href="/catalogue/magical-explorer/saison1/vostfr/",
        episode_name="S1 · Épisode 13",
        raw_date="Aujourd&#039;hui · 17:48",
    )

    with caplog.at_level(logging.WARNING, logger="anime_sama_api.top_level"):
        episodes = parse_cards(broken_card + valid_card)

    assert [episode.series_name for episode in episodes] == ["Magical Explorer"]
    assert episodes[0].timestamp == datetime(2026, 12, 19, 17, 48)
    assert caplog.records


def test_yesterday_just_before_midnight():
    episodes = parse_cards(
        make_card(raw_date="Hier · 23:50"), now=datetime(2026, 12, 20, 0, 5)
    )

    assert episodes[0].timestamp == datetime(2026, 12, 19, 23, 50)


@pytest.mark.parametrize(
    ("raw_date", "now", "expected"),
    [
        ("12/12/2026 17:48", FROZEN_NOW, datetime(2026, 12, 12, 17, 48)),
        ("Avant-hier · 09:15", FROZEN_NOW, datetime(2026, 12, 17, 9, 15)),
        ("19/12 · 10:00", FROZEN_NOW, datetime(2026, 12, 19, 10, 0)),
        ("20/12 · 10:00", FROZEN_NOW, datetime(2025, 12, 20, 10, 0)),
    ],
)
def test_defensive_date_formats(raw_date, now, expected):
    episodes = parse_cards(make_card(raw_date=raw_date), now=now)

    assert episodes[0].timestamp == expected


@pytest.mark.live
@pytest.mark.asyncio
async def test_new_episodes_live():
    url = await find_site_url()
    assert url is not None

    episodes = await AnimeSama(url).new_episodes()

    assert len(episodes) > 0
    assert all(isinstance(episode.timestamp, datetime) for episode in episodes)
    assert all(episode.page_url.startswith(url) for episode in episodes)


@pytest.mark.parametrize(
    "broken_card",
    [
        # Card without a data-url link.
        (
            '<div class="as-carte" data-nom="Ghost" data-img="ghost.jpg">'
            "<h3>Ghost</h3></div>"
        ),
        # Card without a usable name.
        (
            '<div class="as-carte" data-url="/catalogue/ghost/" '
            'data-img="ghost.jpg"></div>'
        ),
    ],
)
def test_card_without_name_or_link_is_skipped_with_warning(broken_card, caplog):
    valid_card = make_card(
        slug="magical-explorer",
        name="Magical Explorer",
        href="/catalogue/magical-explorer/saison1/vostfr/",
        episode_name="S1 · Épisode 13",
        raw_date="Aujourd&#039;hui · 17:48",
    )

    with caplog.at_level(logging.WARNING, logger="anime_sama_api.top_level"):
        episodes = parse_cards(broken_card + valid_card)

    assert [episode.series_name for episode in episodes] == ["Magical Explorer"]
    assert any("skipping" in record.message.casefold() for record in caplog.records)
