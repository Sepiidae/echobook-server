"""The staging area: uploaded bytes wait here, on the server's own disk, until the organise job
copies them into the repo's storage. It is scratch space, not the library, so it uses plain files.

Nothing a user typed becomes a staging path: an item's folder is its id, and its files are named
by position (`files/00003`). The names users gave live only in the database."""

import hashlib
import os
import shutil
import stat
import zipfile
from dataclasses import dataclass
from pathlib import Path

from .paths import safe_relpath, with_suffix_number

READ_BLOCK = 1024 * 1024
IMAGE_MAGIC = (
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)
IMAGE_EXTENSIONS = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/gif": "gif",
    "image/webp": "webp",
}


class UnpackError(Exception):
    """An archive that can't be unpacked safely. The message is safe to show."""


def item_dir(root: Path, staging_path: str) -> Path:
    return root / staging_path


def file_path(root: Path, staging_path: str, position: int) -> Path:
    return root / staging_path / "files" / f"{position:05d}"


def write_at(path: Path, offset: int, data: bytes) -> None:
    """Write a chunk at an offset and drop anything after it (left by a chunk whose database
    update never committed)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
    try:
        os.lseek(fd, offset, os.SEEK_SET)
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        os.ftruncate(fd, offset + len(data))
    finally:
        os.close(fd)


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while block := fh.read(READ_BLOCK):
            digest.update(block)
    return digest.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def image_type(data: bytes) -> str | None:
    """A raster image's media type from its magic bytes (never SVG)."""
    for magic, media_type in IMAGE_MAGIC:
        if data.startswith(magic):
            return media_type
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def sniff_image(path: Path) -> str | None:
    with path.open("rb") as fh:
        return image_type(fh.read(16))


def remove(root: Path, staging_path: str) -> None:
    if staging_path and "/" not in staging_path and staging_path not in (".", ".."):
        shutil.rmtree(item_dir(root, staging_path), ignore_errors=True)


@dataclass(frozen=True)
class Unpacked:
    path: str  # sanitised, unique within the item
    size: int


def _skip(info: zipfile.ZipInfo) -> bool:
    name = info.filename.replace("\\", "/")
    parts = [p for p in name.split("/") if p]
    mode = info.external_attr >> 16
    return (
        info.is_dir()
        or not parts
        or parts[0] == "__MACOSX"
        or any(p.startswith(".") and p not in (".", "..") for p in parts)
        or stat.S_ISLNK(mode)
        or info.flag_bits & 0x1 != 0  # encrypted
    )


def unpack_zip(
    archive: Path,
    dest: Path,
    first_position: int,
    max_files: int,
    max_bytes: int,
    too_big: str = "the archive unpacks to more than the upload limit",
) -> list[Unpacked]:
    """Unpack a zip's files into `dest` as `files/<position>`, never by their own names. Sizes
    are counted as the bytes come out, not as the archive declares them, and stop at
    `max_bytes` in all (so a zip bomb stops early). Names are cleaned and made unique."""
    out: list[Unpacked] = []
    seen: set[str] = set()
    total = 0
    try:
        with zipfile.ZipFile(archive) as zf:
            members = [i for i in zf.infolist() if not _skip(i)]
            if len(members) > max_files:
                raise UnpackError(f"the archive holds more than {max_files} files")
            for info in members:
                rel = safe_relpath(info.filename)
                candidate, n = rel, 1
                while candidate.casefold() in seen:
                    n += 1
                    candidate = with_suffix_number(rel, n)
                seen.add(candidate.casefold())
                position = first_position + len(out)
                target = dest / "files" / f"{position:05d}"
                target.parent.mkdir(parents=True, exist_ok=True)
                size = 0
                with zf.open(info) as src, target.open("wb") as dst:
                    while block := src.read(READ_BLOCK):
                        size += len(block)
                        total += len(block)
                        if total > max_bytes:
                            raise UnpackError(too_big)
                        dst.write(block)
                if size:
                    out.append(Unpacked(candidate, size))
                else:
                    target.unlink()
    except (zipfile.BadZipFile, zipfile.LargeZipFile, NotImplementedError, EOFError) as exc:
        raise UnpackError(f"the archive can't be read ({type(exc).__name__})") from None
    except (RuntimeError, ValueError) as exc:  # bad passwords, bad compression data
        raise UnpackError(f"the archive can't be read ({type(exc).__name__})") from None
    return out
