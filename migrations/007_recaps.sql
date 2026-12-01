ALTER TABLE users ADD COLUMN signup_ref text;
ALTER TABLE users ADD CONSTRAINT signup_ref_length
    CHECK (signup_ref IS NULL OR length(signup_ref) BETWEEN 1 AND 64);

CREATE TABLE recap_cards (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    partnership_id bigint NOT NULL REFERENCES partnerships(id),
    kind text NOT NULL CHECK (kind IN ('milestone', 'weekly')),
    milestone integer NOT NULL,
    period_start date NOT NULL,
    period_end date NOT NULL,
    token text NOT NULL UNIQUE CHECK (token ~ '^[A-Za-z0-9_-]{43}$'),
    metrics jsonb NOT NULL CHECK (jsonb_typeof(metrics) = 'object'),
    creator_consent_at timestamptz,
    partner_consent_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT one_recap_per_period UNIQUE (partnership_id, kind, milestone, period_end),
    CONSTRAINT recap_period CHECK (
        (kind = 'milestone' AND milestone IN (7, 30, 100)
            AND period_end - period_start + 1 = milestone)
        OR (kind = 'weekly' AND milestone = 0 AND period_end - period_start = 6
            AND extract(isodow FROM period_start) = 1
            AND extract(isodow FROM period_end) = 7)
    )
);
CREATE INDEX recap_partnership_period_idx ON recap_cards (partnership_id, period_end DESC);

ALTER TABLE events DROP CONSTRAINT known_event_type;
ALTER TABLE events ADD CONSTRAINT known_event_type CHECK (event_type IN (
    'signup', 'invite_created', 'invite_opened', 'invite_accepted',
    'check_in', 'nudge_sent', 'streak_broken', 'ledger_settled', 'save_used',
    'match_attempted', 'match_created', 'match_left',
    'recap_created', 'recap_consent_changed', 'recap_opened'
));
