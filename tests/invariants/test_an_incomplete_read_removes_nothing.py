"""Design §8.3: an incomplete read removes nothing.

With an expired session or a failed query, the pass still imports, and trashes only in the
libraries it read in full: a deletion in a library it could not read waits for a pass that does.
A removal never follows from an absence (F17): a favourite is removed, or a photo trashed, only
when its own record says so.
"""

from pathlib import Path

from tests.fakes.command import run_command
from tests.fakes.icloud import ALICE, FakeICloud
from tests.invariants.deleting import BOB, SHARED, TRASH, deletions, members, shared, trash_server


def test_a_deletion_waits_while_its_library_cannot_be_read(tmp_path: Path) -> None:
    immich = trash_server()
    photos = [shared(n) for n in (1, 2, 3)]
    bob = FakeICloud({BOB: [], SHARED: photos}, contributor="_bob")  # only Bob sees it
    icloud = {"alice": FakeICloud({ALICE: []}, contributor="_alice"), "bob": bob}

    def run() -> None:
        run_command(tmp_path, ["run"], config=TRASH, icloud=icloud, transport=immich.transport)

    run()
    for photo in photos:
        bob.delete(photo)
    run()  # more than the brake: held
    run_command(tmp_path, ["accept-deletions"], config=TRASH)
    del icloud["bob"]  # his session expired: the Shared Library cannot be read
    run()
    nothing = deletions(immich)
    icloud["bob"] = bob
    run()

    assert nothing == []
    assert [len(body["ids"]) for body in deletions(immich)] == [1, 1, 1]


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
