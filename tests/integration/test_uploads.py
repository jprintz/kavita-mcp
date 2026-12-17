"""Large reports and images through upload_part, and editing a published report,
against the throwaway (see conftest.py): real File Browser, real Kavita."""

import asyncio
import base64
import hashlib
import io
import re
import zipfile

import httpx
import pytest
from mcp import Client

from tests.images import png
from tests.integration.conftest import eventually

pytestmark = pytest.mark.integration

PART = 48_000  # what an agent with a 64 KB per-call limit sends


async def upload(client: Client, title: str, file: str, data: bytes) -> dict:
    """Send a file like an agent would: base64, split into PART-sized calls, in parallel."""
    text = base64.b64encode(data).decode()
    parts = [text[i : i + PART] for i in range(0, len(text), PART)]
    sha = hashlib.sha256(data).hexdigest()

    async def one(i: int) -> dict:
        args = {"title": title, "file": file, "part": i + 1, "parts": len(parts), "data": parts[i]}
        if i == 0:
            args["sha256"] = sha
        r = await client.call_tool("upload_part", args)
        assert not r.is_error, r.content[0].text
        return __import__("json").loads(r.content[0].text)

    results = await asyncio.gather(*(one(i) for i in range(len(parts))))
    done = [r for r in results if r["complete"]]
    assert len(done) == 1, results
    assert done[0]["sha256"] == sha and done[0]["verified"] and done[0]["sha256_matches"]
    return done[0]


async def call(client: Client, tool: str, args: dict) -> dict:
    r = await client.call_tool(tool, args)
    assert not r.is_error, r.content[0].text
    return __import__("json").loads(r.content[0].text)


async def download_epub(env, slug: str) -> bytes:
    async with httpx.AsyncClient(base_url=env["FILEBROWSER_URL"], timeout=60) as fb:
        token = (await fb.post("/api/login", content=b"{}")).text
        r = await fb.get(f"/api/raw/Reports/{slug}/{slug}.epub", headers={"X-Auth": token})
        r.raise_for_status()
        return r.content


def images_in_order(epub: bytes) -> list[bytes]:
    """The image bytes each <img> in reading order points at."""
    with zipfile.ZipFile(io.BytesIO(epub)) as z:
        chapters = sorted(n for n in z.namelist() if re.search(r"ch\d+\.xhtml$", n))
        out = []
        for ch in chapters:
            for src in re.findall(r'<img src="\.\./([^"]+)"', z.read(ch).decode()):
                out.append(z.read(f"EPUB/{src}"))
        return out


async def test_large_report_with_dozens_of_full_size_images(env, kavita, unique):
    title = f"Big illustrated report {unique}"
    images = {f"figure-{i:02d}.png": png(260, 260, noise=True) for i in range(36)}  # ~200 KB each
    sections = []
    for i, name in enumerate(images):
        body = f"Paragraph {i} " + "lorem ipsum dolor sit amet " * 400
        sections.append(f"# Section {i}\n\n{body}\n\n![Figure {i}]({name})\n")
    markdown = "\n".join(sections)
    assert len(markdown) > 300_000 and sum(map(len, images.values())) > 6_000_000

    async with Client(env["KAVITA_MCP_URL"]) as client:
        for name, data in images.items():
            await upload(client, title, name, data)
        await upload(client, title, "document.md", markdown.encode())
        status = await call(client, "upload_status", {"title": title})
        assert len(status["images"]) == 36 and not status["incomplete_uploads"]
        result = await call(client, "add_document", {"title": title, "scan_now": True})

    assert result["series_id"], result
    assert result["book"]["verified"] is True
    assert result["markdown"]["sha256"] == hashlib.sha256(markdown.encode()).hexdigest()
    assert [i["name"] for i in result["images"]] == sorted(images)
    assert "unused_images" not in result and "dropped_images" not in result
    epub = await download_epub(env, result["slug"])
    assert hashlib.sha256(epub).hexdigest() == result["book"]["sha256"]
    assert images_in_order(epub) == list(images.values())  # every image, in place, byte-exact
    detail = (await kavita.get(f"/api/Series/{result['series_id']}")).json()
    assert detail["pages"] > 0


async def test_edit_adds_images_in_place_and_keeps_progress(env, kavita, unique):
    title = f"Agentic platform {unique}"
    captions = [
        "*Diagram: Six layers over one estate. Bottom to top: data, identity, tools.*",
        "*Diagram: Every action, human or agent, passes the action broker.*",
        "*Diagram: Four phases over 36 months, with three gates.*",
    ]
    markdown = "\n\n".join(
        f"# Part {i}\n\n" + "Text text text. " * 200 + f"\n\n{c}\n\nAfter {i}."
        for i, c in enumerate(captions)
    )
    async with Client(env["KAVITA_MCP_URL"]) as client:
        first = await call(
            client, "add_document", {"title": title, "markdown": markdown, "scan_now": True}
        )
        sid = first["series_id"]
        assert sid
        # Read some of it.
        volumes = (await kavita.get("/api/Series/volumes", params={"seriesId": sid})).json()
        chapter = volumes[0]["chapters"][0]
        progress = {
            "volumeId": volumes[0]["id"],
            "chapterId": chapter["id"],
            "pageNum": 1,
            "seriesId": sid,
            "libraryId": int(env["REPORTS_LIBRARY_ID"]),
        }
        (await kavita.post("/api/Reader/progress", json=progress)).raise_for_status()

        diagrams = {
            "layers.png": png(1000, 600, noise=True),
            "broker.png": png(800, 500, noise=True),
            "roadmap.png": png(1200, 400, noise=True),
        }
        for name, data in diagrams.items():
            await upload(client, None or title, name, data)
        edits = [
            {"paragraph_starting_with": "Diagram: Six layers over one estate",
             "new_text": "![Six layers over one estate](layers.png)"},
            {"paragraph_starting_with": "Diagram: Every action, human or agent",
             "new_text": "![Action broker path](broker.png)"},
            {"paragraph_starting_with": "Diagram: Four phases over 36 months",
             "new_text": "![Roadmap: four phases and three gates](roadmap.png)"},
        ]  # fmt: skip
        result = await call(
            client, "update_document", {"series_id": sid, "edits": edits, "scan_now": True}
        )

    assert result["book"]["verified"] is True
    assert [e["edit"] for e in result["edits"]] == [1, 2, 3]
    assert {i["name"]: i["shown"] for i in result["images"]} == dict.fromkeys(diagrams, 1)
    epub = await download_epub(env, first["slug"])
    assert images_in_order(epub) == list(diagrams.values())
    text = zipfile.ZipFile(io.BytesIO(epub)).read
    assert b"Diagram:" not in b"".join(
        text(n) for n in zipfile.ZipFile(io.BytesIO(epub)).namelist() if n.endswith(".xhtml")
    )

    async def kavita_sees_new_version():
        r = await kavita.get(f"/api/Series/{sid}")
        return r.status_code == 200 and r.json()["pagesRead"] >= 1 and r.json()["id"] == sid

    assert await eventually(kavita_sees_new_version)
    found = (
        await kavita.post(
            "/api/Series/v2",
            json={
                "statements": [
                    {"field": 24, "comparison": 0, "value": f"/reports/{first['slug']}"}
                ],
                "combination": 1,
            },
        )
    ).json()
    assert [s["id"] for s in found] == [sid]  # the same book, not a new one


async def test_edit_recovers_report_published_before_sources(env, kavita, unique):
    title = f"Old style report {unique}"
    dot = base64.b64encode(png(6, 6)).decode()
    markdown = (
        f"# Old\n\nIntro.\n\n![Existing](data:image/png;base64,{dot})\n\n"
        "*Diagram: Six layers over one estate*\n\nEnd.\n"
    )
    async with Client(env["KAVITA_MCP_URL"]) as client:
        first = await call(
            client, "add_document", {"title": title, "markdown": markdown, "scan_now": True}
        )
        slug, sid = first["slug"], first["series_id"]
        # Make it look like a report published before sources were kept.
        async with httpx.AsyncClient(base_url=env["FILEBROWSER_URL"]) as fb:
            token = (await fb.post("/api/login", content=b"{}")).text
            r = await fb.delete(f"/api/resources/.kavita-mcp/{slug}/", headers={"X-Auth": token})
            assert r.status_code in (200, 204)
        await upload(client, title, "layers.png", png(300, 200, noise=True))
        result = await call(
            client,
            "update_document",
            {
                "series_id": sid,
                "edits": [
                    {
                        "paragraph_starting_with": "Diagram: Six layers",
                        "new_text": "![Six layers](layers.png)",
                    }
                ],
            },
        )
    assert "rebuilt from the EPUB" in result["recovered_source"]
    assert sorted(i["name"] for i in result["images"]) == ["epub-file0.png", "layers.png"]
    assert len(images_in_order(await download_epub(env, slug))) == 2


async def test_bad_upload_is_refused_with_a_clear_error(env, unique):
    title = f"Bad upload {unique}"
    data = base64.b64encode(png(50, 50, noise=True)).decode()
    async with Client(env["KAVITA_MCP_URL"]) as client:
        r = await client.call_tool(
            "upload_part",
            {
                "title": title,
                "file": "x.png",
                "part": 1,
                "parts": 1,
                "data": data,
                "sha256": "0" * 64,
            },
        )
        assert r.is_error and "sha256" in r.content[0].text
        r = await client.call_tool(
            "add_document", {"title": title, "markdown": "# T\n\n![x](x.png)\n"}
        )
        assert r.is_error and "x.png" in r.content[0].text
