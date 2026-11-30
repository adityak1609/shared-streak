"""Write funnel events in the same transaction as the action they describe."""

from psycopg.types.json import Jsonb


def record_event(db, event_type, *, user_id=None, partnership_id=None, payload=None):
    db.execute(
        "INSERT INTO events (user_id, event_type, partnership_id, payload) "
        "VALUES (%s, %s, %s, %s)",
        (user_id, event_type, partnership_id, Jsonb(payload or {})),
    )
