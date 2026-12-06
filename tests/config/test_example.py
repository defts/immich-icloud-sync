"""The example configuration loads, and the defaults it shows are the real ones."""

import re
import shutil
from pathlib import Path

from immich_icloud_sync.config.load import load_config
from immich_icloud_sync.config.model import (
    Api,
    Config,
    Hidden,
    Import,
    Schedule,
    SharedLibrary,
)

EXAMPLE = Path(__file__).parents[2] / "examples" / "config.toml"


def test_the_example_configuration_loads_with_the_defaults(tmp_path: Path) -> None:
    shutil.copy(EXAMPLE, tmp_path / "config.toml")
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "immich_alice").write_text("key-alice\n")

    config = load_config(tmp_path / "config.toml", {"IMMICH_API_KEY_BOB": "key-bob"})

    assert [account.name for account in config.accounts] == ["alice", "bob"]
    assert config.imports == Import()
    assert config.hidden == Hidden()
    assert config.shared_library == SharedLibrary()
    assert config.schedule == Schedule()
    assert config.api == Api()
    assert (config.owner_rules, config.notify) == ((), ())


def test_every_section_of_the_configuration_is_in_the_example() -> None:
    text = EXAMPLE.read_text()
    shown = set(re.findall(r"^#? ?\[\[?([a-z_]+)\]\]?", text, re.MULTILINE))
    shown |= set(re.findall(r"^([a-z_]+) =", text, re.MULTILINE))

    fields = {str(field.validation_alias or name) for name, field in Config.model_fields.items()}
    assert fields <= shown
