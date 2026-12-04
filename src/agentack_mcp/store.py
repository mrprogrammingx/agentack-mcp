"""SQLite storage for OAuth and sign-in state (MCP_DB_PATH, a Docker volume in production).

Nothing secret is stored in a usable form:
- codes, access and refresh tokens, magic links, pending-authorization handles and pending
  sign-in ids: SHA-256;
- AgenTack keys, registered clients and a pending link's email: AES-GCM (crypto.py);
- accounts are keyed by an HMAC of the email; client IPs (rate limits) by an HMAC too.

Every write runs in its own short transaction (BEGIN IMMEDIATE). Times are Unix seconds.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS clients (
    client_id   TEXT PRIMARY KEY,
    info_enc    TEXT NOT NULL,
    created_at  INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS pending_auth (
    handle_hash   TEXT PRIMARY KEY,
    client_id     TEXT NOT NULL,
    params_json   TEXT NOT NULL,
    expires_at    INTEGER NOT NULL,
    used_at       INTEGER
);
CREATE TABLE IF NOT EXISTS magic_links (
    token_hash    TEXT PRIMARY KEY,
    pending_hash  TEXT NOT NULL,
    email_hash    TEXT NOT NULL,
    email_enc     TEXT NOT NULL,
    browser_hash  TEXT NOT NULL,
    expires_at    INTEGER NOT NULL,
    used_at       INTEGER
);
CREATE TABLE IF NOT EXISTS login_attempts (
    attempt_hash  TEXT PRIMARY KEY,
    token_hash    TEXT NOT NULL UNIQUE,
    pending_hash  TEXT NOT NULL,
    browser_hash  TEXT NOT NULL,
    expires_at    INTEGER NOT NULL,
    last_poll_at  INTEGER,
    confirmed_at  INTEGER,
    account_id    INTEGER,
    claimed_at    INTEGER
);
CREATE TABLE IF NOT EXISTS accounts (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    email_hash     TEXT NOT NULL UNIQUE,
    key_enc        TEXT NOT NULL,
    created_at     INTEGER NOT NULL,
    last_login_at  INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS auth_codes (
    code_hash     TEXT PRIMARY KEY,
    client_id     TEXT NOT NULL,
    account_id    INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    params_json   TEXT NOT NULL,
    expires_at    INTEGER NOT NULL,
    used_at       INTEGER,
    family_id     TEXT
);
CREATE TABLE IF NOT EXISTS tokens (
    token_hash    TEXT PRIMARY KEY,
    kind          TEXT NOT NULL CHECK (kind IN ('access', 'refresh')),
    family_id     TEXT NOT NULL,
    client_id     TEXT NOT NULL,
    account_id    INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    scopes        TEXT NOT NULL,
    expires_at    INTEGER NOT NULL,
    used_at       INTEGER,
    revoked_at    INTEGER
);
CREATE INDEX IF NOT EXISTS tokens_family ON tokens(family_id);
CREATE INDEX IF NOT EXISTS tokens_account ON tokens(account_id);
CREATE INDEX IF NOT EXISTS magic_links_email ON magic_links(email_hash);
CREATE TABLE IF NOT EXISTS rate_events (
    bucket        TEXT NOT NULL,
    subject_hash  TEXT NOT NULL,
    at            INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS rate_events_lookup ON rate_events(bucket, subject_hash, at);
"""


class Store:
    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as conn:
            conn.executescript(SCHEMA)

    def _open(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, isolation_level=None, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 10000")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        with closing(self._open()) as conn:
            yield conn

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        """One write transaction: committed on success, rolled back on any error."""
        with closing(self._open()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def one(self, sql: str, *args: object) -> sqlite3.Row | None:
        with self.connect() as conn:
            return conn.execute(sql, args).fetchone()

    # Rate limits

    def hit(self, bucket: str, subject_hash: str, now: int, window: int, limit: int) -> bool:
        """Count one event and say whether it is within `limit` events per `window` seconds.
        Over the limit, nothing is recorded (a blocked caller can't extend its own block)."""
        with self.write() as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM rate_events WHERE bucket = ? AND subject_hash = ? AND at > ?",
                (bucket, subject_hash, now - window),
            ).fetchone()[0]
            if count >= limit:
                return False
            conn.execute("INSERT INTO rate_events (bucket, subject_hash, at) VALUES (?, ?, ?)", (bucket, subject_hash, now))
            return True

    # Housekeeping

    def purge_expired(self, now: int) -> None:
        """Drop rows nobody can use any more. Used refresh tokens stay until their own
        expiry, so a replayed old one is still recognised (and revokes its family)."""
        with self.write() as conn:
            conn.execute("DELETE FROM pending_auth WHERE expires_at < ?", (now,))
            conn.execute("DELETE FROM magic_links WHERE expires_at < ?", (now,))
            # Kept one link lifetime longer: a sign-in confirmed near the end can still finish.
            conn.execute("DELETE FROM login_attempts WHERE expires_at < ?", (now - 15 * 60,))
            conn.execute("DELETE FROM auth_codes WHERE expires_at < ?", (now,))
            conn.execute("DELETE FROM tokens WHERE expires_at < ?", (now,))
            conn.execute("DELETE FROM rate_events WHERE at < ?", (now - 86400,))

    # Accounts

    def delete_account(self, email_hash: str) -> bool:
        """Delete an account with its stored key, tokens and codes, and any pending magic
        link for the email. True if there was an account."""
        with self.write() as conn:
            row = conn.execute("SELECT id FROM accounts WHERE email_hash = ?", (email_hash,)).fetchone()
            conn.execute("DELETE FROM magic_links WHERE email_hash = ?", (email_hash,))
            if row is None:
                return False
            conn.execute("DELETE FROM login_attempts WHERE account_id = ?", (row["id"],))
            conn.execute("DELETE FROM tokens WHERE account_id = ?", (row["id"],))
            conn.execute("DELETE FROM auth_codes WHERE account_id = ?", (row["id"],))
            conn.execute("DELETE FROM accounts WHERE id = ?", (row["id"],))
            return True
