"""EchoBook server: REST API for the EchoBook ebook and audiobook library."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("echobook-server")
except PackageNotFoundError:  # running from a source tree without an install
    __version__ = "0.0.0"
