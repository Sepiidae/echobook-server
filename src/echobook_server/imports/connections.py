"""The kinds of import connection users can save, what each needs, and how to open one.

Outbound requests (ARCHITECTURE.md §2.11):

- The URL must be http(s), without credentials, query or fragment.
- Every request, including links the source hands back and every redirect, stays on exactly the
  configured host: no other host and no subdomain (`SourceHttp`, `exact_hosts`). None of the
  supported servers needs another host: they serve files and covers from their own.
- Connections are checked when they are made (`echobook_server.netguard`), after resolving the
  name, and go to the checked address (so DNS rebinding can't swap it): never loopback,
  link-local (cloud metadata), "this network", multicast or broadcast. Private and LAN addresses
  are allowed by default, on purpose: the servers people import from usually run beside
  EchoBook. Administrators can refuse them with ECHOBOOK_IMPORT_ALLOW_PRIVATE=false.
- Each API request must finish within a few minutes and each file download within hours, as a
  whole, so a server that drips bytes can't hold a worker; downloads stop for a cancel between
  chunks. Responses are size capped and only parsed as the source's API, and errors name the
  host and status, never a response body.
- Credentials go only to the server they were given for: changing the URL drops every saved
  credential not given again with it.

Folders (a Calibre library) are read only by administrators' connections, and only inside the
folders listed in ECHOBOOK_IMPORT_ROOTS, checked when the connection is saved and again each time
it is opened. Paths from inside the library are confined to it (`imports.paths`).
"""

import json
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..catalogs.http import CatalogHttp
from ..security.crypto import SecretBox
from .audiobookshelf import AudiobookshelfSource
from .base import ImportSource
from .booklore import BookloreSource
from .calibre_library import CalibreLibrarySource
from .calibre_server import CalibreServerSource
from .http import Secret, normalise_base_url
from .jellyfin import JellyfinSource
from .jellyfin import sign_in as jellyfin_sign_in
from .kavita import KavitaSource
from .komga import KomgaSource
from .models import UnsafePath, UnsafeURL
from .storyteller import StorytellerSource

IMPORT_SECRETS_PURPOSE = "import-secrets"
SECRET_FIELDS = ("token", "api_key", "password")


class SettingsError(ValueError):
    """Settings that can't make a connection. The message is safe to show."""


@dataclass(frozen=True)
class Kind:
    slug: str
    label: str
    url: bool = True
    """Reached over HTTP (else: a folder on this server)."""
    username: bool = False
    secrets: tuple[str, ...] = ()
    """Credential fields it takes."""
    required: tuple[tuple[str, ...], ...] = ()
    """Each entry: one of these must be given (`username` counts as a field)."""
    admin_only: bool = False
    sign_in: (
        Callable[[CatalogHttp, dict[str, Any], dict[str, Secret]], Awaitable[dict[str, str]]] | None
    ) = field(repr=False, default=None)
    """Exchanges a username and password for a token when the connection is saved, so only the
    token is kept. None: credentials are kept as given."""
    build: Callable[[CatalogHttp, dict[str, Any], dict[str, Secret]], ImportSource] = field(
        repr=False, default=lambda http, config, secrets: _unreachable()
    )


def _unreachable() -> ImportSource:  # pragma: no cover - every kind sets `build`
    raise SettingsError("this kind of connection can't be opened")


def _user(config: dict[str, Any]) -> str | None:
    value = config.get("username")
    return str(value) if value else None


async def _jellyfin_token(
    http: CatalogHttp, config: dict[str, Any], secrets: dict[str, Secret]
) -> dict[str, str]:
    username = _user(config)
    if username is None:
        raise SettingsError("a password needs a username")
    token = await jellyfin_sign_in(http, config["url"], username, secrets["password"])
    return {"token": token.reveal()}


def _jellyfin(
    http: CatalogHttp, config: dict[str, Any], secrets: dict[str, Secret]
) -> ImportSource:
    if "token" not in secrets:
        raise SettingsError("sign in again: give the Jellyfin password or an access token")
    return JellyfinSource(http, config["url"], token=secrets["token"], username=_user(config))


KINDS: dict[str, Kind] = {
    kind.slug: kind
    for kind in (
        Kind(
            "audiobookshelf",
            "Audiobookshelf",
            secrets=("token",),
            required=(("token",),),
            build=lambda http, c, s: AudiobookshelfSource(http, c["url"], s["token"]),
        ),
        Kind(
            "calibre-server",
            "Calibre content server",
            username=True,
            secrets=("password",),
            build=lambda http, c, s: CalibreServerSource(
                http, c["url"], _user(c), s.get("password")
            ),
        ),
        Kind(
            "calibre-library",
            "Calibre library folder",
            url=False,
            admin_only=True,
            build=lambda http, c, s: CalibreLibrarySource(Path(c["path"])),
        ),
        Kind(
            "jellyfin",
            "Jellyfin",
            username=True,
            secrets=("token", "password"),
            required=(("token", "password"),),
            sign_in=_jellyfin_token,
            build=_jellyfin,
        ),
        Kind(
            "kavita",
            "Kavita",
            secrets=("api_key",),
            required=(("api_key",),),
            build=lambda http, c, s: KavitaSource(http, c["url"], s["api_key"]),
        ),
        Kind(
            "komga",
            "Komga",
            username=True,
            secrets=("api_key", "password"),
            required=(("api_key", "password"),),
            build=lambda http, c, s: KomgaSource(
                http,
                c["url"],
                api_key=s.get("api_key"),
                username=_user(c),
                password=s.get("password"),
            ),
        ),
        Kind(
            "booklore",
            "BookLore",
            username=True,
            secrets=("token", "password"),
            required=(("token", "password"),),
            build=lambda http, c, s: BookloreSource(
                http,
                c["url"],
                username=_user(c),
                password=s.get("password"),
                access_token=s.get("token"),
            ),
        ),
        Kind(
            "storyteller",
            "Storyteller",
            username=True,
            secrets=("token", "password"),
            required=(("token", "password"),),
            build=lambda http, c, s: StorytellerSource(
                http, c["url"], token=s.get("token"), username=_user(c), password=s.get("password")
            ),
        ),
    )
}


def kind_of(slug: str) -> Kind:
    try:
        return KINDS[slug]
    except KeyError:
        raise SettingsError(f"unknown kind of import {slug!r}") from None


def confine(path: str, roots: Sequence[Path]) -> Path:
    """The folder, resolved, if it lies inside one of the allowed roots."""
    if not roots:
        raise SettingsError(
            "this server doesn't allow imports from folders: an administrator lists the folders "
            "that may be imported from in ECHOBOOK_IMPORT_ROOTS"
        )
    raw = Path(path)
    if not raw.is_absolute() or "\x00" in path:
        raise SettingsError("the folder must be an absolute path")
    try:
        resolved = raw.resolve(strict=True)
    except (OSError, RuntimeError):
        raise SettingsError("that folder doesn't exist on the server") from None
    if not resolved.is_dir():
        raise SettingsError("that path isn't a folder")
    for root in roots:
        try:
            base = Path(root).resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if resolved == base or resolved.is_relative_to(base):
            return resolved
    raise SettingsError("that folder isn't inside one the server allows imports from")


def clean_config(
    kind: Kind, config: dict[str, Any], roots: Sequence[Path], is_admin: bool
) -> dict[str, Any]:
    """The settings to store, checked and normalised. Secrets are never part of them."""
    out: dict[str, Any] = {}
    if kind.admin_only and not is_admin:
        raise SettingsError(f"only administrators can import from a {kind.label.lower()}")
    if kind.url:
        try:
            out["url"] = normalise_base_url(str(config.get("url") or ""))
        except UnsafeURL as exc:
            raise SettingsError(f"the server URL isn't usable: {exc}") from None
    else:
        out["path"] = str(confine(str(config.get("path") or ""), roots))
    if kind.username and config.get("username"):
        name = str(config["username"]).strip()
        if len(name) > 255 or any(c in name for c in "\r\n\x00"):
            raise SettingsError("the username must be one line of at most 255 characters")
        out["username"] = name
    libraries = config.get("library_ids")
    if libraries is not None:
        if not isinstance(libraries, list) or not all(isinstance(x, str) for x in libraries):
            raise SettingsError("library_ids must be a list of the source's library ids")
        out["library_ids"] = list(dict.fromkeys(x for x in libraries if x))[:100]
    # None: the repo's own approval rule. False: review every imported book. True is the same
    # as None: a connection can make approval stricter than the repo's rule, never looser.
    auto = config.get("auto_approve")
    out["auto_approve"] = None if auto is None else bool(auto)
    out["import_progress"] = bool(config.get("import_progress", True))
    unknown = set(config) - {
        "url",
        "path",
        "username",
        "library_ids",
        "auto_approve",
        "import_progress",
    }
    if unknown:
        raise SettingsError(f"unknown settings: {', '.join(sorted(unknown))}")
    return out


def check_secrets(kind: Kind, secrets: dict[str, str], config: dict[str, Any]) -> None:
    """Refuse fields the kind doesn't take, and a missing required one."""
    extra = set(secrets) - set(kind.secrets)
    if extra:
        raise SettingsError(f"a {kind.label} connection doesn't take {', '.join(sorted(extra))}")
    for value in secrets.values():
        try:
            Secret(value)
        except ValueError as exc:
            raise SettingsError(str(exc)) from None
    for options in kind.required:
        if not any(secrets.get(o) for o in options):
            raise SettingsError(f"a {kind.label} connection needs {' or '.join(options)}")
    if "password" in secrets and kind.username and not config.get("username"):
        raise SettingsError("a password needs a username")


def seal(box: SecretBox, secrets: dict[str, str]) -> str | None:
    if not secrets:
        return None
    return box.seal(json.dumps(secrets).encode(), IMPORT_SECRETS_PURPOSE)


def unseal(box: SecretBox, sealed: str | None) -> dict[str, str]:
    if not sealed:
        return {}
    value = json.loads(box.open(sealed, IMPORT_SECRETS_PURPOSE))
    return {str(k): str(v) for k, v in value.items()} if isinstance(value, dict) else {}


def open_source(
    http: CatalogHttp,
    kind_slug: str,
    config: dict[str, Any],
    secrets: dict[str, str],
    roots: Sequence[Path],
) -> ImportSource:
    """An `ImportSource` for a saved connection. A folder is checked against the allowed roots
    again, since they may have changed since it was saved."""
    kind = kind_of(kind_slug)
    if not kind.url:
        config = {**config, "path": str(confine(str(config.get("path") or ""), roots))}
    try:
        return kind.build(http, config, {k: Secret(v) for k, v in secrets.items() if v})
    except (UnsafeURL, UnsafePath) as exc:
        raise SettingsError(str(exc)) from None
    except ValueError as exc:
        raise SettingsError(str(exc)) from None
