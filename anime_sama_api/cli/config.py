# TODO: Allway hard to read but I can't find a better way to do it
import logging
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

# import platformdirs for config_dir and download_dir
from platformdirs import user_config_dir, user_downloads_dir

from anime_sama_api.langs import Lang, lang2ids

logger = logging.getLogger(__name__)


MANAGED_KEYS = {
    "format",
    "format_sort",
    "players_hostname",
}


@dataclass(frozen=True)
class PlayersConfig:
    prefers: list[str] = field(default_factory=list)
    bans: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Config:
    prefer_languages: list[Lang]
    download_path: Path
    episode_path: str
    download: bool
    show_players: bool
    max_retry_time: int
    format: str
    format_sort: str
    internal_player_command: list[str]
    url: str
    provider_url: str
    players_config: PlayersConfig
    concurrent_downloads: dict[str, int]


def sync_managed_config(
    default_config_file: Path,
    system_config_file: Path,
) -> None:
    """
    Synchronise uniquement les options techniques entre :
    - le config.toml du package installé
    - le config.toml utilisateur (AppData / config système)

    Les commentaires, lignes vides et préférences utilisateur sont conservés.
    """

    default_text = default_config_file.read_text(encoding="utf-8")
    default_data = tomllib.loads(default_text)

    # Premier lancement : on copie simplement le config du package
    if not system_config_file.exists():
        system_config_file.parent.mkdir(parents=True, exist_ok=True)
        system_config_file.write_text(default_text, encoding="utf-8")
        logger.info("Default config created at %s", system_config_file)
        return

    user_text = system_config_file.read_text(encoding="utf-8")
    user_data = tomllib.loads(user_text)

    # On vérifie si une option technique a changé
    changed = any(
        user_data.get(key) != default_data.get(key)
        for key in MANAGED_KEYS
    )

    if not changed:
        return

    # 1. Mise à jour de format et format_sort
    for key in ("format", "format_sort"):
        pattern = re.compile(
            rf"(?m)^(\s*{key}\s*=\s*).*$"
        )

        replacement = rf'\1"{default_data[key]}"'

        if pattern.search(user_text):
            user_text = pattern.sub(replacement, user_text, count=1)
        else:
            user_text += f'\n{key} = "{default_data[key]}"\n'

    # 2. Mise à jour de la section [players_hostname]
    section_pattern = re.compile(
        r"(?ms)^\[players_hostname\].*?(?=^\[|\Z)"
    )

    default_section_match = re.search(
        r"(?ms)^\[players_hostname\].*?(?=^\[|\Z)",
        default_text,
    )

    if default_section_match:
        user_text = section_pattern.sub(
            default_section_match.group(0),
            user_text,
            count=1,
        )

    system_config_file.write_text(user_text, encoding="utf-8")

    logger.info(
        "Config file Up-to-Date : %s",
        system_config_file,
    )


def load_config() -> Config:
    # 1. Load default config from the package
    default_config_file = Path(__file__).parent / "config.toml"
    if not default_config_file.exists():
        raise FileNotFoundError(
            f"The default config.toml could not be found at {default_config_file}"
        )

    with open(default_config_file, "rb") as f:
        config_dict = tomllib.load(f)

    # 2. Determine user config path
    # Order of priority:
    # - current directory (./config.toml)
    # - system config directory (e.g. ~/AppData/Local/anime-sama_api/config.toml)
    local_config = Path("config.toml")
    system_config_dir = Path(user_config_dir("anime-sama_api", appauthor=False))
    system_config_file = system_config_dir / "config.toml"

    # Synchronisation technique avant lecture de la config utilisateur
    sync_managed_config(default_config_file, system_config_file)

    user_config_data = {}
    if local_config.exists():
        with open(local_config, "rb") as f:
            user_config_data = tomllib.load(f)
    elif system_config_file.exists():
        with open(system_config_file, "rb") as f:
            user_config_data = tomllib.load(f)
    else:
        # Recreate default config if not found anywhere
        from shutil import copy

        system_config_dir.mkdir(parents=True, exist_ok=True)
        copy(default_config_file, system_config_file)
        logger.info("Default config created at %s", system_config_file)

    # 3. Merge configs (user values override defaults)
    config_dict.update(user_config_data)

    # 4. Backward compatibility and data cleaning
    # Languages conversion
    new_langs: list[Lang] = []
    for lang in config_dict.get("prefer_languages", []):
        if lang == "VO":
            lang = "VOSTFR"
        if lang in lang2ids:
            new_langs.append(lang)
        else:
            logger.warning("'%s' is not a valid language, ignoring it.", lang)
    config_dict["prefer_languages"] = new_langs

    # Path detection and expansion
    raw_path = config_dict.get("download_path")
    if not raw_path:
        # Default to system Downloads / Anime-Sama if not specified
        config_dict["download_path"] = Path(user_downloads_dir()) / "Anime-Sama"
    else:
        config_dict["download_path"] = Path(raw_path).expanduser()

    # Internal player command string to list
    player_cmd = config_dict.get("internal_player_command")
    if isinstance(player_cmd, str):
        config_dict["internal_player_command"] = player_cmd.split()
    elif player_cmd is None:
        config_dict["internal_player_command"] = []

    # Players config mapping
    players_data = config_dict.pop("players_hostname", {})
    if "players" in config_dict:  # Old key removal
        del config_dict["players"]
    config_dict["players_config"] = PlayersConfig(**players_data)

    # Spelling
    config_dict["episode_path"] = config_dict["episode_path"].replace(
        "{serie}", "{series}"
    )

    # Ensure all required keys are present for Config dataclass
    return Config(**config_dict)


# Exported config instance
config = load_config()