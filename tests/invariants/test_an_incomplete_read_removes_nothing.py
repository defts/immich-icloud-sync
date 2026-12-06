"""Design §8.3: an incomplete read removes nothing.

With an expired session or a failed query, the pass still imports, but trashes nothing. A removal
never follows from an absence (F17): a favourite is removed, or a photo trashed, only when its own
record says so, and a trashing waits for a pass that read every account.
"""

from pathlib import Path

from tests.fakes.command import run_command
from tests.invariants.deleting import TRASH, deletions, members, shared, trash_server


def test_a_pass_that_could_not_read_an_account_trashes_nothing(tmp_path: Path) -> None:
    immich = trash_server()
    icloud = members(shared(1))
    run_command(tmp_path, ["run"], config=TRASH, icloud=icloud, transport=immich.transport)
    icloud["alice"].delete(shared(1))
    del icloud["bob"]  # its session expired

    result = run_command(tmp_path, ["run"], config=TRASH, icloud=icloud, transport=immich.transport)

    assert result.code == 1
    assert deletions(immich) == []


def test_a_photo_missing_from_a_read_is_not_deleted(tmp_path: Path) -> None:
    immich = trash_server()
    icloud = members(shared(1), shared(2))
    run_command(
        tmp_path, ["run", "--full"], config=TRASH, icloud=icloud, transport=immich.transport
    )
    icloud["alice"].vanish(shared(1))

    run_command(
        tmp_path, ["run", "--full"], config=TRASH, icloud=icloud, transport=immich.transport
    )

    assert deletions(immich) == []
