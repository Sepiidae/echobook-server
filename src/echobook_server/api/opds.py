"""OPDS catalogs for reading apps, the switch that turns them on, and app passwords.

/opds is OPDS 1.2 (Atom) and /opds/v2 the same catalog as OPDS 2.0 (JSON). Both start from the
repos the user can see, then each repo's books, recent additions, authors and series, with
search. Downloads and covers are under /opds/books and honour Range like the library API.

Apps sign in with HTTP Basic and an app password (never the account password); a Bearer access
token works too. Everything is read-only, off until an admin turns it on (404 until then), and
sees exactly what the library API does: repos.visible_repos, repos.access and
library.book_access decide, and anything hidden is a 404.

The /opds routes aren't part of the /api/v1 contract (they speak OPDS, not JSON); the switch and
app passwords are.
"""

import base64
import json
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Annotated, Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import select

from ..db import utcnow
from ..library import entries
from ..metadata.model import Format
from ..models import Author, Book, BookFile, BookStatus, Cover, CoverKind, Series, User
from ..opds import (
    ACQUISITION,
    ATOM_ACQUISITION,
    ATOM_NAVIGATION,
    OPDS2,
    OPENSEARCH_TYPE,
    Contributor,
    Feed,
    Link,
    NavItem,
    Page,
    Publication,
    atom,
    atom_entry,
    json_feed,
    opensearch,
    publication_json,
)
from ..opds.feed import ATOM_ENTRY, IMAGE, PSE_STREAM, SORT_NEW, THUMBNAIL, FeedKind
from ..security.tokens import InvalidToken
from ..services import auth, library, repos
from ..services import opds as service
from ..services.orgs import NotFound
from .deps import AdminUser, Box, CurrentUser, Session, get_issuer, http_error
from .errors import service_errors
from .files import safe_type, serve

router = APIRouter(include_in_schema=False)
api_router = APIRouter(prefix="/api/v1", tags=["opds"])

PAGE_SIZE = 50
CHALLENGE = 'Basic realm="EchoBook", charset="UTF-8"'
FEED_CACHE = "private, no-cache"
# The OpenSearch template is a full URL built from the request (scheme from X-Forwarded-Proto when
# uvicorn trusts the proxy: FORWARDED_ALLOW_IPS), so no shared cache may keep it.
SEARCH_HEADERS = {
    "Cache-Control": FEED_CACHE,
    "Vary": "Authorization, Host, X-Forwarded-Proto, X-Forwarded-Host",
}
TITLE = "EchoBook"


# -- who is asking -----------------------------------------------------------------------------


def _challenge(detail: str = "sign in with an app password") -> HTTPException:
    return HTTPException(
        status.HTTP_401_UNAUTHORIZED, detail, headers={"WWW-Authenticate": CHALLENGE}
    )


async def opds_user(request: Request, session: Session) -> User:
    """The reader: an app password over Basic, or an access token. 404 while OPDS is off."""
    if not await service.enabled(session):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "not found")
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    value = value.strip()
    if scheme.lower() == "bearer" and value:
        issuer = await get_issuer(request)
        try:
            claims = issuer.verify(value, "access")
        except InvalidToken:
            raise _challenge("your sign-in has expired") from None
        user = await session.get(User, claims.user_id)
        if user is None or not user.is_active:
            raise _challenge()
        return user
    if scheme.lower() == "basic" and value:
        try:
            username, sep, password = base64.b64decode(value, validate=True).decode().partition(":")
        except (ValueError, UnicodeDecodeError):
            raise _challenge() from None
        if not sep or not username or not password:
            raise _challenge()
        try:
            user = await service.authenticate(session, username, password, service.SCOPE)
        except auth.LockedOut as exc:
            await session.commit()
            raise http_error(exc) from None
        except auth.AuthError:
            await session.commit()  # keep the failed attempt's count
            raise _challenge("wrong username or app password") from None
        await session.commit()
        return user
    raise _challenge()


Reader = Annotated[User, Depends(opds_user)]


# -- building feeds ----------------------------------------------------------------------------


class Urls:
    """Root-relative links for one request's OPDS version."""

    def __init__(self, request: Request) -> None:
        root = request.scope.get("root_path", "")
        path = request.url.path.removeprefix(root)
        self.v2 = path == "/opds/v2" or path.startswith("/opds/v2/")
        self.root = root
        self.base = f"{root}/opds/v2" if self.v2 else f"{root}/opds"
        self.request = request

    def feed(self, path: str = "", **params: Any) -> str:
        query = urlencode({k: v for k, v in params.items() if v is not None})
        return f"{self.base}{path}" + (f"?{query}" if query else "")

    def file(self, book_id: uuid.UUID, file_id: uuid.UUID) -> str:
        return f"{self.root}/opds/books/{book_id}/files/{file_id}"

    def cover(self, book_id: uuid.UUID, size: CoverKind) -> str:
        return f"{self.root}/opds/books/{book_id}/cover?size={size.value}"

    def absolute(self, href: str) -> str:
        """For the OpenSearch description, whose template should be a full URL. The scheme and
        host are the request's, which uvicorn takes from X-Forwarded-Proto and the Host header
        when the proxy is trusted (FORWARDED_ALLOW_IPS; the server has no public URL setting)."""
        return str(self.request.base_url).rstrip("/") + href.removeprefix(self.root)


def _respond(urls: Urls, feed: Feed) -> Response:
    headers = {"Cache-Control": FEED_CACHE, "Vary": "Authorization"}
    if urls.v2:
        body = json.dumps(json_feed(feed), ensure_ascii=False).encode()
        return Response(body, media_type=OPDS2, headers=headers)
    media = ATOM_NAVIGATION if feed.kind == "navigation" else ATOM_ACQUISITION
    return Response(atom(feed), media_type=media, headers=headers)


def _feed(urls: Urls, kind: FeedKind, feed_id: str, title: str, path: str, **extra: Any) -> Feed:
    search = extra.pop("search", "/search")
    return Feed(
        id=feed_id,
        title=title,
        updated=utcnow(),
        kind=kind,
        self_href=extra.pop("self_href", urls.feed(path)),
        start_href=urls.feed(),
        search_href=urls.feed(f"{search}.xml"),
        search_template=urls.feed(search) + "{?query}",
        **extra,
    )


def _page(urls: Urls, path: str, number: int, total: int, **params: Any) -> Page:
    last = max(1, -(-total // PAGE_SIZE))
    return Page(
        number=number,
        size=PAGE_SIZE,
        total=total,
        first=urls.feed(path, **params),
        previous=urls.feed(path, **params, page=number - 1 if number > 2 else None)
        if number > 1
        else None,
        next=urls.feed(path, **params, page=number + 1) if number < last else None,
        last=urls.feed(path, **params, page=last if last > 1 else None),
    )


async def _publications(session: Session, urls: Urls, books: list[Book]) -> list[Publication]:
    ids = [b.id for b in books]
    people = await library.people_of(session, ids)
    series = await library.series_names(session, [b.series_id for b in books])
    files = await library.files_of(session, ids)
    covers = await library.covers_of(session, ids)
    out = []
    for book in books:
        kinds = {c.kind: c for c in covers[book.id]}
        original = kinds.get(CoverKind.ORIGINAL)
        thumbnail = kinds.get(CoverKind.THUMBNAIL) or original
        durations = [f.duration_ms for f in files[book.id] if f.duration_ms]
        repo = f"/repos/{book.repo_id}"
        out.append(
            Publication(
                id=f"urn:uuid:{book.id}",
                entry_href=urls.feed(f"/books/{book.id}"),
                title=book.title,
                subtitle=book.subtitle,
                updated=book.updated_at,
                added=book.created_at,
                audio=any(f.media_type.startswith("audio/") for f in files[book.id]),
                authors=[
                    Contributor(p.name, urls.feed(f"{repo}/authors/{p.id}"))
                    for p in people[book.id]
                    if p.role == "author"
                ],
                narrators=[Contributor(p.name) for p in people[book.id] if p.role == "narrator"],
                language=book.language,
                published=book.published,
                publisher=book.publisher,
                description=book.description,
                subjects=list(book.subjects or []),
                series=series.get(book.series_id) if book.series_id else None,
                series_index=book.series_index,
                series_href=urls.feed(f"{repo}/series/{book.series_id}")
                if book.series_id
                else None,
                duration_ms=sum(durations) if durations else None,
                acquisitions=[
                    Link(
                        urls.file(book.id, f.id),
                        ACQUISITION,
                        safe_type(f.media_type),
                        f.name if len(files[book.id]) > 1 else None,
                        f.size,
                    )
                    for f in files[book.id]
                ]
                + [
                    Link(
                        urls.file(book.id, f.id) + "/pages/{pageNumber}?width={maxWidth}",
                        PSE_STREAM,
                        "image/jpeg",
                        f.name if len(files[book.id]) > 1 else None,
                        pse_count=f.page_count,
                    )
                    for f in files[book.id]
                    if f.format == Format.CBZ and f.page_count
                ],
                cover=Link(urls.cover(book.id, CoverKind.ORIGINAL), IMAGE, original.media_type)
                if original
                else None,
                thumbnail=Link(
                    urls.cover(book.id, CoverKind.THUMBNAIL), THUMBNAIL, thumbnail.media_type
                )
                if thumbnail
                else None,
            )
        )
    return out


async def _book_feed(
    session: Session,
    urls: Urls,
    repo_ids: list[uuid.UUID],
    query: library.BookQuery,
    feed: Feed,
    path: str,
    page: int,
    **params: Any,
) -> Response:
    query.limit, query.offset = PAGE_SIZE, (page - 1) * PAGE_SIZE
    books, total = await library.list_books(session, repo_ids, query) if repo_ids else ([], 0)
    feed.publications = await _publications(session, urls, books)
    feed.page = _page(urls, path, page, total, **params)
    if page > 1:
        feed.self_href = urls.feed(path, **params, page=page)
    return _respond(urls, feed)


async def _visible(session: Session, user: User) -> list[uuid.UUID]:
    return [acc.repo.id for acc in await repos.visible_repos(session, user)]


async def _repo(session: Session, user: User, repo_id: uuid.UUID) -> repos.RepoAccess:
    async with service_errors(session):
        return await repos.access(session, user, repo_id)


Endpoint = Callable[..., Awaitable[Response]]
PageNo = Annotated[int, Query(ge=1, le=100_000)]
SearchTerms = Annotated[str, Query(max_length=200)]


def _routes(path: str) -> Callable[[Endpoint], Endpoint]:
    """Serve a feed at /opds<path> (OPDS 1.2) and /opds/v2<path> (OPDS 2.0)."""

    def register(endpoint: Endpoint) -> Endpoint:
        for prefix in ("/opds", "/opds/v2"):
            router.add_api_route(prefix + path, endpoint, methods=["GET"], response_class=Response)
        return endpoint

    return register


# -- downloads (shared by both versions; registered first) -------------------------------------


@router.get("/opds/books/{book_id}/files/{file_id}", response_class=Response)
async def download(
    book_id: uuid.UUID,
    file_id: uuid.UUID,
    request: Request,
    user: Reader,
    session: Session,
    box: Box,
) -> Response:
    """The same file, headers and Range handling as /api/v1/books/{id}/files/{file_id}."""
    async with service_errors(session):
        book, acc = await library.book_access(session, user, book_id)
        row = await session.scalar(
            select(BookFile).where(BookFile.id == file_id, BookFile.book_id == book.id)
        )
        if row is None:
            raise NotFound()
        where = await library.place(session, box, acc.repo)
    path = where.full(row.path)

    def body(start: int, length: int) -> Any:
        return library.read_range(where.op, path, start, length)

    return serve(
        request,
        size=row.size,
        etag=row.sha256,
        media_type=row.media_type,
        filename=row.name,
        cache="private, max-age=3600",
        body=body,
    )


@router.get("/opds/books/{book_id}/cover", response_class=Response)
async def cover(
    book_id: uuid.UUID,
    request: Request,
    user: Reader,
    session: Session,
    box: Box,
    size: CoverKind = CoverKind.THUMBNAIL,
) -> Response:
    async with service_errors(session):
        book, acc = await library.book_access(session, user, book_id)
        rows = {
            c.kind: c
            for c in (await session.scalars(select(Cover).where(Cover.book_id == book.id))).all()
        }
        picture = rows.get(size) or rows.get(CoverKind.ORIGINAL)
        if picture is None:
            raise NotFound()
        where = await library.place(session, box, acc.repo)
    path = where.full(picture.path)

    def body(start: int, length: int) -> Any:
        return library.read_range(where.op, path, start, length)

    return serve(
        request,
        size=picture.size,
        etag=picture.sha256,
        media_type=picture.media_type,
        filename=picture.name,
        cache="private, max-age=86400",
        body=body,
    )


@router.get("/opds/books/{book_id}/files/{file_id}/pages/{page}", response_class=Response)
async def comic_page(
    book_id: uuid.UUID,
    file_id: uuid.UUID,
    page: Annotated[int, Path(ge=0, le=100_000)],
    request: Request,
    user: Reader,
    session: Session,
    box: Box,
    width: Annotated[int | None, Query(ge=1)] = None,  # PSE's {maxWidth}: pages aren't resized
) -> Response:
    """OPDS-PSE: page `page` (from 0) of a CBZ, in the order the library API's pages list gives.
    Served like the library API's entries (Range, ETag, the entry's own type)."""
    async with service_errors(session):
        book, acc = await library.book_access(session, user, book_id)
        row = await session.scalar(
            select(BookFile).where(BookFile.id == file_id, BookFile.book_id == book.id)
        )
        if row is None or row.format != Format.CBZ:
            raise NotFound()
        where = await library.place(session, box, acc.repo)
    full = where.full(row.path)
    try:
        found = await entries.pages(where.op, full)
        if page >= len(found):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such page")
        entry = await entries.locate(where.op, full, found[page].path, False)
    except (entries.EntryMissing, entries.BadPath):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such page") from None
    except entries.Unreadable as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from None

    def body(start: int, length: int) -> Any:
        return entries.stream(where.op, full, entry, start, length)

    response = serve(
        request,
        size=entry.size,
        etag=entry.etag(row.sha256),
        media_type=entry.media_type,
        filename=entry.name,
        cache="private, max-age=3600",
        body=body,
    )
    response.headers["Content-Type"] = entry.media_type
    response.headers["Content-Security-Policy"] = entry.csp
    return response


# -- feeds -------------------------------------------------------------------------------------


@_routes("")
async def start(request: Request, user: Reader, session: Session) -> Response:
    """Recently added across every visible repo, then one entry per repo."""
    urls = Urls(request)
    visible = await repos.visible_repos(session, user)
    feed = _feed(urls, "navigation", "urn:echobook:opds", TITLE, "")
    feed.navigation.append(
        NavItem(
            "urn:echobook:opds:recent",
            "Recently added",
            urls.feed("/recent"),
            "acquisition",
            SORT_NEW,
            "The newest books in all your libraries",
        )
    )
    for acc in visible:
        feed.navigation.append(
            NavItem(
                f"urn:uuid:{acc.repo.id}",
                acc.repo.name,
                urls.feed(f"/repos/{acc.repo.id}"),
                "navigation",
                summary=acc.repo.description or None,
            )
        )
    return _respond(urls, feed)


@_routes("/recent")
async def recent(request: Request, user: Reader, session: Session, page: PageNo = 1) -> Response:
    urls = Urls(request)
    feed = _feed(urls, "acquisition", "urn:echobook:opds:recent", "Recently added", "/recent")
    feed.up_href = urls.feed()
    query = library.BookQuery(sort="-added")
    return await _book_feed(
        session, urls, await _visible(session, user), query, feed, "/recent", page
    )


@_routes("/search")
async def search(
    request: Request,
    user: Reader,
    session: Session,
    q: SearchTerms = "",
    query: SearchTerms = "",
    page: PageNo = 1,
) -> Response:
    """Titles and people in every visible repo. `q` (OPDS 1.2) or `query` (OPDS 2.0)."""
    urls = Urls(request)
    terms = (q or query).strip()
    feed = _feed(urls, "acquisition", "urn:echobook:opds:search", f"Search: {terms}", "/search")
    feed.self_href = urls.feed("/search", q=terms or None)
    feed.up_href = urls.feed()
    repo_ids = await _visible(session, user) if terms else []
    return await _book_feed(
        session, urls, repo_ids, library.BookQuery(q=terms), feed, "/search", page, q=terms
    )


@_routes("/search.xml")
async def search_description(request: Request, user: Reader) -> Response:
    urls = Urls(request)
    template = urls.absolute(urls.feed("/search")) + "?q={searchTerms}"
    return Response(opensearch(TITLE, template), media_type=OPENSEARCH_TYPE, headers=SEARCH_HEADERS)


@_routes("/repos/{repo_id}")
async def repo_start(
    repo_id: uuid.UUID, request: Request, user: Reader, session: Session
) -> Response:
    urls = Urls(request)
    acc = await _repo(session, user, repo_id)
    base = f"/repos/{repo_id}"
    feed = _feed(
        urls,
        "navigation",
        f"urn:uuid:{repo_id}",
        acc.repo.name,
        base,
        search=f"{base}/search",
        up_href=urls.feed(),
    )
    for suffix, title, kind, rel in (
        ("books", "All books", "acquisition", "subsection"),
        ("recent", "Recently added", "acquisition", SORT_NEW),
        ("authors", "Authors", "navigation", "subsection"),
        ("series", "Series", "navigation", "subsection"),
    ):
        feed.navigation.append(
            NavItem(
                f"urn:uuid:{repo_id}:{suffix}",
                title,
                urls.feed(f"{base}/{suffix}"),
                kind,  # type: ignore[arg-type]
                rel,
            )
        )
    return _respond(urls, feed)


async def _repo_books(
    request: Request,
    user: User,
    session: Session,
    repo_id: uuid.UUID,
    suffix: str,
    title: str,
    query: library.BookQuery,
    page: int,
    **params: Any,
) -> Response:
    urls = Urls(request)
    acc = await _repo(session, user, repo_id)
    base = f"/repos/{repo_id}"
    path = f"{base}/{suffix}"
    feed = _feed(
        urls,
        "acquisition",
        f"urn:uuid:{repo_id}:{suffix}",
        f"{acc.repo.name}: {title}",
        path,
        search=f"{base}/search",
        up_href=urls.feed(base),
    )
    return await _book_feed(session, urls, [repo_id], query, feed, path, page, **params)


@_routes("/repos/{repo_id}/books")
async def repo_books(
    repo_id: uuid.UUID, request: Request, user: Reader, session: Session, page: PageNo = 1
) -> Response:
    query = library.BookQuery(sort="title")
    return await _repo_books(request, user, session, repo_id, "books", "All books", query, page)


@_routes("/repos/{repo_id}/recent")
async def repo_recent(
    repo_id: uuid.UUID, request: Request, user: Reader, session: Session, page: PageNo = 1
) -> Response:
    query = library.BookQuery(sort="-added")
    return await _repo_books(
        request, user, session, repo_id, "recent", "Recently added", query, page
    )


@_routes("/repos/{repo_id}/search")
async def repo_search(
    repo_id: uuid.UUID,
    request: Request,
    user: Reader,
    session: Session,
    q: SearchTerms = "",
    query: SearchTerms = "",
    page: PageNo = 1,
) -> Response:
    terms = (q or query).strip()
    urls = Urls(request)
    acc = await _repo(session, user, repo_id)
    base = f"/repos/{repo_id}"
    path = f"{base}/search"
    feed = _feed(
        urls,
        "acquisition",
        f"urn:uuid:{repo_id}:search",
        f"{acc.repo.name}: {terms}",
        path,
        search=path,
        up_href=urls.feed(base),
        self_href=urls.feed(path, q=terms or None),
    )
    ids = [repo_id] if terms else []
    return await _book_feed(
        session, urls, ids, library.BookQuery(q=terms), feed, path, page, q=terms
    )


@_routes("/repos/{repo_id}/search.xml")
async def repo_search_description(
    repo_id: uuid.UUID, request: Request, user: Reader, session: Session
) -> Response:
    urls = Urls(request)
    acc = await _repo(session, user, repo_id)
    template = urls.absolute(urls.feed(f"/repos/{repo_id}/search")) + "?q={searchTerms}"
    body = opensearch(acc.repo.name, template)
    return Response(body, media_type=OPENSEARCH_TYPE, headers=SEARCH_HEADERS)


@_routes("/repos/{repo_id}/authors")
async def repo_authors(
    repo_id: uuid.UUID, request: Request, user: Reader, session: Session, page: PageNo = 1
) -> Response:
    urls = Urls(request)
    acc = await _repo(session, user, repo_id)
    base = f"/repos/{repo_id}"
    rows, total = await library.list_authors(
        session, repo_id, None, "author", PAGE_SIZE, (page - 1) * PAGE_SIZE
    )
    feed = _feed(
        urls,
        "navigation",
        f"urn:uuid:{repo_id}:authors",
        f"{acc.repo.name}: Authors",
        f"{base}/authors",
        search=f"{base}/search",
        up_href=urls.feed(base),
    )
    feed.navigation = [
        NavItem(
            f"urn:uuid:{a.id}",
            a.name,
            urls.feed(f"{base}/authors/{a.id}"),
            "acquisition",
            count=n,
            summary=f"{n} book{'s' if n != 1 else ''}",
        )
        for a, n in rows
    ]
    feed.page = _page(urls, f"{base}/authors", page, total)
    return _respond(urls, feed)


@_routes("/repos/{repo_id}/authors/{author_id}")
async def repo_author(
    repo_id: uuid.UUID,
    author_id: uuid.UUID,
    request: Request,
    user: Reader,
    session: Session,
    page: PageNo = 1,
) -> Response:
    await _repo(session, user, repo_id)
    author = await session.get(Author, author_id)
    if author is None or author.repo_id != repo_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "not found")
    query = library.BookQuery(author_id=author_id, sort="series")
    return await _repo_books(
        request, user, session, repo_id, f"authors/{author_id}", author.name, query, page
    )


@_routes("/repos/{repo_id}/series")
async def repo_series_list(
    repo_id: uuid.UUID, request: Request, user: Reader, session: Session, page: PageNo = 1
) -> Response:
    urls = Urls(request)
    acc = await _repo(session, user, repo_id)
    base = f"/repos/{repo_id}"
    rows, total = await library.list_series(
        session, repo_id, None, PAGE_SIZE, (page - 1) * PAGE_SIZE
    )
    feed = _feed(
        urls,
        "navigation",
        f"urn:uuid:{repo_id}:series",
        f"{acc.repo.name}: Series",
        f"{base}/series",
        search=f"{base}/search",
        up_href=urls.feed(base),
    )
    feed.navigation = [
        NavItem(
            f"urn:uuid:{s.id}",
            s.name,
            urls.feed(f"{base}/series/{s.id}"),
            "acquisition",
            count=n,
            summary=f"{n} book{'s' if n != 1 else ''}",
        )
        for s, n in rows
    ]
    feed.page = _page(urls, f"{base}/series", page, total)
    return _respond(urls, feed)


@_routes("/repos/{repo_id}/series/{series_id}")
async def repo_series(
    repo_id: uuid.UUID,
    series_id: uuid.UUID,
    request: Request,
    user: Reader,
    session: Session,
    page: PageNo = 1,
) -> Response:
    await _repo(session, user, repo_id)
    series = await session.get(Series, series_id)
    if series is None or series.repo_id != repo_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "not found")
    query = library.BookQuery(series_id=series_id, sort="series")
    return await _repo_books(
        request, user, session, repo_id, f"series/{series_id}", series.name, query, page
    )


@_routes("/books/{book_id}")
async def book_entry(
    book_id: uuid.UUID, request: Request, user: Reader, session: Session
) -> Response:
    """One book: an OPDS 1.2 entry document, or an OPDS 2.0 publication."""
    urls = Urls(request)
    async with service_errors(session):
        book, _ = await library.book_access(session, user, book_id)
    if book.status != BookStatus.READY:  # writers see organising books in the API, not in feeds
        raise HTTPException(status.HTTP_404_NOT_FOUND, "not found")
    (publication,) = await _publications(session, urls, [book])
    headers = {"Cache-Control": FEED_CACHE, "Vary": "Authorization"}
    if urls.v2:
        body = json.dumps(publication_json(publication), ensure_ascii=False).encode()
        return Response(body, media_type=OPDS2, headers=headers)
    return Response(atom_entry(publication), media_type=ATOM_ENTRY, headers=headers)


# -- /api/v1: the switch and app passwords -----------------------------------------------------


class OpdsSettings(BaseModel):
    enabled: bool
    feed_path: str = "/opds"  # OPDS 1.2 (Atom); give apps this URL on the server
    feed_v2_path: str = "/opds/v2"  # OPDS 2.0 (JSON)


class OpdsSettingsUpdate(BaseModel):
    enabled: bool


class AppPasswordOut(BaseModel):
    id: uuid.UUID
    name: str
    scopes: list[str]  # ["opds"]: the read-only OPDS feeds and their downloads
    created_at: datetime
    last_used_at: datetime | None


class AppPasswordCreate(BaseModel):
    name: str = Field(min_length=1, max_length=service.MAX_NAME)


class AppPasswordCreated(AppPasswordOut):
    password: str  # shown this once; only a digest is kept
    username: str  # what the app signs in with, beside the password


def _app_out(view: service.AppPassword) -> dict[str, Any]:
    return {
        "id": view.id,
        "name": view.name,
        "scopes": view.scopes,
        "created_at": view.created_at,
        "last_used_at": view.last_used_at,
    }


@api_router.get("/opds/settings")
async def get_settings(user: CurrentUser, session: Session) -> OpdsSettings:
    """Whether the OPDS catalog is on, and where. Any signed-in user may ask."""
    return OpdsSettings(enabled=await service.enabled(session))


@api_router.put("/opds/settings")
async def put_settings(
    body: OpdsSettingsUpdate, admin: AdminUser, session: Session
) -> OpdsSettings:
    """Turn the OPDS catalog on or off for the whole server (administrators)."""
    await service.set_enabled(session, body.enabled)
    await session.commit()
    return OpdsSettings(enabled=await service.enabled(session))


@api_router.get("/me/app-passwords", tags=["me"])
async def list_app_passwords(user: CurrentUser, session: Session) -> list[AppPasswordOut]:
    """App passwords for reading apps (OPDS), newest first. Their values are never shown again."""
    return [AppPasswordOut(**_app_out(v)) for v in await service.list_app_passwords(session, user)]


@api_router.post("/me/app-passwords", tags=["me"], status_code=status.HTTP_201_CREATED)
async def create_app_password(
    body: AppPasswordCreate, user: CurrentUser, session: Session
) -> AppPasswordCreated:
    """A new app password for a reading app. The answer holds the password, this one time. It
    opens only the read-only OPDS catalog; changing the account password revokes them all."""
    async with service_errors(session):
        view, raw = await service.create_app_password(session, user, body.name)
    await session.commit()
    return AppPasswordCreated(**_app_out(view), password=raw, username=user.username)


@api_router.delete(
    "/me/app-passwords/{app_password_id}", tags=["me"], status_code=status.HTTP_204_NO_CONTENT
)
async def revoke_app_password(
    app_password_id: uuid.UUID, user: CurrentUser, session: Session
) -> None:
    """Revoke an app password: the app is signed out at its next request."""
    if not await service.revoke_app_password(session, user, app_password_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such app password")
    await session.commit()
