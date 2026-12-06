import pytest

from immich_icloud_sync.config.model import OwnerRule
from immich_icloud_sync.icloud.model import Camera, Library
from immich_icloud_sync.rules.owners import NoOwner, Owners
from tests.fakes.icloud import photo

SHARED = Library("shared", "SharedSync-0000")
CANON = Camera("Canon", "EOS R6")
RULES = (
    OwnerRule(make="Canon", model="EOS R6", owner="bob"),
    OwnerRule(make="GoPro", owner="alice"),
)


def owners(fallback: str | None = None, *, complete: bool = True) -> Owners:
    return Owners(
        contributors={"_alice": "alice", "_bob": "bob"},
        rules=RULES,
        fallback=fallback,
        complete=complete,
    )


def test_a_shared_photo_belongs_to_its_contributor() -> None:
    assert owners().of(photo(1, library=SHARED, contributor="_bob")) == "bob"


def test_a_camera_rule_comes_before_the_contributor() -> None:
    assert owners().of(photo(1, library=SHARED, contributor="_alice", camera=CANON)) == "bob"


@pytest.mark.parametrize(
    ("camera", "owner"),
    [
        (Camera("GoPro", "HERO12 Black"), "alice"),
        (Camera("gopro"), "alice"),
        (Camera("Canon", "EOS R5"), "bob"),
        (Camera("Canon"), "bob"),
    ],
)
def test_a_rule_matches_a_make_and_its_model_when_it_names_one(camera: Camera, owner: str) -> None:
    assert owners().of(photo(1, library=SHARED, contributor="_bob", camera=camera)) == owner


def test_a_participant_without_an_account_goes_to_the_fallback_owner() -> None:
    assert owners("alice").of(photo(1, library=SHARED, contributor="_carol")) == "alice"


def test_without_a_fallback_a_participant_without_an_account_is_skipped() -> None:
    decided = owners().of(photo(1, library=SHARED, contributor="_carol"))

    assert decided == NoOwner("put in the Shared Library by someone without an account here")


def test_a_photo_without_a_known_contributor_waits_while_an_account_is_unknown() -> None:
    decided = owners("alice", complete=False).of(photo(1, library=SHARED, contributor="_carol"))

    assert decided == NoOwner("its contributor is not known yet", retry=True)


def test_a_camera_rule_decides_even_while_an_account_is_unknown() -> None:
    decided = owners(complete=False).of(
        photo(1, library=SHARED, contributor="_carol", camera=CANON)
    )

    assert decided == "bob"
