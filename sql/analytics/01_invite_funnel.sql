-- One row per invite in the funnel. "Link created" is the observable proxy
-- for sending, and repeat link opens count once. Day 1 is activation day IST.
WITH invites AS (
    SELECT p.id, app_local_date(p.activated_at) AS day_one,
           bool_or(e.event_type = 'invite_created') AS link_created,
           bool_or(e.event_type = 'invite_opened') AS link_opened,
           bool_or(e.event_type = 'invite_accepted') AS accepted
    FROM partnerships p
    JOIN events e ON e.partnership_id = p.id
    WHERE p.source = 'invite'
    GROUP BY p.id
), outcomes AS (
    SELECT i.*,
           i.day_one <= app_local_date(now()) - 2 AS day_one_mature,
           i.day_one + 13 <= app_local_date(now()) - 2 AS day_14_mature,
           (SELECT count(*) = 2 FROM check_ins ci
            WHERE ci.partnership_id = i.id AND ci.local_date = i.day_one) AS day_one_done,
           count(c.local_date) = 14 AS stayed_complete
    FROM invites i
    LEFT JOIN complete_days c
      ON c.partnership_id = i.id AND c.local_date BETWEEN i.day_one AND i.day_one + 13
    GROUP BY i.id, i.day_one, i.link_created, i.link_opened, i.accepted
)
SELECT count(*) FILTER (WHERE link_created) AS links_created,
       count(*) FILTER (WHERE link_created AND link_opened) AS links_opened,
       count(*) FILTER (WHERE link_created AND accepted) AS invites_accepted,
       count(*) FILTER (WHERE link_created AND accepted AND day_one_mature) AS day_one_eligible,
       count(*) FILTER (
           WHERE link_created AND accepted AND day_one_mature AND day_one_done
       ) AS both_done_day_one,
       count(*) FILTER (WHERE link_created AND accepted AND day_14_mature) AS day_14_eligible,
       count(*) FILTER (
           WHERE link_created AND accepted AND day_14_mature AND stayed_complete
       ) AS streak_alive_day_14
FROM outcomes;
