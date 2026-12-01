-- Existing partnerships have no stake until both members agree to one.
ALTER TABLE partnerships ADD COLUMN forfeit_text text;
ALTER TABLE partnerships ADD CONSTRAINT forfeit_text_length CHECK (
    forfeit_text IS NULL OR
    (forfeit_text = btrim(forfeit_text) AND length(forfeit_text) BETWEEN 1 AND 80)
);

-- Keep the actual broken calendar day separate from the event detection time.
ALTER TABLE events ADD COLUMN broken_on date;
UPDATE events
SET broken_on = (payload ->> 'missed_date')::date,
    payload = payload || '{"rule_version":"v1"}'::jsonb
WHERE event_type = 'streak_broken';
ALTER TABLE events ADD CONSTRAINT broken_event_date CHECK (
    (event_type = 'streak_broken' AND broken_on IS NOT NULL)
    OR (event_type <> 'streak_broken' AND broken_on IS NULL)
);
CREATE UNIQUE INDEX one_broken_event_per_day
    ON events (partnership_id, broken_on)
    WHERE event_type = 'streak_broken';

ALTER TABLE events DROP CONSTRAINT known_event_type;
ALTER TABLE events ADD CONSTRAINT known_event_type CHECK (event_type IN (
    'signup', 'invite_created', 'invite_opened', 'invite_accepted',
    'check_in', 'nudge_sent', 'streak_broken', 'ledger_settled'
));

CREATE TABLE ledger (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    partnership_id bigint NOT NULL REFERENCES partnerships(id),
    owed_by bigint NOT NULL REFERENCES users(id),
    owed_to bigint NOT NULL REFERENCES users(id),
    forfeit_text text NOT NULL,
    broken_on date NOT NULL,
    settled_at timestamptz,
    settled_by bigint REFERENCES users(id),
    CONSTRAINT one_debt_per_break UNIQUE (partnership_id, broken_on),
    CONSTRAINT different_debt_members CHECK (owed_by <> owed_to),
    CONSTRAINT ledger_text_length CHECK (
        forfeit_text = btrim(forfeit_text) AND length(forfeit_text) BETWEEN 1 AND 80
    ),
    CONSTRAINT settlement_by_creditor CHECK (
        (settled_at IS NULL AND settled_by IS NULL)
        OR (settled_at IS NOT NULL AND settled_by IS NOT NULL AND settled_by = owed_to)
    )
);
CREATE INDEX ledger_creditor_open_idx ON ledger (owed_to, partnership_id)
    WHERE settled_at IS NULL;

CREATE FUNCTION validate_ledger_members() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM partnerships p
        WHERE p.id = NEW.partnership_id
          AND p.partner_id IS NOT NULL
          AND ((p.creator_id = NEW.owed_by AND p.partner_id = NEW.owed_to)
            OR (p.partner_id = NEW.owed_by AND p.creator_id = NEW.owed_to))
          AND NEW.broken_on > app_local_date(p.activated_at)
    ) THEN
        RAISE EXCEPTION 'Ledger debt must be between partners after activation';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER ledger_members_guard
BEFORE INSERT OR UPDATE OF partnership_id, owed_by, owed_to, broken_on ON ledger
FOR EACH ROW EXECUTE FUNCTION validate_ledger_members();
