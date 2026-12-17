"""Each report's source: its markdown and images, kept next to the library.

An agent can pass only so much in one tool call (a client may cap a call at
64 KB), so files arrive in parts through upload_part: base64 text, in any order,
each part a file of its own until the last one arrives and the whole file is
decoded, checked and put in place. Everything lives in File Browser, so an
upload survives a restart of kavita-mcp and costs no memory while it waits:

    <sources>/<slug>/source.md               the markdown of the published book
    <sources>/<slug>/draft.md                uploaded markdown, until add_document uses it
    <sources>/<slug>/images/<name>           uploaded images, shared by draft and book
    <sources>/<slug>/parts/<file>/<n>-of-<m> parts on their way
    <sources>/<slug>/parts/<file>/sha256-<hex>  the checksum the whole file must have

<sources> is outside the folders Kavita reads, so Kavita never sees any of it.
"""

import asyncio
import base64
import binascii
import hashlib
import re
import tempfile
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from kavita_mcp.errors import KavitaMcpError
from kavita_mcp.filebrowser import FileBrowserClient
from kavita_mcp.images import ImageFile, check_content, check_name

MARKDOWN = "document.md"
MAX_PARTS = 100_000
PART_RE = re.compile(r"^(\d{5,6})-of-(\d{5,6})$")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
B64_RE = re.compile(r"^[A-Za-z0-9+/=]*$")
LIST_MISSING = 20


class UploadError(KavitaMcpError, ValueError):
    pass


@dataclass(frozen=True)
class Caps:
    max_part_bytes: int
    max_image_bytes: int
    max_markdown_bytes: int


def _part_name(part: int, parts: int) -> str:
    return f"{part:05d}-of-{parts:05d}"


def _ranges(numbers: list[int]) -> str:
    """[1, 2, 3, 7] -> "1-3, 7"."""
    out, start, prev = [], None, None
    for n in sorted(numbers):
        if start is None:
            start = prev = n
        elif n == prev + 1:
            prev = n
        else:
            out.append(f"{start}-{prev}" if start != prev else f"{start}")
            start = prev = n
    if start is not None:
        out.append(f"{start}-{prev}" if start != prev else f"{start}")
    return ", ".join(out)


class Sources:
    def __init__(self, files: FileBrowserClient, root: str, caps: Caps):
        self._files = files
        self._root = root.rstrip("/")
        self._caps = caps
        self._locks: defaultdict[tuple[str, str], asyncio.Lock] = defaultdict(asyncio.Lock)

    def dir(self, slug: str) -> str:
        return f"{self._root}/{slug}/"

    def source_path(self, slug: str) -> str:
        return f"{self.dir(slug)}source.md"

    def draft_path(self, slug: str) -> str:
        return f"{self.dir(slug)}draft.md"

    def image_path(self, slug: str, name: str) -> str:
        return f"{self.dir(slug)}images/{name}"

    def _parts_dir(self, slug: str, file: str) -> str:
        return f"{self.dir(slug)}parts/{file}/"

    # -- uploading -------------------------------------------------------------

    async def put_part(
        self, slug: str, file: str, part: int, parts: int, data: str, sha256: str | None
    ) -> dict:
        if file != MARKDOWN:
            check_name(file)
        if not 1 <= parts <= MAX_PARTS:
            raise UploadError(f"parts must be 1 to {MAX_PARTS}")
        if not 1 <= part <= parts:
            raise UploadError(f"part must be 1 to {parts} (parts)")
        data = "".join(data.split())
        if not data:
            raise UploadError("data is empty")
        if len(data) > self._caps.max_part_bytes:
            raise UploadError(
                f"This part is {len(data)} characters; one part may be at most "
                f"{self._caps.max_part_bytes}. Split the base64 into more parts"
            )
        if not B64_RE.match(data):
            raise UploadError(
                "data is not base64: send the base64 of the file (letters, digits, + / =), "
                "e.g. from `base64 -w0 FILE`"
            )
        if sha256 is not None:
            sha256 = sha256.strip().lower()
            if not SHA_RE.match(sha256):
                raise UploadError("sha256 must be 64 hex digits, as `sha256sum FILE` prints")

        folder = self._parts_dir(slug, file)
        async with self._locks[(slug, file)]:
            items = await self._files.list_items(folder, missing_ok=True)
            have, other_total = self._parse(items, parts)
            restarted = False
            if other_total:
                # The same file split differently: start that file over.
                await self._files.delete(folder)
                have, restarted = set(), True
            if sha256 is not None:
                for i in items:
                    if i["name"].startswith("sha256-") and i["name"] != f"sha256-{sha256}":
                        await self._files.delete(folder + i["name"])
                if f"sha256-{sha256}" not in {i["name"] for i in items} or restarted:
                    await self._files.upload(f"{folder}sha256-{sha256}", b"")
            await self._files.upload(folder + _part_name(part, parts), data.encode("ascii"))
            have.add(part)
            result = {"file": file, "part": part, "parts": parts, "received": len(have)}
            if restarted:
                result["note"] = (
                    "Parts of this file split into a different number of parts were "
                    "discarded: send all of its parts again with this parts count."
                )
            if len(have) < parts:
                missing = sorted(set(range(1, parts + 1)) - have)
                result["complete"] = False
                result["missing"] = _ranges(missing[:LIST_MISSING]) + (
                    ", ..." if len(missing) > LIST_MISSING else ""
                )
                return result
            done = await self._assemble(slug, file, parts, folder)
        result.update(complete=True, **done)
        return result

    @staticmethod
    def _parse(items: list[dict], parts: int) -> tuple[set[int], bool]:
        have, other = set(), False
        for i in items:
            m = PART_RE.match(i["name"])
            if not m:
                continue
            if int(m.group(2)) == parts:
                have.add(int(m.group(1)))
            else:
                other = True
        return have, other

    async def _assemble(self, slug: str, file: str, parts: int, folder: str) -> dict:
        """Decode the parts in order into one file, check it and put it in place."""
        items = await self._files.list_items(folder, missing_ok=True)
        expected = next(
            (i["name"][len("sha256-") :] for i in items if i["name"].startswith("sha256-")),
            None,
        )
        cap = self._caps.max_markdown_bytes if file == MARKDOWN else self._caps.max_image_bytes
        digest = hashlib.sha256()
        size = 0
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "file"
            carry = ""
            with out.open("wb") as f:
                for n in range(1, parts + 1):
                    text = (await self._files.download(folder + _part_name(n, parts))).decode(
                        "ascii"
                    )
                    text = carry + text
                    cut = len(text) - len(text) % 4
                    chunk, carry = text[:cut], text[cut:]
                    try:
                        raw = base64.b64decode(chunk, validate=True)
                    except binascii.Error:
                        await self._files.delete(folder)
                        raise UploadError(
                            f"{file}: the parts together are not valid base64 (part {n} or one "
                            "before it is cut or garbled). Its parts were discarded: send them "
                            "all again"
                        ) from None
                    size += len(raw)
                    if size > cap:
                        await self._files.delete(folder)
                        raise UploadError(
                            f"{file} is larger than the limit of {cap} bytes; its parts were "
                            "discarded"
                        )
                    digest.update(raw)
                    f.write(raw)
            if carry:
                await self._files.delete(folder)
                raise UploadError(
                    f"{file}: the base64 ends mid-way (its length isn't a multiple of 4), so a "
                    "part is cut short. Its parts were discarded: send them all again"
                )
            sha = digest.hexdigest()
            if expected and sha != expected:
                await self._files.delete(folder)
                raise UploadError(
                    f"{file}: the decoded file has sha256 {sha}, not the {expected} you gave: "
                    "a part was changed on the way, or the parts are of different files. Its "
                    "parts were discarded: send them all again"
                )
            head = out.open("rb").read(16)
            if file == MARKDOWN:
                try:
                    out.read_text(encoding="utf-8")
                except UnicodeDecodeError:
                    await self._files.delete(folder)
                    raise UploadError(
                        f"{MARKDOWN} is not UTF-8 text; its parts were discarded"
                    ) from None
                target = self.draft_path(slug)
            else:
                try:
                    check_content(file, head)
                except KavitaMcpError:
                    await self._files.delete(folder)
                    raise
                target = self.image_path(slug, file)
            await self._files.upload_file(target, out)
        stored = await self._files.sha256(target)
        await self._files.delete(folder)
        if stored is not None and stored != sha:
            raise UploadError(
                f"{file} was decoded with sha256 {sha} but the upload service stored a file "
                f"with sha256 {stored}: send it again"
            )
        result = {"bytes": size, "sha256": sha, "verified": stored == sha}
        if expected:
            result["sha256_matches"] = True
        return result

    # -- reading ---------------------------------------------------------------

    async def images(self, slug: str) -> dict[str, int]:
        """Uploaded image name -> size."""
        items = await self._files.list_items(f"{self.dir(slug)}images/", missing_ok=True)
        return {i["name"]: i["size"] for i in items if not i["isDir"]}

    async def status(self, slug: str) -> dict:
        root = {i["name"]: i for i in await self._files.list_items(self.dir(slug), missing_ok=True)}
        images = []
        for name, size in sorted((await self.images(slug)).items()):
            images.append(
                {
                    "name": name,
                    "bytes": size,
                    "sha256": await self._files.sha256(self.image_path(slug, name)),
                }
            )
        incomplete = []
        if "parts" in root:
            for entry in await self._files.list_items(f"{self.dir(slug)}parts/", missing_ok=True):
                items = await self._files.list_items(
                    self._parts_dir(slug, entry["name"]), missing_ok=True
                )
                totals = {int(m.group(2)) for i in items if (m := PART_RE.match(i["name"]))}
                for total in sorted(totals):
                    have, _ = self._parse(items, total)
                    missing = sorted(set(range(1, total + 1)) - have)
                    incomplete.append(
                        {
                            "file": entry["name"],
                            "parts": total,
                            "received": len(have),
                            "missing": _ranges(missing[:LIST_MISSING])
                            + (", ..." if len(missing) > LIST_MISSING else ""),
                        }
                    )

        async def markdown(name: str, path: str) -> dict | None:
            if name not in root:
                return None
            return {"bytes": root[name]["size"], "sha256": await self._files.sha256(path)}

        return {
            "markdown_draft": await markdown("draft.md", self.draft_path(slug)),
            "published_source": await markdown("source.md", self.source_path(slug)),
            "images": images,
            "incomplete_uploads": incomplete,
        }

    async def exists(self, path: str) -> bool:
        return await self._files.exists(path)

    async def read_text(self, path: str) -> str:
        return (await self._files.download(path)).decode("utf-8")

    async def write_text(self, path: str, text: str) -> None:
        await self._files.upload(path, text.encode("utf-8"))

    async def image_files(self, slug: str) -> dict[str, ImageFile]:
        """Every uploaded image of the report, for the build to stream: name -> file."""
        out = {}
        for name, size in (await self.images(slug)).items():
            check_name(name)  # never a path from the listing
            out[name] = self._files.image_file(self.image_path(slug, name), size)
        return out

    async def put_image(self, slug: str, name: str, data: bytes) -> None:
        await self._files.upload(self.image_path(slug, name), data)

    async def delete(self, slug: str) -> None:
        await self._files.delete(self.dir(slug))

    async def delete_file(self, path: str) -> None:
        await self._files.delete(path)
