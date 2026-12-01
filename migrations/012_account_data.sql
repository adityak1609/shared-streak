ALTER TABLE users ADD COLUMN data_notice_acknowledged_at timestamptz;

-- One remaining member can keep the shared outcome without a fake user row.
ALTER TABLE partnerships ADD COLUMN archived_at timestamptz;
ALTER TABLE partnerships ALTER COLUMN creator_id DROP NOT NULL;
ALTER TABLE partnerships DROP CONSTRAINT valid_status_members;
ALTER TABLE partnerships ADD CONSTRAINT valid_status_members CHECK (
    (archived_at IS NULL AND creator_id IS NOT NULL AND (
        (status = 'pending' AND partner_id IS NULL AND activated_at IS NULL)
        OR (status IN ('active', 'ended') AND partner_id IS NOT NULL AND activated_at IS NOT NULL)
    ))
    OR (archived_at IS NOT NULL AND status = 'ended' AND activated_at IS NOT NULL
        AND ended_at IS NOT NULL AND end_reason IS NOT DISTINCT FROM 'account_deleted'
        AND num_nonnulls(creator_id, partner_id) = 1)
);

ALTER TABLE partnerships DROP CONSTRAINT valid_match_details;
ALTER TABLE partnerships ADD CONSTRAINT valid_match_details CHECK (
    (
        (source = 'invite' AND match_rule IS NULL AND match_category IS NULL)
        OR (source = 'match' AND match_rule IS NOT NULL AND match_rule IN ('A', 'B')
            AND match_category IS NOT NULL AND match_category IN ('placement', 'fitness', 'study', 'other')
            AND forfeit_text IS NULL)
    )
    AND (
        archived_at IS NOT NULL
        OR (source = 'invite' AND ended_at IS NULL AND end_reason IS NULL)
        OR (source = 'match' AND (
            (status = 'active' AND ended_at IS NULL AND end_reason IS NULL)
            OR (status = 'ended' AND ended_at IS NOT NULL
                AND end_reason IS NOT DISTINCT FROM 'match_left'
                AND ended_at >= activated_at AND ended_at < activated_at + interval '48 hours')
        ))
    )
);

CREATE OR REPLACE FUNCTION track_active_match_members() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF OLD.source <> NEW.source OR (OLD.archived_at IS NOT NULL AND NEW.archived_at IS NULL) THEN
            RAISE EXCEPTION 'Partnership source and archival cannot be undone';
        END IF;
        IF OLD.source = 'match' AND NEW.archived_at IS NULL AND (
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
CREATE OR REPLACE TRIGGER matched_members_guard
AFTER INSERT OR UPDATE OF source, creator_id, partner_id, activated_at, match_rule, match_category, status, archived_at
ON partnerships FOR EACH ROW EXECUTE FUNCTION track_active_match_members();

CREATE TABLE archived_complete_days (
    partnership_id bigint NOT NULL REFERENCES partnerships(id) ON DELETE CASCADE,
    local_date date NOT NULL,
    PRIMARY KEY (partnership_id, local_date)
);

CREATE OR REPLACE VIEW complete_days AS
SELECT c.partnership_id, c.local_date
FROM check_ins c
JOIN partnerships p ON p.id = c.partnership_id
WHERE p.archived_at IS NULL AND p.partner_id IS NOT NULL
  AND c.user_id IN (p.creator_id, p.partner_id)
GROUP BY c.partnership_id, c.local_date
HAVING count(DISTINCT c.user_id) = 2
UNION
SELECT s.partnership_id, s.covered_date
FROM saves s JOIN partnerships p ON p.id = s.partnership_id WHERE p.archived_at IS NULL
UNION
SELECT a.partnership_id, a.local_date
FROM archived_complete_days a JOIN partnerships p ON p.id = a.partnership_id WHERE p.archived_at IS NOT NULL;

ALTER TABLE ledger ALTER COLUMN owed_by DROP NOT NULL;
ALTER TABLE ledger ALTER COLUMN owed_to DROP NOT NULL;
ALTER TABLE ledger ADD CONSTRAINT ledger_retains_a_member CHECK (num_nonnulls(owed_by, owed_to) >= 1);
ALTER TABLE ledger DROP CONSTRAINT settlement_by_creditor;
ALTER TABLE ledger ADD CONSTRAINT settlement_by_creditor CHECK (
    (settled_at IS NULL AND settled_by IS NULL)
    OR (settled_at IS NOT NULL AND settled_by IS NOT DISTINCT FROM owed_to)
);

CREATE OR REPLACE FUNCTION validate_ledger_members() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM partnerships p
        WHERE p.id = NEW.partnership_id AND NEW.broken_on > app_local_date(p.activated_at)
          AND (
            (p.archived_at IS NULL
              AND ((p.creator_id = NEW.owed_by AND p.partner_id = NEW.owed_to)
                OR (p.partner_id = NEW.owed_by AND p.creator_id = NEW.owed_to)))
            OR (p.archived_at IS NOT NULL AND TG_OP = 'UPDATE'
                AND num_nonnulls(NEW.owed_by, NEW.owed_to) = 1
                AND coalesce(NEW.owed_by, NEW.owed_to) = coalesce(p.creator_id, p.partner_id))
          )
    ) THEN
        RAISE EXCEPTION 'Ledger debt must be between partners after activation';
    END IF;
    RETURN NEW;
END;
$$;
