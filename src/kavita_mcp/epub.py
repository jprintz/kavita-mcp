"""Markdown to EPUB 3 with pandoc, and reading the EPUB's package metadata."""

import base64
import binascii
import hashlib
import io
import json
import re
import shutil
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from xml.etree import ElementTree

from kavita_mcp.errors import KavitaMcpError
from kavita_mcp.images import ImageFile
from kavita_mcp.slug import kavita_would_split

DATA_URI_RE = re.compile(r"data:image/[A-Za-z0-9.+-]+;base64,([A-Za-z0-9+/=\s]+)")


class MarkdownTooLarge(KavitaMcpError):
    pass


class ImageTooLarge(KavitaMcpError):
    pass


class PandocError(KavitaMcpError):
    pass


class InvalidEpub(KavitaMcpError):
    pass


@dataclass(frozen=True)
class DocumentMeta:
    title: str
    author: str
    language: str
    date: str  # YYYY-MM-DD
    summary: str | None
    collection: str | None
    slug: str


class MissingImages(KavitaMcpError):
    pass


@dataclass(frozen=True)
class BuildReport:
    """What the build did with the document's images.

    used: uploaded image name -> how many times the document shows it.
    placed: uploaded image name -> sha256 of the bytes written into the EPUB.
    dropped: images that became their alt text (a URL, a path, SVG, ...).
    """

    used: dict[str, int]
    dropped: list[str]
    placed: dict[str, str] = field(default_factory=dict)


PLACEHOLDER = b"kavita-mcp-image:"
COPY_CHUNK = 1024 * 1024


def check_markdown(markdown: str, *, max_markdown_bytes: int, max_image_bytes: int) -> None:
    """The size caps: the markdown's, and each data: URI image's."""
    size = len(markdown.encode("utf-8"))
    if size > max_markdown_bytes:
        raise MarkdownTooLarge(
            f"The markdown is {size} bytes; the limit is {max_markdown_bytes} bytes. "
            "Upload large images with upload_part instead of embedding them"
        )
    for match in DATA_URI_RE.finditer(markdown):
        try:
            image = base64.b64decode(re.sub(r"\s", "", match.group(1)))
        except binascii.Error:
            continue  # not valid base64: pandoc keeps it as a broken image
        if len(image) > max_image_bytes:
            raise ImageTooLarge(
                f"An embedded image is {len(image)} bytes; the limit is {max_image_bytes} bytes"
            )


def build_book(
    markdown: str,
    meta: DocumentMeta,
    out: Path,
    *,
    images: dict[str, ImageFile | Path] | None = None,
    pandoc: str = "pandoc",
    max_markdown_bytes: int,
    max_image_bytes: int,
    timeout: float = 120.0,
) -> BuildReport:
    """Build the EPUB into the file out.

    images: uploaded image name -> where to read it. pandoc sees only a
    placeholder for each (safe.lua); the images are streamed into the finished
    EPUB afterwards, stored rather than compressed, so neither pandoc nor this
    process holds them in memory. A name the markdown shows that isn't in images
    raises MissingImages, and nothing is written.
    """
    images = {
        n: ImageFile.from_path(f) if isinstance(f, Path) else f for n, f in (images or {}).items()
    }
    check_markdown(markdown, max_markdown_bytes=max_markdown_bytes, max_image_bytes=max_image_bytes)
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        (work / "input.md").write_text(markdown, encoding="utf-8")
        (work / "meta.yaml").write_text(json.dumps(_pandoc_metadata(meta)), encoding="utf-8")
        (work / "images.txt").write_text("".join(f"{n}\n" for n in sorted(images)))
        package = resources.files("kavita_mcp")
        (work / "safe.lua").write_bytes(package.joinpath("safe.lua").read_bytes())
        (work / "data").mkdir()
        command = [
            pandoc,
            "--sandbox",
            "--data-dir=data",
            # A YAML block or "% title" lines in the markdown must not replace the
            # title and author: they stay body text.
            "--from=markdown-yaml_metadata_block-pandoc_title_block",
            "--to=epub3",
            "--toc",
            "--split-level=1",
            "--epub-title-page=false",
            "--lua-filter=safe.lua",
            "--metadata-file=meta.yaml",
            "--output=out.epub",
            "input.md",
        ]
        _run_pandoc(command, work, timeout)
        report = json.loads((work / "images-report.json").read_text(encoding="utf-8"))
        if report.get("missing"):
            names = ", ".join(report["missing"])
            raise MissingImages(
                f"The markdown shows images that haven't been uploaded for this report: {names}. "
                "Upload them with upload_part (upload_status lists what is there), "
                "or fix the names"
            )
        used = report.get("used") or {}  # Lua encodes an empty table as []
        css = package.joinpath("epub.css").read_bytes()
        placed = _finish(work / "out.epub", out, meta, css, images)
    return BuildReport(used=dict(used), dropped=list(report.get("dropped") or []), placed=placed)


def _run_pandoc(command: list[str], cwd: Path, timeout: float) -> None:
    try:
        result = subprocess.run(command, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise PandocError(f"pandoc took longer than {timeout:.0f} s") from None
    except FileNotFoundError:
        raise PandocError(f"pandoc not found at {command[0]!r}") from None
    if result.returncode != 0:
        head = "\n".join(result.stderr.strip().splitlines()[:5])
        raise PandocError(f"pandoc failed: {head}")


def _finish(
    built: Path, out: Path, meta: DocumentMeta, css: bytes, images: dict[str, ImageFile]
) -> dict[str, str]:
    """Copy pandoc's EPUB to out: our stylesheet, the explicit series for titles
    Kavita would split, and each image placeholder replaced by its image.
    Returns the sha256 of each image written."""
    placed: dict[str, str] = {}
    with zipfile.ZipFile(built) as src:
        # --sandbox ignores --css and the data dir, so pandoc writes its built-in
        # stylesheet; swap in ours.
        new = {n: css for n in src.namelist() if n.endswith(".css")}
        if kavita_would_split(meta.title):
            opf_path, root = _read_opf(src)
            new[opf_path] = _with_explicit_series(root, meta.title)
        with zipfile.ZipFile(out, "w") as dst:
            infos = sorted(src.infolist(), key=lambda i: i.filename != "mimetype")
            for info in infos:
                if info.filename in new:
                    dst.writestr(info, new[info.filename], compress_type=info.compress_type)
                    continue
                data = src.read(info.filename)
                name = _placeholder_name(data)
                if name is None:
                    stored = info.filename == "mimetype"
                    compress = zipfile.ZIP_STORED if stored else info.compress_type
                    dst.writestr(info, data, compress_type=compress)
                    continue
                if name not in images:
                    raise InvalidEpub(f"pandoc placed an image kavita-mcp doesn't have: {name}")
                entry = zipfile.ZipInfo(info.filename, date_time=info.date_time)
                entry.compress_type = zipfile.ZIP_STORED  # PNG, JPEG, ... are compressed already
                # A known size keeps the entry out of ZIP64, which readers (pandoc's
                # among them) may not handle.
                image = images[name]
                entry.file_size = image.size
                digest, written = hashlib.sha256(), 0
                with image.chunks() as chunks, dst.open(entry, "w") as w:
                    for chunk in chunks:
                        digest.update(chunk)
                        written += len(chunk)
                        w.write(chunk)
                if written != image.size:
                    raise InvalidEpub(
                        f"{name}: read {written} bytes, expected {image.size}: publish again"
                    )
                placed[name] = digest.hexdigest()
    return placed


def _placeholder_name(data: bytes) -> str | None:
    if len(data) < 200 and data.startswith(PLACEHOLDER):
        return data[len(PLACEHOLDER) :].decode("utf-8", "replace")
    return None


def build_epub(
    markdown: str,
    meta: DocumentMeta,
    *,
    images: dict[str, Path] | None = None,
    pandoc: str = "pandoc",
    max_markdown_bytes: int,
    max_image_bytes: int,
    timeout: float = 120.0,
) -> bytes:
    """build_book, returning the EPUB's bytes."""
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "book.epub"
        build_book(
            markdown,
            meta,
            out,
            images=images,
            pandoc=pandoc,
            max_markdown_bytes=max_markdown_bytes,
            max_image_bytes=max_image_bytes,
            timeout=timeout,
        )
        return out.read_bytes()


# Kavita's "loose leaf" volume number (ParserConstants.LooseLeafVolume, 0.9.1.4).
LOOSE_LEAF_INDEX = "-100000"


def _with_explicit_series(root: ElementTree.Element, title: str) -> bytes:
    """The package document with calibre:series = the title, as a loose-leaf book.

    Kavita cuts a title with a volume marker ("Report v2 Final" -> series
    "Report", volume 2) and merges every such book into one series. An explicit
    series with the loose-leaf index keeps the full title and a single book
    (checked live on 0.9.1.4). Only for those titles: KOReader shows the index.
    """
    metadata = _metadata(root)
    for name, content in (("calibre:series", title), ("calibre:series_index", LOOSE_LEAF_INDEX)):
        metadata.append(ElementTree.Element(f"{OPF}meta", {"name": name, "content": content}))
    return ElementTree.tostring(root, encoding="utf-8", xml_declaration=True)


def _literal(text: str) -> str:
    """Escape text so pandoc's markdown reader keeps it as is.

    pandoc reads metadata values as markdown: "'" would become a curly quote and
    "*x*" emphasis. Every ASCII punctuation character can be backslash-escaped.
    """
    return re.sub(r"([!-/:-@\[-`{-~])", r"\\\1", text)


def _pandoc_metadata(meta: DocumentMeta) -> dict:
    title = [{"type": "main", "text": _literal(meta.title)}]
    if meta.collection:
        # An EPUB3 collection title: Kavita puts the book in that collection.
        title.append({"type": "collection", "text": _literal(meta.collection)})
    data = {
        "title": title,
        "author": _literal(meta.author),
        "lang": meta.language,
        "date": meta.date,
        "identifier": [{"scheme": "URN", "text": f"urn:kavita-mcp:{meta.slug}"}],
    }
    if meta.summary:
        data["description"] = _literal(meta.summary)
    return data


def _names(epub: bytes) -> list[str]:
    try:
        with zipfile.ZipFile(io.BytesIO(epub)) as z:
            return z.namelist()
    except zipfile.BadZipFile:
        raise InvalidEpub("The file is not a readable EPUB") from None


def replace_entries(
    epub: bytes | Path, new: dict[str, bytes], out: Path | None = None
) -> bytes | None:
    """A copy of the EPUB with some entries' contents replaced: returned, or
    written to out, streaming entry by entry (a book with large images is never
    held in memory whole).

    "mimetype" stays first and stored, as the EPUB spec requires; every other
    entry keeps its name, order and compression.
    """
    source = epub if isinstance(epub, Path) else io.BytesIO(epub)
    target = out if out is not None else io.BytesIO()
    with zipfile.ZipFile(source) as src, zipfile.ZipFile(target, "w") as dst:
        infos = sorted(src.infolist(), key=lambda i: i.filename != "mimetype")
        for info in infos:
            compress = zipfile.ZIP_STORED if info.filename == "mimetype" else info.compress_type
            if info.filename in new:
                dst.writestr(info, new[info.filename], compress_type=compress)
                continue
            entry = zipfile.ZipInfo(info.filename, date_time=info.date_time)
            entry.compress_type = compress
            entry.external_attr = info.external_attr
            entry.file_size = info.file_size
            with src.open(info) as r, dst.open(entry, "w") as w:
                shutil.copyfileobj(r, w, COPY_CHUNK)
    return None if out is not None else target.getvalue()


def read_opf(epub: bytes | Path) -> tuple[str, ElementTree.Element]:
    """The package document's path inside the zip, and its parsed root."""
    source = epub if isinstance(epub, Path) else io.BytesIO(epub)
    try:
        with zipfile.ZipFile(source) as z:
            return _read_opf(z)
    except zipfile.BadZipFile:
        raise InvalidEpub("The file is not a readable EPUB") from None


def _read_opf(z: zipfile.ZipFile) -> tuple[str, ElementTree.Element]:
    try:
        container = ElementTree.fromstring(z.read("META-INF/container.xml"))
        rootfile = container.find(".//{*}rootfile")
        if rootfile is None:
            raise InvalidEpub("The EPUB has no package document")
        path = rootfile.get("full-path", "")
        return path, ElementTree.fromstring(z.read(path))
    except (KeyError, ElementTree.ParseError):
        raise InvalidEpub("The file is not a readable EPUB") from None


OPF_NS = "http://www.idpf.org/2007/opf"
DC_NS = "http://purl.org/dc/elements/1.1/"
OPF = f"{{{OPF_NS}}}"
DC = f"{{{DC_NS}}}"
# Serialise the package document with its usual prefixes (OPF as the default
# namespace, dc:) rather than ns0:/ns1:.
ElementTree.register_namespace("", OPF_NS)
ElementTree.register_namespace("dc", DC_NS)


class _Keep:
    def __repr__(self) -> str:
        return "KEEP"


KEEP = _Keep()


@dataclass(frozen=True)
class EpubInfo:
    title: str
    author: str | None
    summary: str | None
    collection: str | None
    language: str | None
    date: str | None = None  # YYYY-MM-DD


def _title_types(metadata: ElementTree.Element) -> dict[str, str]:
    """dc:title id -> its title-type refinement (main, collection, ...)."""
    return {
        m.get("refines", "").lstrip("#"): (m.text or "")
        for m in metadata.findall(f"{OPF}meta")
        if m.get("property") == "title-type"
    }


def _collection_title(metadata: ElementTree.Element) -> ElementTree.Element | None:
    types = _title_types(metadata)
    for t in metadata.findall(f"{DC}title"):
        if types.get(t.get("id", "")) == "collection":
            return t
    return None


def _metadata(root: ElementTree.Element) -> ElementTree.Element:
    metadata = root.find(f"{OPF}metadata")
    if metadata is None:
        raise InvalidEpub("The EPUB's package document has no metadata")
    return metadata


def read_info(epub: bytes) -> EpubInfo:
    _, root = read_opf(epub)
    metadata = _metadata(root)
    types = _title_types(metadata)
    titles = metadata.findall(f"{DC}title")
    main = next((t for t in titles if types.get(t.get("id", ""), "main") == "main"), None)
    collection = _collection_title(metadata)

    def text(tag: str) -> str | None:
        el = metadata.find(f"{DC}{tag}")
        return el.text if el is not None and el.text else None

    return EpubInfo(
        title=(main.text or "") if main is not None else "",
        author=text("creator"),
        summary=text("description"),
        collection=collection.text if collection is not None else None,
        language=text("language"),
        date=(text("date") or "")[:10] or None,
    )


def rewrite_metadata(
    epub: bytes | Path, *, summary=KEEP, collection=KEEP, out: Path | None = None
) -> bytes | None:
    """A copy of the EPUB with a new summary and/or collection ("" or None removes
    it): returned, or written to out.

    Only the package document changes; every other entry is copied byte for byte.
    """
    opf_path, root = read_opf(epub)
    metadata = _metadata(root)

    if summary is not KEEP:
        for el in metadata.findall(f"{DC}description"):
            metadata.remove(el)
        if summary:
            el = ElementTree.Element(f"{DC}description")
            el.text = summary
            _insert_after_titles(metadata, el)

    if collection is not KEEP:
        old = _collection_title(metadata)
        if old is not None:
            ref = "#" + old.get("id", "")
            for m in metadata.findall(f"{OPF}meta"):
                if m.get("refines") == ref:
                    metadata.remove(m)
            metadata.remove(old)
        if collection:
            title = ElementTree.Element(f"{DC}title", {"id": "kavita-mcp-collection"})
            title.text = collection
            refine = ElementTree.Element(
                f"{OPF}meta", {"refines": "#kavita-mcp-collection", "property": "title-type"}
            )
            refine.text = "collection"
            _insert_after_titles(metadata, title, refine)

    xml = ElementTree.tostring(root, encoding="utf-8", xml_declaration=True)
    return replace_entries(epub, {opf_path: xml}, out)


def _insert_after_titles(metadata: ElementTree.Element, *elements: ElementTree.Element) -> None:
    children = list(metadata)
    last = max(
        (
            i
            for i, c in enumerate(children)
            if c.tag == f"{DC}title" or c.get("refines", "").startswith("#epub-title")
        ),
        default=len(children) - 1,
    )
    for offset, el in enumerate(elements, start=1):
        metadata.insert(last + offset, el)


# Markdown that round-trips through recover.lua: pipe tables, no attribute or div
# syntax.
RECOVER_FORMAT = (
    "markdown-simple_tables-multiline_tables-grid_tables-fenced_divs-bracketed_spans"
    "-header_attributes-link_attributes"
)


def recover_source(
    epub: Path, *, pandoc: str = "pandoc", timeout: float = 120.0
) -> tuple[str, dict[str, bytes]]:
    """Markdown and images back from an EPUB kavita-mcp built, for a report
    published before its source was kept. Text, headings, lists, tables, code,
    links and images survive; layout details may differ from the original."""
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        package = resources.files("kavita_mcp")
        (work / "recover.lua").write_bytes(package.joinpath("recover.lua").read_bytes())
        command = [
            pandoc,
            "--sandbox",
            "--from=epub",
            f"--to={RECOVER_FORMAT}",
            "--wrap=none",
            "--lua-filter=recover.lua",
            "--output=out.md",
            str(epub),
        ]
        _run_pandoc(command, work, timeout)
        markdown = (work / "out.md").read_text(encoding="utf-8")
    images: dict[str, bytes] = {}
    try:
        with zipfile.ZipFile(epub) as z:
            for info in z.infolist():
                name = info.filename.rsplit("/", 1)[-1]
                if "/media/" in f"/{info.filename}" and f"]({name})" in markdown:
                    images[name] = z.read(info.filename)
    except zipfile.BadZipFile:
        raise InvalidEpub("The file is not a readable EPUB") from None
    return markdown, images
