"""Write a consistent, allowlisted PairStreak analysis export."""

import argparse
import csv
import hmac
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

import psycopg
from psycopg.rows import dict_row

from .operator_auth import database_url, require_token


# Columns are explicit. Free text, payloads, and Telegram data never enter the export.
QUERIES = {
    "seasons": """
        SELECT id AS season_id, starts_on, ends_on FROM seasons ORDER BY id
    """,
    "partnerships": """
        SELECT p.id AS pair_id, p.season_id, opened.id AS created_season_id, p.source, p.match_rule,
               p.status, app_local_date(p.created_at) AS created_on,
               app_local_date(p.activated_at) AS activated_on, app_local_date(p.ended_at) AS ended_on,
               p.archived_at IS NOT NULL AS archived
        FROM partnerships p
        LEFT JOIN seasons opened ON app_local_date(p.created_at) BETWEEN opened.starts_on AND opened.ends_on
        ORDER BY p.id
    """,
    "events": """
        SELECT id AS event_id, user_id, partnership_id AS pair_id, event_type,
               app_local_date(created_at) AS local_date,
               date_trunc('hour', created_at, 'UTC') AT TIME ZONE 'UTC' AS event_hour_utc
        FROM events ORDER BY id
    """,
    "check_ins": """
        SELECT c.partnership_id AS pair_id, c.user_id, c.local_date,
               date_trunc('hour', c.checked_in_at, 'UTC') AT TIME ZONE 'UTC' AS checkin_hour_utc,
               (p.activated_at IS NOT NULL AND c.checked_in_at >= p.activated_at
                    AND (p.ended_at IS NULL OR c.checked_in_at <= p.ended_at)) AS was_paired
        FROM check_ins c JOIN partnerships p ON p.id = c.partnership_id
        ORDER BY c.partnership_id, c.user_id, c.local_date
    """,
    "complete_days": """
        SELECT partnership_id AS pair_id, local_date FROM complete_days
        ORDER BY partnership_id, local_date
    """,
    "nudge_events": """
        SELECT n.id AS nudge_id, n.partnership_id AS pair_id, n.target_user AS user_id, n.season_id,
               n.local_date, n.arm, n.tone, n.draw, n.delivered, n.outcome_mature, n.responded_2h,
               coalesce(d.status, CASE WHEN n.arm = 'control' THEN 'control' ELSE 'missing' END) AS delivery_status,
               date_trunc('hour', n.eligible_at, 'UTC') AT TIME ZONE 'UTC' AS eligible_hour_utc,
               date_trunc('hour', n.sent_at, 'UTC') AT TIME ZONE 'UTC' AS sent_hour_utc,
               date_trunc('hour', n.checked_in_at, 'UTC') AT TIME ZONE 'UTC' AS checkin_hour_utc
        FROM nudge_experiment_outcomes n LEFT JOIN notification_deliveries d ON d.nudge_event_id = n.id
        ORDER BY n.id
    """,
    "deliveries": """
        SELECT id AS delivery_id, user_id, nudge_event_id AS nudge_id, kind, local_date, status, detail
        FROM notification_deliveries ORDER BY id
    """,
}
ID_NAMESPACES = {
    "user_id": "user", "pair_id": "pair", "season_id": "season", "created_season_id": "season",
    "event_id": "event", "nudge_id": "nudge", "delivery_id": "delivery",
}


def pseudonym(value, namespace, salt):
    return hmac.digest(salt, f"{namespace}:{value}".encode(), "sha256").hex()


def export(db, output, salt, *, source):
    output = Path(output).resolve()
    if output.exists():
        raise ValueError("Choose a new output directory for each export.")
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as temp:
        staging = Path(temp) / "export"
        staging.mkdir(mode=0o700)
        with db.transaction():
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            snapshot = db.execute(
                "SELECT app_local_date(now()) AS day, "
                "date_trunc('hour', now(), 'UTC') AT TIME ZONE 'UTC' AS hour"
            ).fetchone()
            for name, query in QUERIES.items():
                cursor = db.execute(query)
                columns = [field.name for field in cursor.description]
                with (staging / f"{name}.csv").open("w", encoding="utf-8", newline="") as file:
                    writer = csv.writer(file)
                    writer.writerow(columns)
                    for row in cursor:
                        writer.writerow([
                            pseudonym(row[column], ID_NAMESPACES[column], salt)
                            if column in ID_NAMESPACES and row[column] is not None else row[column]
                            for column in columns
                        ])
        manifest = {"schema_version": 3, "source": source,
                    "as_of_ist_date": snapshot["day"].isoformat(),
                    "snapshot_hour_utc": snapshot["hour"].isoformat(),
                    "time_precision": "hour", "completed_outcome_from_unrounded_timestamps": True}
        (staging / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        staging.rename(output)


def main():
    parser = argparse.ArgumentParser(description="Export analysis CSVs without account identifiers or free text.")
    parser.add_argument("--output", type=Path, default=Path("analysis/data"))
    parser.add_argument("--source", choices=("production", "demo"), required=True,
                        help="Label the data accurately in the report.")
    parser.add_argument("--token-stdin", action="store_true")
    args = parser.parse_args()
    require_token("ANALYSIS_ADMIN_TOKEN", args.token_stdin)
    salt = os.environ.get("ANALYSIS_SALT", "").encode()
    if len(salt) < 32:
        raise SystemExit("Set ANALYSIS_SALT to a private random value of at least 32 bytes.")
    try:
        with psycopg.connect(database_url(), row_factory=dict_row, connect_timeout=5) as db:
            export(db, args.output, salt, source=args.source)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    print(f"Analysis export written to {args.output}.")


if __name__ == "__main__":
    main()
