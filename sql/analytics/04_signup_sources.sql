-- The signup event captures the source at account creation, including v1
-- invite sources and v2 recap shares. Missing attribution is shown separately.
SELECT payload ->> 'ref' AS ref, count(DISTINCT user_id) AS signups
FROM events
WHERE event_type = 'signup'
GROUP BY payload ->> 'ref'
ORDER BY signups DESC, ref NULLS LAST;
