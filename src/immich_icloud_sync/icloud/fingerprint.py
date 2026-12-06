"""iCloud's fingerprint of a file, to check a download before it is uploaded (design F12).

It is the byte 0x01 followed by the SHA-1 of a fixed salt and then the file, in base64.
"""

import base64
import hashlib

SALT = b"com.apple.XattrObjectSalt\x00com.apple.DataObjectSalt\x00"
MARKER = b"\x01"


class Fingerprint:
    """The fingerprint of a file, computed while it streams past."""

    def __init__(self) -> None:
        self._sha1 = hashlib.sha1(SALT, usedforsecurity=False)
        self.size = 0

    def update(self, chunk: bytes) -> None:
        self._sha1.update(chunk)
        self.size += len(chunk)

    def value(self) -> str:
        return base64.b64encode(MARKER + self._sha1.digest()).decode("ascii")
