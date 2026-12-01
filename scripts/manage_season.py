"""Create a 30-day season with python -m scripts.manage_season."""

import argparse
from datetime import date, timedelta

import psycopg
from psycopg.errors import ExclusionViolation

from .operator_auth import database_url, require_token


def main():
    parser = argparse.ArgumentParser(description="Create a 30-day Kolkata season.")
    parser.add_argument("--name", required=True)
    parser.add_argument("--starts-on", required=True, type=date.fromisoformat)
    parser.add_argument("--token-stdin", action="store_true")
    args = parser.parse_args()
    require_token("SEASON_ADMIN_TOKEN", args.token_stdin)
    name = args.name.strip()
    if not 1 <= len(name) <= 80:
        raise SystemExit("Use a season name between 1 and 80 characters.")
    ends_on = args.starts_on + timedelta(days=29)
    try:
        with psycopg.connect(database_url(), connect_timeout=5) as db:
            season_id = db.execute(
                "INSERT INTO seasons (name, starts_on, ends_on) VALUES (%s, %s, %s) RETURNING id",
                (name, args.starts_on, ends_on),
            ).fetchone()[0]
    except ExclusionViolation:
        raise SystemExit("Those dates overlap an existing season.") from None
    print(f"Created season {season_id} ({args.starts_on} to {ends_on}, IST).")


if __name__ == "__main__":
    main()
