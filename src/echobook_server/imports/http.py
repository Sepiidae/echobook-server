"""Talking to another library server: the catalogs' HTTP client, pinned to one host, with
credentials that never reach a log, a repr or an error message."""

import json
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping
from contextlib import asynccontextmanager
from typing import Any

import httpx

from ..catalogs.download import Download as Download
from ..catalogs.download import download as fetch_file
from ..catalogs.http import CatalogHttp, check_url, read_capped
from ..catalogs.models import CatalogError, RateLimited
from ..catalogs.models import ResponseTooLarge as CatalogTooLarge
from ..catalogs.models import UnsafeURL as CatalogUnsafeURL
from .models import (
    AuthenticationFailed,
    Forbidden,
    MalformedResponse,
    ResponseTooLarge,
    SourceUnavailable,
    UnsafeURL,
)

DEFAULT_MAX_JSON_BYTES = 32 * 1024 * 1024
"""Big enough for a page of a few hundred items with their chapters and files."""

Writer = Callable[[bytes], Awaitable[None]]


class Secret:
    """A token, key or password. Its repr and str hide it; `reveal()` is the only way out."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        if not value or any(c in value for c in "\r\n\x00"):
            raise ValueError("a credential must be one non-empty line")
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "Secret('***')"

    __str__ = __repr__

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Secret) and other._value == self._value

    def __hash__(self) -> int:
        return hash(("Secret", self._value))

    def __reduce__(self) -> Any:
        raise TypeError("credentials are not pickled")


def source_http(**options: Any) -> CatalogHttp:
    """A `CatalogHttp` for a self-hosted server: no politeness gap between requests (it is the
    admin's own server), shorter timeouts and fewer retries than for public catalogs. Pass
    `allow_private=False` to refuse private network addresses (see `netguard`)."""
    options.setdefault("min_interval", 0.0)
    options.setdefault("max_attempts", 3)
    options.setdefault("timeout", 30.0)
    options.setdefault("max_response_bytes", DEFAULT_MAX_JSON_BYTES)
    return CatalogHttp(**options)


def normalise_base_url(url: str) -> str:
    """An http(s) base URL without credentials, query or fragment, ending without `/`."""
    try:
        parsed = check_url(url)
    except CatalogUnsafeURL as exc:
        raise UnsafeURL(str(exc)) from None
    if parsed.query or parsed.fragment:
        raise UnsafeURL("a server URL takes no query or fragment")
    return str(parsed.copy_with(query=None, fragment=None)).rstrip("/")


class SourceHttp:
    """Requests to one server, relative to its base URL, with its credentials attached.

    Every URL, including ones the server hands back (download links, covers), must be on the
    base URL's host (any path: some servers serve files from the root). Errors are translated to
    `ImportSourceError` subclasses without chaining, so no URL with a key in it can surface in a
    traceback.
    """

    def __init__(
        self,
        http: CatalogHttp,
        base_url: str,
        *,
        headers: Mapping[str, Secret] | None = None,
        params: Mapping[str, Secret] | None = None,
        max_json_bytes: int = DEFAULT_MAX_JSON_BYTES,
    ) -> None:
        self.http = http
        self.base_url = normalise_base_url(base_url)
        self.host = httpx.URL(self.base_url).host.lower()
        self._headers: dict[str, Secret] = dict(headers or {})
        self._params: dict[str, Secret] = dict(params or {})
        self.max_json_bytes = max_json_bytes

    def __repr__(self) -> str:
        return f"SourceHttp({self.base_url!r})"

    def set_header(self, name: str, value: Secret) -> None:
        """Add or replace a credential header (a session token obtained after logging in)."""
        self._headers[name] = value

    def url(self, path: str) -> str:
        """An absolute URL for `path` (relative to the base URL) or a URL the server returned.

        Raises UnsafeURL for any other host or scheme."""
        if "://" in path or path.startswith("//"):
            target = path
        else:
            target = self.base_url + "/" + path.lstrip("/")
        try:
            parsed = check_url(target, (self.host,), exact=True)
        except CatalogUnsafeURL as exc:
            raise UnsafeURL(str(exc)) from None
        if parsed.host.lower() != self.host:
            raise UnsafeURL(f"host {parsed.host!r} is not the source's host")
        return str(parsed)

    def _request_headers(self, extra: Mapping[str, str] | None) -> dict[str, str]:
        headers = {name: secret.reveal() for name, secret in self._headers.items()}
        headers.update(extra or {})
        return headers

    def _request_params(
        self, params: Mapping[str, str | int] | None
    ) -> dict[str, str | int] | None:
        merged: dict[str, str | int] = {k: v.reveal() for k, v in self._params.items()}
        merged.update(params or {})
        return merged or None

    @asynccontextmanager
    async def stream(
        self,
        path: str,
        *,
        method: str = "GET",
        params: Mapping[str, str | int] | None = None,
        json_body: Any = None,
        form: Mapping[str, str | Secret] | None = None,
        headers: Mapping[str, str] | None = None,
        ok_statuses: Iterable[int] = (200,),
        timeout: float | None = None,
    ) -> AsyncIterator[httpx.Response]:
        """An open response from the source; raises for statuses outside `ok_statuses`."""
        url = self.url(path)
        ok = set(ok_statuses)
        try:
            async with self.http.stream(
                url,
                method=method,
                params=self._request_params(params),
                json=json_body,
                data=_reveal_form(form),
                headers=self._request_headers(headers),
                allowed_hosts=(self.host,),
                private_headers=tuple(self._headers),
                timeout=timeout,
                exact_hosts=True,
            ) as response:
                if response.status_code not in ok:
                    raise _status_error(self.host, response.status_code)
                yield response
        except CatalogTooLarge as exc:
            raise ResponseTooLarge(str(exc)) from None
        except CatalogUnsafeURL as exc:
            raise UnsafeURL(str(exc)) from None
        except RateLimited as exc:
            raise SourceUnavailable(str(exc)) from None
        except CatalogError as exc:
            raise SourceUnavailable(str(exc)) from None
        except httpx.HTTPError as exc:
            raise SourceUnavailable(f"{self.host}: {type(exc).__name__}") from None

    async def get_bytes(
        self,
        path: str,
        *,
        method: str = "GET",
        params: Mapping[str, str | int] | None = None,
        json_body: Any = None,
        form: Mapping[str, str | Secret] | None = None,
        headers: Mapping[str, str] | None = None,
        max_bytes: int | None = None,
        ok_statuses: Iterable[int] = (200,),
    ) -> bytes:
        async with self.stream(
            path,
            method=method,
            params=params,
            json_body=json_body,
            form=form,
            headers=headers,
            ok_statuses=ok_statuses,
        ) as response:
            try:
                return await read_capped(response, max_bytes or self.max_json_bytes)
            except CatalogTooLarge as exc:
                raise ResponseTooLarge(str(exc)) from None

    async def get_json(
        self,
        path: str,
        *,
        method: str = "GET",
        params: Mapping[str, str | int] | None = None,
        json_body: Any = None,
        form: Mapping[str, str | Secret] | None = None,
        headers: Mapping[str, str] | None = None,
        max_bytes: int | None = None,
    ) -> Any:
        """Fetch and decode a JSON document, capped at `max_bytes` (default `max_json_bytes`)."""
        body = await self.get_bytes(
            path,
            method=method,
            params=params,
            json_body=json_body,
            form=form,
            headers={"Accept": "application/json", **(headers or {})},
            max_bytes=max_bytes,
        )
        try:
            return json.loads(body)
        except (ValueError, RecursionError):
            raise MalformedResponse(f"{self.host} did not answer with JSON") from None

    async def download(
        self,
        path: str,
        write: Writer,
        *,
        max_bytes: int,
        media_type_hint: str | None = None,
    ) -> Download:
        """Stream a file from the source into `write`; see `catalogs.download.download`."""
        url = self.url(path)
        if self._params:
            url = str(httpx.URL(url).copy_merge_params(self._request_params(None) or {}))
        try:
            return await fetch_file(
                self.http,
                url,
                write,
                max_bytes=max_bytes,
                allowed_hosts=(self.host,),
                media_type_hint=media_type_hint,
                headers=self._request_headers(None),
                private_headers=tuple(self._headers),
                exact_hosts=True,  # the source's own server; redirects don't leave it
            )
        except CatalogTooLarge as exc:
            raise ResponseTooLarge(str(exc)) from None
        except CatalogUnsafeURL as exc:
            raise UnsafeURL(str(exc)) from None
        except CatalogError as exc:
            raise SourceUnavailable(_strip_query(str(exc))) from None
        except httpx.HTTPError as exc:
            raise SourceUnavailable(f"{self.host}: {type(exc).__name__}") from None


def _reveal_form(form: Mapping[str, str | Secret] | None) -> dict[str, str] | None:
    if form is None:
        return None
    return {k: v.reveal() if isinstance(v, Secret) else v for k, v in form.items()}


def _status_error(host: str, status: int) -> Exception:
    if status == 401:
        return AuthenticationFailed(f"{host} refused the credentials (401)")
    if status == 403:
        return Forbidden(f"{host} does not allow this for these credentials (403)")
    return SourceUnavailable(f"{host} answered {status}")


def _strip_query(message: str) -> str:
    # Catalog errors name hosts, not URLs; this is belt and braces for key-bearing queries.
    return message.split("?", 1)[0]
