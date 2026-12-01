"""Small shared helpers for authenticated operator commands."""

import getpass
import hmac
import os
import sys


def require_token(name, token_stdin):
    expected = os.environ.get(name)
    if not expected:
        raise SystemExit(f"Set {name} before running this command.")
    supplied = (sys.stdin.readline().rstrip("\r\n") if token_stdin
                else getpass.getpass("Operator token: "))
    if not hmac.compare_digest(supplied.encode(), expected.encode()):
        raise SystemExit("Incorrect operator token.")


def database_url():
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise SystemExit("Set DATABASE_URL before running this command.")
    return url
