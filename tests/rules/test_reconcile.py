from dataclasses import replace
from datetime import timedelta

from immich_icloud_sync.icloud.model import Library, Photo, Role
from immich_icloud_sync.immich.models import Asset, Visibility
from immich_icloud_sync.rules.imports import Action, PlannedImport, Skipped
from immich_icloud_sync.rules.reconcile import Found, Missing, reconcile
from tests.fakes.icloud import photo

SHARED = Library("shared", "SharedSync-0000")
LIVE = (Role.ORIGINAL, Role.LIVE_VIDEO, Role.EDITED)


def new(photo_: Photo, owner: str = "alice") -> PlannedImport:
    """What a pass would do with `photo_` were it new: import it for `owner`."""
    return PlannedImport(Action.IMPORT, photo_, owner, tuple(sorted(photo_.roles)))


def asset(
    photo_: Photo, role: Role, *, name: str | None = None, size: int | None = None, hours: int = 0
) -> Asset:
    """The asset another tool made of a file of `photo_`, named `name` if it renamed it."""
    resource = photo_.resource(role)
    return Asset(
        id=f"{name or resource.filename}@{photo_.key.record}",
        filename=name or resource.filename,
        size=resource.size if size is None else size,
        taken_at=photo_.taken_at + timedelta(hours=hours),
        visibility=Visibility.HIDDEN if role is Role.LIVE_VIDEO else Visibility.TIMELINE,
    )


def test_a_photo_whose_files_immich_holds_is_found_with_each_of_them() -> None:
    live = photo(1, roles=LIVE)
    held = [asset(live, role) for role in LIVE]

    result = reconcile([new(live)], {"alice": held})

    assert result.found == (
        Found(live, "alice", {role: f"{live.resource(role).filename}@R0001" for role in LIVE}),
    )
    assert (result.missing, result.extra) == ((), {})


def test_names_another_tool_gave_still_match() -> None:
    live = photo(1, roles=LIVE)
    held = [
        asset(live, Role.ORIGINAL),
        asset(live, Role.LIVE_VIDEO, name="IMG_0001_HEVC.MOV"),
        asset(live, Role.EDITED, name="IMG_0001-adjusted.HEIC"),
    ]

    [found] = reconcile([new(live)], {"alice": held}).found

    assert set(found.files) == set(LIVE)


def test_names_without_their_accents_and_symbols_still_match() -> None:
    """As icloudpd keeps them (F25): `Crème™ brûlée.jpg` becomes `Creme brulee_QWJj.JPG`."""
    [original] = photo(1).resources
    renamed = replace(photo(1), resources=(replace(original, filename="Crème™ brûlée.jpg"),))
    held = asset(renamed, Role.ORIGINAL, name="Creme brulee_QWJjZGV.JPG")

    assert reconcile([new(renamed)], {"alice": [held]}).missing == ()


def test_a_file_of_another_size_or_name_is_another_file() -> None:
    first = photo(1)
    held = [asset(first, Role.ORIGINAL, size=1), asset(first, Role.ORIGINAL, name="DSC_0001.JPG")]

    result = reconcile([new(first)], {"alice": held})

    assert result.missing == (Missing(first, "alice"),)
    assert result.extra == {"alice": 2}


def test_a_photo_held_by_another_account_is_found_there() -> None:
    shared = photo(1, library=SHARED)

    [found] = reconcile([new(shared)], {"alice": [], "bob": [asset(shared, Role.ORIGINAL)]}).found

    assert (found.owner, found.expected) == ("bob", "alice")


def test_the_expected_account_and_then_the_closest_date_win() -> None:
    first = photo(1)
    far, near = asset(first, Role.ORIGINAL, hours=5), asset(first, Role.ORIGINAL, hours=1)
    near = Asset("near", near.filename, near.size, near.taken_at, near.visibility)
    assets = {"alice": [far, near], "bob": [asset(first, Role.ORIGINAL)]}

    [found] = reconcile([new(first)], assets).found

    assert found.files[Role.ORIGINAL] == "near"


def test_the_other_files_of_a_photo_count_in_its_owner_account_only() -> None:
    live = photo(1, roles=LIVE)
    assets = {
        "alice": [asset(live, Role.ORIGINAL)],
        "bob": [asset(live, Role.EDITED), asset(live, Role.LIVE_VIDEO)],
    }

    [found] = reconcile([new(live)], assets).found

    assert set(found.files) == {Role.ORIGINAL}


def test_an_asset_immich_has_not_sized_yet_matches_by_name() -> None:
    first = photo(1)
    unsized = asset(first, Role.ORIGINAL)
    unsized = Asset(unsized.id, unsized.filename, None, unsized.taken_at, unsized.visibility)

    assert reconcile([new(first)], {"alice": [unsized]}).missing == ()


def test_a_photo_deleted_in_immich_is_found_in_its_trash() -> None:
    first = photo(1)
    trashed = replace(asset(first, Role.ORIGINAL), trashed=True)

    [found] = reconcile([new(first)], {"alice": [trashed]}).found

    assert found.trashed


def test_photos_immich_lacks_are_missing_the_newest_first_with_what_a_pass_would_do() -> None:
    old, new_one = photo(1, taken="2020-01-01T10:00:00+00:00"), photo(2)

    result = reconcile([Skipped(old, "hidden"), new(new_one)], {"alice": []})

    assert result.missing == (Missing(new_one, "alice"), Missing(old, None, "hidden"))


def test_a_photo_a_pass_would_leave_out_is_found_in_any_account() -> None:
    hidden = photo(1, hidden=True)

    [found] = reconcile([Skipped(hidden, "hidden")], {"bob": [asset(hidden, Role.ORIGINAL)]}).found

    assert (found.owner, found.expected) == ("bob", None)


def test_photos_duplicated_in_photos_share_one_asset() -> None:
    """Several photos can have one original (F19)."""
    first = photo(1)
    twin = Photo(**{**first.__dict__, "key": photo(2).key})

    result = reconcile([new(first), new(twin)], {"alice": [asset(first, Role.ORIGINAL)]})

    assert len(result.found) == 2
    assert result.extra == {}
