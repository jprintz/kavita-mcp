"""Uploaded images: their names, and what their bytes say they are."""

import re
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path

from kavita_mcp.errors import KavitaMcpError

CHUNK = 1024 * 1024


@dataclass(frozen=True)
class ImageFile:
    """An uploaded image a build can read: its size, and its bytes in chunks."""

    size: int
    chunks: Callable[[], AbstractContextManager[Iterator[bytes]]]

    @classmethod
    def from_path(cls, path: Path) -> "ImageFile":
        @contextmanager
        def chunks():
            with path.open("rb") as f:
                yield iter(lambda: f.read(CHUNK), b"")

        return cls(size=path.stat().st_size, chunks=chunks)


# A bare file name: what markdown refers to as ![alt](name) or ![alt](images/name).
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
EXT_MIME = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "webp": "image/webp",
}


class InvalidImage(KavitaMcpError):
    pass


def check_name(name: str) -> str:
    """The image's MIME type from its name; raises for a name markdown can't use."""
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if not NAME_RE.match(name) or ".." in name or ext not in EXT_MIME:
        raise InvalidImage(
            f"Not a usable image name: {name!r}. Use letters, digits, '.', '-' and '_' "
            "(up to 100 characters), ending in .png, .jpg, .jpeg, .gif or .webp"
        )
    return EXT_MIME[ext]


def sniff(head: bytes) -> str | None:
    """The MIME type the first bytes of an image show, or None."""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return None


def check_content(name: str, head: bytes) -> None:
    """Raises unless the bytes are the kind of image the name says."""
    expected = check_name(name)
    found = sniff(head)
    if found is None:
        raise InvalidImage(
            f"{name} is not a PNG, JPEG, GIF or WebP image (its first bytes are none of "
            "those): check that the data is the base64 of the image file"
        )
    if found != expected:
        raise InvalidImage(f"{name} is a {found} image: give it a matching extension")
