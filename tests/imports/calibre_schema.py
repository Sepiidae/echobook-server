"""Builds a Calibre `metadata.db` for tests from the subset of Calibre's schema the reader uses.

The table definitions are copied from Calibre's `resources/metadata_sqlite.sql` (Calibre 9.22,
kovidgoyal/calibre@31a3b45a) and the custom column tables `db/backend.py` creates, without the
triggers and views (they call functions only Calibre registers).
"""

import sqlite3
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE authors ( id INTEGER PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE,
    sort TEXT COLLATE NOCASE, link TEXT NOT NULL DEFAULT '', UNIQUE(name));
CREATE TABLE books ( id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL DEFAULT 'Unknown' COLLATE NOCASE, sort TEXT COLLATE NOCASE,
    timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP, pubdate TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    series_index REAL NOT NULL DEFAULT 1.0, author_sort TEXT COLLATE NOCASE,
    path TEXT NOT NULL DEFAULT '', uuid TEXT, has_cover BOOL DEFAULT 0,
    last_modified TIMESTAMP NOT NULL DEFAULT '2000-01-01 00:00:00+00:00');
CREATE TABLE books_authors_link ( id INTEGER PRIMARY KEY, book INTEGER NOT NULL,
    author INTEGER NOT NULL, UNIQUE(book, author));
CREATE TABLE books_languages_link ( id INTEGER PRIMARY KEY, book INTEGER NOT NULL,
    lang_code INTEGER NOT NULL, item_order INTEGER NOT NULL DEFAULT 0, UNIQUE(book, lang_code));
CREATE TABLE books_publishers_link ( id INTEGER PRIMARY KEY, book INTEGER NOT NULL,
    publisher INTEGER NOT NULL, UNIQUE(book));
CREATE TABLE books_ratings_link ( id INTEGER PRIMARY KEY, book INTEGER NOT NULL,
    rating INTEGER NOT NULL, UNIQUE(book, rating));
CREATE TABLE books_series_link ( id INTEGER PRIMARY KEY, book INTEGER NOT NULL,
    series INTEGER NOT NULL, UNIQUE(book));
CREATE TABLE books_pages_link ( book INTEGER PRIMARY KEY, pages INTEGER DEFAULT 0 NOT NULL,
    algorithm INTEGER DEFAULT 0 NOT NULL, format TEXT DEFAULT '' NOT NULL COLLATE NOCASE,
    format_size INTEGER DEFAULT 0 NOT NULL, timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    needs_scan INTEGER NOT NULL DEFAULT 0 CHECK(needs_scan IN (0, 1)));
CREATE TABLE books_tags_link ( id INTEGER PRIMARY KEY, book INTEGER NOT NULL,
    tag INTEGER NOT NULL, UNIQUE(book, tag));
CREATE TABLE comments ( id INTEGER PRIMARY KEY, book INTEGER NOT NULL,
    text TEXT NOT NULL COLLATE NOCASE, UNIQUE(book));
CREATE TABLE custom_columns ( id INTEGER PRIMARY KEY AUTOINCREMENT, label TEXT NOT NULL,
    name TEXT NOT NULL, datatype TEXT NOT NULL, mark_for_delete BOOL DEFAULT 0 NOT NULL,
    editable BOOL DEFAULT 1 NOT NULL, display TEXT DEFAULT '{}' NOT NULL,
    is_multiple BOOL DEFAULT 0 NOT NULL, normalized BOOL NOT NULL, UNIQUE(label));
CREATE TABLE data ( id INTEGER PRIMARY KEY, book INTEGER NOT NULL,
    format TEXT NOT NULL COLLATE NOCASE, uncompressed_size INTEGER NOT NULL,
    name TEXT NOT NULL, UNIQUE(book, format));
CREATE TABLE identifiers ( id INTEGER PRIMARY KEY, book INTEGER NOT NULL,
    type TEXT NOT NULL DEFAULT 'isbn' COLLATE NOCASE, val TEXT NOT NULL COLLATE NOCASE,
    UNIQUE(book, type));
CREATE TABLE languages ( id INTEGER PRIMARY KEY, lang_code TEXT NOT NULL COLLATE NOCASE,
    link TEXT NOT NULL DEFAULT '', UNIQUE(lang_code));
CREATE TABLE library_id ( id INTEGER PRIMARY KEY, uuid TEXT NOT NULL, UNIQUE(uuid));
CREATE TABLE publishers ( id INTEGER PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE,
    sort TEXT COLLATE NOCASE, link TEXT NOT NULL DEFAULT '', UNIQUE(name));
CREATE TABLE ratings ( id INTEGER PRIMARY KEY,
    rating INTEGER CHECK(rating > -1 AND rating < 11), link TEXT NOT NULL DEFAULT '',
    UNIQUE (rating));
CREATE TABLE series ( id INTEGER PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE,
    sort TEXT COLLATE NOCASE, link TEXT NOT NULL DEFAULT '', UNIQUE (name));
CREATE TABLE tags ( id INTEGER PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE,
    link TEXT NOT NULL DEFAULT '', UNIQUE (name));
CREATE TABLE last_read_positions ( id INTEGER PRIMARY KEY, book INTEGER NOT NULL,
    format TEXT NOT NULL COLLATE NOCASE, user TEXT NOT NULL, device TEXT NOT NULL,
    cfi TEXT NOT NULL, epoch REAL NOT NULL, pos_frac REAL NOT NULL DEFAULT 0,
    UNIQUE(user, device, book, format));
CREATE TABLE annotations ( id INTEGER PRIMARY KEY, book INTEGER NOT NULL,
    format TEXT NOT NULL COLLATE NOCASE, user_type TEXT NOT NULL, user TEXT NOT NULL,
    timestamp REAL NOT NULL, annot_id TEXT NOT NULL, annot_type TEXT NOT NULL,
    annot_data TEXT NOT NULL, searchable_text TEXT NOT NULL DEFAULT '',
    UNIQUE(book, user_type, user, format, annot_type, annot_id));
"""


class CalibreDb:
    """A small writer for a test library: `add_book` returns the new book's id."""

    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(root / "metadata.db")
        self.conn.executescript(SCHEMA)
        self.conn.execute(
            "INSERT INTO library_id (uuid) VALUES ('0b5e8c3a-9c1e-4d55-9a57-1a0d2c3b4e5f')"
        )

    def close(self) -> None:
        self.conn.commit()
        self.conn.close()

    def _id(self, table: str, column: str, value: Any, **extra: Any) -> int:
        row = self.conn.execute(f"SELECT id FROM {table} WHERE {column} = ?", (value,)).fetchone()
        if row:
            return int(row[0])
        names = [column, *extra]
        cur = self.conn.execute(
            f"INSERT INTO {table} ({', '.join(names)}) VALUES ({', '.join('?' * len(names))})",
            (value, *extra.values()),
        )
        return int(cur.lastrowid or 0)

    def add_book(
        self,
        title: str,
        *,
        path: str,
        authors: tuple[tuple[str, str], ...] = (),
        series: tuple[str, float] | None = None,
        tags: tuple[str, ...] = (),
        languages: tuple[str, ...] = (),
        identifiers: dict[str, str] | None = None,
        publisher: str | None = None,
        rating: int | None = None,
        comments: str | None = None,
        formats: dict[str, str] | None = None,
        has_cover: bool = False,
        pubdate: str = "0101-01-01 00:00:00+00:00",
        timestamp: str = "2024-01-02 03:04:05.123456+00:00",
        last_modified: str = "2024-01-02 03:04:05.123456+00:00",
        uuid: str | None = None,
    ) -> int:
        cur = self.conn.execute(
            "INSERT INTO books (title, sort, timestamp, pubdate, series_index, path, uuid,"
            " has_cover, last_modified) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                title,
                title,
                timestamp,
                pubdate,
                series[1] if series else 1.0,
                path,
                uuid,
                int(has_cover),
                last_modified,
            ),
        )
        book = int(cur.lastrowid or 0)
        for name, sort in authors:
            author = self._id("authors", "name", name, sort=sort)
            self.conn.execute(
                "INSERT INTO books_authors_link (book, author) VALUES (?, ?)", (book, author)
            )
        if series:
            sid = self._id("series", "name", series[0], sort=series[0])
            self.conn.execute(
                "INSERT INTO books_series_link (book, series) VALUES (?, ?)", (book, sid)
            )
        for tag in tags:
            self.conn.execute(
                "INSERT INTO books_tags_link (book, tag) VALUES (?, ?)",
                (book, self._id("tags", "name", tag)),
            )
        for order, code in enumerate(languages):
            self.conn.execute(
                "INSERT INTO books_languages_link (book, lang_code, item_order) VALUES (?, ?, ?)",
                (book, self._id("languages", "lang_code", code), order),
            )
        for scheme, value in (identifiers or {}).items():
            self.conn.execute(
                "INSERT INTO identifiers (book, type, val) VALUES (?, ?, ?)", (book, scheme, value)
            )
        if publisher:
            self.conn.execute(
                "INSERT INTO books_publishers_link (book, publisher) VALUES (?, ?)",
                (book, self._id("publishers", "name", publisher, sort=publisher)),
            )
        if rating is not None:
            self.conn.execute(
                "INSERT INTO books_ratings_link (book, rating) VALUES (?, ?)",
                (book, self._id("ratings", "rating", rating)),
            )
        if comments:
            self.conn.execute("INSERT INTO comments (book, text) VALUES (?, ?)", (book, comments))
        for fmt, name in (formats or {}).items():
            self.conn.execute(
                "INSERT INTO data (book, format, uncompressed_size, name) VALUES (?, ?, ?, ?)",
                (book, fmt, 0, name),
            )
        return book

    def add_custom_column(
        self, label: str, name: str, datatype: str, *, normalized: bool, is_multiple: bool = False
    ) -> int:
        cur = self.conn.execute(
            "INSERT INTO custom_columns (label, name, datatype, is_multiple, normalized)"
            " VALUES (?, ?, ?, ?, ?)",
            (label, name, datatype, int(is_multiple), int(normalized)),
        )
        num = int(cur.lastrowid or 0)
        table, link = f"custom_column_{num}", f"books_custom_column_{num}_link"
        kind = {"int": "INT", "rating": "INT", "float": "REAL", "bool": "BOOL"}.get(
            datatype, "timestamp" if datatype == "datetime" else "TEXT"
        )
        if normalized:
            extra = "extra REAL," if datatype == "series" else ""
            self.conn.executescript(
                f"CREATE TABLE {table}(id INTEGER PRIMARY KEY AUTOINCREMENT,"
                f" value {kind} NOT NULL, link TEXT NOT NULL DEFAULT '', UNIQUE(value));"
                f"CREATE TABLE {link}(id INTEGER PRIMARY KEY AUTOINCREMENT,"
                f" book INTEGER NOT NULL, value INTEGER NOT NULL, {extra} UNIQUE(book, value));"
            )
        else:
            self.conn.executescript(
                f"CREATE TABLE {table}(id INTEGER PRIMARY KEY AUTOINCREMENT, book INTEGER,"
                f" value {kind} NOT NULL, UNIQUE(book));"
            )
        return num

    def set_custom(self, num: int, book: int, value: Any, extra: float | None = None) -> None:
        normalized = self.conn.execute(
            "SELECT normalized FROM custom_columns WHERE id = ?", (num,)
        ).fetchone()[0]
        if normalized:
            vid = self._id(f"custom_column_{num}", "value", value)
            if extra is None:
                self.conn.execute(
                    f"INSERT INTO books_custom_column_{num}_link (book, value) VALUES (?, ?)",
                    (book, vid),
                )
            else:
                self.conn.execute(
                    f"INSERT INTO books_custom_column_{num}_link (book, value, extra)"
                    " VALUES (?, ?, ?)",
                    (book, vid, extra),
                )
        else:
            self.conn.execute(
                f"INSERT INTO custom_column_{num} (book, value) VALUES (?, ?)", (book, value)
            )
