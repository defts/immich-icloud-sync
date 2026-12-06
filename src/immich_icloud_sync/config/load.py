"""Read the TOML configuration file and explain every problem in it."""

import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from pydantic import ValidationError
from pydantic_core import ErrorDetails

from immich_icloud_sync.config.model import Config
from immich_icloud_sync.config.secrets import LoadContext


class ConfigError(Exception):
    def __init__(self, path: Path, problems: Sequence[str]) -> None:
        self.path = path
        self.problems = tuple(problems)
        super().__init__(str(self))

    def __str__(self) -> str:
        lines = [f"{self.path}: invalid configuration"]
        lines += (f"  {problem}" for problem in self.problems)
        return "\n".join(lines)


def load_config(path: Path, environ: Mapping[str, str]) -> Config:
    try:
        with path.open("rb") as file:
            data = tomllib.load(file)
    except OSError as error:
        raise ConfigError(path, [f"cannot read it: {error.strerror}"]) from None
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(path, [f"not valid TOML: {error}"]) from None
    context = LoadContext(environ=environ, base_dir=path.absolute().parent)
    try:
        return Config.model_validate(_place_data_dir(data, context), context=context)
    except ValidationError as error:
        problems = [_describe(details, data) for details in error.errors(include_url=False)]
        raise ConfigError(path, problems) from None


def default_data_dir(environ: Mapping[str, str]) -> Path:
    """`$XDG_DATA_HOME/immich-icloud-sync`, or `~/.local/share/immich-icloud-sync`."""
    xdg = Path(environ.get("XDG_DATA_HOME", ""))
    if not xdg.is_absolute():
        xdg = Path(environ.get("HOME") or Path.home()) / ".local" / "share"
    return xdg / "immich-icloud-sync"


def _place_data_dir(data: dict[str, Any], context: LoadContext) -> dict[str, Any]:
    """Default `data_dir`, and read a relative one from the configuration file's directory."""
    given = data.get("data_dir")
    if given is None:
        return data | {"data_dir": default_data_dir(context.environ)}
    if isinstance(given, str):
        return data | {"data_dir": context.base_dir / Path(given).expanduser()}
    return data


def _describe(error: ErrorDetails, data: dict[str, Any]) -> str:
    """One line per problem, naming the account it is about rather than its position."""
    location = list(error["loc"])
    where = None
    if location[:1] == ["account"] and len(location) > 1 and isinstance(location[1], int):
        where = _account_label(data, location[1])
        location = location[2:]
    setting = ".".join(str(part) for part in location)
    match error["type"]:
        case "missing":
            text = f"{setting} is missing"
        case "extra_forbidden":
            text = f"{setting} is an unknown setting"
        case "value_error":
            text = f"{setting}: {error.get('ctx', {}).get('error', error['msg'])}"
        case _:
            text = f"{setting}: {error['msg']}" if setting else error["msg"]
    return f"{where}: {text}" if where else text


def _account_label(data: dict[str, Any], index: int) -> str:
    accounts = data.get("account")
    entry = accounts[index] if isinstance(accounts, list) and index < len(accounts) else None
    name = entry.get("name") if isinstance(entry, dict) else None
    return f'account "{name}"' if isinstance(name, str) else f"account #{index + 1}"
