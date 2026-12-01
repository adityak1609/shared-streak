# How v1 works

## Tables and constraints

`users` has one row per account. The username check allows only lowercase ASCII letters, digits, and underscores, which makes the unique constraint case insensitive in practice because signup lowercases input. `password_hash` stores Werkzeug's hash, never a password.

`partnerships` has a creator slot and a partner slot. Pending goals have only the creator; activation fills the second slot. The status/member check prevents an active partnership with no partner, while the distinct-members check prevents self-acceptance. `invite_token` is a unique 43-character URL-safe value generated from 32 random bytes. `ref` is an optional source tag. The creator and partner indexes serve the dashboard's membership query.

`check_ins` stores both the exact `checked_in_at` timestamp and a generated, stored `local_date`. `app_timezone()` is the single `Asia/Kolkata` setting used by `app_local_date()`. The primary key on `(partnership_id, user_id, local_date)` makes a second tap on the same day harmless. A trigger rejects writes by nonmembers, and `(partnership_id, local_date)` supports complete-day aggregation.

`nudges` similarly stores the exact timestamp and its generated local date. The unique constraint on `(partnership_id, from_user, sent_local_date)` enforces one nudge per sender and goal per day. A trigger ensures sender and recipient are the two members of an active partnership. The recipient/day index finds dashboard banners. The route locks the partnership row and checks the recipient's daily check-in before inserting, so check-in and nudge actions are serialized.

`events` stores the seven v1 funnel events. Its type check avoids misspelled event names; its JSON-object check keeps payloads easy to query. `user_id` can be null for anonymous invite opens. A partial unique index allows only one `streak_broken` event for a partnership and missed date. The event's `created_at` is when the break was observed on a dashboard visit or check-in; `payload.missed_date` is the first missed day.

`login_attempts` records failed attempts for a username and IP. The indexes support the fifteen-minute limits and pruning of old rows. Successful login clears failures for that pair.

## Shared streak query

The migration defines `complete_days` first:

```sql
SELECT c.partnership_id, c.local_date
FROM check_ins c
JOIN partnerships p ON p.id = c.partnership_id
WHERE p.partner_id IS NOT NULL
  AND c.user_id IN (p.creator_id, p.partner_id)
GROUP BY c.partnership_id, c.local_date
HAVING count(DISTINCT c.user_id) = 2;
```

The join finds the partnership for each check-in. The filters require an accepted partner and count only the two members. Grouping produces one row per goal and date. `HAVING` keeps only dates with both users. A future save feature can extend this view without changing the streak calculation.

`streak_stats` then uses gaps and islands:

```sql
WITH numbered_days AS (
    SELECT partnership_id, local_date,
           local_date - (row_number() OVER (
               PARTITION BY partnership_id ORDER BY local_date
           ))::integer AS run_key
    FROM complete_days
),
runs AS (
    SELECT partnership_id, min(local_date) AS first_day,
           max(local_date) AS last_day, count(*) AS days
    FROM numbered_days
    GROUP BY partnership_id, run_key
),
best AS (
    SELECT partnership_id, max(days) AS best_streak
    FROM runs GROUP BY partnership_id
),
current_runs AS (
    SELECT partnership_id, days AS current_streak
    FROM runs
    WHERE last_day IN (app_local_date(now()), app_local_date(now()) - 1)
)
SELECT p.id AS partnership_id,
       coalesce(c.current_streak, 0) AS current_streak,
       coalesce(b.best_streak, 0) AS best_streak
FROM partnerships p
LEFT JOIN current_runs c ON c.partnership_id = p.id
LEFT JOIN best b ON b.partnership_id = p.id;
```

1. `numbered_days` numbers complete dates separately for each partnership. For consecutive dates, `local_date - row_number()` stays constant; a gap changes the key.
2. `runs` groups each constant key. `count(*)` is the run length, and `last_day` tells us when it ended.
3. `best` takes the longest run ever.
4. `current_runs` keeps a run ending today or yesterday. An unfinished today does not break yesterday's streak; an unfinished yesterday does.
5. The final left joins include pending and never-completed partnerships with zero streaks.

## Routes and transactions

| Route | Action |
| --- | --- |
| `GET /`, `GET /dashboard` | Landing page and member-only dashboard |
| `GET, POST /signup`, `GET, POST /login`, `POST /logout` | Account and session flow |
| `GET, POST /goals/new` | Create a pending goal and invite |
| `GET /invite/<token>`, `POST /invite/<token>/accept` | Public preview and atomic acceptance |
| `POST /partnerships/<id>/check-in` | Idempotent daily check-in |
| `POST /partnerships/<id>/nudge` | One daily dashboard nudge while the partner is unchecked |
| `POST /partnerships/<id>/restart` | The same check-in action, shown after a break |
| `GET /health` | Database and migration readiness |

Invite acceptance takes a `FOR UPDATE` lock on the partnership, rejects the creator, and fills the partner slot only while status is pending. Check-ins and nudges also lock that row, validate membership, then write the action and its event in one transaction. Each action captures one timestamp after taking the lock, so a midnight boundary cannot make its read and write refer to different days.

The event types are `signup`, `invite_created`, `invite_opened`, `invite_accepted`, `check_in`, `nudge_sent`, and `streak_broken`. `invite_opened` excludes the creator's own preview; `signup`, `invite_opened`, and `invite_accepted` include the source tag in JSON payload. A repeated check-in or nudge does not create a second event.
