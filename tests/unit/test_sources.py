"""Uploads in parts: order, checks, restarts."""

import base64
import hashlib

import pytest

from kavita_mcp.images import InvalidImage
from kavita_mcp.sources import Caps, Sources, UploadError
from tests.fakes import FakeFiles
from tests.images import png

CAPS = Caps(max_part_bytes=100_000, max_image_bytes=10_000_000, max_markdown_bytes=1_000_000)


def make():
    files = FakeFiles()
    return Sources(files, "/.kavita-mcp", CAPS), files


def split(data: bytes, size: int) -> list[str]:
    text = base64.b64encode(data).decode()
    return [text[i : i + size] for i in range(0, len(text), size)]


async def test_parts_in_any_order_assemble_byte_exact():
    sources, files = make()
    image = png(300, 200, noise=True)
    parts = split(image, 4999)  # not a multiple of 4: boundaries fall mid-quantum
    order = list(range(len(parts)))[::-1]
    sha = hashlib.sha256(image).hexdigest()
    results = [
        await sources.put_part(
            "r", "layers.png", i + 1, len(parts), parts[i], sha if i == 3 else None
        )
        for i in order
    ]
    assert all(not r["complete"] for r in results[:-1])
    last = results[-1]
    assert last["complete"] and last["bytes"] == len(image) and last["sha256"] == sha
    assert last["verified"] and last["sha256_matches"]
    assert files.files["/.kavita-mcp/r/images/layers.png"] == image
    assert not [p for p in files.files if "/parts/" in p]


async def test_incomplete_reports_missing_parts():
    sources, _ = make()
    parts = split(png(50, 50, noise=True), 1000)
    r = await sources.put_part("r", "a.png", 2, len(parts), parts[1], None)
    assert r["complete"] is False and r["received"] == 1
    assert r["missing"].startswith("1, 3-")
    status = await sources.status("r")
    assert status["incomplete_uploads"][0]["file"] == "a.png"
    assert status["incomplete_uploads"][0]["received"] == 1


async def test_sha256_mismatch_discards_parts():
    sources, files = make()
    image = png()
    with pytest.raises(UploadError, match="sha256"):
        await sources.put_part("r", "a.png", 1, 1, split(image, 10**6)[0], "0" * 64)
    assert not files.files


async def test_not_an_image_is_refused():
    sources, files = make()
    data = base64.b64encode(b"<svg onload=alert(1)>").decode()
    with pytest.raises(InvalidImage, match="not a PNG"):
        await sources.put_part("r", "a.png", 1, 1, data, None)
    assert not files.files


async def test_extension_must_match_content():
    sources, _ = make()
    with pytest.raises(InvalidImage, match="matching extension"):
        await sources.put_part("r", "a.jpg", 1, 1, split(png(), 10**6)[0], None)


async def test_garbled_base64_is_refused():
    sources, files = make()
    good = split(png(20, 20, noise=True), 400)
    good[1] = good[1][:-3]  # a cut part
    for i, part in enumerate(good):
        if i < len(good) - 1:
            await sources.put_part("r", "a.png", i + 1, len(good), part, None)
    with pytest.raises(UploadError, match="send them all again|cut short|not valid base64"):
        await sources.put_part("r", "a.png", len(good), len(good), good[-1], None)
    assert not [p for p in files.files if "/parts/" in p]


@pytest.mark.parametrize(
    "file, part, parts, data, message",
    [
        ("../x.png", 1, 1, "AAAA", "image name"),
        ("a.svg", 1, 1, "AAAA", "image name"),
        ("a.png", 2, 1, "AAAA", "part must be"),
        ("a.png", 1, 1, "not base64!", "not base64"),
        ("a.png", 1, 1, "", "empty"),
        ("a.png", 1, 1, "A" * 100_004, "at most"),
    ],
)
async def test_bad_arguments(file, part, parts, data, message):
    sources, files = make()
    with pytest.raises((UploadError, InvalidImage), match=message):
        await sources.put_part("r", file, part, parts, data, None)
    assert not files.files


async def test_different_split_starts_over():
    sources, files = make()
    image = png(30, 30, noise=True)
    old = split(image, 500)
    await sources.put_part("r", "a.png", 1, len(old), old[0], None)
    new = split(image, 100_000)
    r = await sources.put_part("r", "a.png", 1, 1, new[0], None)
    assert r["complete"] and "discarded" in r["note"]
    assert files.files["/.kavita-mcp/r/images/a.png"] == image


async def test_markdown_upload_becomes_draft():
    sources, files = make()
    text = "# Rapport\n\nÅsa's text.\n" * 1000
    parts = split(text.encode(), 9000)
    for i, p in enumerate(parts, start=1):
        r = await sources.put_part("r", "document.md", i, len(parts), p, None)
    assert r["complete"]
    assert files.files["/.kavita-mcp/r/draft.md"].decode() == text
    status = await sources.status("r")
    assert status["markdown_draft"]["bytes"] == len(text.encode())
    assert status["published_source"] is None


async def test_markdown_must_be_utf8():
    sources, _ = make()
    with pytest.raises(UploadError, match="UTF-8"):
        await sources.put_part(
            "r", "document.md", 1, 1, base64.b64encode(b"\xff\xfe").decode(), None
        )


async def test_image_cap():
    files = FakeFiles()
    sources = Sources(files, "/s", Caps(100_000, 50, 100))
    with pytest.raises(UploadError, match="limit"):
        await sources.put_part("r", "a.png", 1, 1, split(png(20, 20), 10**6)[0], None)
