"""RAR and 7z archives through an external tool found at runtime.

No permissively licensed Python library reads them (py7zr is LGPL; rarfile needs a tool anyway),
so CBR and CB7 support is optional: it works when `bsdtar` (libarchive, BSD licence) or 7-Zip
(`7zz`/`7z`) is installed. Members are streamed to memory through a pipe with a size cap and a
timeout; nothing is extracted to disk."""

import os
import shutil
import subprocess
import threading
from pathlib import Path
from xml.etree.ElementTree import Element

from .safety import Budget, Deadline, ExtractionError, Limits, parse_xml, safe_member_name

TOOLS = ("bsdtar", "7zz", "7z", "7za")


def find_tool() -> str | None:
    """The first archive tool on PATH. ECHOBOOK_ARCHIVE_TOOL names one explicitly (or 'none')."""
    override = os.environ.get("ECHOBOOK_ARCHIVE_TOOL")
    if override:
        return None if override == "none" else shutil.which(override)
    for tool in TOOLS:
        found = shutil.which(tool)
        if found:
            return found
    return None


def _is_bsdtar(tool: str) -> bool:
    return Path(tool).name.lower().startswith("bsdtar")


def _escape_pattern(name: str) -> str:
    """bsdtar takes member names as glob patterns."""
    return "".join("\\" + c if c in "\\*?[]" else c for c in name)


class ToolArchive:
    def __init__(
        self, path: Path, tool: str, limits: Limits, budget: Budget, deadline: Deadline
    ) -> None:
        self.path = path
        self.tool = tool
        self.limits = limits
        self.budget = budget
        self.deadline = deadline
        self.skipped: list[str] = []
        self._names: dict[str, str] = {}  # normalised name -> name as stored
        for raw in self._list():
            name = safe_member_name(raw)
            if name is None:
                self.skipped.append(raw)
            else:
                self._names.setdefault(name, raw)
        self._folded = {n.lower(): n for n in self._names}

    def _timeout(self) -> float:
        return max(0.1, min(self.limits.tool_timeout, self.deadline.remaining()))

    def _run_capped(self, args: list[str], cap: int) -> bytes:
        self.deadline.check()
        try:
            proc = subprocess.Popen(
                args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            raise ExtractionError(f"archive tool failed to start ({exc})") from exc
        assert proc.stdout is not None
        chunks: list[bytes] = []
        total = 0
        timed_out = threading.Event()

        def stop() -> None:
            timed_out.set()
            proc.kill()

        timer = threading.Timer(self._timeout(), stop)
        timer.start()
        try:
            while True:
                chunk = proc.stdout.read(256 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > cap:
                    proc.kill()
                    raise ExtractionError("archive entry is too large (possible archive bomb)")
                self.budget.take(len(chunk))
                chunks.append(chunk)
            code = proc.wait()
        finally:
            timer.cancel()
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            proc.stdout.close()
        if timed_out.is_set():
            raise ExtractionError("archive tool timed out or was stopped")
        if code != 0:
            raise ExtractionError(f"archive tool could not read the archive (exit {code})")
        return b"".join(chunks)

    def _list(self) -> list[str]:
        cap = 16 * 1024 * 1024
        if _is_bsdtar(self.tool):
            out = self._run_capped([self.tool, "-tf", str(self.path)], cap)
            names = out.decode("utf-8", "replace").splitlines()
        else:
            out = self._run_capped(
                [self.tool, "l", "-slt", "-ba", "-p-", "--", str(self.path)], cap
            )
            names = []
            is_dir = False
            current: str | None = None
            for line in [*out.decode("utf-8", "replace").splitlines(), ""]:
                if line.startswith("Path = "):
                    current = line[7:]
                    is_dir = False
                elif line.startswith("Folder = +") or (
                    line.startswith("Attributes = ") and "D" in line[13:14]
                ):
                    is_dir = True
                elif not line.strip() and current is not None:
                    if not is_dir:
                        names.append(current)
                    current = None
        names = [n for n in names if n and not n.endswith("/")]
        if len(names) > self.limits.max_entries:
            raise ExtractionError(f"archive has too many entries ({len(names)})")
        return names

    @property
    def names(self) -> list[str]:
        return list(self._names)

    def find(self, name: str) -> str | None:
        if name in self._names:
            return name
        return self._folded.get(name.lower())

    def read(self, name: str, max_bytes: int | None = None) -> bytes:
        raw = self._names.get(name)
        if raw is None:
            raise ExtractionError(f"missing archive entry {name!r}")
        cap = min(max_bytes or self.limits.max_entry_bytes, self.limits.max_entry_bytes)
        if _is_bsdtar(self.tool):
            if raw.startswith("-"):
                raise ExtractionError(f"archive entry name not supported: {raw!r}")
            args = [self.tool, "-xOqf", str(self.path), _escape_pattern(raw)]
        else:
            args = [self.tool, "x", "-so", "-spd", "-p-", "--", str(self.path), raw]
        return self._run_capped(args, cap)

    def read_xml(self, name: str) -> Element:
        return parse_xml(self.read(name, self.limits.max_xml_bytes))
