"""Job kinds: each registers a handler, and how many jobs of that kind may run at once across
every worker of the server."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .context import JobContext

type Result = dict[str, Any] | None
type Handler = Callable[["JobContext"], Awaitable[Result]]


@dataclass(frozen=True)
class JobKind:
    name: str
    handler: Handler
    concurrency: int = 1  # across all workers; ECHOBOOK_JOB_LIMITS overrides it


class Registry:
    def __init__(self) -> None:
        self._kinds: dict[str, JobKind] = {}

    def register(self, name: str, handler: Handler, *, concurrency: int = 1) -> None:
        if name in self._kinds:
            raise ValueError(f"job kind {name!r} is already registered")
        if concurrency < 1:
            raise ValueError("concurrency must be at least 1")
        self._kinds[name] = JobKind(name, handler, concurrency)

    def handler(self, name: str, *, concurrency: int = 1) -> Callable[[Handler], Handler]:
        """Decorator form of `register`."""

        def decorate(handler: Handler) -> Handler:
            self.register(name, handler, concurrency=concurrency)
            return handler

        return decorate

    def get(self, name: str) -> JobKind | None:
        return self._kinds.get(name)

    def names(self) -> list[str]:
        return sorted(self._kinds)


# The server's job kinds. Features register theirs here when they're imported.
default_registry = Registry()
