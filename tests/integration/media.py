"""Small media files, each one unique so that Immich never takes it for one it already holds."""

import struct
import zlib
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

type Media = Callable[[Path, str], Path]

CLIP = Path(__file__).with_name("clip.mp4")  # one 16x16 frame of H.264


def image(directory: Path, name: str) -> Path:
    """An 8x8 PNG, made unique by a text chunk."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(kind + data)
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", crc)

    header = struct.pack(">IIBBBBB", 8, 8, 8, 0, 0, 0, 0)  # 8x8, 8-bit greyscale
    rows = b"".join(b"\x00" + bytes(range(0, 256, 32)) for _ in range(8))
    data = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"tEXt", b"Comment\x00" + uuid4().bytes.hex().encode())
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )
    return _write(directory / name, data)


def video(directory: Path, name: str) -> Path:
    """The clip, made unique by a trailing `free` box."""
    nonce = uuid4().bytes
    data = CLIP.read_bytes() + struct.pack(">I", 8 + len(nonce)) + b"free" + nonce
    return _write(directory / name, data)


def _write(path: Path, data: bytes) -> Path:
    path.write_bytes(data)
    return path
