-- Keep the assignment on the preference row when a user leaves the queue.
CREATE TABLE match_preferences (
    user_id bigint PRIMARY KEY REFERENCES users(id),
    category text NOT NULL CHECK (category IN ('placement', 'fitness', 'study', 'other')),
    check_in_window text NOT NULL CHECK (check_in_window IN ('morning', 'afternoon', 'evening', 'night')),
    arm text CHECK (arm IN ('A', 'B')),
    queued_at timestamptz,
    CHECK (queued_at IS NULL OR arm IS NOT NULL)
);
CREATE INDEX match_waiting_idx ON match_preferences (queued_at, user_id)
    WHERE queued_at IS NOT NULL;

ALTER TABLE partnerships
    ADD COLUMN source text NOT NULL DEFAULT 'invite',
    ADD COLUMN match_rule text,
    ADD COLUMN match_category text,
    ADD COLUMN ended_at timestamptz,
    ADD COLUMN end_reason text;
ALTER TABLE partnerships ADD CONSTRAINT valid_match_details CHECK (
    (source = 'invite' AND match_rule IS NULL AND match_category IS NULL
     AND ended_at IS NULL AND end_reason IS NULL)
    OR (source = 'match'
        AND match_rule IS NOT NULL AND match_rule IN ('A', 'B')
        AND match_category IS NOT NULL AND match_category IN ('placement', 'fitness', 'study', 'other')
        AND forfeit_text IS NULL
        AND (
            (status = 'active' AND ended_at IS NULL AND end_reason IS NULL)
            OR (status = 'ended' AND ended_at IS NOT NULL AND end_reason IS NOT NULL
                AND end_reason = 'match_left' AND ended_at >= activated_at
                AND ended_at < activated_at + interval '48 hours')
        ))
);

-- One primary key covers both seats in a pair, regardless of creator/partner order.
CREATE TABLE active_match_members (
    user_id bigint PRIMARY KEY REFERENCES users(id),
    partnership_id bigint NOT NULL REFERENCES partnerships(id) ON DELETE CASCADE
);
CREATE INDEX active_match_members_pair_idx ON active_match_members (partnership_id);

CREATE FUNCTION track_active_match_members() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF OLD.source <> NEW.source THEN
            RAISE EXCEPTION 'Partnership source cannot be changed';
        END IF;
        IF OLD.source = 'match' AND (
            ROW(OLD.creator_id, OLD.partner_id, OLD.activated_at, OLD.match_rule, OLD.match_category)
                IS DISTINCT FROM
            ROW(NEW.creator_id, NEW.partner_id, NEW.activated_at, NEW.match_rule, NEW.match_category)
            OR (OLD.status = 'ended' AND NEW.status <> 'ended')
        ) THEN
            RAISE EXCEPTION 'Matched members and assignment cannot be changed';
        END IF;
        IF OLD.source = 'match' AND OLD.status = 'active' AND NEW.status = 'ended' THEN
            DELETE FROM active_match_members WHERE partnership_id = NEW.id;
        END IF;
    ELSIF NEW.source = 'match' AND NEW.status = 'active' THEN
        INSERT INTO active_match_members (user_id, partnership_id)
        SELECT user_id, NEW.id
        FROM (VALUES (NEW.creator_id), (NEW.partner_id)) AS members(user_id)
        ORDER BY user_id;
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER matched_members_guard
AFTER INSERT OR UPDATE OF source, creator_id, partner_id, activated_at, match_rule, match_category, status
ON partnerships FOR EACH ROW EXECUTE FUNCTION track_active_match_members();

ALTER TABLE events DROP CONSTRAINT known_event_type;
ALTER TABLE events ADD CONSTRAINT known_event_type CHECK (event_type IN (
    'signup', 'invite_created', 'invite_opened', 'invite_accepted',
    'check_in', 'nudge_sent', 'streak_broken', 'ledger_settled', 'save_used',
    'match_attempted', 'match_created', 'match_left'
));
CREATE UNIQUE INDEX one_match_attempt_per_user_run
    ON events (user_id, (payload ->> 'run_id')) WHERE event_type = 'match_attempted';
