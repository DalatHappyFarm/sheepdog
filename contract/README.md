# contract/

A safety net for porting the server: one scripted scenario, run against any implementation, compared with golden files recorded from the Python server.

| File | What |
| --- | --- |
| `run.py` | the contract test |
| `fixture.py` | builds the fixture database with the server's own code |
| `bench.py` | the load benchmark: the fixture only, with a random token per run; a copy of a real board only with `--live-db PATH` |
| `harness.py` | starts and stops a server process, shared by the other scripts |
| `pages.py` | writes the four HTML pages a server sends, to a folder |
| `golden/` | recorded results: `http.json`, `cli.json`, `db.json`, `alt-server.json`, `migrate.json`, `allow.json`, `privacy.json`, `hook-token.json`, `boards.json`, `routes.json`, `canonical.json`, `signin.json`, `sessions.json` |
| `rewrite-cases.json` | inputs and answers of the path and name rewrite, checked by both the Go and the Python tests |
| `board-cases.json` | board names, home URLs, cookie names, canonical URLs, session idle times and session lifetimes that are accepted (with what is kept after trimming) and refused, checked by both the Go and the Python tests (the URL cases are what both `IsHTTPURL` and `is_http_url` must agree on) |
| `baseline-pages/` | the two pages as the Python server sends them, the board page (of a plain board that asks for a token) and the architecture page (first recorded, with two sign-in pages that are gone, before `web/` existed; refresh with `python3 contract/pages.py contract/baseline-pages` when a page changes on purpose) |
| `bench-python.txt` | benchmark numbers for the Python server |

## Running

```
python3 contract/run.py                                       # Python server, compare with golden/, exit 1 on any difference
python3 contract/run.py --record                              # rewrite golden/ (only ever against the Python server)
python3 contract/run.py --server "bin/sheepdog serve" --cli bin/sheepdog   # the Go binary (go build -o bin/sheepdog ./cmd/sheepdog)
python3 contract/bench.py --server "bin/sheepdog serve"                  # numbers: bench-python.txt and bench-go.txt
```

The server command is the interface: the runner appends `--host 127.0.0.1 --port P --db FILE` (and `--no-auth` in one stage) and puts `SHEEPDOG_TOKEN`, `SHEEPDOG_TOOL_EVENTS` and `TZ=UTC` in the environment, the way `sheepdog.py serve` takes them (it blanks `SHEEPDOG_HOOK_TOKEN`, `SHEEPDOG_NAME`, `SHEEPDOG_HOME_URL`, `SHEEPDOG_COOKIE`, `SHEEPDOG_CANONICAL_URL`, `SHEEPDOG_SESSION_IDLE` and `SHEEPDOG_SESSION_MAX`, so a setting of yours is never the contract's).
Wait for readiness is a TCP connect.
The CLI (`task`, `agent`, `hook`, `brief`, `wait`, `done`, `archive`) is always a client of the server under test; `--cli` picks it, default `python3 sheepdog.py`.
The runner runs eleven stages, each with its own databases in a temp folder: the fixture (main scenario), an empty database with auth off and `SHEEPDOG_TOOL_EVENTS=0` (`alt-server.json`), an old-schema database (`migrate.json`), a server with an allowlist (`allow.json`), one with a fake user, home and host (`privacy.json`), one with a hook-only token (`hook-token.json`), several boards side by side (`boards.json`), four boards that `sheepdog hook` picks between by folder (`routes.json`) boards that answer at their canonical host only (`canonical.json`), the sign-in view and Sign out link of a board a farm runs and the old cookies a board deletes (`signin.json`) and the tickets and sessions a browser signs in with (`sessions.json`).
Nothing touches port 8787 or the live database (`bench.py` reads a board of yours only when asked with `--live-db`).

## What is recorded

Per HTTP step: request line, status, `Content-Type`, the headers `Cache-Control`, `X-Content-Type-Options`, `Content-Security-Policy` (`frame-ancestors 'self'` on every answer, redirects, errors and images included), `Location`, `Set-Cookie`, `Retry-After` (when present), and the body.
Per CLI step: arguments, stdin (first 80 characters), exit code, stdout, stderr.
JSON bodies are compared as parsed JSON, so key order and whitespace do not matter.
HTML pages and PNGs are recorded as `{sha256, bytes}`, and the four HTML pages are also compared with `baseline-pages/` byte for byte, with the first differing offset printed.
Other bodies (plain text, the empty hook reply) are recorded as text.
`Date`, `Server`, `Content-Length` and the other headers are not recorded.
After the scenario the server is stopped and the database is dumped: every `sqlite_master` entry with its SQL (whitespace collapsed to single spaces) and every table, rows in rowid order, JSON text columns (`notes`, `data`, `brief_options`) parsed.

## Normalization rules

Nothing else is changed.

1. Timestamps: any value under the keys `ts`, `created_at`, `updated_at`, `started_at`, `ended_at`, `last_event_at`, `done_at`, `brief_at`, `delivered_at`, `end_at` that is an integer becomes `"<ts>"`.
   `null` stays `null`, so "set" versus "not set" still compares.
   Applies to every JSON body, CLI output, and database row, at any depth (task notes carry `ts` too).
2. Revisions: an integer under `rev` or `cursor` becomes `"<rev>"`.
   Row ids (events, decisions) are not normalized: the fixture and the scenario are deterministic, so the Go server must produce the same ids.
3. Event `data`: the events API returns `data` as a JSON-encoded string.
   When it parses to an object, it is compared as that object (key order and spacing inside the string are not part of the contract).
   Same for the `data` column in the database dump.
4. JSON syntax errors: the text of the 400 for a request body that is not valid JSON (`bad-json`, `bad-json-hook`) is Python's own parser message, so `error` is replaced by `"<json syntax error>"` in those two steps.
   Status and shape still compare.
   Every other error text is the server's own and compares exactly.
5. Temp paths: the temp folder in CLI arguments is written `<tmp>`.
6. Cookie names: a server names the old sign-in cookie it deletes after its port, which differs on every run, so `board_token_<port>` is written `board_token_<port>` in the recorded `Set-Cookie` (the runner sends the real name). No server sets a cookie any more; every `Set-Cookie` in a recording is a deletion.
7. Ports: the port of the server under test, in a `Location` header or in the answer of a 421, is written `<port>` (a canonical URL names the port the board listens on, which differs on every run).
8. Tickets and sessions: a ticket or a session is 64 random hex characters, so the value under the keys `ticket` and `session` is written `"<64 hex>"` (when it has that shape; anything else stays as it is, so a wrong shape fails), `#ticket=` and 64 hex characters in a `Location` header is written `#ticket=<64 hex>`, a stored session hash (`hash` in the database dump) is written `"<hash>"`, and `last_used` is a timestamp like the others (rule 1).

The fixture is built relative to the build moment (the server judges stale agents and the 24 hour failure window against the real clock), through a patched clock, so the shape is the same on every run and only the timestamps differ, which rule 1 hides.
The standup steps use `?off=0` or the server's default zone with `TZ=UTC`, and the fixture's "last working day" task is dated with the same rule the server uses, so the answers do not depend on the weekday.
The tasks that are done at creation (and F7, done a moment ago) are dated four hours before the build, or just after midnight UTC when that is earlier, so they stay on today's date in the first hours of a day too (the standup files a task under the day it finished).
The runner aborts if the UTC date changes while it runs.

## Scenario coverage

Every route of the `ROUTES` table (the `/architecture` page lists the same), plus the CLI, the auth cases and the error cases:

- Every step: `Content-Security-Policy: frame-ancestors 'self'` is recorded on each HTTP answer of every stage.
- Pages and auth: the board page (with a token, with none, with a wrong one, with `Accept: text/html` or without: the same bytes each time, and the same as the baseline page), no token, bad token, lowercase `bearer`, `/?token=` with the right token and with wrong ones (the same 302 to `/` for all: the token is never compared, no ticket, no cookie), a cookie that signs nobody in (and is deleted), POST without token, `/login` (gone: 401 without a token, 404 with one, 415 for the form an old page posts), `/signout` (an old link: a 302 to `/`), `/architecture` with and without token (public, the same page).
- `/brand/`: the four files without a token, with a token, an unknown name, a real file that is not on the list, three traversal forms, an empty name.
- Reads: `/api/state` (full, empty delta, garbage and negative `since`, delta after changes), `/api/standup` (`off=0`, default zone, garbage `off`), `/api/task/<key>/events` (fixture, hook-created, unknown, escaped key).
- Wrong method or route: GET on a POST route, POST on a GET route, POST on `/`, unknown paths, a request-target that starts with `//` (read with one slash: the page, a read with the token, an unknown path; the canonical redirect never starts with `//`) (every POST step sends `Content-Type: application/json` unless the step says otherwise; `""` sends none).
- `/api/task`: create, update, `running` alias, same status, done, reopen, `dropped` (created, and moved to later: over, never needs you, has an end), redaction of `next` and notes, clipping (title 500, note 20000), clearing `waiting`, every validation error, parent set, self, missing, one level only, parent with children, clear, empty body.
- `/api/agent`: create, update, `task_key` alias, no task, failed, long id and name clipped, bad status, missing id, unknown task.
- `/api/archive`: ok, unknown, missing key.
- `/api/task/<key>/brief`: ok, on a done task and on a dropped one (status kept), empty, too many options, options not a list, bad option id, option without label, duplicate, relative cwd, unknown task, clipping.
- `/api/task/<key>/decision`: option, reply, approve (no decision row), unknown option, empty reply, bad or missing action, reply over 20000 characters (400), reply of exactly 20000, unknown task, task without a brief folder.
- `/api/decisions/wait`: relative or missing cwd, claim under a folder, nothing left, negative timeout, the `waiter` flag before and after a waiter was seen, and a real long-poll that is started first and delivered to by a decision made afterwards.
- `/api/decision/<id>/done`: ok, again, unknown, a fixture decision that was delivered.
- `/api/hook`, raw payloads: SessionStart (with and without source), SessionEnd, UserPromptSubmit (no decisions, no cwd, from the parent folder, from a sibling folder, from a subfolder that receives the decision, then empty), Notification, Stop, PreToolUse (Agent, repeated Agent, ordinary tool ignored, SendMessage with and without a `Task N` prefix), SubagentStart (adopting the placeholder, without an id), PostToolUse (Bash with token redaction and tool count, Edit, Grep, Glob, a tool with no detail, Agent async launch, Agent completed, Agent without a Pre), PostToolUseFailure (Bash with 60 lines of output and secrets, exit code from the error text, `exit_code` at top level, string tool response, huge output, the Agent tool as `Task`), SubagentStop, an unknown event, malformed shapes (tool input not an object, agent id not a string), missing event name, empty body.
- Limits: a body over 1 MB (413), a 1 MB hook body (accepted), a hook body over 8 MB (413), bad JSON, JSON array, JSON scalar.
- CLI: `open --print` (an address with a one-time ticket, `<url>/#ticket=<64 hex>`, which then signs in at `/api/session`; `open` itself starts a browser and is in the unit tests), `task` (create, `--status running`, `--parent`, clear parent, server error), `agent` (create, done, server error), `brief` (three options and `--primary`, `--file -` from stdin, bad `--primary`, too many options, unknown task), `wait` (delivering a decision made while it waits), `done` (ok, unknown), `archive` (ok, unknown), `hook` (UserPromptSubmit delivering a decision then silent, SessionStart, PostToolUse, PostToolUseFailure with a huge error, Agent Pre and Post, ordinary PreToolUse ignored, SubagentStop, garbage stdin, empty stdin: always exit 0).
- Alternate config (`alt-server.json`): no auth (state, board, `?token=`, `/login`, task, wait, all open), `SHEEPDOG_TOOL_EVENTS=0` (ordinary PostToolUse skipped, ordinary failure and the Agent tool still logged), and the schema of a brand new database.
- Allowlist (`allow.json`): a server started with `SHEEPDOG_ALLOW` and `--allow`; outside hooks are dropped with the normal empty reply and change nothing, inside hooks are stored, a prompt from outside never delivers, API and CLI calls are not filtered.
- Privacy (`privacy.json`): a server started with a fake user (`jdoe`), home, host name, temp dir and allowed root; every write path (tasks, agents, briefs, decisions, every hook event type) gets raw paths and names, and the run fails if anything identifying shows up in an answer or in the database. Delivery by folder (a prompt from a sub-folder, the waiter) is checked in the same stage.
- Hook-only token (`hook-token.json`): a server started with `SHEEPDOG_HOOK_TOKEN` and one started with `--hook-token`, with a card waiting for the farmer.
  The hook-only token is accepted on `POST /api/hook` and gets 401 on every other route that needs a credential (state, standup, events, wait, `GET /api/hook`, task, brief, decision, done, agent, archive; the board page and the architecture page are public), it does not sign in (`/?token=` goes to the front page with no ticket, `POST /api/session` is a 401) and a cookie never carries it.
  A wrong or missing token gets 401 on `/api/hook`, the main token keeps working, and the state delta shows that only the two accepted hooks changed anything.
  It is report only: once the farmer has answered the card, a forged `UserPromptSubmit` from the card's folder sent with the hook-only token gets the empty reply and the decision stays pending, so the waiter (main token) still gets it.
  The same server shows that `GET /api/decisions/wait` needs the token as a header: a cookie, which authenticates nothing, gets 401 and claims nothing.
- Boards (`boards.json`): servers started with a name and a home URL by flag, by environment and by both (the flag wins).
  Their board page is recorded as a hash (so Go must produce the same bytes) with the `<title>`, the header's brand block and the sign-in view beside it: the name and the link, escaped (a name and an address full of `<`, `&` and quotes).
  The cookie name setting (`--cookie-name`, `SHEEPDOG_COOKIE`, the flag wins, default `board_token_<port>`) is the name of the old cookie the board deletes, with `board_token`, when a browser still brings it: the deletions are recorded, and a cookie of another board's name is left alone.
  Two boards on one host and one browser: neither sets a cookie, each signs in with a session of its own, and a session or a token of one is nothing to the other (and cannot log it out).
  Bad settings (a name with a brace or over 64 characters, a home URL that is not http or https, has no host, has a port that is not a number, or has a `%` or a `\` before its path, a cookie name with a space, the same from the environment, a bad flag over a good variable) end `serve` with exit 1 and the same message in both servers, before the database is created.
- Canonical URL (`canonical.json`): a board started with `--canonical-url` (the flag beats an environment variable that says otherwise; only scheme, host and port of the URL count) and one started from `SHEEPDOG_CANONICAL_URL` with a default port.
  The canonical host answers as always (the board page, `/?token=` going to the front page, a host written in capitals, a default port written out or left out).
  Any other `Host` (the `127.0.0.1` address, the host name without the port, another name) is sent to the canonical URL before anything else: `GET` and `HEAD` get a 302 with the same path and query and no `Set-Cookie` (but the deletion of an old sign-in cookie that the request brings), also with a valid token in the header, for the front page, the `/?token=` link and a brand image; `POST` gets 421 with the address in the message, for the session route, a task and a hook, and none of them stores or sets anything.
  With a `localhost` canonical URL the board also answers on `[::1]` (the stage needs an IPv6 loopback), and when a program holds `[::1]:<port>` `serve` ends with exit 1 and one line that names the address (the port is written `<port>`); the database is already open by then.
  Bad URLs (no scheme, a port out of range, a `%` in the host, not http or https) end `serve` with exit 1 before the database is created, from the flag and from the environment, and a bad flag beats a good variable.
- Sign-in view and sign-out (`signin.json`): a board with a home URL, a standalone one with a name only, one with no token, one with no token and no home URL, and two that name their cookie `board_token` and `farm.one-1`.
  The board page is the same for everyone.
  The farm board's sign-in view (what it says) sends the farmer to the farm map in plain words, with the link (escaped) and no token form or token jargon; its header has All boards and Sign out under the name.
  A standalone board's view keeps the token form, its label, its hint and its button, and has Sign out alone under the name; a board with no token has only All boards (or nothing).
  `GET /signout` needs no token, goes to `/` and sets no cookie; a `POST` is not a sign-out (404 with a token, 401 without).
  An old sign-in cookie that the browser still brings (this board's name, and `board_token`, once when they are the same) is deleted by whatever the board answers (the page, an API answer, an error), and a cookie of another name is left alone.
- Sessions (`sessions.json`): tickets (made with the main token only; an empty body or `{}`), and a session from a ticket (good once) or from the token.
  A session works on the routes the page calls (state, standup, a task's events, task, decision, archive, logout) and is refused on every other: the hook route (a prompt hook from it claims nothing, and the main token's `wait` still finds the decision pending), the brief, done and agent routes, the wait, tickets and revoke routes, and an unknown route; an unknown session is refused everywhere.
  The body of `/api/session` is exactly one of `ticket` and `token`, as text: every other shape is a 400 (not a guess, so never counted or throttled), a body over 4096 bytes a 413.
  JSON and nothing else: text/plain, a form, no Content-Type, multipart and a look-alike (`application/jsonx`) are 415 on `/api/session`, and text/plain or a form on `/api/task`, `/api/hook`, `/api/tickets`, `/api/logout` and an unknown route too, before any credential is looked at; nothing is made or ended, and none of them counts against the throttle (five of them sit before the first wrong token).
  `application/json; charset=utf-8` and `Application/JSON` are accepted.
  Logout ends that session only (and the main token has none to end); revoke ends every session and not the main token.
  The throttle counts wrong tokens at `POST /api/session` and nothing else: five of them, then 429 with `Retry-After` for a token, the right one included.
  A wrong or used ticket is a 401 and never counts, a good ticket still signs in while the token is throttled, a body that is not a guess is a 400, and the old `/?token=` link (the right token included, in the main scenario and here) is a 302 to `/` that neither counts nor is held back.
  The idle time: 720 h by default, from `SHEEPDOG_SESSION_IDLE`, and the flag wins; bad values (a day, zero, a fraction, too long, not a duration, a bad flag over a good variable) end `serve` with exit 1.
  The lifetime (`--session-max`, `SHEEPDOG_SESSION_MAX`): the same two ways, 720 h by default, the same bad values; `expires_in` is the smaller of the idle time and the lifetime.
  A board started with a lifetime of 3 s signs a session in, answers it at once, and refuses it after 4.2 s in real time though it was used a moment before (the one wait in this stage).
  Rotation: a board is restarted on the same database with the same token (the session still works), then with another token (the old session and the old token are refused, a session made with the new token works, and a hash taken from the database is no credential on any board).
  A board with no token needs no session, still makes tickets, and answers a token with 401.
  What no stage can wait for is in the unit tests: a ticket that expires after 60 s, a session that goes idle for 720 h, the once-a-minute renewal and the 1000-ticket limit.
- Hook routes (`routes.json`): four boards (alpha, an inner folder of alpha, beta, and the default one that `SHEEPDOG_URL` names) and a routes file; real `sheepdog hook` runs, recorded with the board each one reached.
  The longest dir wins, `/work/alpha` does not hold `/work/alphabet`, `~` is expanded, a folder no route holds goes to the default board, and so does a hook with no folder or a relative one.
  The longest route is the only one that can take the hook: when its token file cannot be used (readable by others, missing, empty, a FIFO) nothing is posted, to no board (not beta's route above it, not the default board), and the rest of beta's folder is not affected; a hook never waits for a FIFO (a run that did would time out).
  A prompt hook from a routed folder gets that board's decision and one from elsewhere does not; a routed board that is down is not replaced by another; a broken, empty, missing, FIFO or unset routes file means the default board; every run exits 0 with nothing on stderr.
  The folders are made up: one under the temp dir would be rewritten by the board before it compares it with a card's.
- Migration (`migrate.json`): an old `tasks` table gets its added columns, `done_at` is backfilled from `updated_at`, and the final schema and rows are compared.

Not covered, and why:

- `PUT`, `DELETE`, `HEAD`, `OPTIONS`: Python's `http.server` answers 501 with its own HTML error page; nothing depends on it.
- Malformed HTTP (bad `Content-Length`, truncated body, slow clients): the Python server relies on the standard library's behaviour and a 10 second socket timeout, which the scenario cannot pin without being slow or flaky.
- `GET /api/decisions/wait` with a non-numeric `timeout`: it waits the default 25 seconds, too slow for the suite.
- The `wait` hang-up race (a waiter that disconnects before the claim) and the hourly prune: not reachable from a short scripted run.
- Server startup errors (`SHEEPDOG_TOKEN` missing, port in use) and the old `BOARD_*` environment names.
- A CLI that cannot reach the server (the message carries an operating system error text).
- `standup` with a non-zero `off`: the answer depends on the time of day the test runs, so only the unit tests in `test_sheepdog.py` cover it (they fix the clock).
