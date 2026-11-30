-- All calendar days in this app use this one timezone definition.
CREATE FUNCTION app_timezone() RETURNS text
LANGUAGE sql IMMUTABLE
AS $$ SELECT 'Asia/Kolkata'::text $$;

CREATE FUNCTION app_local_date(ts timestamptz) RETURNS date
LANGUAGE sql IMMUTABLE
AS $$ SELECT (ts AT TIME ZONE app_timezone())::date $$;

CREATE TABLE partnerships (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    goal text NOT NULL,
    creator_id bigint NOT NULL REFERENCES users(id),
    partner_id bigint REFERENCES users(id),
    status text NOT NULL DEFAULT 'pending',
    invite_token text NOT NULL UNIQUE,
    ref text,
    created_at timestamptz NOT NULL DEFAULT now(),
    activated_at timestamptz,
    CONSTRAINT goal_length CHECK (length(btrim(goal)) BETWEEN 1 AND 160),
    CONSTRAINT distinct_members CHECK (partner_id IS NULL OR partner_id <> creator_id),
    CONSTRAINT valid_status_members CHECK (
        (status = 'pending' AND partner_id IS NULL AND activated_at IS NULL)
        OR (status IN ('active', 'ended') AND partner_id IS NOT NULL
            AND activated_at IS NOT NULL)
    ),
    CONSTRAINT invite_token_format CHECK (invite_token ~ '^[A-Za-z0-9_-]{43}$'),
    CONSTRAINT ref_length CHECK (ref IS NULL OR length(ref) BETWEEN 1 AND 64)
);

CREATE INDEX partnerships_creator_idx ON partnerships (creator_id);
CREATE INDEX partnerships_partner_idx ON partnerships (partner_id);

CREATE TABLE check_ins (
    partnership_id bigint NOT NULL REFERENCES partnerships(id),
    user_id bigint NOT NULL REFERENCES users(id),
    checked_in_at timestamptz NOT NULL DEFAULT now(),
    local_date date GENERATED ALWAYS AS (app_local_date(checked_in_at)) STORED,
    PRIMARY KEY (partnership_id, user_id, local_date)
);

CREATE INDEX check_ins_day_idx ON check_ins (partnership_id, local_date);

CREATE FUNCTION validate_check_in_member() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM partnerships p
        WHERE p.id = NEW.partnership_id
          AND p.status IN ('pending', 'active')
          AND NEW.user_id IN (p.creator_id, p.partner_id)
    ) THEN
        RAISE EXCEPTION 'User cannot check in to this partnership';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER check_in_member_guard
BEFORE INSERT OR UPDATE OF partnership_id, user_id ON check_ins
FOR EACH ROW EXECUTE FUNCTION validate_check_in_member();

CREATE TABLE nudges (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    partnership_id bigint NOT NULL REFERENCES partnerships(id),
    from_user bigint NOT NULL REFERENCES users(id),
    to_user bigint NOT NULL REFERENCES users(id),
    sent_at timestamptz NOT NULL DEFAULT now(),
    sent_local_date date GENERATED ALWAYS AS (app_local_date(sent_at)) STORED,
    tone text,
    CONSTRAINT distinct_nudge_users CHECK (from_user <> to_user),
    CONSTRAINT tone_length CHECK (tone IS NULL OR length(tone) BETWEEN 1 AND 32),
    CONSTRAINT one_nudge_per_sender_day UNIQUE (partnership_id, from_user, sent_local_date)
);

CREATE INDEX nudges_recipient_day_idx ON nudges (to_user, sent_local_date DESC);

CREATE FUNCTION validate_nudge_members() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM partnerships p
        WHERE p.id = NEW.partnership_id AND p.status = 'active'
          AND ((p.creator_id = NEW.from_user AND p.partner_id = NEW.to_user)
            OR (p.partner_id = NEW.from_user AND p.creator_id = NEW.to_user))
    ) THEN
        RAISE EXCEPTION 'Nudge must be between active partners';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER nudge_members_guard
BEFORE INSERT OR UPDATE OF partnership_id, from_user, to_user ON nudges
FOR EACH ROW EXECUTE FUNCTION validate_nudge_members();

CREATE TABLE events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id bigint REFERENCES users(id) ON DELETE SET NULL,
    event_type text NOT NULL,
    partnership_id bigint REFERENCES partnerships(id),
    payload jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT known_event_type CHECK (event_type IN (
        'signup', 'invite_created', 'invite_opened', 'invite_accepted',
        'check_in', 'nudge_sent', 'streak_broken'
    )),
    CONSTRAINT payload_is_object CHECK (jsonb_typeof(payload) = 'object'),
    CONSTRAINT broken_event_has_date CHECK (
        event_type <> 'streak_broken'
        OR (partnership_id IS NOT NULL AND payload ? 'missed_date')
    )
);

CREATE INDEX events_type_time_idx ON events (event_type, created_at);
CREATE INDEX events_partnership_time_idx ON events (partnership_id, created_at);
CREATE UNIQUE INDEX one_broken_event_per_missed_day
    ON events (partnership_id, (payload ->> 'missed_date'))
    WHERE event_type = 'streak_broken';

-- Future saves can change this definition without changing the streak query.
CREATE VIEW complete_days AS
SELECT c.partnership_id, c.local_date
FROM check_ins c
JOIN partnerships p ON p.id = c.partnership_id
WHERE p.partner_id IS NOT NULL
  AND c.user_id IN (p.creator_id, p.partner_id)
GROUP BY c.partnership_id, c.local_date
HAVING count(DISTINCT c.user_id) = 2;

CREATE VIEW streak_stats AS
WITH numbered_days AS (
    SELECT partnership_id, local_date,
           local_date - (row_number() OVER (
               PARTITION BY partnership_id ORDER BY local_date
           ))::integer AS run_key
    FROM complete_days
),
runs AS (
    SELECT partnership_id, min(local_date) AS first_day,
           max(local_date) AS last_day, count(*) AS days
    FROM numbered_days
    GROUP BY partnership_id, run_key
),
best AS (
    SELECT partnership_id, max(days) AS best_streak
    FROM runs GROUP BY partnership_id
),
current_runs AS (
    SELECT partnership_id, days AS current_streak
    FROM runs
    WHERE last_day IN (app_local_date(now()), app_local_date(now()) - 1)
)
SELECT p.id AS partnership_id,
       coalesce(c.current_streak, 0) AS current_streak,
       coalesce(b.best_streak, 0) AS best_streak
FROM partnerships p
LEFT JOIN current_runs c ON c.partnership_id = p.id
LEFT JOIN best b ON b.partnership_id = p.id;
