from pathlib import Path
from textwrap import dedent

import pytest

from immich_icloud_sync.config.load import ConfigError, load_config
from immich_icloud_sync.config.model import Account

ENVIRON = {"HOME": "/home/user", "ALICE_KEY": "key-from-env"}


def account(tmp_path: Path, secret_lines: str, environ: dict[str, str] = ENVIRON) -> Account:
    path = tmp_path / "config.toml"
    path.write_text(
        dedent("""
            [immich]
            url = "http://immich.test"

            [[account]]
            name = "alice"
            apple_id = "alice@example.com"
        """)
        + secret_lines
        + "\n"
    )
    return load_config(path, environ).accounts[0]


def problem(tmp_path: Path, secret_lines: str, environ: dict[str, str] = ENVIRON) -> str:
    with pytest.raises(ConfigError) as error:
        account(tmp_path, secret_lines, environ)
    [only] = error.value.problems
    return only


def test_a_secret_is_read_from_a_file_without_its_final_newline(tmp_path: Path) -> None:
    (tmp_path / "key").write_text("key-from-file\n")

    secret = account(tmp_path, f'immich_api_key_file = "{tmp_path / "key"}"').immich_api_key

    assert secret.reveal() == "key-from-file"
    assert secret.source == f"file {tmp_path / 'key'}"


def test_a_relative_secret_file_is_relative_to_the_configuration_file(tmp_path: Path) -> None:
    (tmp_path / "key").write_text("key-from-file")

    secret = account(tmp_path, 'immich_api_key_file = "key"').immich_api_key

    assert secret.reveal() == "key-from-file"


def test_a_secret_is_read_from_an_environment_variable(tmp_path: Path) -> None:
    secret = account(tmp_path, 'immich_api_key_env = "ALICE_KEY"').immich_api_key

    assert secret.reveal() == "key-from-env"
    assert secret.source == "environment variable ALICE_KEY"


def test_a_secret_written_in_the_file_is_refused_without_being_repeated(tmp_path: Path) -> None:
    message = problem(tmp_path, 'immich_api_key = "pasted-key"')

    assert message == (
        'account "alice": write immich_api_key_file or immich_api_key_env instead of '
        "immich_api_key: secrets never go in the configuration file"
    )
    assert "pasted-key" not in message


def test_a_secret_needs_a_source(tmp_path: Path) -> None:
    assert problem(tmp_path, "") == (
        'account "alice": set immich_api_key_file or immich_api_key_env'
    )


def test_a_secret_has_a_single_source(tmp_path: Path) -> None:
    (tmp_path / "key").write_text("key")
    lines = 'immich_api_key_file = "key"\nimmich_api_key_env = "ALICE_KEY"'

    assert problem(tmp_path, lines) == (
        'account "alice": set immich_api_key_file or immich_api_key_env, not both'
    )


def test_a_missing_secret_file_is_reported(tmp_path: Path) -> None:
    assert problem(tmp_path, 'immich_api_key_file = "/nowhere/key"') == (
        'account "alice": immich_api_key_file: cannot read /nowhere/key: No such file or directory'
    )


def test_an_empty_secret_file_is_reported(tmp_path: Path) -> None:
    (tmp_path / "key").write_text("\n")

    assert problem(tmp_path, 'immich_api_key_file = "key"') == (
        f'account "alice": immich_api_key_file: {tmp_path / "key"} is empty'
    )


def test_an_unset_environment_variable_is_reported(tmp_path: Path) -> None:
    assert problem(tmp_path, 'immich_api_key_env = "UNSET_KEY"') == (
        'account "alice": immich_api_key_env: UNSET_KEY is not set'
    )


def test_an_empty_environment_variable_is_reported(tmp_path: Path) -> None:
    environ = ENVIRON | {"EMPTY_KEY": ""}

    assert problem(tmp_path, 'immich_api_key_env = "EMPTY_KEY"', environ) == (
        'account "alice": immich_api_key_env: EMPTY_KEY is not set'
    )


@pytest.mark.parametrize("value", ["", "1KEY", "MY-KEY", 3])
def test_an_environment_variable_name_is_checked(tmp_path: Path, value: str | int) -> None:
    rendered = f'"{value}"' if isinstance(value, str) else str(value)

    assert problem(tmp_path, f"immich_api_key_env = {rendered}") == (
        'account "alice": immich_api_key_env: must be the name of an environment variable'
    )


def test_a_secret_file_path_must_be_text(tmp_path: Path) -> None:
    assert problem(tmp_path, "immich_api_key_file = 3") == (
        'account "alice": immich_api_key_file: must be a file path'
    )
