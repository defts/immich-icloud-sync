import base64
import hashlib

import pytest

from immich_icloud_sync.icloud.fingerprint import Fingerprint
from tests.fakes.fingerprint import fingerprint_of

# Computed once, with the formula that matched real iCloud files (design F12).
EMPTY = "AW2cWT2PxzWixMKuuNMTHJ8CJ3sH"
ABC = "AYnnoj1r4lMYTs3JP/g7mjGaDCgO"


@pytest.mark.parametrize(("data", "expected"), [(b"", EMPTY), (b"abc", ABC)])
def test_a_file_has_the_fingerprint_icloud_gives_it(data: bytes, expected: str) -> None:
    assert fingerprint_of(data) == expected


def test_the_fingerprint_is_a_marker_byte_and_a_salted_sha1() -> None:
    raw = base64.b64decode(fingerprint_of(b"abc"))

    assert raw[0] == 1
    assert len(raw) == 1 + hashlib.sha1(usedforsecurity=False).digest_size


def test_a_file_read_in_pieces_has_the_same_fingerprint() -> None:
    running = Fingerprint()
    for piece in (b"a", b"", b"bc"):
        running.update(piece)

    assert running.value() == ABC
    assert running.size == 3


def test_reading_the_value_does_not_end_the_computation() -> None:
    running = Fingerprint()
    running.update(b"ab")
    running.value()
    running.update(b"c")

    assert running.value() == ABC
