"""Async client for File Browser's HTTP API (v2.63, login method "noauth").

kavita-mcp writes books through File Browser instead of mounting the library:
File Browser owns the folder (Podman re-owns it to File Browser's user namespace
at every start) and makes files 0644 and folders 0755, which Kavita needs.
"""

import asyncio
import hashlib
from collections.abc import AsyncIterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote

import httpx

from kavita_mcp.errors import KavitaMcpError
from kavita_mcp.images import ImageFile


class UploadServiceError(KavitaMcpError):
    pass


class UploadUnreachable(UploadServiceError):
    pass


CHUNK = 1024 * 1024


async def _read_chunks(path: Path) -> AsyncIterator[bytes]:
    with path.open("rb") as f:
        while chunk := await asyncio.to_thread(f.read, CHUNK):
            yield chunk


class FileBrowserClient:
    def __init__(
        self, base_url: str, *, http: httpx.AsyncClient | None = None, timeout: float = 60.0
    ):
        self._base = base_url.rstrip("/")
        self._http = http or httpx.AsyncClient(timeout=timeout)
        self._timeout = timeout
        self._token: str | None = None
        self._login_lock = asyncio.Lock()

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _send(self, method: str, url: str, **kwargs) -> httpx.Response:
        try:
            return await self._http.request(method, url, **kwargs)
        except httpx.TransportError as e:
            raise UploadUnreachable(
                f"The upload service is unreachable at {self._base}: {e}"
            ) from None

    async def _login(self, stale: str | None) -> str:
        async with self._login_lock:
            if self._token is None or self._token == stale:
                # noauth: an empty login returns a token (2 h) for File Browser's only user.
                r = await self._send("POST", f"{self._base}/api/login", content=b"{}")
                if r.status_code != 200:
                    raise UploadServiceError(
                        f"The upload service refused the login ({r.status_code})"
                    )
                self._token = r.text.strip()
            return self._token

    async def _request(self, method: str, api: str, path: str, **kwargs) -> httpx.Response:
        url = f"{self._base}/api/{api}{quote(path)}"
        token = await self._login(None)
        r = await self._send(method, url, headers={"X-Auth": token}, **kwargs)
        if r.status_code == 401:  # token expired: log in again, once
            token = await self._login(token)
            r = await self._send(method, url, headers={"X-Auth": token}, **kwargs)
            if r.status_code == 401:
                raise UploadServiceError("The upload service keeps refusing the login token")
        return r

    @staticmethod
    def _fail(r: httpx.Response, what: str) -> None:
        raise UploadServiceError(f"The upload service failed to {what} ({r.status_code})")

    async def upload(self, path: str, data: bytes) -> None:
        r = await self._request(
            "POST", "resources", path, params={"override": "true"}, content=data
        )
        if r.status_code != 200:
            self._fail(r, f"write {path}")

    async def upload_file(self, path: str, local: Path) -> None:
        """Upload a local file without reading it into memory."""
        url = f"{self._base}/api/resources{quote(path)}"
        token = None
        for _ in (1, 2):
            token = await self._login(token)
            r = await self._send(
                "POST",
                url,
                headers={"X-Auth": token, "Content-Length": str(local.stat().st_size)},
                params={"override": "true"},
                content=_read_chunks(local),
            )
            if r.status_code == 401:
                continue  # token expired: log in again, once
            if r.status_code != 200:
                self._fail(r, f"write {path}")
            return
        raise UploadServiceError("The upload service keeps refusing the login token")

    async def download_file(self, path: str, local: Path) -> str:
        """Download into a local file without holding it in memory; returns its sha256."""
        digest = hashlib.sha256()
        token = None
        for _ in (1, 2):
            token = await self._login(token)
            url = f"{self._base}/api/raw{quote(path)}"
            try:
                async with self._http.stream("GET", url, headers={"X-Auth": token}) as r:
                    if r.status_code == 401:
                        continue
                    if r.status_code != 200:
                        self._fail(r, f"read {path}")
                    with local.open("wb") as f:
                        async for chunk in r.aiter_bytes(CHUNK):
                            digest.update(chunk)
                            f.write(chunk)
                    return digest.hexdigest()
            except httpx.TransportError as e:
                raise UploadUnreachable(
                    f"The upload service is unreachable at {self._base}: {e}"
                ) from None
        raise UploadServiceError("The upload service keeps refusing the login token")

    def image_file(self, path: str, size: int) -> ImageFile:
        """A file the build (in a worker thread) streams straight from File Browser,
        so an image is never copied to /tmp, which is memory in a read-only container."""
        base, timeout = self._base, self._timeout

        @contextmanager
        def chunks():
            try:
                with httpx.Client(timeout=timeout) as http:
                    token = self._token
                    for _ in (1, 2):
                        if token is None:
                            r = http.post(f"{base}/api/login", content=b"{}")
                            if r.status_code != 200:
                                self._fail(r, "log in")
                            token = r.text.strip()
                        url = f"{base}/api/raw{quote(path)}"
                        with http.stream("GET", url, headers={"X-Auth": token}) as r:
                            if r.status_code == 401:
                                token = None  # expired: log in again, once
                                continue
                            if r.status_code != 200:
                                self._fail(r, f"read {path}")
                            yield r.iter_bytes(CHUNK)
                            return
                    raise UploadServiceError("The upload service keeps refusing the login token")
            except httpx.TransportError as e:
                raise UploadUnreachable(
                    f"The upload service is unreachable at {base}: {e}"
                ) from None

        return ImageFile(size=size, chunks=chunks)

    async def download(self, path: str) -> bytes:
        r = await self._request("GET", "raw", path)
        if r.status_code != 200:
            self._fail(r, f"read {path}")
        return r.content

    async def delete(self, path: str) -> bool:
        r = await self._request("DELETE", "resources", path)
        if r.status_code == 404:
            return False
        if r.status_code not in (200, 204):
            self._fail(r, f"delete {path}")
        return True

    async def exists(self, path: str) -> bool:
        r = await self._request("GET", "resources", path)
        if r.status_code == 404:
            return False
        if r.status_code != 200:
            self._fail(r, f"look up {path}")
        return True

    async def list_dir(self, path: str) -> list[str]:
        return [item["name"] for item in await self.list_items(path)]

    async def list_items(self, path: str, *, missing_ok: bool = False) -> list[dict]:
        """A folder's entries: {name, size, isDir}. missing_ok: [] for no such folder."""
        r = await self._request("GET", "resources", path)
        if r.status_code == 404 and missing_ok:
            return []
        if r.status_code != 200:
            self._fail(r, f"list {path}")
        return [
            {"name": i["name"], "size": i.get("size", 0), "isDir": bool(i.get("isDir"))}
            for i in r.json().get("items") or []
        ]

    async def sha256(self, path: str) -> str | None:
        """The file's sha256 as File Browser computes it, None if there is no such file."""
        r = await self._request("GET", "resources", path, params={"checksum": "sha256"})
        if r.status_code == 404:
            return None
        if r.status_code != 200:
            self._fail(r, f"read the checksum of {path}")
        return (r.json().get("checksums") or {}).get("sha256")
