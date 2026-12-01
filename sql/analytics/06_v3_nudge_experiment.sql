-- Optional: SET pairstreak.season_id = '1';
-- Use all mature assignments regardless of delivery. An accepted Telegram
-- delivery is a process metric. It is not the experiment denominator.
WITH mature AS (
    SELECT * FROM nudge_experiment_outcomes
    WHERE outcome_mature
      AND (analytics_season_id() IS NULL OR season_id = analytics_season_id())
), groups AS (
    SELECT unnest(ARRAY['control', 'hype', 'guilt', 'funny', 'neutral', 'any treatment']) AS arm
)
SELECT g.arm, count(n.id) AS assignments, count(DISTINCT n.target_user) AS users,
       count(*) FILTER (WHERE n.delivered) AS accepted_deliveries,
       count(*) FILTER (WHERE n.responded_2h) AS checkins_within_2h,
       round(avg(n.responded_2h::int), 4) AS response_rate
FROM groups g LEFT JOIN mature n ON n.arm = g.arm OR (g.arm = 'any treatment' AND n.arm <> 'control')
GROUP BY g.arm
ORDER BY CASE WHEN g.arm = 'control' THEN 0 WHEN g.arm = 'any treatment' THEN 2 ELSE 1 END, g.arm;
