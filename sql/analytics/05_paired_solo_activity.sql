-- Count each person once per active IST day. Classify each check-in using
-- partnership status when it was recorded. Paired activity takes precedence
-- on days when a user checks in on both paired and pending goals.
WITH user_days AS (
    SELECT c.user_id, c.local_date,
           bool_or(p.activated_at IS NOT NULL AND c.checked_in_at >= p.activated_at
               AND (p.ended_at IS NULL OR c.checked_in_at < p.ended_at)) AS paired
    FROM check_ins c
    JOIN partnerships p ON p.id = c.partnership_id
    WHERE c.local_date < app_local_date(now())
    GROUP BY c.user_id, c.local_date
)
SELECT CASE WHEN paired THEN 'paired' ELSE 'solo' END AS mode,
       count(*) AS active_user_days, count(DISTINCT user_id) AS active_users,
       round(count(*)::numeric / count(DISTINCT user_id), 2) AS active_days_per_active_user
FROM user_days
GROUP BY paired
ORDER BY mode;
