ALTER TABLE nudges ADD CONSTRAINT nudge_tone_values CHECK (
    tone IS NULL OR tone IN ('hype', 'guilt', 'funny', 'neutral')
);

CREATE INDEX check_ins_response_idx
    ON check_ins (partnership_id, user_id, checked_in_at);

-- A missing date changes date - row_number, separating consecutive runs.
CREATE VIEW streak_runs AS
WITH numbered AS (
    SELECT partnership_id, local_date,
           local_date - (row_number() OVER (
               PARTITION BY partnership_id ORDER BY local_date
           ))::integer AS run_key
    FROM complete_days
)
SELECT partnership_id, min(local_date) AS first_day,
       max(local_date) AS last_day, count(*) AS days
FROM numbered
GROUP BY partnership_id, run_key;

CREATE OR REPLACE VIEW streak_stats AS
SELECT p.id AS partnership_id,
       coalesce(max(r.days) FILTER (
           WHERE r.last_day IN (app_local_date(now()), app_local_date(now()) - 1)
       ), 0) AS current_streak,
       coalesce(max(r.days), 0) AS best_streak
FROM partnerships p
LEFT JOIN streak_runs r ON r.partnership_id = p.id
GROUP BY p.id;
