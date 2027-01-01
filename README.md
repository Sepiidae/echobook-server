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
