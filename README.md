# PairStreak

A mobile-friendly Flask and PostgreSQL app for two people sharing a daily goal. Both check-ins complete an Asia/Kolkata calendar day. A save can cover a day when only one partner checked in. A user can join multiple partnerships.

**v3** adds 30-day seasons, opt-in Telegram check-ins and reminders, a randomized nudge experiment, account deletion, and a workshop analysis notebook. [v3 setup and experiment definitions](docs/v3.md)

## Run locally

Use Python 3.11 or newer, Docker, and PowerShell:

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
docker compose up -d db
$localDb = (docker compose config --format json | ConvertFrom-Json).services.db.environment
$env:DATABASE_URL = 'host=127.0.0.1 port=15432 dbname={0} user={1} password={2}' -f $localDb.POSTGRES_DB, $localDb.POSTGRES_USER, $localDb.POSTGRES_PASSWORD
$env:SECRET_KEY = 'replace-this-with-a-long-random-secret'
$env:SESSION_COOKIE_SECURE = 'false'
$env:PUBLIC_BASE_URL = 'http://127.0.0.1:5000'
python scripts/migrate.py
flask --app app run --debug
```

Open <http://127.0.0.1:5000>. Use `127.0.0.1` for the local Docker database so it connects directly to the IPv4 loopback port. Generate a real secret with `python -c "import secrets; print(secrets.token_hex(32))"` and keep it out of Git. Use `SESSION_COOKIE_SECURE=false` for local HTTP only. Leave it unset behind HTTPS in production.

## Try PairStreak

1. **Invite a friend.** Create a goal and send the invite link. Your friend can sign up and accept in a separate browser session. If you proposed a chai stake, your friend must agree to its terms.
2. **Check in and nudge.** Check in once per goal per day. If your partner hasn't checked in, you can send one nudge. Its tone is randomly selected and appears on their dashboard.
3. **Save a day.** If only you checked in yesterday, you can cover your partner’s missed check-in through the end of today in Kolkata. Each pair gets two saves per month, charged to the month of the missed day.
4. **Settle a chai stake.** If a run of at least three complete days ends and exactly one partner missed the first incomplete day, a debt becomes final when the save window closes. The person owed can settle it from the ledger. A new debt requires another run of at least three complete days.
5. **Find a partner.** Set your category and check-in window under Match Me and join the pool. The operator runs matching manually. Either participant can leave the match within 48 hours. [Match Me operator guide](docs/m3-match-me.md)
6. **Share a recap.** Open Recaps from an active goal to see milestone and completed-week cards. The share page and its downloadable PNG are available via the share link only while both partners approve that card.
7. **Connect Telegram.** Open Settings to opt in to reminders. You can check in from a reminder or check your goals with `/status`. Disconnect with `/stop` or from Settings.
8. **Join a season.** New pairs activate into the current season when an operator has scheduled one. At the end, open the season summary from your goal card.

## Data and security

- Usernames are stored in lowercase and must be 3–30 letters, digits, or underscores.
- Passwords are hashed with Werkzeug; the database stores no plaintext password.
- A signed session cookie identifies the user. Every form POST includes a per-session CSRF token.
- Login is limited to five failed attempts per username and IP, or 30 from one IP, in fifteen minutes. Successful login clears that username/IP pair's failures. Attempts older than one day are pruned during login.
- The migration runner applies numbered SQL files once and rejects edits to applied files by checksum.
- `complete_days` is the only definition of a complete day. `streak_runs` groups those dates by `local_date - row_number()`. `streak_stats` finds the best run and the current run ending today or yesterday.
- Exact check-in timestamps and generated local dates are both stored. `app_timezone()` is the single day-boundary constant. Check-in and nudge uniqueness constraints enforce daily limits. Membership triggers guard writes. Invite acceptance locks its partnership row so only one person can join.
- “Restart” is today's check-in; it preserves historical data and the best streak. M1 writes a `streak_broken` event only after a streak of at least three complete days breaks and the following-day save window closes. `broken_on` is the missed calendar day; `created_at` is when the break was observed. Existing v1 events are marked as using the old rule.

The database connection is opened only for routes that need it and closed after the request. SQL values are passed as parameters to psycopg. See the [v1 architecture](docs/architecture.md), [chai ledger rules](docs/m1-chai-stakes.md), and [v2 data model and operations](docs/v2.md).

## PostgreSQL tests

Set `TEST_DATABASE_URL` to a disposable PostgreSQL database. The suite creates and removes an isolated schema:

```powershell
pip install -r requirements-dev.txt
$env:TEST_DATABASE_URL = $env:DATABASE_URL
python -m pytest -q
```

The suite uses real PostgreSQL for migration, SQL, and route tests. It covers concurrent invitations, break detection, save quota and IST boundaries, matching, recap consent and attribution, nudge assignment, and analytics. pytest is installed only for development.

Install `requirements-analysis.txt` to include verification of the v3 notebook and report code. The v3 tests cover simultaneous ticks, Telegram permission and replay checks, the quiet-hour boundary, midnight outcomes, and account deletion.

## Deploy

Create a Python web service with the included Procfile and a PostgreSQL database. Set `DATABASE_URL`, a long random `SECRET_KEY`, and `PUBLIC_BASE_URL` to your public HTTPS origin. Leave `SESSION_COOKIE_SECURE` unset to use secure cookies. The start command runs migrations and then starts Gunicorn. Set `/health` as the health check. The [release checks](docs/v2.md#release-checks) cover the host settings to verify before inviting participants.

Invite links can include `?ref=whatsapp-group-a`. The tag survives login/signup and is saved with `invite_opened`, `signup`, and `invite_accepted` events for source analysis. Tags use lowercase letters, numbers, underscores, or hyphens, up to 64 characters. A default goal source can be supplied through `/goals/new?ref=campaign-name`; ordinary users do not need to enter analytics settings.

## What this data can and can't claim

Run the five commented queries in [sql/analytics](sql/analytics/) with a PostgreSQL client. Report cohort sizes alongside percentages and keep dates whose observation windows are still open out of the denominators.

- **Invite funnel.** Link creation and opening are observable. Actual sends and unique viewers are unknown. The funnel counts each invite once per stage and defines survival as continuous completion through day 14.
- **Match Me.** Compare per-arm wait and match rates before comparing pair survival. Restricting analysis to users who actually matched can introduce selection bias. With about 30 users, the experiment illustrates the method and will have wide uncertainty.
- **Nudge tones.** The app randomizes tone among sent nudges. Delivery is in-app, so a send does not prove the recipient saw it. Repeated observations from one recipient are correlated. Cluster by user for inference and account for shared partners where possible. These results cannot estimate a nudge versus no nudge effect.
- **Signup sources.** These are tagged referrals. Sharing and exposure outside the app are unobserved, and source attribution alone cannot establish causality.
- **Paired versus solo activity.** People choose their own participation mode and can switch between modes. Active days reflect that selection and different time at risk.

## Dependencies

- **Flask:** HTTP routes, Jinja templates, sessions, and Werkzeug password hashing.
- **psycopg 3 with binary package:** PostgreSQL driver. The binary package makes local setup easier across operating systems.
- **Gunicorn:** Linux production web server.
- **Pillow:** Renders recap PNGs on the server with a bundled, licensed TrueType font.
- **httpx:** Makes HTTPS requests to the Telegram Bot API with bounded timeouts.
- **pandas and matplotlib (analysis only):** Load exports, summarize results, and draw notebook charts.
- **pytest (development only):** Runs the real-PostgreSQL test suite; it is not installed by `requirements.txt` in production.
