import hashlib

import pytest

from kavita_mcp.config import Settings
from kavita_mcp.documents import (
    BookTooLarge,
    ConfirmationRequired,
    NoMarkdown,
    NotAManagedReport,
    Publisher,
)
from kavita_mcp.epub import BuildReport, read_info, rewrite_metadata
from kavita_mcp.kavita import KavitaForbidden, KavitaUnreachable
from kavita_mcp.slug import InvalidTitle
from tests.conftest import FIXTURES
from tests.fakes import BOOKS_ID, FakeFiles, FakeKavita

SAMPLE = (FIXTURES / "sample.epub").read_bytes()
SETTINGS = Settings.from_env(
    {
        "KAVITA_API_KEY": "k" * 20,
        "KAVITA_PUBLIC_URL": "https://k.example",
        "SCAN_TIMEOUT_SECONDS": "1",
    }
)


def fake_build(markdown, meta, out, *, images=None, **_caps):
    """A real EPUB (the sample) carrying the requested summary and collection; every
    uploaded image counts as shown once if the markdown names it."""
    out.write_bytes(rewrite_metadata(SAMPLE, summary=meta.summary, collection=meta.collection))
    used = {n: markdown.count(f"]({n})") for n in images or {} if f"]({n})" in markdown}
    placed = {}
    for n in used:
        with images[n].chunks() as chunks:
            placed[n] = hashlib.sha256(b"".join(chunks)).hexdigest()
    return BuildReport(used=used, dropped=[], placed=placed)


def make(**kavita_kwargs):
    files = FakeFiles()
    kavita = FakeKavita(files, **kavita_kwargs)
    publisher = Publisher(SETTINGS, kavita, files, build=fake_build, poll_interval=0.01)
    return publisher, kavita, files


async def test_add_new_without_scan():
    publisher, kavita, files = make()
    result = await publisher.add(markdown="# Hi", title="Q3 Report")
    assert result["status"] == "published"
    assert result["series_id"] is None
    assert result["slug"] == "q3-report"
    assert result["path"] == "/reports/q3-report/q3-report.epub"
    assert "about 6 minutes" in result["note"]
    assert sorted(files.files) == [
        "/.kavita-mcp/q3-report/source.md",
        "/Reports/q3-report/q3-report.epub",
    ]
    assert files.files["/.kavita-mcp/q3-report/source.md"] == b"# Hi"
    assert kavita.scans == 0


async def test_add_existing_returns_series_id():
    publisher, kavita, files = make()
    files.files["/Reports/q3-report/q3-report.epub"] = SAMPLE
    sid = kavita.put("/reports/q3-report")
    result = await publisher.add(markdown="# Hi", title="Q3 Report")
    assert result["status"] == "updated"
    assert result["series_id"] == sid
    assert result["url"] == f"https://k.example/library/2/series/{sid}"


async def test_add_same_slug_different_title_reports_updated():
    publisher, _, files = make()
    await publisher.add(markdown="# A", title="Q3 Report")
    second = await publisher.add(markdown="# B", title="Q3 report!")
    assert second["status"] == "updated"
    assert [p for p in files.files if p.startswith("/Reports/")] == [
        "/Reports/q3-report/q3-report.epub"
    ]


async def test_add_passes_metadata_to_build():
    seen = {}

    def build(markdown, meta, out, *, images=None, **caps):
        seen.update(meta=meta, caps=caps)
        out.write_bytes(SAMPLE)
        return BuildReport(used={}, dropped=[])

    files = FakeFiles()
    publisher = Publisher(SETTINGS, FakeKavita(files), files, build=build)
    await publisher.add(
        markdown="# x",
        title="  Åsa's årsrapport ",
        collection=" Research ",
        summary="S",
        language="sv",
    )
    meta = seen["meta"]
    assert (meta.title, meta.author, meta.collection, meta.summary, meta.language, meta.slug) == (
        "Åsa's årsrapport",
        "Claude",
        "Research",
        "S",
        "sv",
        "asas-arsrapport",
    )
    assert seen["caps"] == {
        "max_markdown_bytes": SETTINGS.max_markdown_bytes,
        "max_image_bytes": SETTINGS.max_image_bytes,
    }


@pytest.mark.parametrize("title", ["", "   ", "x" * 201])
async def test_add_rejects_bad_title(title):
    publisher, _, files = make()
    with pytest.raises(InvalidTitle):
        await publisher.add(markdown="# x", title=title)
    assert files.files == {}


async def test_add_scan_now_waits_for_series():
    publisher, kavita, _ = make()
    result = await publisher.add(markdown="# Hi", title="Q3 Report", scan_now=True)
    assert kavita.scans == 1
    sid = result["series_id"]
    assert sid is not None
    assert result["url"] == f"https://k.example/library/2/series/{sid}"


async def test_add_scan_now_timeout_says_file_in_place():
    publisher, _, files = make(imports=False)
    result = await publisher.add(markdown="# Hi", title="Q3 Report", scan_now=True)
    assert result["series_id"] is None
    assert "in place" in result["note"]
    assert files.files


async def test_add_scan_now_kavita_down_after_upload():
    publisher, kavita, files = make()
    kavita.scan_error = KavitaUnreachable("Kavita is unreachable at http://kavita:5000: refused")
    result = await publisher.add(markdown="# Hi", title="Q3 Report", scan_now=True)
    assert files.files
    assert "in place" in result["note"] and "Kavita" in result["note"]


async def test_add_scan_now_forbidden_note():
    publisher, kavita, files = make()
    kavita.scan_error = KavitaForbidden("Kavita refused this: it needs an admin key")
    result = await publisher.add(markdown="# Hi", title="Q3 Report", scan_now=True)
    assert files.files
    assert "admin" in result["note"]


async def test_update_refuses_books_series():
    publisher, kavita, _ = make()
    sid = kavita.put("/books/x", library_id=BOOKS_ID)
    with pytest.raises(NotAManagedReport):
        await publisher.update(sid, summary="x")


async def test_update_moves_collection():
    publisher, kavita, files = make()
    files.files["/Reports/weekly-digest/weekly-digest.epub"] = SAMPLE  # collection "Weekly"
    sid = kavita.put("/reports/weekly-digest")
    result = await publisher.update(sid, collection="Research")
    assert kavita.removed == [("Weekly", sid)]
    assert kavita.added == [("Research", sid)]
    assert (
        read_info(files.files["/Reports/weekly-digest/weekly-digest.epub"]).collection == "Research"
    )
    assert result["collection"] == "Research"


async def test_update_clears_collection():
    publisher, kavita, files = make()
    files.files["/Reports/weekly-digest/weekly-digest.epub"] = SAMPLE
    sid = kavita.put("/reports/weekly-digest")
    await publisher.update(sid, collection="")
    assert kavita.removed == [("Weekly", sid)]
    assert kavita.added == []
    assert read_info(files.files["/Reports/weekly-digest/weekly-digest.epub"]).collection is None


async def test_update_summary_keeps_collection():
    publisher, kavita, files = make()
    files.files["/Reports/weekly-digest/weekly-digest.epub"] = SAMPLE
    sid = kavita.put("/reports/weekly-digest")
    result = await publisher.update(sid, summary="New summary")
    info = read_info(files.files["/Reports/weekly-digest/weekly-digest.epub"])
    assert (info.summary, info.collection) == ("New summary", "Weekly")
    assert kavita.added == kavita.removed == []
    assert result["summary"] == "New summary"


async def test_update_needs_a_change():
    publisher, kavita, files = make()
    files.files["/Reports/weekly-digest/weekly-digest.epub"] = SAMPLE
    sid = kavita.put("/reports/weekly-digest")
    with pytest.raises(ValueError):
        await publisher.update(sid)


async def test_delete_requires_confirm():
    publisher, kavita, files = make()
    files.files["/Reports/q3/q3.epub"] = SAMPLE
    sid = kavita.put("/reports/q3")
    with pytest.raises(ConfirmationRequired):
        await publisher.delete(sid, confirm=False)
    assert files.files


async def test_delete_removes_folder():
    publisher, kavita, files = make()
    files.files["/Reports/q3/q3.epub"] = SAMPLE
    sid = kavita.put("/reports/q3")
    result = await publisher.delete(sid, confirm=True, scan_now=True)
    assert list(files.files) == ["/Reports/.kavita-mcp"]  # only the placeholder is left
    assert sid not in kavita.series_by_id
    assert result["deleted"] is True


async def test_delete_refuses_books_series():
    publisher, kavita, _ = make()
    sid = kavita.put("/books/q3", library_id=BOOKS_ID)
    with pytest.raises(NotAManagedReport):
        await publisher.delete(sid, confirm=True)


# Kavita re-reads a book only when the file's mtime, cut to the minute, is later
# than its last scan (0.9.1.4, CacheHelper.IsFileUnmodifiedSinceCreationOrLastScan):
# a change within the same minute is ignored unless the scan is forced.


def scanned(kavita, sid, seconds_ago: float):
    from datetime import UTC, datetime, timedelta

    when = datetime.now(UTC) - timedelta(seconds=seconds_ago)
    kavita.series_by_id[sid]["lastFolderScanned"] = when.replace(tzinfo=None).isoformat()


async def test_update_scan_now_forces_series_scan():
    publisher, kavita, files = make()
    files.files["/Reports/weekly-digest/weekly-digest.epub"] = SAMPLE
    sid = kavita.put("/reports/weekly-digest")
    scanned(kavita, sid, 3600)
    result = await publisher.update(sid, summary="x", scan_now=True)
    assert kavita.series_scans == [(2, sid)]
    assert "re-reading" in result["note"]


async def test_update_soon_after_scan_forces_series_scan():
    publisher, kavita, files = make()
    files.files["/Reports/weekly-digest/weekly-digest.epub"] = SAMPLE
    sid = kavita.put("/reports/weekly-digest")
    scanned(kavita, sid, 5)
    await publisher.update(sid, summary="x")
    assert kavita.series_scans == [(2, sid)]


async def test_update_long_after_scan_relies_on_watcher():
    publisher, kavita, files = make()
    files.files["/Reports/weekly-digest/weekly-digest.epub"] = SAMPLE
    sid = kavita.put("/reports/weekly-digest")
    scanned(kavita, sid, 3600)
    result = await publisher.update(sid, summary="x")
    assert kavita.series_scans == []
    assert "about 6 minutes" in result["note"]


async def test_republish_soon_after_scan_forces_series_scan():
    publisher, kavita, files = make()
    files.files["/Reports/q3-report/q3-report.epub"] = SAMPLE
    sid = kavita.put("/reports/q3-report")
    scanned(kavita, sid, 5)
    result = await publisher.add(markdown="# Fixed", title="Q3 Report")
    assert kavita.series_scans == [(2, sid)]
    assert result["series_id"] == sid


async def test_forced_scan_forbidden_note():
    publisher, kavita, files = make()
    files.files["/Reports/weekly-digest/weekly-digest.epub"] = SAMPLE
    sid = kavita.put("/reports/weekly-digest")
    scanned(kavita, sid, 5)
    kavita.scan_error = KavitaForbidden("Kavita refused this: it needs an admin key")
    result = await publisher.update(sid, summary="x")
    assert "admin" in result["note"] and "minute" in result["note"]


async def test_add_scan_now_repeats_a_dropped_scan_request():
    # Kavita drops a library-scan request while another scan of that library runs
    # ("A duplicate request for Library Scan ... Skipping", TaskScheduler.cs).
    files = FakeFiles()
    kavita = FakeKavita(files)
    kavita.drop_scans = 2
    publisher = Publisher(
        SETTINGS, kavita, files, build=fake_build, poll_interval=0.01, rescan_interval=0.05
    )
    result = await publisher.add(markdown="# Hi", title="Q3 Report", scan_now=True)
    assert result["series_id"] is not None
    assert kavita.scans == 3


async def test_update_collection_failure_leaves_epub_unchanged():
    publisher, kavita, files = make()
    path = "/Reports/weekly-digest/weekly-digest.epub"
    files.files[path] = SAMPLE
    sid = kavita.put("/reports/weekly-digest")
    kavita.collection_error = KavitaUnreachable("Kavita is unreachable")
    with pytest.raises(KavitaUnreachable):
        await publisher.update(sid, collection="Research")
    assert read_info(files.files[path]).collection == "Weekly"
    kavita.collection_error = None  # a retry settles on the right state
    await publisher.update(sid, collection="Research")
    assert kavita.removed == [("Weekly", sid)]
    assert kavita.added == [("Research", sid)]
    assert read_info(files.files[path]).collection == "Research"


async def test_delete_keeps_reports_folder_non_empty():
    # Kavita aborts every scan of a library whose root folder is empty, so the
    # last report's series would stay forever (ScannerService.CheckMounts).
    publisher, kavita, files = make()
    files.files["/Reports/q3/q3.epub"] = SAMPLE
    sid = kavita.put("/reports/q3")
    await publisher.delete(sid, confirm=True)
    assert list(files.files) == ["/Reports/.kavita-mcp"]


@pytest.mark.parametrize(
    "error",
    [KavitaUnreachable("Kavita is unreachable"), KavitaForbidden("needs an admin key")],
)
async def test_delete_scan_now_failure_note_says_deleted(error):
    publisher, kavita, files = make()
    files.files["/Reports/q3/q3.epub"] = SAMPLE
    sid = kavita.put("/reports/q3")
    # another report remains, so the delete goes through the library scan
    files.files["/Reports/other/other.epub"] = SAMPLE
    kavita.put("/reports/other")
    kavita.scan_error = error
    result = await publisher.delete(sid, confirm=True, scan_now=True)
    assert "in place" not in result["note"]
    assert "deleted" in result["note"]


# Kavita removes nothing in a scan that finds no series at all, so the last
# report's series would stay: kavita-mcp deletes it in Kavita itself.


async def test_delete_last_report_deletes_series_in_kavita():
    publisher, kavita, files = make()
    files.files["/Reports/q3/q3.epub"] = SAMPLE
    sid = kavita.put("/reports/q3")
    result = await publisher.delete(sid, confirm=True)
    assert kavita.deleted == [sid]
    assert sid not in kavita.series_by_id
    assert "removed" in result["note"]


async def test_delete_with_other_reports_leaves_it_to_the_scan():
    publisher, kavita, files = make()
    files.files["/Reports/q3/q3.epub"] = SAMPLE
    files.files["/Reports/other/other.epub"] = SAMPLE
    sid = kavita.put("/reports/q3")
    kavita.put("/reports/other")
    await publisher.delete(sid, confirm=True, scan_now=True)
    assert kavita.deleted == []
    assert sid not in kavita.series_by_id


async def test_delete_last_report_without_admin_says_so():
    publisher, kavita, files = make()
    files.files["/Reports/q3/q3.epub"] = SAMPLE
    sid = kavita.put("/reports/q3")
    kavita.scan_error = KavitaForbidden("Kavita refused this: it needs an admin key")
    result = await publisher.delete(sid, confirm=True)
    assert "deleted" in result["note"] and "admin" in result["note"]
    assert "next report" in result["note"]


# -- uploads, images and edits ---------------------------------------------------

from kavita_mcp.edits import Edit, EditFailed  # noqa: E402
from kavita_mcp.epub import MissingImages  # noqa: E402
from tests.images import png  # noqa: E402

SRC = "/.kavita-mcp/q3-report/"
PNG_SHA = hashlib.sha256(png()).hexdigest()
EPUB = "/Reports/q3-report/q3-report.epub"


def missing_build(markdown, meta, out, *, images=None, **_caps):
    raise MissingImages("The markdown shows images that haven't been uploaded: x.png")


async def test_add_reports_images_and_verified_book():
    publisher, _, files = make()
    files.files[SRC + "images/layers.png"] = png()
    files.files[SRC + "images/spare.png"] = png()
    result = await publisher.add(markdown="# A\n\n![L](layers.png)\n", title="Q3 Report")
    assert result["images"] == [
        {"name": "layers.png", "bytes": len(png()), "sha256": PNG_SHA, "shown": 1}
    ]
    assert result["unused_images"] == ["spare.png"]
    assert result["book"]["verified"] is True
    assert result["book"]["sha256"] == hashlib.sha256(files.files[EPUB]).hexdigest()
    assert result["markdown"]["from"] == "argument"
    assert files.files[SRC + "source.md"] == b"# A\n\n![L](layers.png)\n"


async def test_add_from_uploaded_draft_consumes_it():
    publisher, _, files = make()
    files.files[SRC + "draft.md"] = b"# Long report"
    result = await publisher.add(markdown=None, title="Q3 Report")
    assert result["markdown"] == {
        "from": "uploaded draft",
        "bytes": 13,
        "sha256": hashlib.sha256(b"# Long report").hexdigest(),
    }
    assert files.files[SRC + "source.md"] == b"# Long report"
    assert SRC + "draft.md" not in files.files


async def test_add_without_markdown_or_draft():
    publisher, _, files = make()
    with pytest.raises(NoMarkdown, match="document.md"):
        await publisher.add(markdown=None, title="Q3 Report")
    assert not files.files


async def test_missing_image_publishes_nothing():
    files = FakeFiles()
    publisher = Publisher(SETTINGS, FakeKavita(files), files, build=missing_build)
    files.files[SRC + "draft.md"] = b"# x"
    with pytest.raises(MissingImages):
        await publisher.add(markdown=None, title="Q3 Report")
    assert EPUB not in files.files and SRC + "source.md" not in files.files
    assert SRC + "draft.md" in files.files  # kept for the next try


async def test_book_cap():
    settings = Settings.from_env({"KAVITA_API_KEY": "k" * 20, "MAX_BOOK_BYTES": "100"})
    files = FakeFiles()
    publisher = Publisher(settings, FakeKavita(files), files, build=fake_build)
    files.files[SRC + "images/a.png"] = b"\0" * 200
    with pytest.raises(BookTooLarge, match="MAX_BOOK_BYTES"):
        await publisher.add(markdown="# x", title="Q3 Report")


async def published(source: bytes | None = b"# A\n\n*Diagram: Six layers over one estate.*\n"):
    publisher, kavita, files = make()
    files.files[EPUB] = rewrite_metadata(SAMPLE, summary="Old", collection="Research")
    if source is not None:
        files.files[SRC + "source.md"] = source
    sid = kavita.put("/reports/q3-report")
    return publisher, kavita, files, sid


async def test_update_edits_add_an_image_without_resending():
    publisher, kavita, files, sid = await published()
    files.files[SRC + "images/layers.png"] = png()
    result = await publisher.update(
        sid,
        edits=[Edit(paragraph_starting_with="Diagram: Six layers", new_text="![Six](layers.png)")],
    )
    assert files.files[SRC + "source.md"] == b"# A\n\n![Six](layers.png)\n"
    assert result["edits"] == [{"edit": 1, "replaced_chars": 38, "new_chars": 18}]
    assert result["images"] == [
        {"name": "layers.png", "bytes": len(png()), "sha256": PNG_SHA, "shown": 1}
    ]
    assert result["book"]["verified"] is True
    # Metadata carried over from the published EPUB.
    assert (result["summary"], result["collection"]) == ("Old", "Research")
    assert kavita.added == [] and kavita.removed == []
    assert "recovered_source" not in result


async def test_update_edits_and_collection_together():
    publisher, kavita, files, sid = await published()
    result = await publisher.update(sid, edits=[], collection="Work")
    assert result["collection"] == "Work"
    assert kavita.removed == [("Research", sid)] and kavita.added == [("Work", sid)]
    assert read_info(files.files[EPUB]).collection == "Work"


async def test_update_failed_edit_changes_nothing():
    publisher, _, files, sid = await published()
    before = dict(files.files)
    with pytest.raises(EditFailed, match="matches nothing"):
        await publisher.update(sid, edits=[Edit(old_text="absent", new_text="x")])
    assert files.files == before


async def test_update_recovers_source_of_an_old_report():
    seen = {}

    def recover(epub):
        seen["epub"] = epub.read_bytes()
        return "# A\n\n![Old](file0.png)\n\n*Diagram: Six layers.*\n", {"file0.png": png()}

    files = FakeFiles()
    kavita = FakeKavita(files)
    publisher = Publisher(SETTINGS, kavita, files, build=fake_build, recover=recover)
    files.files[EPUB] = SAMPLE
    sid = kavita.put("/reports/q3-report")
    result = await publisher.update(
        sid, edits=[Edit(paragraph_starting_with="Diagram: Six", new_text="New.")]
    )
    assert seen["epub"] == SAMPLE
    assert files.files[SRC + "source.md"] == b"# A\n\n![Old](epub-file0.png)\n\nNew.\n"
    assert files.files[SRC + "images/epub-file0.png"] == png()
    assert "rebuilt from the EPUB" in result["recovered_source"]
    assert result["images"][0]["name"] == "epub-file0.png"


async def test_delete_removes_sources():
    publisher, _, files, sid = await published()
    files.files["/Reports/other/other.epub"] = SAMPLE
    await publisher.delete(sid, confirm=True)
    assert not [p for p in files.files if p.startswith(SRC)]


async def test_update_build_failure_leaves_kavita_and_book_alone():
    files = FakeFiles()
    kavita = FakeKavita(files)
    publisher = Publisher(SETTINGS, kavita, files, build=missing_build)
    files.files[EPUB] = rewrite_metadata(SAMPLE, summary="Old", collection="Research")
    files.files[SRC + "source.md"] = b"# A\n"
    sid = kavita.put("/reports/q3-report")
    before = dict(files.files)
    with pytest.raises(MissingImages):
        await publisher.update(sid, edits=[], collection="Work")
    assert kavita.added == [] and kavita.removed == []
    assert files.files == before
