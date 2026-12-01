# M0 audit: v1 Shared Streak

Audited against the original v1 request and the v2 M0 instructions on 1 December 2026. This audit covers the Flask routes, templates, JavaScript, CSS, SQL migrations, migration runner, tests, and deployment files. No v2 features are included.

## Verification

With Docker PostgreSQL running and `TEST_DATABASE_URL` set to the local test database, `python -m unittest discover -s tests -v` passed **21 tests**. The tests create an isolated schema and exercise real PostgreSQL, including concurrent invite acceptance, authorization, duplicate check-ins, the month boundary, and 11:59 p.m./12:01 a.m. Kolkata time. This is local verification; no public deployment was tested.

## Fixed in M0

| Finding | Effect | Fix |
| --- | --- | --- |
| Malformed usernames and overlong passwords returned before the login-attempt query. | An attacker could send unlimited malformed login requests without reaching the rate limiter. | Count invalid input under a short sentinel username, still apply the per-IP limit, and never persist a huge attacker-supplied username. Regression test covers the fifth and sixth malformed attempts. |
| `SESSION_COOKIE_SECURE=1` silently disabled secure cookies. | A common true setting could send session cookies over HTTP. | Accept `true/1/yes/on` and `false/0/no/off`; reject unknown values at startup. Regression test checks the `Secure` cookie attribute. |

## V1 requirements and security review

| Area | Finding |
| --- | --- |
| Accounts | Username/password signup and login, Werkzeug password hashes, signed sessions, and logout are implemented. No email verification, as requested. |
| CSRF | The application checks a per-session token on every POST, PUT, PATCH, and DELETE. Mutation forms supply it. A missing token is rejected before a route runs. |
| Route access | `/`, `/signup`, `/login`, `/invite/<token>`, and `/health` are deliberately public. `/dashboard` and `/goals/new` require a session. Invite acceptance requires a session and the token. Check-in, restart, and nudge require membership in a pending or active partnership; nudge additionally requires an active pair. Logout changes only the current session and requires CSRF. |
| Public invite | Anyone holding the unguessable link can view its goal and creator username. The token is generated from 32 random bytes. This access model matches v1. The page sets `Referrer-Policy: no-referrer`. |
| Invite acceptance race | Acceptance locks the partnership row with `FOR UPDATE`, rejects the creator, and fills the only empty partner slot. A real-PostgreSQL concurrent test confirms one winner. Database checks also prevent self-pairing and an active pair without two members. |
| SQL injection | Dynamic values in application queries use psycopg parameters. The migration runner uses SQL identifiers only for static migration machinery; no user data is interpolated into query text. Jinja's HTML autoescaping protects rendered user text. |
| Login throttling | Failed attempts are limited to five per username/IP and 30 per IP within 15 minutes. An advisory transaction lock serializes attempts across usernames on the same IP. M0 closes the malformed-input bypass. |
| Calendar day | `app_timezone()` is the single `Asia/Kolkata` constant. Stored generated `local_date` values derive from the full timestamp. The check-in and nudge routes capture one database timestamp after locking the pair, avoiding a read/write mismatch at midnight. |
| Shared streak | `complete_days` contains only days with both members' check-ins. `streak_stats` uses date minus `row_number()` for consecutive runs, returns the best run, and treats a run ending yesterday as current while today is still incomplete. Pending and never-completed pairs show zero. The streak edge-case tests pass. |
| Data and analytics | The required seven event types are recorded. Check-in and nudge limits have database uniqueness constraints. The break event has a unique partnership/missed-date index. `ref` is captured for invite attribution. |
| Deployment | A `Procfile`, env-based configuration, migration runner, and `/health` endpoint exist. Deployment to a public host and real HTTPS behavior remain unverified. |

No missing core v1 feature was found in this review. The UI and naming were iterated after the first prototype, but their appearance has no automated visual acceptance check.

## Open findings and decisions before v2

| Priority | Finding / tradeoff | Recommendation |
| --- | --- | --- |
| Medium | Behind some hosting proxies, `request.remote_addr` may be the proxy address. The per-IP limit could then group many classmates together. Accepting `X-Forwarded-For` blindly would let clients forge their IP. | Configure trusted-proxy handling only after choosing the host and verifying its proxy chain. Until then, retain the safer direct address behavior. |
| Medium | The invite token is a bearer secret in the URL and stored in plaintext. It may appear in server or proxy access logs, and anyone with it can view the goal. | Keep the v1 link-sharing behavior. Before launch, decide whether private goals or invite expiry/revocation are needed; avoid logging full invite URLs. |
| Medium | Signup has no automated abuse limit. Bulk account creation can grow the database even though login is throttled. | Decide a lightweight signup throttle or hosting-layer abuse control for public launch. |
| Medium | `streak_broken` is recorded lazily when a member views the dashboard or checks in, not at the midnight when the break occurred. After a long gap it records the first missed day. | Use `payload.missed_date` for break-date analysis and document detection delay. The v2 ledger design must define how to backfill missed days without creating false charges. |
| Low | `invite_created` means a link was generated, not that it was sent. `invite_opened` counts page visits, including repeat visits, not unique people. | Name funnel metrics according to observed events. Do not claim actual sends or unique viewers from these rows. |
| Low | The existing suite uses Python `unittest`; the requested v2 stack specifies `pytest`. | Option A: keep `unittest` to avoid a new dependency. Option B (recommended for v2): add `pytest` at the planning milestone and explain the dependency, while retaining real-PostgreSQL coverage. |
| Low | The repository and UI say “Shared Streak”; the v2 brief says “PairStreak.” | Decide the public name before v2 UI and deployment polish. |

The open items are choices or launch checks, so M0 leaves them unchanged. They should be resolved in the v2 plan before implementing the dependent features.

## Status after M1

- The two M0 authentication defects remain fixed and covered by tests.
- M1 adds `events.broken_on`, preserves and labels legacy v1 break events, and documents the lazy detection delay and three-day rule. The no-cron detection delay remains by design.
- The `pytest` deviation is resolved with a test-only dependency; the PostgreSQL suite runs under pytest.
- Trusted-proxy configuration, invite-link exposure, signup abuse control, interpretation of link-created/opened events, public naming, and public deployment verification remain open for later milestones or launch decisions.

## Status after v2

- The UI uses PairStreak. The funnel and README distinguish link creation and opens from actual sends and unique viewers.
- The save window, real break date, and PostgreSQL tests cover the original break timing and test framework findings.
- Trusted proxy handling, invite access logs, signup abuse controls, and public HTTPS verification depend on the chosen host. See the [release checks](docs/v2.md#release-checks).
