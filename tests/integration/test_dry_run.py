"""`run --dry-run` from the fake iCloud against a real server."""

from pathlib import Path

import pytest

from immich_icloud_sync.icloud.model import Role
from immich_icloud_sync.immich.preflight import REQUIRED_PERMISSIONS
from tests.fakes.command import run_command
from tests.fakes.icloud import ALICE, FakeICloud, photo
from tests.integration.server import Person, Server

pytestmark = pytest.mark.integration

CONFIG = """\
data_dir = "data"

[immich]
url = "{url}"

[[account]]
name = "alice"
apple_id = "alice@example.com"
immich_api_key_env = "KEY_ALICE"
"""


def test_a_dry_run_plans_a_personal_library_and_changes_nothing(
    server: Server, person: Person, tmp_path: Path
) -> None:
    icloud = FakeICloud(
        {ALICE: [photo(1, roles=[Role.ORIGINAL, Role.LIVE_VIDEO]), photo(2, hidden=True)]}
    )

    result = run_command(
        tmp_path,
        ["run", "--dry-run"],
        icloud={"alice": icloud},
        config=CONFIG.format(url=server.url),
        environ={"KEY_ALICE": person.api_key(REQUIRED_PERMISSIONS)},
    )

    assert (result.code, result.err) == (0, "")
    assert "alice, personal library: 2 to import, 8.0 MB to upload" in result.out.splitlines()
    assert person.assets() == set()
    assert not (tmp_path / "data").exists()
