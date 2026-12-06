"""The iCloud fingerprint of some bytes, in one call."""

from immich_icloud_sync.icloud.fingerprint import Fingerprint


def fingerprint_of(data: bytes) -> str:
    running = Fingerprint()
    running.update(data)
    return running.value()
