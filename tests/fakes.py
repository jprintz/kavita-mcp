"""In-memory stand-ins for Kavita and File Browser, for tool-level tests."""

import hashlib
from contextlib import contextmanager
from pathlib import Path

from kavita_mcp.images import ImageFile
from kavita_mcp.kavita import KavitaNotFound

REPORTS_ID = 2
BOOKS_ID = 1


class FakeFiles:
    """File Browser: path -> bytes."""

    def __init__(self):
        self.files: dict[str, bytes] = {}

    async def exists(self, path: str) -> bool:
        return path in self.files

    async def upload(self, path: str, data: bytes) -> None:
        self.files[path] = data

    async def download(self, path: str) -> bytes:
        return self.files[path]

    async def delete(self, path: str) -> bool:
        hit = [p for p in self.files if p.startswith(path)]
        for p in hit:
            del self.files[p]
        return bool(hit)

    async def list_dir(self, path: str) -> list[str]:
        return sorted({p[len(path) :].split("/")[0] for p in self.files if p.startswith(path)})

    async def list_items(self, path: str, *, missing_ok: bool = False) -> list[dict]:
        names = await self.list_dir(path)
        if not names and not missing_ok:
            raise KeyError(path)
        out = []
        for n in names:
            full = path + n
            is_dir = full not in self.files
            out.append({"name": n, "size": 0 if is_dir else len(self.files[full]), "isDir": is_dir})
        return out

    async def upload_file(self, path: str, local: Path) -> None:
        self.files[path] = local.read_bytes()

    async def download_file(self, path: str, local: Path) -> str:
        local.write_bytes(self.files[path])
        return hashlib.sha256(self.files[path]).hexdigest()

    def image_file(self, path: str, size: int) -> ImageFile:
        data = self.files[path]

        @contextmanager
        def chunks():
            yield iter([data[i : i + 1000] for i in range(0, len(data), 1000)])

        return ImageFile(size=size, chunks=chunks)

    async def sha256(self, path: str) -> str | None:
        if path not in self.files:
            return None
        return hashlib.sha256(self.files[path]).hexdigest()


class FakeKavita:
    """Kavita with a Books and a Reports library; a scan mirrors FakeFiles."""

    def __init__(self, files: FakeFiles, *, imports: bool = True):
        self.files = files
        self.imports = imports  # False: scans never pick anything up
        self.scan_error: Exception | None = None
        self.scans = 0
        self.drop_scans = 0  # Kavita drops a scan request while a scan runs: ignore this many
        self.collection_error: Exception | None = None
        self.series_scans: list[tuple[int, int]] = []
        self.deleted: list[int] = []
        self.series_by_id: dict[int, dict] = {}
        self.added: list[tuple[str, int]] = []
        self.removed: list[tuple[str, int]] = []
        self.next_id = 100

    def put(self, folder: str, *, library_id: int = REPORTS_ID, name: str = "x") -> int:
        self.next_id += 1
        self.series_by_id[self.next_id] = {
            "id": self.next_id,
            "name": name,
            "folderPath": folder,
            "libraryId": library_id,
            "libraryName": "Reports" if library_id == REPORTS_ID else "Books",
            "pages": 3,
            "pagesRead": 0,
            "wordCount": 100,
            "created": "2026-10-28T10:00:00",
            "lastFolderScanned": "2000-01-01T00:00:00",
        }
        return self.next_id

    async def health(self) -> bool:
        return True

    async def libraries(self) -> list[dict]:
        return [
            {"id": BOOKS_ID, "name": "Books", "folders": ["/books"]},
            {"id": REPORTS_ID, "name": "Reports", "folders": ["/reports/"]},
        ]

    async def series(self, series_id: int) -> dict:
        if series_id not in self.series_by_id:
            raise KavitaNotFound(f"Kavita has no such item (/api/Series/{series_id})")
        return self.series_by_id[series_id]

    async def series_by_folder(self, folder: str) -> dict | None:
        return next((s for s in self.series_by_id.values() if s["folderPath"] == folder), None)

    async def scan_library(self, library_id: int) -> None:
        if self.scan_error:
            raise self.scan_error
        self.scans += 1
        if self.drop_scans:
            self.drop_scans -= 1
            return
        if not self.imports:
            return
        folders = {"/reports/" + p.split("/")[2] for p in self.files.files if p.count("/") == 3}
        if not folders:
            return  # like Kavita: a scan that finds no series removes none either
        for sid, s in list(self.series_by_id.items()):
            if s["libraryId"] == REPORTS_ID and s["folderPath"] not in folders:
                del self.series_by_id[sid]
        for folder in folders:
            if await self.series_by_folder(folder) is None:
                self.put(folder)

    async def delete_series(self, series_id: int) -> None:
        if self.scan_error:
            raise self.scan_error
        self.deleted.append(series_id)
        self.series_by_id.pop(series_id, None)

    async def scan_series(self, library_id: int, series_id: int) -> None:
        if self.scan_error:
            raise self.scan_error
        self.series_scans.append((library_id, series_id))

    async def server_time(self):
        from datetime import UTC, datetime

        return datetime.now(UTC)

    async def add_to_collection(self, series_id: int, title: str) -> int:
        if self.collection_error:
            raise self.collection_error
        self.added.append((title, series_id))
        return 1

    async def remove_from_collection(self, series_id: int, title: str) -> None:
        if self.collection_error:
            raise self.collection_error
        self.removed.append((title, series_id))
