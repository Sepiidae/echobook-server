# Instructions for AI agents (Claude Code, Codex, Copilot, Cursor and others)

This is the **EchoBook server**: the Python REST API (FastAPI, SQLAlchemy 2 + Alembic, Pydantic v2,
managed with `uv`). Repository: <https://github.com/Sepiidae/echobook-server>. Use the `gh` CLI.
Read the plan first: <https://github.com/Sepiidae/echobook/blob/main/docs/ARCHITECTURE.md>.
`CLAUDE.md` points here: this file is the single source of agent instructions.

## Track every change with a GitHub issue

1. Before you start, find or create the issue:
   `gh issue list -R Sepiidae/echobook-server --state open --search "<keywords>"`, else
   `gh issue create -R Sepiidae/echobook-server --title "<what will change>" --label <bug|enhancement|documentation> --body "<what, why, acceptance criteria>"`.
   Work that spans repositories gets an issue in each, linked to each other.
2. Comment on the issue with decisions, trade-offs and test results as you go.
3. Put `Fixes #<n>` (or `Refs #<n>`) in every commit and pull request.
4. When you stop, the issue says what shipped or what is left.

Never put secrets, tokens, personal data or anyone's library contents in issues, commits or logs.

## Commands

- Set up: `uv sync`. Run: `uv run echobook serve`.
- Before every commit, all of these must pass:
  `uv run ruff check && uv run ruff format --check && uv run mypy && uv run pytest`.
- After changing any route or model, regenerate the contract and commit it:
  `uv run echobook openapi > openapi/v1.json`. CI fails if it is stale.
- Use a scratch data directory (`ECHOBOOK_DATA_DIR=$(mktemp -d)`), never a real one.
- Schema changes: edit the models in `src/echobook_server/models/`, then
  `ECHOBOOK_DATA_DIR=$(mktemp -d) uv run alembic revision --autogenerate -m "<what>"`, read and fix
  the generated file, and run the tests on all three databases: set `ECHOBOOK_TEST_DATABASE_URL`
  to `postgresql+asyncpg://...` or `mysql+aiomysql://...` (see the `databases` job in CI).
  CI runs `alembic check`: the models and migrations must match.
  In `downgrade()`, drop tables without dropping their indexes first: MariaDB refuses to drop an
  index that a foreign key uses. `user` is reserved in PostgreSQL, so the table is `user_account`.

## Rules that keep the system working

- **The API is the contract.** Other clients generate code from `openapi/v1.json`. Within
  `/api/v1`, changes are **additive only**: no renamed, removed or retyped fields or routes. A
  breaking change needs `/api/v2` and an ADR in the `echobook` repository.
- **Three databases.** Every model and Alembic migration must work on SQLite, PostgreSQL and
  MariaDB. No PostgreSQL-only types (arrays, JSONB operators); UUIDv7 primary keys; JSON as `JSON`.
  Never edit a migration that has been released: add a new one.
- **Backups are portable.** The backup format (manifest + one NDJSON file per table) must restore
  into any of the three databases. If you add a table, add it to backup/restore and its round-trip
  test.
- **Storage goes through OpenDAL** (`storage_location`). No code writes book files with plain
  `open()` outside the filesystem backend.
- **Users get no storage by default.** Only admins grant server storage. Don't add shortcuts that
  skip the quota or approval checks.
- **Sidecars are the source of truth for metadata on disk.** When approved metadata changes, rewrite
  `metadata.opf` as well as the database rows.
- **No feature gates in the server.** Paid and donation features are gated only in the native
  clients (`echobook-clients`, `echobook-core::features`).
- Secrets (OIDC client secrets, cloud credentials) are encrypted at rest. Never log them.
- **Assume concurrent requests.** Every check of a password or code starts with
  `services.auth.claim_attempt` (counts the attempt and locks the user's row first). One-time
  things (refresh tokens, codes) are claimed with a conditional `UPDATE ... WHERE used_at IS NULL`
  and a rowcount check, never read-then-write. Invariants such as "at least one admin" lock the
  rows (`with_for_update`) and re-check after the change. Add a test to `tests/test_races.py`.
- Use only dependencies under permissive licences (MIT, BSD, Apache-2.0, ISC, PSF). MPL-2.0 is
  also accepted for dependencies used unmodified (certifi, via httpx), decided by the maintainer on
  2027-01-01. No GPL, LGPL or AGPL libraries (which rules out PyMuPDF). Use pypdf.
- External programs are different: ffmpeg/ffprobe (audiobook generation) and bsdtar (CBR/CB7) are
  installed alongside the server and run as separate processes, never linked or bundled into the
  PyInstaller build. The Docker image installs both; the deb/rpm recommend them.

## Git, CI and releases

- `main` is protected. Work on a branch and open a PR with `Fixes #<n>`. Merge when the
  **CI passed** check is green.
- Releases: bump `version` in `pyproject.toml`, then push a `v<version>` tag. **Ask the user
  first.** A tag publishes Docker images, the MSI, deb and rpm packages, and the update feed that
  installed servers upgrade from.
- Never change the MSI `UpgradeCode` in `packaging/windows/`.
- Prefer build tools that are free without conditions. Exception, decided by the maintainer on
  2027-01-01: WiX 7 (pinned, 7.0.1) under its Open Source Maintenance Fee EULA, accepted with
  `-acceptEula wix7`. The fee applies from US$10,000 a year in gross revenue; if the project or
  its owner gets near that, tell the maintainer. Don't accept any other fee EULA without asking.
