"""Streaming downloads of catalog files.

The bytes go to a writer the caller supplies (a staging file through OpenDAL, say), never to a
path this module picks. Server-supplied file names (`Content-Disposition`, the URL's last
segment) are ignored: the caller names the file, and `Download.extension` is derived from the
media type only.
"""

import hashlib
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass

from .http import CatalogHttp, declared_length
from .models import CatalogError, NotFound, ResponseTooLarge

Writer = Callable[[bytes], Awaitable[None]]

EXTENSIONS = {
    "application/epub+zip": ".epub",
    "application/kepub+zip": ".kepub.epub",
    "application/x-mobipocket-ebook": ".mobi",
    "application/vnd.amazon.ebook": ".azw3",
    "application/pdf": ".pdf",
    "application/zip": ".zip",
    "application/x-zip-compressed": ".zip",
    "text/plain": ".txt",
    "text/html": ".html",
    "application/xhtml+xml": ".xhtml",
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4b",
    "audio/x-m4b": ".m4b",
    "audio/ogg": ".ogg",
    "image/jpeg": ".jpg",
    "image/png": ".png",
}


def extension_for(media_type: str) -> str:
    """A safe extension for a media type, or `.bin` if it is unknown."""
    return EXTENSIONS.get(media_type.split(";")[0].strip().lower(), ".bin")


@dataclass(frozen=True, slots=True)
class Download:
    url: str
    """The final URL, after redirects."""
    media_type: str
    """What the server said it sent, without parameters; may be generic."""
    size: int
    sha256: str
    extension: str


async def download(
    http: CatalogHttp,
    url: str,
    write: Writer,
    *,
    max_bytes: int,
    allowed_hosts: Iterable[str] | None = None,
    media_type_hint: str | None = None,
    headers: Mapping[str, str] | None = None,
    private_headers: Iterable[str] = (),
    exact_hosts: bool = False,
    deadline: float | None = None,
) -> Download:
    """Stream `url` into `write`, stopping with ResponseTooLarge past `max_bytes`.

    Part of the file may already have been written when an error is raised; the caller discards
    it. `media_type_hint` (from the catalog entry) chooses the extension when the server sends a
    generic type such as `application/octet-stream`. `headers` (credentials, say) are added to the
    request; see `CatalogHttp.stream` for `private_headers` and `exact_hosts`. The whole
    download must finish within `deadline` seconds (default `http.download_deadline`); the
    writer is where callers check for cancellation between chunks.
    """
    async with http.stream(
        url,
        allowed_hosts=allowed_hosts,
        headers={**(headers or {}), "Accept-Encoding": "identity"},
        private_headers=private_headers,
        exact_hosts=exact_hosts,
        deadline=http.download_deadline if deadline is None else deadline,
    ) as response:
        if response.status_code in (404, 410):
            raise NotFound(f"{response.url.host} answered {response.status_code}")
        if response.status_code != 200:
            raise CatalogError(f"{response.url.host} answered {response.status_code}")
        declared = declared_length(response)
        if declared is not None and declared > max_bytes:
            raise ResponseTooLarge(f"{declared} bytes is over the {max_bytes}-byte limit")
        digest = hashlib.sha256()
        size = 0
        # Decoded bytes are counted, so a compressed response cannot expand past the limit.
        async for chunk in response.aiter_bytes():
            size += len(chunk)
            if size > max_bytes:
                raise ResponseTooLarge(f"download is over the {max_bytes}-byte limit")
            digest.update(chunk)
            await write(chunk)
        served = response.headers.get("Content-Type", "").split(";")[0].strip().lower()
        final_url = str(response.url)
    chosen = served
    if media_type_hint and (not served or extension_for(served) == ".bin"):
        chosen = media_type_hint.split(";")[0].strip().lower()
    return Download(
        url=final_url,
        media_type=chosen or "application/octet-stream",
        size=size,
        sha256=digest.hexdigest(),
        extension=extension_for(chosen),
    )
