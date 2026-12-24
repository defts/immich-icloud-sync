import io
import subprocess
import sys
from collections.abc import Callable
from importlib.metadata import version
from pathlib import Path
from typing import Any

import httpx
import pytest

from immich_icloud_sync.cli import Terminal, icloud_session, main
from immich_icloud_sync.icloud.cloudkit import CloudKit
from immich_icloud_sync.icloud.model import Changes, Library, Photo, Role
from immich_icloud_sync.icloud.port import SignInNeeded
from immich_icloud_sync.state.store import StateStore
from immich_icloud_sync.sync.lock import one_at_a_time
from tests.fakes.cloudkit import personal_library
from tests.fakes.command import CONFIG, Person, Result, run_command
from tests.fakes.config import account
from tests.fakes.icloud import ALICE, FakeICloud, photo
from tests.fakes.immich import PERMISSIONS, AssetsStub, assets_server, server

BOB = Library("personal", "bob")
SHARED = Library("shared", "SharedSync-0000")
LIVE = (Role.ORIGINAL, Role.LIVE_VIDEO, Role.EDITED)
KEYS = {"secret-alice": "alice", "secret-bob": "bob"}


def dry_run(tmp_path: Path, config: str = CONFIG, **icloud: FakeICloud) -> Result:
    return run_command(
        tmp_path,
        ["run", "--dry-run"],
        icloud=icloud,
        transport=server(KEYS).transport,
        config=config,
    )


def test_a_dry_run_prints_the_plan_of_each_personal_library(tmp_path: Path) -> None:
    resumed, completed = photo(30, roles=LIVE), photo(7, roles=[Role.ORIGINAL, Role.EDITED])
    with StateStore.open(tmp_path / "data" / "state.db") as state:
        state.start_import(resumed.key, owner="alice")
        state.record_file(resumed.key, Role.LIVE_VIDEO, asset_id="a1", fingerprint="f")
        state.start_import(completed.key, owner="alice")
        state.record_file(completed.key, Role.ORIGINAL, asset_id="a2", fingerprint="f")
        state.finish_import(completed.key, at=resumed.taken_at)
    alice = FakeICloud(
        {
            ALICE: [photo(42, roles=LIVE, favorite=True), resumed, completed],
            SHARED: [photo(1, library=SHARED)],
        }
    )

    result = dry_run(tmp_path, alice=alice, bob=FakeICloud({BOB: []}))

    assert (result.code, result.err) == (0, "")
    assert result.out.splitlines() == [
        "Immich 3.4.2 at http://immich.test:2283",
        "",
        "alice, personal library: 1 to import, 1 to resume, 1 to complete, 15.5 MB to upload",
        "  import    2026-11-28 18:02  IMG_0042.HEIC  original, live video, edited  favourite",
        "  resume    2026-11-28 18:02  IMG_0030.HEIC  original, edited",
        "  complete  2026-11-28 18:02  IMG_0007.HEIC  edited",
        "",
        "alice, shared library: 1 skipped",
        "  skip      2026-11-28 18:02  IMG_0001.HEIC  not uploaded  "
        "put in the Shared Library by someone without an account here",
        "",
        "bob, personal library: nothing to do",
        "",
        "Dry run: nothing was changed.",
    ]


def test_a_dry_run_writes_nothing(tmp_path: Path) -> None:
    state_file = tmp_path / "data" / "state.db"

    dry_run(tmp_path, alice=FakeICloud({ALICE: [photo(1)]}))
    assert not state_file.parent.exists()

    StateStore.open(state_file).close()
    before = state_file.read_bytes()
    dry_run(tmp_path, alice=FakeICloud({ALICE: [photo(1)]}))
    assert state_file.read_bytes() == before


def test_hidden_photos_are_skipped_when_the_configuration_says_so(tmp_path: Path) -> None:
    config = CONFIG + '\n[hidden]\nmode = "skip"\n'

    result = dry_run(tmp_path, config, alice=FakeICloud({ALICE: [photo(1, hidden=True)]}))

    assert "alice, personal library: 1 skipped" in result.out


def test_an_account_without_an_icloud_session_fails_the_run(tmp_path: Path) -> None:
    result = dry_run(tmp_path, alice=FakeICloud({ALICE: []}))

    assert result.code == 1
    assert (
        "bob: not read, no iCloud session yet: sign in with `immich-icloud-sync auth bob`"
        in result.out.splitlines()
    )


def test_a_run_stops_before_planning_when_the_server_is_not_ready(tmp_path: Path) -> None:
    result = run_command(
        tmp_path,
        ["run", "--dry-run"],
        transport=server({"secret-alice": "alice"}).transport,
    )

    assert result.code == 1
    assert result.out == ""
    assert (
        result.err == "error: account bob: Immich answered 401 to GET /users/me: Invalid API key\n"
    )


def test_a_run_imports_tells_each_photo_and_sums_up(tmp_path: Path) -> None:
    immich = assets_server(KEYS)
    alice = FakeICloud({ALICE: [photo(42, roles=LIVE, favorite=True), photo(7)]})
    bob = FakeICloud({BOB: [photo(1, library=BOB)]})

    result = run_command(
        tmp_path, ["run"], icloud={"alice": alice, "bob": bob}, transport=immich.transport
    )

    assert (result.code, result.err) == (0, "")
    assert result.out.splitlines() == [
        "Immich 3.4.2 at http://immich.test:2283",
        "",
        "alice, personal library: 2 to import, 10.5 MB to upload",
        "  imported  2026-11-28 18:02  IMG_0042.HEIC  original, live video, edited",
        "  imported  2026-11-28 18:02  IMG_0007.HEIC  original",
        "bob, personal library: 1 to import, 3.0 MB to upload",
        "  imported  2026-11-28 18:02  IMG_0001.HEIC  original",
        "",
        "alice, personal library: 2 imported",
        "bob, personal library: 1 imported",
    ]
    assert len(immich.uploads) == 5
    assert list((tmp_path / "data" / "tmp").iterdir()) == []


def test_the_next_run_does_nothing(tmp_path: Path) -> None:
    immich = assets_server(KEYS)
    icloud = {"alice": FakeICloud({ALICE: [photo(1)]}), "bob": FakeICloud({BOB: []})}
    run_command(tmp_path, ["run"], icloud=icloud, transport=immich.transport)
    requests = len(immich.requests)

    result = run_command(tmp_path, ["run"], icloud=icloud, transport=immich.transport)

    assert result.code == 0
    assert "alice, personal library: nothing to do" in result.out.splitlines()
    assert [r.url.path for r in immich.requests[requests:]] == [
        "/api/server/version",
        "/api/users/me",
        "/api/api-keys/me",
        "/api/users/me",
        "/api/api-keys/me",
    ]


def test_a_full_run_reads_every_photo_again(tmp_path: Path) -> None:
    immich = assets_server(KEYS)
    alice = FakeICloud({ALICE: [photo(1)]})
    icloud = {"alice": alice, "bob": FakeICloud({BOB: []})}
    run_command(tmp_path, ["run"], icloud=icloud, transport=immich.transport)

    result = run_command(tmp_path, ["run", "--full"], icloud=icloud, transport=immich.transport)

    assert alice.reads == [(ALICE, None), (ALICE, None)]
    assert "alice, personal library: 1 up to date" in result.out.splitlines()


def test_a_run_with_an_account_it_cannot_read_fails(tmp_path: Path) -> None:
    immich = assets_server(KEYS)

    result = run_command(
        tmp_path, ["run"], icloud={"alice": FakeICloud({ALICE: []})}, transport=immich.transport
    )

    assert result.code == 1
    assert result.out.splitlines()[-1] == (
        "bob: not read, no iCloud session yet: sign in with `immich-icloud-sync auth bob`"
    )


def test_a_run_with_a_failed_photo_fails(tmp_path: Path) -> None:
    immich = assets_server(KEYS)
    immich.refused = {"IMG_0001.HEIC"}
    icloud = {"alice": FakeICloud({ALICE: [photo(1)]}), "bob": FakeICloud({BOB: []})}

    result = run_command(tmp_path, ["run"], icloud=icloud, transport=immich.transport)

    assert result.code == 1
    assert "alice, personal library: 0 imported, 1 failed, tried again at the next pass" in (
        result.out.splitlines()
    )


def test_a_run_clears_what_a_stopped_one_left(tmp_path: Path) -> None:
    leftover = tmp_path / "data" / "tmp" / "half.part"
    leftover.parent.mkdir(parents=True)
    leftover.write_bytes(b"half")
    icloud = {"alice": FakeICloud({ALICE: []}), "bob": FakeICloud({BOB: []})}

    run_command(tmp_path, ["run"], icloud=icloud, transport=assets_server(KEYS).transport)

    assert not leftover.exists()


def test_a_run_waits_for_no_other(tmp_path: Path) -> None:
    with one_at_a_time(tmp_path / "data"):
        result = run_command(tmp_path, ["run"], transport=assets_server(KEYS).transport)

    assert result.code == 1
    assert result.err == f"error: another pass is running on {tmp_path / 'data'}\n"


def test_a_run_stops_when_immich_goes_away(tmp_path: Path) -> None:
    immich = assets_server(KEYS)

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    immich.routes["POST", "/api/assets"] = down
    icloud = {"alice": FakeICloud({ALICE: [photo(1)]}), "bob": FakeICloud({BOB: []})}

    result = run_command(tmp_path, ["run"], icloud=icloud, transport=immich.transport)

    assert result.code == 1
    assert result.err == ("error: cannot reach Immich at http://immich.test:2283: refused\n")


def test_a_run_stopped_by_hand_says_the_next_one_resumes(tmp_path: Path) -> None:
    class Interrupted(FakeICloud):
        def download(self, photo: Photo, role: Role, into: Path) -> None:  # noqa: ARG002
            into.write_bytes(b"half")
            raise KeyboardInterrupt

    icloud = {"alice": Interrupted({ALICE: [photo(1)]}), "bob": FakeICloud({BOB: []})}

    result = run_command(tmp_path, ["run"], icloud=icloud, transport=assets_server(KEYS).transport)

    assert result.code == 130
    assert result.err == "error: stopped: the next pass resumes where this one stopped\n"
    assert list((tmp_path / "data" / "tmp").iterdir()) == []


def test_auth_signs_an_account_in_and_says_where_its_session_is(tmp_path: Path) -> None:
    person = Person(codes=["123456"])

    result = run_command(tmp_path, ["auth", "bob"], person=person)

    assert (result.code, result.err) == (0, "")
    session = tmp_path / "data" / "sessions" / "bob"
    assert person.signed_in == [("bob@example.com", session)]
    assert result.out == f"Signed in: the iCloud session of bob is kept in {session}.\n"


def test_auth_stopped_by_hand_says_the_session_is_as_it_was(tmp_path: Path) -> None:
    class Leaving(Person):
        def code(self) -> str:
            raise KeyboardInterrupt

    result = run_command(tmp_path, ["auth", "bob"], person=Leaving())

    assert (result.code, result.err) == (130, "error: stopped: the session is as it was\n")


def test_auth_of_an_unknown_account_is_refused(tmp_path: Path) -> None:
    result = run_command(tmp_path, ["auth", "carol"])

    assert result.code == 2
    assert result.err == "error: no account named carol in the configuration: alice, bob\n"


def test_a_failed_sign_in_is_explained(tmp_path: Path) -> None:
    result = run_command(tmp_path, ["auth", "alice"], person=Person(codes=["000000"]))

    assert result.code == 1
    assert result.err == "error: the code was refused 3 times\n"


def test_an_account_without_a_session_has_to_sign_in(tmp_path: Path) -> None:
    with pytest.raises(SignInNeeded, match="no iCloud session yet"):
        icloud_session(account("alice"), tmp_path)


def test_an_account_reads_icloud_through_its_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[tuple[str, Path]] = []

    def open_session(apple_id: str, directory: Path) -> CloudKit:
        opened.append((apple_id, directory))
        return CloudKit(personal_library())

    monkeypatch.setattr("immich_icloud_sync.cli.open_session", open_session)

    icloud = icloud_session(account("alice"), tmp_path)

    assert icloud.libraries() == [ALICE]
    assert opened == [("alice@example.com", tmp_path / "sessions" / "alice")]


def test_the_terminal_asks_for_the_password_without_showing_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[str] = []

    def answer(text: str) -> Callable[[str], str]:
        def prompt(question: str) -> str:
            asked.append(question)
            return text

        return prompt

    monkeypatch.setattr("getpass.getpass", answer("secret"))
    monkeypatch.setattr("builtins.input", answer("123 456"))
    out = io.StringIO()
    terminal = Terminal(out)

    assert terminal.password("alice@example.com") == "secret"
    assert terminal.code() == "123 456"
    terminal.tell("Apple sent a code.")
    assert asked == ["Apple password of alice@example.com (not stored): ", "Two-factor code: "]
    assert out.getvalue() == "Apple sent a code.\n"


def test_an_unreadable_state_is_reported(tmp_path: Path) -> None:
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "state.db").write_text("not a database" * 10)

    result = dry_run(tmp_path, alice=FakeICloud({ALICE: []}))

    assert result.code == 1
    assert result.err.startswith("error: ")
    assert result.err.endswith("state.db: file is not a database\n")


def test_check_prints_the_configuration_and_the_server(tmp_path: Path) -> None:
    result = run_command(tmp_path, ["check"], transport=server(KEYS).transport)

    assert (result.code, result.err) == (0, "")
    assert result.out.splitlines() == [
        f"Configuration {tmp_path / 'config.toml'}",
        f"  data_dir                       {tmp_path / 'data'}",
        "  immich.url                     http://immich.test:2283",
        "  import.since                   every photo",
        "  import.videos                  yes",
        "  import.live_photo_videos       yes",
        "  import.edited_versions         yes",
        "  hidden.mode                    lock",
        "  deletions.mode                 off",
        "  deletions.window_days          30",
        "  deletions.brake                200",
        "  deletions.personal_delay       15m",
        "  shared_library.enabled         yes",
        "  shared_library.target          none",
        "  shared_library.fallback_owner  none",
        "  schedule.interval              15m",
        "  schedule.full_scan             Sun 03:30",
        "  api.listen                     127.0.0.1:8787",
        "  api.token                      none",
        "  api.sign_in_token              none",
        "  account alice: Apple ID alice@example.com, "
        "Immich API key from environment variable KEY_ALICE",
        f"  account bob: Apple ID bob@example.com, Immich API key from file {tmp_path / 'bob.key'}",
        "",
        "Immich 3.4.2 at http://immich.test:2283",
        "  account alice: Immich user alice@example.com",
        "  account bob: Immich user bob@example.com",
        "",
        "Ready.",
    ]


def test_check_says_what_is_left_out_and_who_owns_a_camera(tmp_path: Path) -> None:
    config = CONFIG + "\n[import]\nlive_photo_videos = false\nedited_versions = false\n"
    config += '[[owner_rule]]\nmake = "Canon"\nowner = "bob"\n'

    result = run_command(tmp_path, ["check"], config=config, transport=server(KEYS).transport)

    assert "  import.edited_versions         no" in result.out.splitlines()
    assert "  owner_rule: Canon (any model) to bob" in result.out.splitlines()


def test_a_run_leaves_out_what_the_configuration_says(tmp_path: Path) -> None:
    config = CONFIG + "\n[import]\nvideos = false\nlive_photo_videos = false\n"
    config += "edited_versions = false\n"
    immich = assets_server(KEYS)
    alice = FakeICloud({ALICE: [photo(1, roles=LIVE), photo(2, video=True)]})
    icloud = {"alice": alice, "bob": FakeICloud({BOB: []})}

    run_command(tmp_path, ["run"], config=config, icloud=icloud, transport=immich.transport)

    assert [upload["file"] for upload in immich.uploads] == ["IMG_0001.HEIC"]


def test_check_says_where_shared_photos_go(tmp_path: Path) -> None:
    config = CONFIG + '\n[shared_library]\ntarget = "album:Family"\n'
    immich = assets_server(KEYS)
    immich.routes["GET", "/api/api-keys/me"] = httpx.Response(200, json={"permissions": ["all"]})
    family = httpx.Response(200, json=[{"id": "album-1", "albumName": "Family"}])
    immich.routes["GET", "/api/albums"] = family

    result = run_command(tmp_path, ["check"], config=config, transport=immich.transport)

    assert (result.code, result.err) == (0, "")
    assert "  shared photos go to album:Family, seen by every account" in result.out.splitlines()


def test_check_lists_every_problem_of_the_server(tmp_path: Path) -> None:
    result = run_command(tmp_path, ["check"], transport=server({}).transport)

    assert result.code == 1
    assert result.err.splitlines() == [
        "error: account alice: Immich answered 401 to GET /users/me: Invalid API key",
        "error: account bob: Immich answered 401 to GET /users/me: Invalid API key",
    ]


def test_an_invalid_configuration_is_explained(tmp_path: Path) -> None:
    result = run_command(tmp_path, ["check"], config=CONFIG.replace("apple_id", "apple"))

    assert result.code == 2
    assert result.err.splitlines() == [
        f"error: {tmp_path / 'config.toml'}: invalid configuration",
        '  account "alice": apple_id is missing',
        '  account "alice": apple is an unknown setting',
        '  account "bob": apple_id is missing',
        '  account "bob": apple is an unknown setting',
    ]


def test_the_configuration_can_come_from_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "config.toml"
    path.write_text(CONFIG.replace("http://immich.test:2283", "http://127.0.0.1:9"))
    (tmp_path / "bob.key").write_text("secret-bob")
    monkeypatch.setenv("IMMICH_ICLOUD_SYNC_CONFIG", str(path))
    monkeypatch.setenv("KEY_ALICE", "secret-alice")

    assert main(["check"]) == 1
    assert "error: cannot reach Immich at http://127.0.0.1:9" in capsys.readouterr().err


def test_a_configuration_is_needed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("IMMICH_ICLOUD_SYNC_CONFIG", raising=False)

    assert main(["check"]) == 2
    assert capsys.readouterr().err == (
        "error: no configuration: pass --config or set IMMICH_ICLOUD_SYNC_CONFIG\n"
    )


def test_the_version_is_printed(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        main(["--version"])

    assert stopped.value.code == 0
    assert capsys.readouterr().out == f"immich-icloud-sync {version('immich-icloud-sync')}\n"


def test_the_package_runs_as_a_module() -> None:
    finished = subprocess.run(
        [sys.executable, "-m", "immich_icloud_sync", "--version"],
        capture_output=True,
        text=True,
        check=True,
    )

    assert finished.stdout == f"immich-icloud-sync {version('immich-icloud-sync')}\n"


READING = [*PERMISSIONS, "asset.read"]


def held(
    photo_: Photo, role: Role = Role.ORIGINAL, *, name: str | None = None, owner: str = "alice"
) -> dict[str, Any]:
    """An asset as a search lists it, the file of `photo_` another tool uploaded as `name`."""
    resource = photo_.resource(role)
    return {
        "id": f"held-{name or resource.filename}",
        "ownerId": f"id-{owner}",
        "originalFileName": name or resource.filename,
        "fileCreatedAt": photo_.taken_at.isoformat(),
        "exifInfo": {"fileSizeInByte": resource.size},
        "visibility": "hidden" if role is Role.LIVE_VIDEO else "timeline",
    }


def reconciled() -> tuple[AssetsStub, dict[str, FakeICloud]]:
    """Alice's Live Photo, a favourite, is in Immich but its edit, her photo 2 is not; Bob's
    photo 3 is in Alice's account, and Alice has an asset of her own."""
    live, kept = photo(1, roles=LIVE, favorite=True), photo(3, library=BOB)
    immich = assets_server(KEYS, READING)
    immich.held["secret-alice"] = [
        held(live),
        held(live, Role.LIVE_VIDEO, name="IMG_0001_HEVC.MOV"),
        held(kept),
        held(photo(9), name="scan.jpg"),
    ]
    icloud = {
        "alice": FakeICloud({ALICE: [live, photo(2, taken="2026-11-20T08:00:00+01:00")]}),
        "bob": FakeICloud({BOB: [kept]}),
    }
    return immich, icloud


def test_reconcile_tells_what_immich_lacks_and_changes_nothing(tmp_path: Path) -> None:
    immich, icloud = reconciled()

    result = run_command(tmp_path, ["reconcile"], icloud=icloud, transport=immich.transport)

    assert (result.code, result.err) == (0, "")
    assert result.out.splitlines() == [
        "Immich 3.4.2 at http://immich.test:2283",
        "",
        "alice, personal library read: 2 in iCloud",
        "bob, personal library read: 1 in iCloud",
        "",
        "alice, personal library: 2 in iCloud, 1 in Immich, 1 without every file, 1 missing",
        "  missing   2026-11-20 08:00  IMG_0002.HEIC  original  for alice",
        "  partial   2026-11-28 18:02  IMG_0001.HEIC  edited    added by a pass once adopted",
        "",
        "bob, personal library: 1 in iCloud, 1 in Immich, "
        "1 held by another account than a pass would choose, 0 missing",
        "  owner     2026-11-28 18:02  IMG_0003.HEIC  held by alice  a pass would choose bob",
        "",
        "In Immich without a photo in iCloud: alice 1",
        "Nothing was downloaded, and nothing changed.",
    ]
    assert (immich.uploads, immich.updates) == ([], [])
    with StateStore.open(tmp_path / "data" / "state.db") as state:
        assert state.all_imports() == {}


def test_after_adopting_a_run_adds_only_what_immich_lacks(tmp_path: Path) -> None:
    immich, icloud = reconciled()

    adopted = run_command(
        tmp_path, ["reconcile", "--adopt"], icloud=icloud, transport=immich.transport
    )
    result = run_command(tmp_path, ["run"], icloud=icloud, transport=immich.transport)

    assert adopted.out.splitlines()[-1] == (
        "Adopted: 2. Passes follow them from now on, without a copy."
    )
    assert "bob, personal library: 1 up to date" in result.out.splitlines()
    assert [upload["file"] for upload in immich.uploads] == ["IMG_E0001.HEIC", "IMG_0002.HEIC"]
    assert immich.stacks == [["asset-IMG_E0001.HEIC", "held-IMG_0001.HEIC"]]
    assert {"ids": ["held-IMG_0001.HEIC"], "isFavorite": True} in immich.updates


def test_a_photo_a_partner_shows_in_the_timeline_is_held_by_the_partner(tmp_path: Path) -> None:
    immich = assets_server(KEYS, READING)
    taken = photo(1)
    shared = held(taken, owner="bob")
    immich.held = {"secret-alice": [shared], "secret-bob": [shared]}  # as the search lists it
    icloud = {"alice": FakeICloud({ALICE: [taken]}), "bob": FakeICloud({BOB: []})}

    run_command(tmp_path, ["reconcile", "--adopt"], icloud=icloud, transport=immich.transport)

    with StateStore.open(tmp_path / "data" / "state.db") as state:
        assert [record.owner for record in state.all_imports().values()] == ["bob"]


def test_reconcile_lists_the_photos_deleted_in_immich_after_their_import(tmp_path: Path) -> None:
    immich, icloud = reconciled()
    run_command(tmp_path, ["run"], icloud=icloud, transport=immich.transport)  # imports photo 2

    result = run_command(tmp_path, ["reconcile"], icloud=icloud, transport=immich.transport)

    lines = result.out.splitlines()  # the search does not list photo 2: deleted in Immich since
    assert lines[5:8] == [
        "alice, personal library: 2 in iCloud, 1 in Immich, 1 without every file, "
        "1 deleted in Immich, 0 missing",
        "  partial   2026-11-28 18:02  IMG_0001.HEIC  edited       added by a pass once adopted",
        "  deleted   2026-11-20 08:00  IMG_0002.HEIC  from Immich  a pass leaves it out",
    ]


def test_reconcile_tells_the_records_it_cannot_read(tmp_path: Path) -> None:
    class Unreadable(FakeICloud):
        def changes(self, library: Library, cursor: str | None) -> Changes:
            found = super().changes(library, cursor)
            return Changes(found.photos, found.cursor, ("R9: no resOriginal in its master",))

    immich, icloud = reconciled()
    icloud["bob"] = Unreadable({BOB: [photo(3, library=BOB)]})

    result = run_command(tmp_path, ["reconcile"], icloud=icloud, transport=immich.transport)

    assert result.out.splitlines()[3:5] == [
        "bob, personal library read: 1 in iCloud",
        "  unreadable: R9: no resOriginal in its master",
    ]


def test_adopted_shared_photos_count_as_published(tmp_path: Path) -> None:
    config = CONFIG + '\n[shared_library]\ntarget = "album:Family"\n'
    immich = assets_server(KEYS, ["all"])
    immich.routes["GET", "/api/albums"] = httpx.Response(
        200, json=[{"id": "album-1", "albumName": "Family"}]
    )
    shared = photo(1, library=SHARED)
    immich.held["secret-alice"] = [held(shared)]
    icloud = {
        "alice": FakeICloud({ALICE: [], SHARED: [shared]}),
        "bob": FakeICloud({BOB: [], SHARED: [shared]}),
    }

    run_command(
        tmp_path, ["reconcile", "--adopt"], config=config, icloud=icloud, transport=immich.transport
    )
    run_command(tmp_path, ["run"], config=config, icloud=icloud, transport=immich.transport)

    assert (immich.uploads, immich.published) == ([], [])


def test_reconcile_needs_keys_that_read_assets(tmp_path: Path) -> None:
    immich, icloud = reconciled()
    immich.routes["GET", "/api/api-keys/me"] = httpx.Response(
        200, json={"permissions": PERMISSIONS}
    )

    result = run_command(tmp_path, ["reconcile"], icloud=icloud, transport=immich.transport)

    assert result.code == 1
    assert result.err.splitlines() == [
        "error: account alice: its API key lacks asset.read",
        "error: account bob: its API key lacks asset.read",
    ]


def test_reconcile_with_an_account_it_cannot_read_fails(tmp_path: Path) -> None:
    immich, icloud = reconciled()
    del icloud["bob"]

    result = run_command(tmp_path, ["reconcile"], icloud=icloud, transport=immich.transport)

    assert result.code == 1
    assert result.out.splitlines()[-2] == (
        "bob: not read, no iCloud session yet: sign in with `immich-icloud-sync auth bob`"
    )
