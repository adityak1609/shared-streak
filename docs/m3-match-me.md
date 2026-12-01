# Match Me

Open **Match Me** after signing in, choose a goal category and preferred check-in window, and opt into the waiting list. A successful match appears on both dashboards as a shared goal named for its category. The app only shares your username and goal category with your match. Either member can leave within 48 hours. Leaving releases both people from the active match and keeps the history. Joining the waiting list again is optional.

## Run one matching batch

Set `DATABASE_URL` and `MATCH_ADMIN_TOKEN` in the operator environment. Generate a token with `python -c "import secrets; print(secrets.token_urlsafe(32))"` and store it with your deployment secrets. Run `python -m scripts.match_me` from the repository root and enter the token at the prompt. Use `--token-stdin` for automation that passes the token privately over standard input.

The command prints a run ID, how many pairs formed, and how many users remain waiting. An empty run succeeds. There is no public matching endpoint.

## Assignment and outcomes

Each user independently receives an even chance of arm A or B on their first opt-in. The assignment is stored on their preference row and stays fixed across runs, preference edits, opt-out, and rejoin. A run tries waiting users in queue order within their assigned arm. A uses the category and preferred window, and selects the oldest eligible candidate. B uses the category and picks uniformly from eligible candidates regardless of window. When no candidate is available in the same arm, the user keeps waiting in that arm.

Both members of a new pair receive a `match_attempted` event with `outcome=paired` and the partnership ID. Every unpaired user in the same run receives `outcome=waiting`. Each event carries `run_id` and `arm`. The pair also gets a `match_created` event. Repeated attempts by the same person are related observations. To study the effect on the whole queue, include unmatched users in assignment-level outcomes such as time to match. Comparing survival among formed pairs measures a selected subset whose composition can differ by arm. With a class-sized pilot, counts and estimates are illustrative.

The matching run and preference changes share a transaction lock, so opting out and pairing cannot claim the same waiting state. The `active_match_members` primary key also blocks a user from holding two active Match Me partnerships, even if they appear in different seats. Invited partnerships remain separate. An ended match is never reactivated, and matched goals carry no chai stake.
