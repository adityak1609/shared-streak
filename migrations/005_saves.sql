CREATE FUNCTION save_month_start(day date) RETURNS date
LANGUAGE sql IMMUTABLE STRICT
AS $$ SELECT day - (extract(day FROM day)::integer - 1) $$;

CREATE TABLE saves (
    partnership_id bigint NOT NULL REFERENCES partnerships(id),
    covered_date date NOT NULL,
    used_by bigint NOT NULL REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    covered_month date GENERATED ALWAYS AS (save_month_start(covered_date)) STORED,
    quota_slot smallint NOT NULL,
    PRIMARY KEY (partnership_id, covered_date),
    CONSTRAINT save_month_slot_range CHECK (quota_slot BETWEEN 1 AND 2),
    CONSTRAINT save_month_slot_unique UNIQUE (partnership_id, covered_month, quota_slot),
    CONSTRAINT save_following_day CHECK (covered_date = app_local_date(created_at) - 1),
    CONSTRAINT save_requires_check_in FOREIGN KEY (partnership_id, used_by, covered_date)
        REFERENCES check_ins(partnership_id, user_id, local_date)
);

CREATE FUNCTION validate_save() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    pair partnerships%ROWTYPE;
BEGIN
    -- The app takes this same lock before finalizing breaks and making check-ins.
    SELECT * INTO pair FROM partnerships WHERE id = NEW.partnership_id FOR UPDATE;
    IF NOT FOUND OR pair.status <> 'active'
        OR NEW.used_by NOT IN (pair.creator_id, pair.partner_id) THEN
        RAISE EXCEPTION 'Only a member of an active partnership may spend a save'
            USING ERRCODE = '23514', CONSTRAINT = 'save_active_member';
    END IF;
    IF NEW.covered_date < app_local_date(pair.activated_at)
        OR NEW.covered_date <> app_local_date(NEW.created_at) - 1 THEN
        RAISE EXCEPTION 'A save can only cover yesterday, after the partnership started'
            USING ERRCODE = '23514', CONSTRAINT = 'save_following_day';
    END IF;
    IF EXISTS (SELECT 1 FROM saves s WHERE s.partnership_id = pair.id
               AND s.covered_date = NEW.covered_date) THEN
        RAISE EXCEPTION 'This day has already been saved'
            USING ERRCODE = '23505', CONSTRAINT = 'saves_pkey';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM check_ins c WHERE c.partnership_id = pair.id
                   AND c.local_date = NEW.covered_date AND c.user_id = NEW.used_by)
        OR EXISTS (SELECT 1 FROM check_ins c WHERE c.partnership_id = pair.id
                   AND c.local_date = NEW.covered_date AND c.user_id <> NEW.used_by) THEN
        RAISE EXCEPTION 'Only the member who checked in alone can spend a save'
            USING ERRCODE = '23514', CONSTRAINT = 'save_requires_sole_check_in';
    END IF;
    IF EXISTS (SELECT 1 FROM ledger l WHERE l.partnership_id = pair.id
               AND l.broken_on = NEW.covered_date) THEN
        RAISE EXCEPTION 'The missed day has already been finalized'
            USING ERRCODE = '23514', CONSTRAINT = 'save_already_finalized';
    END IF;

    SELECT slot INTO NEW.quota_slot
    FROM generate_series(1, 2) AS slot
    WHERE NOT EXISTS (
        SELECT 1 FROM saves s WHERE s.partnership_id = pair.id
          AND s.covered_month = save_month_start(NEW.covered_date) AND s.quota_slot = slot
    )
    ORDER BY slot LIMIT 1;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Both monthly saves have been used'
            USING ERRCODE = '23514', CONSTRAINT = 'save_month_quota';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER save_guard BEFORE INSERT ON saves
    FOR EACH ROW EXECUTE FUNCTION validate_save();

CREATE OR REPLACE VIEW complete_days AS
SELECT c.partnership_id, c.local_date
FROM check_ins c
JOIN partnerships p ON p.id = c.partnership_id
WHERE p.partner_id IS NOT NULL
  AND c.user_id IN (p.creator_id, p.partner_id)
GROUP BY c.partnership_id, c.local_date
HAVING count(DISTINCT c.user_id) = 2
UNION
SELECT partnership_id, covered_date FROM saves;

ALTER TABLE events DROP CONSTRAINT known_event_type;
ALTER TABLE events ADD CONSTRAINT known_event_type CHECK (event_type IN (
    'signup', 'invite_created', 'invite_opened', 'invite_accepted',
    'check_in', 'nudge_sent', 'streak_broken', 'ledger_settled', 'save_used'
));
