"""Design §8.5: deletions are bounded.

Only photos imported within `window_days` are trashed; more than `brake` deletions in a day wait
until someone accepts them; a deletion from a personal library waits `personal_delay`, the time for
a photo moved to the Shared Library to show up there. The rule's own tests cover each guard; these
go through the command, as a user meets them.
"""

from pathlib import Path

from tests.fakes.command import run_command
from tests.fakes.icloud import ALICE, FakeICloud, photo
from tests.invariants.deleting import BOB, TRASH, deletions, members, shared, trash_server


def test_more_deletions_than_the_brake_wait_for_someone_to_accept_them(tmp_path: Path) -> None:
    immich = trash_server()
    icloud = members(shared(1), shared(2), shared(3))
    run_command(tmp_path, ["run"], config=TRASH, icloud=icloud, transport=immich.transport)
    for number in (1, 2, 3):
        icloud["alice"].delete(shared(number))

    held = run_command(tmp_path, ["run"], config=TRASH, icloud=icloud, transport=immich.transport)
    run_command(tmp_path, ["accept-deletions"], config=TRASH)
    released = run_command(
        tmp_path, ["run"], config=TRASH, icloud=icloud, transport=immich.transport
    )

    assert "Deletions are held by the brake" in held.out
    assert "3 deletions held by the brake" in held.out
    assert [len(body["ids"]) for body in deletions(immich)] == [1, 1, 1]
    assert "3 trashed" in released.out


def test_a_deletion_from_a_personal_library_waits(tmp_path: Path) -> None:
    immich = trash_server()
    alice = FakeICloud({ALICE: [photo(1)]})
    icloud = {"alice": alice, "bob": FakeICloud({BOB: []})}
    run_command(tmp_path, ["run"], config=TRASH, icloud=icloud, transport=immich.transport)
    alice.delete(photo(1))

    run_command(tmp_path, ["run"], config=TRASH, icloud=icloud, transport=immich.transport)
    accepted = run_command(tmp_path, ["accept-deletions"], config=TRASH)

    assert deletions(immich) == []
    assert accepted.out.startswith("0 deletions accepted")  # the delay is not the brake's
