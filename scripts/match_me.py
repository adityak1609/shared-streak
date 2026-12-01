"""Run one Match Me batch with the operator token: python -m scripts.match_me."""

import argparse
import getpass
import hmac
import os
import sys

import psycopg
from psycopg.rows import dict_row

from app.matching import run_matching


def main():
    parser = argparse.ArgumentParser(description="Pair waiting PairStreak users.")
    parser.add_argument("--token-stdin", action="store_true", help="Read the token from stdin.")
    args = parser.parse_args()

    expected = os.environ.get("MATCH_ADMIN_TOKEN")
    if not expected:
        raise SystemExit("Set MATCH_ADMIN_TOKEN before running Match Me.")
    if args.token_stdin:
        supplied = sys.stdin.readline().rstrip("\r\n")
    else:
        supplied = getpass.getpass("Match Me operator token: ")
    if not hmac.compare_digest(supplied.encode(), expected.encode()):
        raise SystemExit("Incorrect Match Me operator token.")

    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        raise SystemExit("Set DATABASE_URL before running Match Me.")
    with psycopg.connect(database_url, autocommit=True, row_factory=dict_row,
                         connect_timeout=5) as db:
        result = run_matching(db)
    print(f"Run {result['run_id']}: {result['pairs']} new pairs, {result['waiting']} still waiting.")


if __name__ == "__main__":
    main()
