"""PyInstaller entry point for the frozen `echobook` executable."""

from echobook_server.cli import main

raise SystemExit(main())
