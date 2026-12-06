"""Secrets of the configuration: read from a file or an environment variable, never inline."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, SecretStr, ValidationInfo
from pydantic_core import PydanticCustomError

ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


@dataclass(frozen=True)
class LoadContext:
    """What validation needs from outside the file: the environment and the file's directory."""

    environ: Mapping[str, str]
    base_dir: Path


def load_context(info: ValidationInfo) -> LoadContext:
    if not isinstance(info.context, LoadContext):
        raise TypeError("the configuration is validated with a LoadContext")
    return info.context


class Secret(BaseModel):
    """A secret value, masked when printed, with where it came from."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    value: SecretStr
    source: str

    def reveal(self) -> str:
        return self.value.get_secret_value()


def take_secret(data: Any, name: str, context: LoadContext) -> Any:
    """Replace `<name>_file` or `<name>_env` in raw settings with the secret they point to."""
    if not isinstance(data, dict):
        return data
    data = dict(data)
    file_key, env_key = f"{name}_file", f"{name}_env"
    if name in data:
        raise PydanticCustomError(
            "secret_inline",
            "write {file} or {env} instead of {name}: secrets never go in the configuration file",
            {"file": file_key, "env": env_key, "name": name},
        )
    sources = {key: data.pop(key) for key in (file_key, env_key) if key in data}
    if not sources:
        raise PydanticCustomError(
            "secret_missing", "set {file} or {env}", {"file": file_key, "env": env_key}
        )
    if len(sources) > 1:
        raise PydanticCustomError(
            "secret_twice", "set {file} or {env}, not both", {"file": file_key, "env": env_key}
        )
    if file_key in sources:
        data[name] = _from_file(file_key, sources[file_key], context.base_dir)
    else:
        data[name] = _from_env(env_key, sources[env_key], context.environ)
    return data


def _from_file(key: str, value: object, base_dir: Path) -> Secret:
    if not isinstance(value, str) or not value:
        raise _invalid(key, "must be a file path")
    path = base_dir / Path(value).expanduser()
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError as error:
        raise _invalid(key, f"cannot read {path}: {error.strerror}") from None
    if not text:
        raise _invalid(key, f"{path} is empty")
    return Secret(value=SecretStr(text), source=f"file {path}")


def _from_env(key: str, value: object, environ: Mapping[str, str]) -> Secret:
    if not isinstance(value, str) or not ENV_NAME.fullmatch(value):
        raise _invalid(key, "must be the name of an environment variable")
    text = environ.get(value, "").strip()
    if not text:
        raise _invalid(key, f"{value} is not set")
    return Secret(value=SecretStr(text), source=f"environment variable {value}")


def _invalid(key: str, problem: str) -> PydanticCustomError:
    return PydanticCustomError(
        "secret_source", "{key}: {problem}", {"key": key, "problem": problem}
    )
