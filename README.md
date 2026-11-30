# Shared Streak

A mobile-friendly Flask and PostgreSQL prototype for two friends sharing a daily goal. A user can join many partnerships. A shared streak grows only when both members check in on the same Kolkata calendar day.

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
python scripts/migrate.py
flask --app app run --debug
```

Open <http://127.0.0.1:5000>. Generate a real secret with `python -c "import secrets; print(secrets.token_hex(32))"` and keep it out of Git. `SESSION_COOKIE_SECURE=false` is only for local HTTP; leave it unset behind HTTPS in production.

## Try the prototype

1. Sign up, create a goal, and copy its invite link.
2. Open that link in a private browser window and sign up as a second user.
3. Accept the invite. Both accounts can check in; the streak starts when both check in for the same day.
4. Before the second user checks in, send a nudge. It appears on their dashboard.

## Data and security

- Usernames are stored in lowercase and must be 3–30 letters, digits, or underscores.
- Passwords are hashed with Werkzeug; the database stores no plaintext password.
- A signed session cookie identifies the user. Every form POST includes a per-session CSRF token.
- Login is limited to five failed attempts per username and IP in fifteen minutes. Successful login clears that pair's failures.
- The migration runner applies numbered SQL files once and rejects edits to applied files by checksum.
- `complete_days` defines days when both members checked in. `streak_stats` uses `local_date - row_number()` to group consecutive dates, then chooses the longest run and the run ending today or yesterday. Today may be incomplete without breaking the streak.
- Exact check-in timestamps and generated local dates are both stored. `app_timezone()` is the single day-boundary constant. Check-in and nudge uniqueness constraints enforce daily limits. Membership triggers guard writes. Invite acceptance locks its partnership row so only one person can join.
- “Restart” is today's check-in; it preserves historical data and the best streak. A `streak_broken` event is written when a member next views a broken streak. Its `missed_date` payload records the missed day; `created_at` records when the break was observed.

The database connection is opened only for routes that need it and closed after the request. SQL values are passed as parameters to psycopg.

## Streak tests

Set `TEST_DATABASE_URL` to a disposable PostgreSQL database. The suite creates and removes an isolated schema:

```powershell
$env:TEST_DATABASE_URL = $env:DATABASE_URL
python -m unittest discover -s tests -v
```

It covers no check-ins, one-sided check-ins, a gap, incomplete today versus yesterday, a month boundary, duplicates, and the 11:59 pm / 12:01 am IST boundary.

## Deploy

Create a Python web service on a provider that runs the included `Procfile`, plus a PostgreSQL database. Set `DATABASE_URL` and a long random `SECRET_KEY`. Leave `SESSION_COOKIE_SECURE` unset so cookies require HTTPS. Run `python scripts/migrate.py` before starting the service. The production command is `gunicorn 'app:create_app()'`.

## Dependencies

- **Flask:** HTTP routes, Jinja templates, sessions, and Werkzeug password hashing.
- **psycopg 3 with binary package:** PostgreSQL driver. The binary package makes local setup easier across operating systems.
- **Gunicorn:** Linux production web server.
