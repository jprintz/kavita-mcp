"""Uploaded images in the EPUB, and recovering a source from an EPUB."""

import hashlib
import zipfile
from pathlib import Path

import pytest

from kavita_mcp.epub import DocumentMeta, MissingImages, build_book, read_opf, recover_source
from tests.images import png

BIG = 64 * 1024 * 1024
META = DocumentMeta(
    title="The Agentic IT Platform",
    author="Claude",
    language="en",
    date="2026-12-17",
    summary=None,
    collection=None,
    slug="the-agentic-it-platform",
)
OPF = "{http://www.idpf.org/2007/opf}"


def build(tmp: Path, md: str, images: dict[str, bytes], pandoc: str):
    files = {}
    (tmp / "img").mkdir(exist_ok=True)
    for name, data in images.items():
        (tmp / "img" / name).write_bytes(data)
        files[name] = tmp / "img" / name
    out = tmp / "book.epub"
    report = build_book(
        md,
        META,
        out,
        images=files,
        pandoc=pandoc,
        max_markdown_bytes=BIG,
        max_image_bytes=BIG,
    )
    return out, report


def media(epub: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(epub) as z:
        return {n: z.read(n) for n in z.namelist() if "/media/" in n}


def xhtml(epub: Path) -> str:
    with zipfile.ZipFile(epub) as z:
        return "".join(z.read(n).decode() for n in z.namelist() if n.endswith(".xhtml"))


def test_uploaded_images_land_where_referenced(tmp_path, pandoc_bin):
    a, b = png(40, 20), png(10, 10)
    md = (
        "# One\n\n![Layers](layers.png)\n\n# Two\n\n![Again](images/layers.png)\n\n"
        "![Flow](flow.png)\n"
    )
    out, report = build(tmp_path, md, {"layers.png": a, "flow.png": b, "unused.png": b}, pandoc_bin)
    assert report.used == {"layers.png": 2, "flow.png": 1}
    assert report.placed == {
        "layers.png": hashlib.sha256(a).hexdigest(),
        "flow.png": hashlib.sha256(b).hexdigest(),
    }
    assert sorted(media(out).values()) == sorted([a, b])
    text = xhtml(out)
    assert text.count("<img") == 3 and 'alt="Layers"' in text and 'alt="Flow"' in text
    _, root = read_opf(out)
    types = {i.get("href"): i.get("media-type") for i in root.iter(f"{OPF}item")}
    assert sorted(t for h, t in types.items() if "media/" in h) == ["image/png", "image/png"]


def test_images_are_stored_uncompressed_and_byte_exact(tmp_path, pandoc_bin):
    big = png(1200, 900, noise=True)  # about 3 MB
    out, _ = build(tmp_path, "![Photo](photo.png)\n", {"photo.png": big}, pandoc_bin)
    with zipfile.ZipFile(out) as z:
        info = next(i for i in z.infolist() if "/media/" in i.filename)
        assert info.compress_type == zipfile.ZIP_STORED
        assert z.read(info.filename) == big
        assert z.infolist()[0].filename == "mimetype"
        assert z.infolist()[0].compress_type == zipfile.ZIP_STORED


def test_missing_image_raises_and_writes_nothing(tmp_path, pandoc_bin):
    with pytest.raises(MissingImages, match="nope.png"):
        build(tmp_path, "![x](nope.png)\n\n![y](layers.png)\n", {"layers.png": png()}, pandoc_bin)
    assert not (tmp_path / "book.epub").exists()


def test_paths_and_urls_are_never_read(tmp_path, pandoc_bin):
    md = "![a](../img/layers.png)\n\n![b](/etc/passwd)\n\n![c](https://x.example/c.png)\n"
    out, report = build(tmp_path, md, {"layers.png": png()}, pandoc_bin)
    assert media(out) == {}
    assert report.used == {}
    assert set(report.dropped) == {"../img/layers.png", "/etc/passwd", "https://x.example/c.png"}


def test_epubcheck_with_uploaded_images(tmp_path, pandoc_bin, epubcheck):
    md = "# A\n\n![Layers](layers.png)\n\n# B\n\n![Flow](flow.png)\n"
    out, _ = build(tmp_path, md, {"layers.png": png(30, 30), "flow.png": png(5, 5)}, pandoc_bin)
    epubcheck(out.read_bytes())


def test_recover_source_round_trip(tmp_path, pandoc_bin):
    md = (
        "# The plan\n\nIntro with *emphasis*, a [link](https://example.com).\n\n"
        "*Diagram: Six layers over one estate. Bottom to top.*\n\n"
        "![Existing](old.png)\n\n## Detail\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n"
        "- one\n- two\n\n```python\nprint('hi')\n```\n\n# Second\n\nMore.\n"
    )
    image = png(8, 8)
    out, _ = build(tmp_path, md, {"old.png": image}, pandoc_bin)
    markdown, images = recover_source(out, pandoc=pandoc_bin)
    assert "Table of Contents" not in markdown
    assert "*Diagram: Six layers over one estate. Bottom to top.*" in markdown
    assert "# The plan" in markdown and "## Detail" in markdown and "# Second" in markdown
    assert "{#" not in markdown and ":::" not in markdown
    assert "| a" in markdown and "``` python" in markdown
    [(name, data)] = images.items()
    assert f"![Existing]({name})" in markdown and data == image
    # And it builds again into the same structure.
    again, report = build(tmp_path, markdown, {name: data}, pandoc_bin)
    assert report.used == {name: 1}
