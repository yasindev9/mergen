"""SQLite connection setup (WAL write / mode=ro read-only) and SQL migration runner."""

# Author: Yasin Durak | https://github.com/yasindev9/mergen

from __future__ import annotations

import sqlite3
from pathlib import Path
from urllib.parse import quote

from mergen.domain.errors import StorageError
from mergen.domain.ids import compute_content_hash
from mergen.domain.models import utc_now_iso

MIGRATIONS_DIR = Path(__file__).parent / "migrations"


def _list_migration_files() -> list[tuple[str, Path]]:
    if not MIGRATIONS_DIR.exists():
        raise StorageError(f"Migrasyon klasörü bulunamadı: {MIGRATIONS_DIR}")
    files = sorted(MIGRATIONS_DIR.glob("*.sql"), key=lambda p: p.name)
    return [(path.stem, path) for path in files]


def open_write_connection(db_path: Path) -> sqlite3.Connection:
    """Open a read/write SQLite connection configured with WAL and strict integrity."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        conn.execute("PRAGMA temp_store = MEMORY;")
        return conn
    except sqlite3.Error as exc:
        raise StorageError(f"Veritabanı yazma bağlantısı açılamadı: {exc}") from exc


def open_readonly_connection(db_path: Path) -> sqlite3.Connection:
    """Open a strictly read-only SQLite connection (URI mode=ro + query_only=ON)."""
    if not db_path.exists():
        raise StorageError(f"Veritabanı dosyası bulunamadı: {db_path}")
    try:
        posix_path = db_path.resolve().as_posix()
        # Windows drive letters (e.g. C:/...) work cleanly with file:///C:/...
        encoded = quote(posix_path, safe="/:")
        prefix = "file:///" if not encoded.startswith("/") else "file:"
        uri = f"{prefix}{encoded}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        return conn
    except sqlite3.Error as exc:
        raise StorageError(f"Salt okunur veritabanı bağlantısı açılamadı: {exc}") from exc


def _applied_migrations(conn: sqlite3.Connection) -> dict[str, str]:
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations'"
    ).fetchone()
    if row is None:
        return {}
    rows = conn.execute("SELECT version, checksum FROM schema_migrations").fetchall()
    return {str(r["version"]): str(r["checksum"]) for r in rows}


def apply_migrations(conn: sqlite3.Connection) -> list[str]:
    """Apply pending numbered SQL migrations atomically and return applied versions."""
    applied = _applied_migrations(conn)
    newly_applied: list[str] = []

    for version, sql_path in _list_migration_files():
        sql_text = sql_path.read_text(encoding="utf-8")
        checksum = compute_content_hash(sql_text)
        if version in applied:
            if applied[version] != checksum:
                raise StorageError(
                    f"Uygulanmış migrasyon değiştirilmiş: {version} "
                    "(yeni bir migrasyon dosyası ekleyin)."
                )
            continue

        try:
            conn.execute("BEGIN IMMEDIATE;")
            for statement in _split_sql_statements(sql_text):
                conn.execute(statement)
            conn.execute(
                "INSERT INTO schema_migrations (version, checksum, applied_at) VALUES (?, ?, ?)",
                (version, checksum, utc_now_iso()),
            )
            conn.execute("COMMIT;")
            newly_applied.append(version)
        except sqlite3.Error as exc:
            conn.execute("ROLLBACK;")
            raise StorageError(f"Migrasyon başarısız ({version}): {exc}") from exc

    return newly_applied


def check_schema_version(conn: sqlite3.Connection) -> None:
    """Validate that a read-only database has all required migrations applied."""
    applied = _applied_migrations(conn)
    expected = {version for version, _ in _list_migration_files()}
    missing = sorted(expected - set(applied.keys()))
    if missing:
        raise StorageError(
            f"Veritabanı şeması güncel değil; eksik migrasyonlar: {', '.join(missing)}. "
            "Önce `mergen init` çalıştırın."
        )


def init_database(db_path: Path) -> tuple[bool, list[str]]:
    """Create workspace.db if missing and apply any pending migrations.

    Returns (created_new_db, newly_applied_migration_versions).
    """
    created_new = not db_path.exists()
    conn = open_write_connection(db_path)
    try:
        applied = apply_migrations(conn)
    finally:
        conn.close()
    return created_new, applied


def _split_sql_statements(sql_text: str) -> list[str]:
    """Split a SQL script into individual complete statements safely."""
    statements: list[str] = []
    buffer: list[str] = []
    for line in sql_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("--") or not stripped:
            continue
        buffer.append(line)
        candidate = "\n".join(buffer)
        if sqlite3.complete_statement(candidate):
            cleaned = candidate.strip()
            if cleaned:
                statements.append(cleaned)
            buffer.clear()
    leftover = "\n".join(buffer).strip()
    if leftover:
        statements.append(leftover)
    return statements
