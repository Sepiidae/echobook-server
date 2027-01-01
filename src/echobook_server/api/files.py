"""Serving stored files safely: HTTP Range for seeking, ETags, and headers that stop a browser
from ever treating an uploaded file as a page (no HTML, no SVG, no sniffing)."""

import re
from collections.abc import AsyncIterator, Callable
from urllib.parse import quote

from fastapi import HTTPException, Request, Response, status
from fastapi.responses import StreamingResponse

# The only types served as themselves. Anything else goes out as a download of octet-stream.
SAFE_TYPES = {
    "application/epub+zip",
    "application/pdf",
    "application/vnd.comicbook+zip",
    "application/vnd.comicbook-rar",
    "application/x-cb7",
    "application/x-mobipocket-ebook",
    "audio/mp4",
    "audio/mpeg",
    "audio/flac",
    "audio/ogg",
    "audio/ogg; codecs=opus",
    "image/jpeg",
    "image/png",
    "image/gif",
    "image/webp",
}
INLINE_PREFIXES = ("audio/", "image/")
type BodyFactory = Callable[[int, int], AsyncIterator[bytes]]  # (start, length) -> bytes
_RANGE = re.compile(r"^bytes=(\d*)-(\d*)$")


def safe_type(media_type: str) -> str:
    return media_type if media_type in SAFE_TYPES else "application/octet-stream"


def disposition(filename: str, media_type: str) -> str:
    """RFC 6266: an ASCII fallback plus the UTF-8 name. Audio and images play inline; anything
    else is an attachment."""
    kind = "inline" if safe_type(media_type).startswith(INLINE_PREFIXES) else "attachment"
    name = filename.rsplit("/", 1)[-1]
    ascii_name = re.sub(r"[^A-Za-z0-9 ._()-]", "_", name)[:150] or "download"
    return f"{kind}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name, safe='')}"


def base_headers(etag: str, media_type: str, filename: str, cache: str) -> dict[str, str]:
    return {
        "ETag": f'"{etag}"',
        "Accept-Ranges": "bytes",
        "Cache-Control": cache,
        "Content-Disposition": disposition(filename, media_type),
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; sandbox",
        "Cross-Origin-Resource-Policy": "same-origin",
    }


def parse_range(header: str | None, size: int) -> tuple[int, int] | None:
    """(start, end inclusive) for a single `bytes=` range, or None to send the whole file.
    Unsatisfiable ranges raise 416. Several ranges are answered with the whole file (allowed)."""
    if not header:
        return None
    match = _RANGE.match(header.strip())
    if not match:
        return None
    first, last = match.groups()
    if first == "" and last == "":
        return None
    if first == "":
        length = int(last)
        if length == 0:
            raise _unsatisfiable(size)
        start, end = max(0, size - length), size - 1
    else:
        start = int(first)
        end = int(last) if last else size - 1
        end = min(end, size - 1)
        if start > end or start >= size:
            raise _unsatisfiable(size)
    return start, end


def _unsatisfiable(size: int) -> HTTPException:
    return HTTPException(
        status.HTTP_416_RANGE_NOT_SATISFIABLE,
        "that range isn't in the file",
        headers={"Content-Range": f"bytes */{size}"},
    )


def not_modified(request: Request, etag: str) -> bool:
    wanted = request.headers.get("if-none-match", "")
    return any(
        tag.strip().strip('"').removeprefix("W/").strip('"') == etag for tag in wanted.split(",")
    )


def serve(
    request: Request,
    *,
    size: int,
    etag: str,
    media_type: str,
    filename: str,
    cache: str,
    body: BodyFactory,
) -> Response:
    headers = base_headers(etag, media_type, filename, cache)
    if not_modified(request, etag):
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)
    wanted = parse_range(request.headers.get("range"), size)
    if_range = request.headers.get("if-range")
    if wanted is not None and if_range and if_range.strip().strip('"') != etag:
        wanted = None  # the file changed since the client's copy: send all of it
    if wanted is None:
        headers["Content-Length"] = str(size)
        return StreamingResponse(body(0, size), media_type=safe_type(media_type), headers=headers)
    start, end = wanted
    headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    headers["Content-Length"] = str(end - start + 1)
    return StreamingResponse(
        body(start, end - start + 1),
        status_code=status.HTTP_206_PARTIAL_CONTENT,
        media_type=safe_type(media_type),
        headers=headers,
    )
