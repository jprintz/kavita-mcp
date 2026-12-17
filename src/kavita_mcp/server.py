"""The MCP server: twelve tools, a /healthz route, and the entry point."""

import argparse
import logging
import time
from collections.abc import Awaitable, Callable
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as package_version
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field
from starlette.requests import Request
from starlette.responses import JSONResponse

from kavita_mcp.config import Settings
from kavita_mcp.documents import Publisher
from kavita_mcp.edits import Edit
from kavita_mcp.epub import KEEP
from kavita_mcp.errors import KavitaMcpError
from kavita_mcp.filebrowser import FileBrowserClient
from kavita_mcp.kavita import KavitaClient
from kavita_mcp.reading import Reader

log = logging.getLogger("kavita_mcp")

try:
    __version__ = package_version("kavita-mcp")
except PackageNotFoundError:  # running from a source checkout
    __version__ = "0.0.0"

INSTRUCTIONS = (
    "Publishes markdown reports as EPUB books into the user's Kavita library (library "
    '"Reports"), where they reach their e-reader through OPDS, and reads the user\'s own '
    "reading state across all their libraries: what they are in the middle of, what is "
    "unread, their want-to-read queue. A new report appears in Kavita about 6 minutes after "
    "add_document, or within seconds with scan_now. Call list_collections before inventing a "
    "collection name. There are no tags. Book contents are never returned. "
    "Large reports and images go in through upload_part, a part at a time (base64, any size "
    "in total); markdown refers to an uploaded image by its name, ![caption](chart.png). "
    "update_document edits a published report's text in place, without resending it."
)


def _hints(title: str, *, read_only: bool, destructive: bool) -> ToolAnnotations:
    return ToolAnnotations(
        title=title,
        read_only_hint=read_only,
        destructive_hint=destructive,
        idempotent_hint=True,
        open_world_hint=False,
    )


READ = {"read_only": True, "destructive": False}
WRITE = {"read_only": False, "destructive": True}
# Changes nothing published; uploading a name again replaces that upload.
UPLOAD = {"read_only": False, "destructive": False}


class EditArg(BaseModel):
    """One change to a report's markdown."""

    new_text: str = Field(description='What goes in its place; "" deletes it')
    old_text: str | None = Field(
        default=None, description="Text that occurs exactly once in the markdown"
    )
    paragraph_starting_with: str | None = Field(
        default=None,
        description="The first words of exactly one paragraph, which is replaced whole",
    )

    def to_edit(self) -> Edit:
        return Edit(
            new_text=self.new_text,
            old_text=self.old_text,
            paragraph_starting_with=self.paragraph_starting_with,
        )


class ReportUnspecified(KavitaMcpError, ValueError):
    pass


async def _slug(publisher: Publisher, title: str | None, series_id: int | None) -> str:
    if (title is None) == (series_id is None):
        raise ReportUnspecified("Give exactly one of title and series_id")
    if title is not None:
        return publisher.slug_for(title)
    return await publisher.slug_of(series_id)


async def _upload(publisher, title, series_id, file, part, parts, data, sha256) -> dict:
    slug = await _slug(publisher, title, series_id)
    result = await publisher.sources.put_part(slug, file, part, parts, data, sha256)
    return {"slug": slug, **result}


async def _status(publisher, title, series_id) -> dict:
    slug = await _slug(publisher, title, series_id)
    return {"slug": slug, **await publisher.sources.status(slug)}


SeriesId = Annotated[
    int, Field(description="Kavita series ID (from list_library, search or add_document)")
]
ScanNow = Annotated[
    bool,
    Field(
        description="Ask Kavita to scan the Reports library now (seconds) instead of waiting "
        "for its folder watcher (about 6 minutes). Needs an admin Kavita key."
    ),
]


async def _run(name: str, target: Any, call: Callable[[], Awaitable[dict]]) -> dict:
    """Log tool name, target and outcome (never arguments); errors become ToolError."""
    start = time.monotonic()
    outcome = "ok"
    try:
        result = await call()
        if target is None and isinstance(result, dict):
            target = result.get("slug")
        return result
    except KavitaMcpError as e:
        outcome = f"error:{type(e).__name__}"
        raise ToolError(str(e)) from None
    except Exception as e:
        outcome = f"error:{type(e).__name__}"
        raise
    finally:
        ms = round((time.monotonic() - start) * 1000)
        log.info("tool=%s target=%s outcome=%s ms=%d", name, target or "-", outcome, ms)


def create_server(publisher: Publisher, reader: Reader) -> MCPServer:
    mcp = MCPServer("kavita_mcp", version=__version__, instructions=INSTRUCTIONS)

    @mcp.tool(annotations=_hints("Publish a markdown document as a book", **WRITE))
    async def add_document(
        title: Annotated[
            str,
            Field(
                description="Book title, up to 200 characters. The same title replaces the same book."
            ),
        ],
        markdown: Annotated[
            str | None,
            Field(
                description="The document, in markdown; headings become the table of contents. "
                'Leave out to use the markdown uploaded with upload_part (file "document.md") '
                "under this title."
            ),
        ] = None,
        author: Annotated[
            str, Field(description="Author shown in Kavita and on the e-reader")
        ] = "Claude",
        collection: Annotated[
            str | None,
            Field(
                description="Kavita collection to put the book in (reused by name, created if new)"
            ),
        ] = None,
        summary: Annotated[
            str | None, Field(description="Short description shown in Kavita")
        ] = None,
        language: Annotated[str, Field(description="Language code, e.g. en or sv")] = "en",
        scan_now: ScanNow = False,
    ) -> dict:
        """Build an EPUB from markdown and put it in the Kavita library "Reports".

        Publishing a title that already exists replaces that book (same folder, same
        Kavita series, reading progress kept); a new title is a new book.

        Images: upload each with upload_part under the same title, then show it with
        ![caption](name.png) (PNG, JPEG, GIF or WebP, full size, as many as needed).
        A name that wasn't uploaded is an error and nothing is published. Small images
        can also be data: URIs; any other image (a URL, a path, SVG) becomes its
        caption. Long markdown can be uploaded the same way (file "document.md") and
        this called without markdown.

        Returns the series ID when Kavita already has the book or scan_now found it
        (otherwise Kavita lists it in about 6 minutes), and what landed: the markdown's
        size and sha256, every image placed (with how often it is shown), images uploaded
        but unused or dropped, and the EPUB's sha256 as the upload service stored it
        (verified: true). To fix or add to a published report later, use update_document.
        """
        return await _run(
            "add_document",
            None,
            lambda: publisher.add(
                markdown=markdown,
                title=title,
                author=author,
                collection=collection,
                summary=summary,
                language=language,
                scan_now=scan_now,
            ),
        )

    @mcp.tool(annotations=_hints("Edit a published report", **WRITE))
    async def update_document(
        series_id: SeriesId,
        edits: Annotated[
            list[EditArg] | None,
            Field(
                description="Changes to the report's markdown, applied in order; all or nothing. "
                "Each has new_text and exactly one of old_text (must occur exactly once) and "
                "paragraph_starting_with (the first words of exactly one paragraph, leading "
                "* _ # > - ignored; the whole paragraph is replaced). [] rebuilds the book "
                "unchanged, e.g. after replacing an image with upload_part."
            ),
        ] = None,
        summary: Annotated[
            str | None, Field(description='New summary; "" removes it; leave out to keep it')
        ] = None,
        collection: Annotated[
            str | None,
            Field(
                description='Move the book to this collection; "" takes it out of its collection; leave out to keep it'
            ),
        ] = None,
        scan_now: ScanNow = False,
    ) -> dict:
        """Change a report published with add_document: edit its text, add or replace
        images, or change its summary or collection. Kavita keeps the same book and the
        reader's progress; the title never changes.

        To add an image: upload it with upload_part (series_id and a file name), then
        an edit whose new_text shows it, e.g. {"paragraph_starting_with": "Diagram: Six
        layers", "new_text": "![Six layers over one estate](layers.png)"}. Only the edits
        are sent, never the whole report. The answer has the same checks as add_document.
        Works only on reports (the "Reports" library). For a report Kavita hasn't listed
        yet, call add_document again with the same title instead.
        """
        return await _run(
            "update_document",
            series_id,
            lambda: publisher.update(
                series_id,
                summary=KEEP if summary is None else summary,
                collection=KEEP if collection is None else collection,
                edits=None if edits is None else [e.to_edit() for e in edits],
                scan_now=scan_now,
            ),
        )

    @mcp.tool(annotations=_hints("Upload part of a report's image or markdown", **UPLOAD))
    async def upload_part(
        file: Annotated[
            str,
            Field(
                description='An image name such as "layers.png" (letters, digits, . - _; '
                ".png .jpg .jpeg .gif .webp), which markdown shows as ![caption](layers.png), "
                'or "document.md" for the report\'s markdown'
            ),
        ],
        part: Annotated[int, Field(ge=1, description="This part's number, from 1")],
        parts: Annotated[int, Field(ge=1, description="How many parts the file has in all")],
        data: Annotated[str, Field(description="This part of the file's base64")],
        title: Annotated[
            str | None,
            Field(
                description="The report's title, as given to add_document (a new or a published report)"
            ),
        ] = None,
        series_id: Annotated[
            int | None, Field(description="Or the series ID of a published report")
        ] = None,
        sha256: Annotated[
            str | None,
            Field(description="The whole file's sha256 (64 hex digits), to check it on arrival"),
        ] = None,
    ) -> dict:
        """Upload a report's image, or its markdown, one part per call, for files too
        large to pass in one call. Parts may come in any order; when the last one
        arrives the file is decoded, checked (base64, sha256, that an image really is
        PNG/JPEG/GIF/WebP) and stored with the report, and the answer says complete:
        true with its size and sha256. Until then it lists the parts still missing.
        Uploading a name again replaces that file. Nothing changes in Kavita until
        add_document or update_document.

        From a sandbox: run `sha256sum FILE` and
        `base64 -w0 FILE | split -b 48000 -d -a 4 - FILE.part.`, then call this once
        per part file (in any order, in parallel if you can), with data filled from
        that part file rather than retyped, part = its number from 1 (FILE.part.0000 is
        part 1), parts = how many part files there are, and sha256 on any of them.
        48000 characters keeps each call under a 64 KB per-call limit.
        """
        return await _run(
            "upload_part",
            title or series_id,
            lambda: _upload(publisher, title, series_id, file, part, parts, data, sha256),
        )

    @mcp.tool(annotations=_hints("Show what has been uploaded for a report", **READ))
    async def upload_status(
        title: Annotated[str | None, Field(description="The report's title")] = None,
        series_id: Annotated[
            int | None, Field(description="Or the series ID of a published report")
        ] = None,
    ) -> dict:
        """What a report has: its uploaded markdown draft and published source (size,
        sha256), its images (name, size, sha256), and uploads still missing parts."""
        return await _run(
            "upload_status",
            title or series_id,
            lambda: _status(publisher, title, series_id),
        )

    @mcp.tool(annotations=_hints("Delete a published report", **WRITE))
    async def delete_document(
        series_id: SeriesId,
        confirm: Annotated[bool, Field(description="Must be true: deleting removes the book file")],
        scan_now: ScanNow = False,
    ) -> dict:
        """Delete a report published with add_document: its file and, after Kavita's next
        scan, its Kavita entry. Only reports can be deleted, never books from other libraries."""
        return await _run(
            "delete_document",
            series_id,
            lambda: publisher.delete(series_id, confirm=confirm, scan_now=scan_now),
        )

    @mcp.tool(annotations=_hints("List books in the library", **READ))
    async def list_library(
        collection: Annotated[
            str | None, Field(description="Only books in this collection")
        ] = None,
        library: Annotated[
            str | None, Field(description='Only this Kavita library, e.g. "Reports" or "Books"')
        ] = None,
        unread_only: Annotated[bool, Field(description="Only books not started")] = False,
        sort: Annotated[
            Literal["added", "title", "read"],
            Field(description="added: newest first; title: A-Z; read: last read first"),
        ] = "added",
        page: Annotated[int, Field(ge=1)] = 1,
        page_size: Annotated[int, Field(ge=1, le=100)] = 25,
    ) -> dict:
        """List the user's books across all their Kavita libraries, one compact row each
        (series ID, title, author, library, added, word count, pages, read status,
        progress). Returns total and next_page."""
        return await _run(
            "list_library",
            collection or library,
            lambda: reader.list_library(
                collection=collection,
                library=library,
                unread_only=unread_only,
                sort=sort,
                page=page,
                page_size=page_size,
            ),
        )

    @mcp.tool(annotations=_hints("Search books by name", **READ))
    async def search(
        query: Annotated[str, Field(description="Words from a title (summaries are not searched)")],
        limit: Annotated[int, Field(ge=1, le=50)] = 10,
    ) -> dict:
        """Find books whose title matches, with the same rows as list_library."""
        return await _run("search", None, lambda: reader.search(query, limit))

    @mcp.tool(annotations=_hints("Show one book's details", **READ))
    async def get_document(series_id: SeriesId) -> dict:
        """Details of one book: author, summary, collections, word count, pages, reading
        progress, added date, file path, want-to-read, Kavita link. Never the content."""
        return await _run("get_document", series_id, lambda: reader.get_document(series_id))

    @mcp.tool(annotations=_hints("List collections and libraries", **READ))
    async def list_collections() -> dict:
        """The user's collection names and library names, to reuse instead of inventing
        near-duplicates before add_document."""
        return await _run("list_collections", None, reader.list_collections)

    @mcp.tool(annotations=_hints("Add to or remove from want-to-read", **WRITE))
    async def want_to_read(
        series_id: SeriesId,
        action: Annotated[Literal["add", "remove"], Field(description="add or remove")] = "add",
    ) -> dict:
        """The user's "read next" queue, shown in Kavita and over OPDS on the e-reader."""
        return await _run("want_to_read", series_id, lambda: reader.want_to_read(series_id, action))

    @mcp.tool(annotations=_hints("What the user is reading or hasn't read", **READ))
    async def reading_status(
        view: Annotated[
            Literal["on_deck", "unread", "want_to_read"],
            Field(description="on_deck: in progress; unread: not started; want_to_read: the queue"),
        ] = "on_deck",
        limit: Annotated[int, Field(ge=1, le=100)] = 20,
    ) -> dict:
        """Answers "what am I in the middle of?", "what haven't I read?" and "what's next?"."""
        return await _run("reading_status", view, lambda: reader.reading_status(view, limit))

    @mcp.tool(annotations=_hints("Mark a book as read", **WRITE))
    async def mark_read(series_id: SeriesId) -> dict:
        """Mark every page of the book as read (replaces the current position)."""
        return await _run("mark_read", series_id, lambda: reader.mark_read(series_id))

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(request: Request) -> JSONResponse:
        checks = await publisher.health()
        return JSONResponse(checks, status_code=200 if all(checks.values()) else 503)

    return mcp


def main() -> None:
    """Run kavita-mcp: Streamable HTTP on /mcp (default), or stdio for local testing."""
    settings = Settings.from_env()
    parser = argparse.ArgumentParser(prog="kavita-mcp", description=main.__doc__)
    parser.add_argument(
        "--transport", choices=["stdio", "streamable-http"], default=settings.transport
    )
    parser.add_argument("--host", default=settings.host)
    parser.add_argument("--port", type=int, default=settings.port)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

    kavita = KavitaClient(settings.kavita_url, settings.kavita_api_key)
    files = FileBrowserClient(settings.filebrowser_url)
    server = create_server(Publisher(settings, kavita, files), Reader(settings, kavita))
    if args.transport == "streamable-http":
        # Bound to 0.0.0.0 behind the tunnel, the Host header is the public name, so
        # the SDK's DNS-rebinding check (on only for localhost) stays off.
        server.run("streamable-http", host=args.host, port=args.port, stateless_http=True)
    else:
        server.run("stdio")


if __name__ == "__main__":
    main()
