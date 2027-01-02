# EchoBook server

EchoBook exists to give people a great reading experience, a great listening experience, and the
two together, whatever their eyes, ears or devices. This server is the part that keeps your
library in order: it takes in your ebooks and audiobooks, reads their metadata and covers, lets you
review them, files them as `repo / author / series / book` on storage you control, and hands them
to the [web](https://github.com/Sepiidae/echobook-web) and
[desktop and Android](https://github.com/Sepiidae/echobook-clients) apps. It runs on your own
hardware, and your books stay yours. Using it is a choice, never a condition: the apps also work
with the library server you already run. Why we build it: [the EchoBook
Manifesto](https://github.com/Sepiidae/echobook/blob/main/MANIFESTO.md). User guides are in
[echobook/docs/guide](https://github.com/Sepiidae/echobook/tree/main/docs/guide).

## Features

**Available now**

- **Accounts:** a first-run setup that creates the administrator (or `echobook admin create`),
  username and password sign-in (argon2id), two-factor sign-in with an authenticator app and
  recovery codes, a list of signed-in devices you can sign out, and a lockout after repeated
  failed attempts.
- **Users, organizations and groups:** administrators add users; organizations have owners,
  admins and members, can hold groups, and can require two-factor sign-in.
- **Storage you control:** administrators add storage locations (folders on the server) and give
  users, groups or organizations space on them, with quotas. Users get no storage until an
  administrator grants it.
- **Repos:** libraries owned by a person or an organization, with a folder layout you can change,
  optional auto-approve, and sharing with people or groups (read, add and edit, or manage).
- **Uploads:** resumable chunked uploads of EPUB, PDF, MOBI, CBZ, CBR, CB7, M4B, M4A, MP3, FLAC,
  Ogg and Opus. Formats are detected by content, and zips of audio files are unpacked.
- **Metadata and covers:** extracted from the files (OPF, PDF info, ComicInfo, ID3 and MP4 tags,
  file names), with a confidence score and duplicate detection (same file, same ISBN, or same
  title and author).
- **Review:** edit, approve or reject each upload, attach files to a book you already have (say,
  the audiobook of an ebook), or approve and reject in bulk.
- **Organised on disk:** approved books are filed by the repo's folder layout with a
  Calibre-compatible `metadata.opf` and the cover beside them, and edits rewrite the sidecar.
- **Browsing and streaming:** books, authors and series per repo, with search, filters and
  sorting; file downloads with HTTP Range, so audio can seek.
- **Job queue:** uploads, organising and backups run as jobs that survive restarts, with live
  progress (Server-Sent Events) and pause, resume, retry, cancel and reorder.
- **Backups and moving databases:** daily backups (on by default), a portable format that
  restores into SQLite, PostgreSQL or MariaDB, and `echobook db migrate` to move between them.
- **Public-domain catalogs:** search and browse Project Gutenberg, Standard Ebooks and LibriVox,
  and add a book to a repo in one step, with the catalog's metadata and attribution. It is then
  filed like any upload: reviewed, or approved automatically where the repo allows it.
  Administrators can turn each catalog off. Available through the API today; the web client's
  Discover page is in progress.
- **DLNA:** TVs, speakers and DLNA apps on your local network can browse and play shared repos.
  Off by default, at two levels (see below).
- **Install your way:** Docker image (amd64 and arm64), deb and rpm with a systemd service, and a
  Windows MSI that installs a service.

**Coming soon** (in open pull requests)

- Reading progress, bookmarks and highlights kept in step on every device, and read-along sync
  maps built from EPUB 3 Media Overlays ([#76](https://github.com/Sepiidae/echobook-server/pull/76)).
- Audiobook generation from EPUB and PDF with an OpenAI-compatible text-to-speech provider you
  choose, with chapter review and cost estimates
  ([#80](https://github.com/Sepiidae/echobook-server/pull/80)).
- Imports from Audiobookshelf, Calibre, Jellyfin, Kavita, Komga, BookLore and Storyteller
  ([#82](https://github.com/Sepiidae/echobook-server/pull/82),
  [#95](https://github.com/Sepiidae/echobook-server/issues/95)).

**Planned** (see the [plan](https://github.com/Sepiidae/echobook/blob/main/docs/ARCHITECTURE.md))

- An OPDS feed for ebook reader apps, and WebDAV.
- Passkeys and single sign-on (OIDC), and cloud storage (S3, GCS, SFTP, Google Drive, Azure).
- Online metadata lookups, forced alignment for read-along, and building ebooks from scans (OCR).

## Run it

```sh
uv sync
uv run echobook serve            # http://127.0.0.1:8080/api/v1/docs
uv run pytest
```

Or with Docker:

```sh
docker run -p 8080:8080 -v echobook-data:/data ghcr.io/sepiidae/echobook-server
```

Settings are environment variables prefixed `ECHOBOOK_` (see `src/echobook_server/config.py`).
SQLite in `ECHOBOOK_DATA_DIR` is the default database. Set `ECHOBOOK_DATABASE_URL` to use
PostgreSQL or MariaDB.

Long-running work (ingest, imports, audiobook generation) runs on a job queue stored in the
database. Each server process runs a worker (`ECHOBOOK_WORKERS` slots, 2 by default; 0 turns it
off). To run workers apart from the API, start `echobook worker` processes against the same
database: any number of replicas and workers can share the queue.

## DLNA (TVs, speakers and DLNA apps)

EchoBook can act as a DLNA/UPnP media server, so devices on your local network can browse
audiobooks by repo, author, series and book, and show covers and comic pages. It is **off by
default, at two levels**: turn it on for the server with `ECHOBOOK_DLNA_ENABLED=true`, then the
owner of each repo turns it on for that repo. A repo is visible only when both are on.

**DLNA has no authentication.** Anyone on your LAN who can reach the DLNA port can browse and play
the shared repos. So EchoBook:

- runs DLNA on its own port (`ECHOBOOK_DLNA_PORT`, 8200), never on the API's port, so a reverse
  proxy in front of the API doesn't expose it;
- listens only on the interfaces in `ECHOBOOK_DLNA_INTERFACES` (IPv4 addresses as JSON, such as
  `'["192.168.1.10"]'`), or else on the private address of the default route. It logs a warning if
  you bind it to a public address;
- answers only private, link-local and loopback client addresses, and SSDP only on those
  interfaces (multicast TTL `ECHOBOOK_DLNA_MULTICAST_TTL`, 2 by default);
- serves media only through unguessable per-item tokens, and only while the repo is still shared.

Don't forward the DLNA port or UDP 1900 to the internet. DLNA needs multicast, so in Docker use
`network_mode: host`. Other settings: `ECHOBOOK_DLNA_NAME` (the name devices show) and
`ECHOBOOK_DLNA_UUID`.

## Backups, restore and moving databases

A backup is a zip: `manifest.json` (format version, server version, schema revision, sections,
and each table's columns, row count and sha256) and one JSON Lines file per table. It doesn't
depend on the database it came from, so it restores into SQLite, PostgreSQL or MariaDB.

```sh
echobook backup create [--sections users,orgs,...] [--out DIR|FILE.zip]
echobook backup verify FILE.zip
echobook backup list                           # the scheduled backups' destination
echobook backup restore FILE.zip [--force] [--database URL] [--old-secret-key-file PATH]
echobook db migrate --to postgresql+asyncpg://user:pass@host/echobook
```

- **Sections:** `users` (accounts, password hashes, sealed TOTP seeds, sessions), `orgs`,
  `storage` (locations and grants), `library` (repos, shares, library metadata), `settings`
  (server settings, including the sealed token-signing key) and `jobs` (off by default). Sections
  that the chosen ones depend on are added, so a selective backup always restores.
- **Backups hold password hashes and sealed secrets.** Keep them as safe as the database. Only
  administrators can list, start or download them (`/api/v1/backups`).
- **Secrets stay sealed.** Nothing is decrypted to make a backup. The manifest holds a
  fingerprint of the secret key (`ECHOBOOK_SECRET_KEY` or `<data dir>/secret.key`), and a restore
  on a server with another key stops before it changes anything. Either restore with the same
  key, or re-key: pass the old key in a file with `--old-secret-key-file`, and the secrets are
  opened with it and sealed again under this server's key as they load.
- **Restore** checks every checksum first, then needs an empty database (`--force` takes a
  snapshot into `<data dir>/backups` and wipes it first). It creates the schema at the backup's
  revision, loads every table in one transaction, then upgrades to this server's schema. Restore
  is command-line only.
- **Moving to another database:** stop the server, then `echobook db migrate --to <url>`. It
  creates the schema on the (empty) target, copies every table, compares row counts and
  checksums, and prints the `ECHOBOOK_DATABASE_URL` to set. It never switches over by itself.
- **Daily backups** run on the job queue. Admins set the time (UTC), sections, how many scheduled
  backups to keep, and the destination (a directory, by default `<data dir>/backups`, or a server
  storage location) with `PUT /api/v1/backups/schedule`.

## Related repositories

- [echobook](https://github.com/Sepiidae/echobook): plan, Helm chart, docker-compose
- [echobook-web](https://github.com/Sepiidae/echobook-web): web client (uploads and admin)
- [echobook-clients](https://github.com/Sepiidae/echobook-clients): desktop and mobile apps (Rust)

## Release announcements

Each release is announced on [sepiidae.com](https://www.sepiidae.com) (Software category) by the
release workflow, using `packaging/wordpress/announce.py` (the same file in echobook-server,
echobook-web and echobook-clients). It needs the Actions variables `WP_URL` and `WP_USER` and the
secret `WP_APP_PASSWORD` (an application password for that WordPress user). If they're missing or
the site is down, the release still succeeds with a warning. Preview a post with `--dry-run`.

## License

MIT. See [LICENSE](LICENSE).
