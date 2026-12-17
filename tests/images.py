"""Real image files for tests: PNGs of any size, built with zlib."""

import os
import struct
import zlib


def png(width: int = 4, height: int = 3, *, noise: bool = False) -> bytes:
    """A valid RGB PNG. noise: random pixels, so it barely compresses (a big file)."""
    row = 3 * width
    raw = b"".join(
        b"\x00" + (os.urandom(row) if noise else bytes([y % 256]) * row) for y in range(height)
    )

    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(raw, 1))
        + chunk(b"IEND", b"")
    )


# The smallest valid JPEG header bytes are enough for sniffing tests.
JPEG_HEAD = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00"
