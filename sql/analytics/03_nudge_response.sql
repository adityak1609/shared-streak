-- Observe the full two-hour window. Count the recipient's first real
-- check-in for this pair after sending, including across midnight.
-- A check-in counts for only the most recent nudge if windows overlap.
WITH exposures AS (
    SELECT n.*, lead(sent_at) OVER (
        PARTITION BY partnership_id, to_user ORDER BY sent_at, id
    ) AS next_nudge_at
    FROM nudges n
), responses AS (
    SELECT tone, to_user, EXISTS (
        SELECT 1 FROM check_ins c
        WHERE c.partnership_id = n.partnership_id AND c.user_id = n.to_user
          AND c.checked_in_at > n.sent_at
          AND c.checked_in_at <= n.sent_at + interval '2 hours'
          AND (n.next_nudge_at IS NULL OR c.checked_in_at < n.next_nudge_at)
    ) AS responded
    FROM exposures n
    WHERE tone IS NOT NULL AND sent_at <= now() - interval '2 hours'
)
SELECT tone, count(*) AS nudges, count(DISTINCT to_user) AS recipients,
       count(*) FILTER (WHERE responded) AS check_ins_within_two_hours,
       round(avg(responded::int), 3) AS response_share
FROM responses
GROUP BY tone
ORDER BY tone;
