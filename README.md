# Shared Streak

M1 of v2 adds optional chai stakes and a private break ledger. Saves, matching, recaps, and nudge experiments are later milestones.

A mobile-friendly Flask and PostgreSQL app for two friends sharing a daily goal. A user can join many partnerships. A shared streak grows only when both members check in on the same Kolkata calendar day.

![Shared Streak dashboard](docs/ui-preview.png)

The dashboard shows daily progress, each partner's check-in, and clear states for pending invites, a partner's turn, completed days, and restarting after a missed day. Invite copying, password visibility, and mobile layouts work with a small amount of vanilla JavaScript; core forms also work without JavaScript.

## Run locally

Use Python 3.11 or newer, Docker, and PowerShell:

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
docker compose up -d db
$env:DATABASE_URL = 'postgresql://streak:streak@localhost:15432/streak'
$env:SECRET_KEY = 'replace-this-with-a-long-random-secret'
$env:SESSION_COOKIE_SECURE = 'false'
$env:PUBLIC_BASE_URL = 'http://127.0.0.1:5000'
python scripts/migrate.py
flask --app app run --debug
```

Open <http://127.0.0.1:5000>. Generate a real secret with `python -c "import secrets; print(secrets.token_hex(32))"` and keep it out of Git. `SESSION_COOKIE_SECURE=false` is only for local HTTP; leave it unset behind HTTPS in production.

## Try the current build

1. Sign up, create a goal, and copy its invite link.
2. Open that link in a private browser window and sign up as a second user.
3. Accept the invite. Both accounts can check in; the streak starts when both check in for the same day.
4. Before the second user checks in, send a nudge. It appears on their dashboard.
5. To see the broken-streak state in a test database, leave a full Kolkata day incomplete after a shared streak. The restart button saves today's check-in without deleting history.
6. To try a chai stake, enter an optional forfeit when creating a goal. Your friend must agree to it when accepting. A debt is recorded only when a streak of at least three complete days breaks, exactly one person misses, and the following-day save window closes. The person owed can mark it settled from the ledger.

## Data and security

- Usernames are stored in lowercase and must be 3–30 letters, digits, or underscores.
- Passwords are hashed with Werkzeug; the database stores no plaintext password.
- A signed session cookie identifies the user. Every form POST includes a per-session CSRF token.
- Login is limited to five failed attempts per username and IP, or 30 from one IP, in fifteen minutes. Successful login clears that username/IP pair's failures. Attempts older than one day are pruned during login.
- The migration runner applies numbered SQL files once and rejects edits to applied files by checksum.
- `complete_days` defines days when both members checked in. `streak_stats` uses `local_date - row_number()` to group consecutive dates, then chooses the longest run and the run ending today or yesterday. Today may be incomplete without breaking the streak.
- Exact check-in timestamps and generated local dates are both stored. `app_timezone()` is the single day-boundary constant. Check-in and nudge uniqueness constraints enforce daily limits. Membership triggers guard writes. Invite acceptance locks its partnership row so only one person can join.
- “Restart” is today's check-in; it preserves historical data and the best streak. M1 writes a `streak_broken` event only after a streak of at least three complete days breaks and the following-day save window closes. `broken_on` is the missed calendar day; `created_at` is when the break was observed. Existing v1 events are marked as using the old rule.

The database connection is opened only for routes that need it and closed after the request. SQL values are passed as parameters to psycopg. See [Architecture](docs/architecture.md) for the v1 schema and streak query, and [M1 chai stakes](docs/m1-chai-stakes.md) for the new ledger rules and constraints.

## PostgreSQL tests

Set `TEST_DATABASE_URL` to a disposable PostgreSQL database. The suite creates and removes an isolated schema:

```powershell
pip install -r requirements-dev.txt
$env:TEST_DATABASE_URL = $env:DATABASE_URL
python -m pytest -q
```

The suite covers the streak edge cases, two-person invite races, solo check-ins while pending, multiple partnerships, CSRF, login throttling, membership checks, nudges, event attribution, and M1 ledger rules. `pytest` is a test-only dependency; the existing `unittest` cases run under it.

## Deploy

Create a Python web service on a provider that runs the included `Procfile`, plus a PostgreSQL database. Set `DATABASE_URL`, a long random `SECRET_KEY`, and `PUBLIC_BASE_URL` to the site's public HTTPS origin (for example, `https://your-app.example`). Leave `SESSION_COOKIE_SECURE` unset so cookies require HTTPS. The `Procfile` runs pending migrations before starting Gunicorn; the runner is safe to run again and serializes concurrent starts. Set the health-check path to `/health`, which checks the database and required migration version. Do not use Flask's debug server in production.

Invite links can include `?ref=whatsapp-group-a`. The tag survives login/signup and is saved with `invite_opened`, `signup`, and `invite_accepted` events for source analysis. Tags use lowercase letters, numbers, underscores, or hyphens, up to 64 characters. A default goal source can be supplied through `/goals/new?ref=campaign-name`; ordinary users do not need to enter analytics settings.

## Dependencies

- **Flask:** HTTP routes, Jinja templates, sessions, and Werkzeug password hashing.
- **psycopg 3 with binary package:** PostgreSQL driver. The binary package makes local setup easier across operating systems.
- **Gunicorn:** Linux production web server.
- **pytest (development only):** Runs the real-PostgreSQL test suite; it is not installed by `requirements.txt` in production.
