CREATE TABLE nudge_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    partnership_id bigint NOT NULL REFERENCES partnerships(id),
    target_user bigint NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    eligible_at timestamptz NOT NULL,
    local_date date GENERATED ALWAYS AS (app_local_date(eligible_at)) STORED,
    ready_at timestamptz NOT NULL,
    draw integer NOT NULL CHECK (draw BETWEEN 0 AND 9999),
    arm text NOT NULL CHECK (arm IN ('control', 'hype', 'guilt', 'funny', 'neutral')),
    tone text,
    sent_at timestamptz,
    delivered boolean NOT NULL DEFAULT false,
    checked_in_at timestamptz,
    CONSTRAINT one_nudge_per_pair_target_day UNIQUE (partnership_id, target_user, local_date),
    CONSTRAINT one_nudge_per_target_day UNIQUE (target_user, local_date),
    CONSTRAINT randomization_arm CHECK (arm = (ARRAY['control','hype','guilt','funny','neutral'])[1 + draw / 2000]),
    CONSTRAINT treatment_tone CHECK (
        (arm = 'control' AND tone IS NULL AND NOT delivered)
        OR (arm <> 'control' AND tone IS NOT NULL AND tone = arm)
    ),
    CONSTRAINT delivery_time_consistent CHECK (delivered = (sent_at IS NOT NULL)),
    CHECK (eligible_at >= ready_at AND (sent_at IS NULL OR sent_at >= eligible_at)),
    CHECK (checked_in_at IS NULL OR checked_in_at >= eligible_at)
);

CREATE INDEX nudge_events_checkin_idx ON nudge_events (partnership_id, target_user, eligible_at)
    WHERE checked_in_at IS NULL;
CREATE INDEX check_ins_user_recent_idx ON check_ins (user_id, checked_in_at DESC, partnership_id);

CREATE TABLE notification_deliveries (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id bigint NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind text NOT NULL CHECK (kind IN ('reminder', 'nudge')),
    nudge_event_id bigint UNIQUE REFERENCES nudge_events(id) ON DELETE CASCADE,
    linked_at timestamptz NOT NULL,
    due_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL CHECK (expires_at > due_at),
    local_date date GENERATED ALWAYS AS (app_local_date(due_at)) STORED,
    status text NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'claimed', 'sent', 'blocked', 'failed', 'unknown', 'dropped')),
    claimed_at timestamptz,
    finished_at timestamptz,
    detail text CHECK (detail IN ('window_closed', 'link_inactive', 'already_checked_in',
                                  'pair_ended', 'claim_interrupted', 'unconfigured')),
    UNIQUE (user_id, kind, local_date),
    CHECK ((kind = 'nudge') = (nudge_event_id IS NOT NULL)),
    CHECK ((status IN ('pending', 'claimed')) = (finished_at IS NULL))
);
CREATE INDEX deliveries_pending_idx ON notification_deliveries (due_at, id) WHERE status = 'pending';

CREATE FUNCTION check_treatment_delivery() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.kind = 'nudge' AND NOT EXISTS (
        SELECT 1 FROM nudge_events n WHERE n.id = NEW.nudge_event_id
          AND n.target_user = NEW.user_id AND n.arm <> 'control'
          AND n.local_date = app_local_date(NEW.due_at)
    ) THEN
        RAISE EXCEPTION 'Only a treatment event can have a nudge delivery';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER treatment_delivery_guard
BEFORE INSERT OR UPDATE OF kind, nudge_event_id, user_id, due_at ON notification_deliveries
FOR EACH ROW EXECUTE FUNCTION check_treatment_delivery();

CREATE FUNCTION attribute_nudge_checkin() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    UPDATE nudge_events SET checked_in_at = NEW.checked_in_at
    WHERE partnership_id = NEW.partnership_id AND target_user = NEW.user_id
      AND checked_in_at IS NULL AND eligible_at <= NEW.checked_in_at;
    RETURN NEW;
END;
$$;
CREATE TRIGGER nudge_checkin_outcome AFTER INSERT ON check_ins
FOR EACH ROW EXECUTE FUNCTION attribute_nudge_checkin();

-- Export this flag before rounding timestamps.
CREATE VIEW nudge_experiment_outcomes AS
SELECT n.*, p.season_id,
       eligible_at + interval '2 hours' <= now() AS outcome_mature,
       coalesce(checked_in_at BETWEEN eligible_at AND eligible_at + interval '2 hours', false) AS responded_2h
FROM nudge_events n JOIN partnerships p ON p.id = n.partnership_id;
