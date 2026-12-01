# M1: chai stakes and break ledger

This milestone adds optional, mutually agreed forfeits. It does not add saves yet. The dashboard explains which missed days are still inside the future save window; M2 will add the action that can cover them.

## Agreement

The creator proposes up to 80 characters while creating a goal. They may edit or remove the proposal only while the invite is pending and nobody has checked in. The invitee sees the exact text and must tick an agreement box to accept a staked goal. Acceptance checks that the proposal still matches the page they viewed; a changed proposal must be reviewed again. After acceptance, the text is frozen. Existing partnerships have a null stake and do not incur ledger debts.

## When a break becomes final

`MIN_QUALIFYING_STREAK_DAYS = 3` is the application constant. A run of at least three consecutive rows in `complete_days` qualifies; a one- or two-day run does not. Its first following incomplete date is `broken_on`. Another break cannot be charged until another run of at least three complete days has formed. The calendar day of acceptance may count toward a streak, but the first chargeable date is the following full Kolkata day.

The following day is reserved for a save. A break on Monday is provisional on Tuesday and finalized on the first dashboard visit or check-in on Wednesday or later. This avoids creating a debt that M2 would have to delete. Finalization inserts one `streak_broken` event even if both members missed Monday. It inserts a ledger row only when exactly one member checked in **and** the pair agreed to a forfeit. The person who missed owes the person who checked in.

The reconciler identifies complete-day runs with the same date-minus-row-number gaps-and-islands idea used by `streak_stats`. For each qualifying run, it considers `last_day + 1`, subject to the activation-day and save-window cutoffs. A row lock on the partnership serializes concurrent dashboard/check-in requests; unique indexes on `(partnership_id, broken_on)` make repeated runs idempotent. A new run of three is required to produce another date. The ledger stores the agreed text as a snapshot.

`events.broken_on` is the calendar date of the break; `events.created_at` is when the app detected it. Existing v1 break events retain their history, receive a `broken_on` value from their old `missed_date` payload, and are marked `rule_version=v1`. New events have `min_streak_days=3` in their payload. Queries comparing rule periods should filter those fields rather than treating the old and new policies as identical.

## Authorization and settlement

Only partnership members may see its ledger. Only `owed_to` may mark a row settled. Repeating settlement does not add another event. The ledger table checks distinct members, a nonblank 80-character snapshot, one row per pair/break date, and a settlement actor equal to the creditor. A trigger verifies both users belong to the partnership and `broken_on` is after its activation date. SQL parameters are used for all route inputs, and the existing global CSRF guard covers each new POST.

## Verify locally

Install test tools with `pip install -r requirements-dev.txt`, set `TEST_DATABASE_URL` to a disposable PostgreSQL database, and run `python -m pytest -q`. The tests create isolated schemas and cover consent, editing, two simultaneous reconcilers, multiple runs, short runs, both missing, a provisional day, other-user access, creditor-only settlement, and the 11:59 p.m./12:01 a.m. Kolkata boundary.
