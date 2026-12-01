-- Pair survival is the share with an uninterrupted run through each day.
-- Use a common cohort old enough to observe all 14 days, including save windows.
-- Keep early exits in the denominator. Report denominators alongside rates.
WITH cohort AS (
    SELECT id, match_rule, app_local_date(activated_at) AS day_one, ended_at
    FROM partnerships
    WHERE source = 'match' AND app_local_date(activated_at) + 13 <= app_local_date(now()) - 2
), daily AS (
    SELECT p.id, p.match_rule, age.day_number,
           c.local_date IS NOT NULL
             AND (p.ended_at IS NULL OR app_local_date(p.ended_at) > p.day_one + age.day_number - 1)
             AS survived_day
    FROM cohort p
    CROSS JOIN generate_series(1, 14) AS age(day_number)
    LEFT JOIN complete_days c
      ON c.partnership_id = p.id AND c.local_date = p.day_one + age.day_number - 1
), survival AS (
    SELECT match_rule, day_number,
           bool_and(survived_day) OVER (
               PARTITION BY id ORDER BY day_number ROWS UNBOUNDED PRECEDING
           ) AS survived
    FROM daily
)
SELECT match_rule, day_number, count(*) AS eligible_pairs,
       count(*) FILTER (WHERE survived) AS surviving_pairs,
       round(avg(survived::int), 3) AS survival_rate
FROM survival
GROUP BY match_rule, day_number
ORDER BY match_rule, day_number;
