CREATE TABLE seasons (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name text NOT NULL CHECK (length(btrim(name)) BETWEEN 1 AND 80),
    starts_on date NOT NULL,
    ends_on date NOT NULL,
    CONSTRAINT thirty_day_season CHECK (ends_on = starts_on + 29),
    CONSTRAINT seasons_do_not_overlap EXCLUDE USING gist (
        daterange(starts_on, ends_on, '[]') WITH &&
    )
);

ALTER TABLE partnerships ADD COLUMN season_id bigint REFERENCES seasons(id);
CREATE INDEX partnerships_season_idx ON partnerships (season_id);

-- Both invite acceptance and Match Me go through this transition.
CREATE FUNCTION assign_activation_season() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF (TG_OP = 'INSERT' AND NEW.status = 'active')
       OR (TG_OP = 'UPDATE' AND OLD.status = 'pending' AND NEW.status = 'active') THEN
        SELECT id INTO NEW.season_id FROM seasons
        WHERE app_local_date(NEW.activated_at) BETWEEN starts_on AND ends_on;
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER partnership_activation_season
BEFORE INSERT OR UPDATE OF status ON partnerships
FOR EACH ROW EXECUTE FUNCTION assign_activation_season();

-- Analytics SQL can opt into a cohort without requiring psql templating.
CREATE FUNCTION analytics_season_id() RETURNS bigint
LANGUAGE sql STABLE AS $$
    SELECT nullif(current_setting('pairstreak.season_id', true), '')::bigint
$$;
