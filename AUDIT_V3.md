# PairStreak v3 M0 audit

Reviewed on **2 December 2026** against v2 commit `39dc018`.

The code review and local PostgreSQL verification are complete. The deployed URL, production event export, and user reports were unavailable at review time. Production cold-start duration, proxy behavior, and event counts remain unverified. Local test fixtures are separate from production data.

The v2 baseline passed 45 tests against PostgreSQL. The four new route assertions reproduced the issues below, and the full suite passed **46 tests** after the fixes.

## Bugs fixed

| Finding | What changed | Verification |
| --- | --- | --- |
| Opening a bookmarked chai ledger could say there were no debts after a qualifying miss had already passed its save deadline. The debt only appeared after loading the dashboard or checking in. | The ledger reconciles due breaks under the same partnership lock used by the dashboard and check-in flow. It uses the existing save cutoff and deduplication rules. | A real PostgreSQL test opens the ledger before any dashboard visit. The creditor can settle the debt, the debtor cannot, and repeated reads leave one debt and one break event. An outsider cannot trigger reconciliation. |
| An ended match still displayed live streak and check-in status, such as “Not yet today.” | Ended cards show the best streak and retain links to history. | The match-leave test verifies the dashboard shows the ended state and best streak, with no live check-in prompts. |
| Header-only requests to public invites and recaps created open events and set referral state. | Only HTML GET requests record opens or attribution. HEAD requests still check link validity and recap approval. | The invite and recap tests confirm HEAD leaves attribution unset, then exercise signup from a normal GET. |
| The local Docker database published its development port on every network interface. | Docker now binds the host port to loopback. Local setup uses the explicit IPv4 address to avoid a connection delay. | Docker reports `127.0.0.1:15432`. The existing local account, partnership, and event counts matched before and after the container was recreated. |

## Security and data integrity

- Web mutations require a session CSRF token. Partnership routes enforce membership in their queries. Ledger settlement also requires the creditor. SQL uses bound parameters, including for usernames, goals, and link tokens.
- Invite acceptance locks the partnership row so only one person can accept. Unique keys prevent duplicate same-day check-ins, saves, and nudges. Tests cover simultaneous invite acceptance and competing save claims. The SQL calendar function applies Asia/Kolkata consistently.
- Public recaps require both partners to approve the same snapshot. The HTML and PNG routes recheck approval. Tests cover revocation, outsider access to a private card, and a save changing the snapshot after approval.
- Login is rate limited and the app defaults to Secure, HttpOnly, and SameSite=Lax session cookies. Login attempts retain a username and IP for abuse control. Pruning runs on later login requests. Verify that the deployment attributes the actual client address, since the code uses `request.remote_addr`.
- Invite and recap URLs carry bearer tokens. The app uses `Referrer-Policy: no-referrer`. Whether the host logs complete paths is unknown. Verify host settings before a broader launch.
- Account deletion needs a deliberate migration. Partnership, save, check-in, ledger, and matching rows reference user IDs. Recap snapshots contain usernames and goal text, and existing sessions are signed cookies. A direct user deletion can fail on foreign keys, and removing check-ins without a history policy can change the remaining partner’s streak.

## User experience and deployment

The Procfile runs the migration check before starting Gunicorn. A cold request may have to wait for the host and database to wake. Each request that uses PostgreSQL opens its own connection. The dashboard locks active partnerships while reconciling breaks, and recap history recomputes metrics for each card while holding a partnership lock. These are places to measure if users report slow dashboard or recap loads.

Once the production URL is available, compare the first request after a known idle period with several immediate requests. Check anonymous landing and health requests, then use a designated test account for dashboard and recap timings. Ask for the affected page and approximate time when checking a reported error or delay. Local test times do not give a production latency estimate.

On this Windows development machine, two PostgreSQL connections using `localhost` took about 5 seconds each after the port was bound to IPv4 loopback. Two connections to `127.0.0.1` took 0.07 and 0.11 seconds. This explains the local health-check delay observed with the old database address.

## Analytics review

| Query | How to read v2 output |
| --- | --- |
| Invite funnel | “Created” counts generated links. “Opened” counts each invite once when there is an open event. A GET from a link preview service can still create an open. Day 1 counts two real check-ins. Day 14 counts 14 consecutive complete days, including saves, after the last save window closes. |
| Match survival | The denominator includes matched pairs with enough time to reach day 14. Earlier exits stay in the denominator. Compare match and wait rates by assignment as well, because users without a match are absent from the survival query. |
| Nudge response | A row records a manual send and tone assignment. The SQL checks for a check-in within two hours of sending, even across midnight. There is no exposure log for whether the recipient saw the banner, and v2 does not assign a no-nudge control. |
| Signup sources and solo activity | Attribution depends on the tagged sign-up path. Activity is counted per user and day, with paired check-ins taking precedence on mixed days. The same person can appear in both groups across days. These counts cannot establish a causal effect of pairing. |

When the export arrives, check the event date range, duplicates, missing identifiers and timestamps, and event order within each pair. Report counts and mature denominators before computing rates. Stable pseudonymous user and pair keys are sufficient. Exclude usernames, goal text, IP addresses, tokens, and full URLs from the supplied data and this report.

## Decisions for review

| Issue | Options and recommendation |
| --- | --- |
| Proxy and signup limits | Use the host’s verified client IP and set signup limits there, or set limits in Flask using a verified proxy chain. Prefer host-level controls when available. Shared college Wi-Fi can put many users behind one address. |
| Link privacy | Keep current bearer links and redact token paths in logs, or add expiry and reissue controls. Redact logs first. Expiry is a product choice because it affects already shared invites. |
| Cold-start and page performance | Measure deployed timings first, or change database and recap queries based on code inspection alone. Measure first so host wake time and query time can be distinguished. |
| Meaning of an “open” | Keep the GET-based metric with its caveat, or add a separate measure of an explicit action on the page. Keep current series comparable and measure explicit actions separately if needed. |

M0 stops before the v3 schema and implementation plan. The missing production review can be added when the export and deployment details are available.
