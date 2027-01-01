# EchoBook server

The REST API for [EchoBook](https://github.com/Sepiidae/echobook), a self-hosted library manager for
ebooks and audiobooks. It handles uploads, metadata extraction and review, organization into
`repo / author / series / book`, users, groups, organizations, sharing, storage and backups.

> **Status:** scaffolding (milestone M0). The plan is in
> [echobook/docs/ARCHITECTURE.md](https://github.com/Sepiidae/echobook/blob/main/docs/ARCHITECTURE.md).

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
