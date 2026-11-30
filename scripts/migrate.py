"""Apply numbered SQL migrations in order: python scripts/migrate.py."""

import hashlib
import os
import re
from pathlib import Path

import psycopg


MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"
MIGRATION_NAME = re.compile(r"^(\d+)_[a-z0-9_]+\.sql$")


def migration_files():
    files = []
    for path in MIGRATIONS.iterdir():
        match = MIGRATION_NAME.fullmatch(path.name)
        if match:
            files.append((int(match.group(1)), path))
    files.sort()
    versions = [version for version, _ in files]
    if len(versions) != len(set(versions)):
        raise ValueError("Migration version numbers must be unique")
    return files


def main():
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        raise SystemExit("Set DATABASE_URL before running migrations")

    with psycopg.connect(database_url, autocommit=True) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version integer PRIMARY KEY,
                filename text NOT NULL,
                checksum text NOT NULL,
                applied_at timestamptz NOT NULL DEFAULT now()
            )
        """)
        for version, path in migration_files():
            sql = path.read_text(encoding="utf-8")
            checksum = hashlib.sha256(sql.encode("utf-8")).hexdigest()
            with conn.transaction():
                conn.execute("SELECT pg_advisory_xact_lock(7182401)")
                applied = conn.execute(
                    "SELECT filename, checksum FROM schema_migrations WHERE version = %s",
                    (version,),
                ).fetchone()
                if applied:
                    if applied != (path.name, checksum):
                        raise RuntimeError(f"Applied migration changed: {path.name}")
                    print(f"Already applied: {path.name}")
                    continue
                conn.execute(sql)
                conn.execute(
                    "INSERT INTO schema_migrations (version, filename, checksum) "
                    "VALUES (%s, %s, %s)",
                    (version, path.name, checksum),
                )
                print(f"Applied: {path.name}")


if __name__ == "__main__":
    main()
