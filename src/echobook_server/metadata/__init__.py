"""Metadata extraction for uploaded books: identify the file from its content, read what it says
about itself, and propose metadata for the user to review (ARCHITECTURE.md §2.4).

Files are untrusted. Parsing runs in a worker thread with a deadline; XML goes through defusedxml;
archives are read into memory with caps and never extracted; a damaged file yields warnings and
whatever could be read, never an exception.

    result = await extract(path, original_name="Author/Series/01 - Title.epub")
"""

import asyncio
import os
from pathlib import Path

from .audio import extract_audio
from .comic import extract_cbz, extract_tool_archive
from .detect import detect
from .epub import extract_epub
from .filename import guess
from .model import (
    AUDIO_FORMATS,
    COMIC_FORMATS,
    MEDIA_TYPES,
    Chapter,
    Confidence,
    Cover,
    Extracted,
    FieldSource,
    Format,
    Person,
    TocEntry,
)
from .pdf import extract_pdf
from .safety import Budget, Deadline, ExtractionError, Limits, Timeout

__all__ = [
    "AUDIO_FORMATS",
    "COMIC_FORMATS",
    "Chapter",
    "Confidence",
    "Cover",
    "Extracted",
    "FieldSource",
    "Format",
    "Limits",
    "Person",
    "TocEntry",
    "extract",
    "extract_sync",
]


def _name_for_guessing(path: Path, original_name: str | None) -> str:
    # Folder names are only trusted when the caller passes the name the user uploaded; the
    # server's own staging directories say nothing about the book.
    return original_name if original_name else path.name


def extract_sync(
    path: str | os.PathLike[str],
    *,
    original_name: str | None = None,
    limits: Limits | None = None,
    deadline: Deadline | None = None,
) -> Extracted:
    """The blocking version of `extract`. Never raises for a bad file."""
    path = Path(path)
    limits = limits or Limits()
    deadline = deadline or Deadline(limits.timeout)
    budget = Budget(limits)
    out = Extracted()
    try:
        with path.open("rb") as fh:
            out.format = detect(fh)
            out.media_type = MEDIA_TYPES[out.format]
            out.sources["format"] = FieldSource(source="magic", confidence=1.0)
            if out.format == Format.EPUB:
                extract_epub(out, fh, limits, budget, deadline)
            elif out.format == Format.PDF:
                extract_pdf(out, fh, limits, budget, deadline)
            elif out.format == Format.CBZ:
                extract_cbz(out, fh, limits, budget, deadline)
            elif out.format in (Format.CBR, Format.CB7):
                extract_tool_archive(out, path, limits, budget, deadline)
            elif out.format in AUDIO_FORMATS:
                extract_audio(out, fh, limits, budget, deadline)
            elif out.format == Format.MOBI:
                out.warn("MOBI/AZW metadata is not read yet; guessed from the file name")
            else:
                out.warn("unrecognised file type")
    except Timeout:
        out.warn("extraction timed out; results are partial")
    except ExtractionError as exc:
        out.warn(str(exc))
    except OSError as exc:
        out.warn(f"file could not be read ({exc.strerror or type(exc).__name__})")
    except Exception as exc:  # a parser bug or a file nobody anticipated: never crash ingest
        out.warn(f"unexpected error reading the file ({type(exc).__name__})")
    guess(out, _name_for_guessing(path, original_name))
    return out


async def extract(
    path: str | os.PathLike[str],
    *,
    original_name: str | None = None,
    limits: Limits | None = None,
) -> Extracted:
    """Read `path` and propose metadata. `original_name` is the name (or relative path) the file
    was uploaded as, for filename and folder guesses. Blocking work runs in a thread; after
    `limits.timeout` seconds the result holds only what the name says, plus a warning."""
    limits = limits or Limits()
    deadline = Deadline(limits.timeout)
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(
                extract_sync, path, original_name=original_name, limits=limits, deadline=deadline
            ),
            timeout=limits.timeout + 1.0,
        )
    except TimeoutError:
        deadline.cancel()  # the worker thread stops at its next check
        out = Extracted()
        out.warn("extraction timed out")
        guess(out, _name_for_guessing(Path(path), original_name))
        return out
