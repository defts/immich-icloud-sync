"""Design §8.2: nothing is permanently deleted from Immich.

Deletions go to the trash, and only when the server's trash is on and keeps items as long as Photos
keeps a deleted photo: long enough for one restored in Photos to come back.
"""

from pathlib import Path

from tests.fakes.command import run_command
from tests.invariants.deleting import TRASH, deletions, members, shared, trash_server


def test_a_deletion_only_ever_moves_files_to_the_trash(tmp_path: Path) -> None:
    immich = trash_server()
    icloud = members(shared(1), shared(2))
    run_command(tmp_path, ["run"], config=TRASH, icloud=icloud, transport=immich.transport)
    icloud["alice"].delete(shared(1))

    run_command(tmp_path, ["run"], config=TRASH, icloud=icloud, transport=immich.transport)

    assert deletions(immich) == [{"ids": ["asset-IMG_0001.HEIC"], "force": False}]
    assert all(request.url.path != "/api/trash/empty" for request in immich.requests)


def test_no_deletion_without_a_trash_that_keeps_long_enough(tmp_path: Path) -> None:
    for immich in (trash_server(enabled=False), trash_server(days=7)):
        result = run_command(tmp_path, ["run"], config=TRASH, transport=immich.transport)

        assert result.code == 1
        assert result.err.startswith("error: deletions need ")
        assert deletions(immich) == []
