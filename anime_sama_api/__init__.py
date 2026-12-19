from .catalogue import Catalogue
from .episode import Episode, Languages, Players
from .langs import Lang, LangId, flags, id2lang, lang2ids
from .season import Season
from .site_http import SiteRequestError
from .top_level import AnimeSama, find_site_url

try:
    from .cli.downloader import download, multi_download
except ImportError:
    import sys

    def main() -> int:
        print(
            "This anime-sama_api function could not run because the required "
            "dependencies were not installed.\nMake sure you've installed "
            "everything with: pip install 'anime-sama_api[cli]'"
        )

        sys.exit(1)

    download = multi_download = main
else:

    def main() -> int:
        from .cli.__main__ import main as cli_main

        return cli_main()


# __package__ = "anime-sama_api"
__all__ = [
    "AnimeSama",
    "Catalogue",
    "Episode",
    "Lang",
    "LangId",
    "Languages",
    "Players",
    "Season",
    "SiteRequestError",
    "download",
    "find_site_url",
    "flags",
    "id2lang",
    "lang2ids",
    "main",
    "multi_download",
]

"""__locals = locals()
for __name in __all__:
    if not __name.startswith("__"):
        setattr(__locals[__name], "__module__", "anime-sama_api")  # noqa"""
