![sheepdog](brand/hero.png)

# sheepdog

Your agents roam. Sheepdog brings them home.

A small, self-hosted board that watches your AI coding agents and brings every decision to you.

<!-- diagram source: docs/diagrams/architecture.json -->
![sheepdog: Claude Code reports events and review cards to sheepdog through hooks and the CLI; you watch and decide on the board, and your decision goes back to the agent that asked. A decision goes Needs you, waiting for Claude, Claude is on it, Done.](docs/diagrams/architecture.svg)

What it does:
- Watches your agents through Claude Code hooks: tasks, sub-agents, failed commands and a live feed.
- Shows review cards you answer in the browser (pick an option or write a reply).
- Delivers your decision back to the agent that asked, once, in the right folder.
- One static binary, SQLite storage, no frameworks, no CDN.
- Private by default: a folder allowlist, paths and names rewritten before storage, secrets redacted.

It watches and takes light edits (status, note, archive); it does not start, stop or control agents.

## Quick start

1. Install: `go install github.com/DalatHappyFarm/sheepdog/cmd/sheepdog@latest`.
2. Pick a token: `export SHEEPDOG_TOKEN=change-me`.
3. Start the server for your projects: `SHEEPDOG_ALLOW=~/work/alpha:~/work/beta sheepdog serve`.
4. Add the hook entries below to `~/.claude/settings.json`, with `SHEEPDOG_URL` and `SHEEPDOG_TOKEN` set in the environment Claude runs in.
5. Run `sheepdog open` to open the board signed in, or open `http://127.0.0.1:8787/` and paste the token (see Sign-in).
6. Start Claude Code in one of those folders; the session appears on the board.

## Install

```sh
go install github.com/DalatHappyFarm/sheepdog/cmd/sheepdog@latest
```

Or build from a checkout: `go build -o bin/sheepdog ./cmd/sheepdog`.
The binary is static (Go, one dependency: `modernc.org/sqlite`, no cgo) and has the pages and brand images embedded.

## Run locally

```sh
SHEEPDOG_TOKEN=change-me sheepdog serve                    # http://127.0.0.1:8787
sheepdog serve --no-auth --db /tmp/board.db                # local dev only, no token
```

Run `sheepdog open` once, or open `http://127.0.0.1:8787/` and paste the token (see Sign-in); the browser keeps a session, never the token, and the board sets no cookie.
API clients send `Authorization: Bearer <token>`.
Options: `--db` (or `SHEEPDOG_DB`; default `~/.local/share/sheepdog/board.db`), `--host`, `--port`, `--allow DIR` (repeatable), `--hook-token TOKEN` (see Access), `--session-idle DURATION` and `--session-max DURATION` (see Sign-in), `--name NAME`, `--home-url URL`, `--cookie-name NAME` and `--canonical-url URL` (see Several boards).
Events older than 30 days and anything beyond 200k rows are pruned on start and hourly.
The old `BOARD_TOKEN`, `BOARD_URL`, `BOARD_DB` and `BOARD_TOOL_EVENTS` names still work while the `SHEEPDOG_*` one is unset.

## Sign-in

A board sets no cookie.
A browser signs in with a session that the page keeps in the `localStorage` of its own origin (scheme, host and port), and sends it on every call as `Authorization: Bearer <session>`.

- A board shows a token form to a browser that has no session: paste the token (`SHEEPDOG_TOKEN`, or what its token file holds) and press Sign in.
  The page posts it to `POST /api/session` by script, so the token is never in a URL.
- From a shell, `sheepdog open [--print]` signs a browser in.
  It reads `SHEEPDOG_URL` and `SHEEPDOG_TOKEN` like the other commands (the token is read the way `serve` reads it), asks the running board for a one-time ticket (`POST /api/tickets`, no redirect followed) and opens `<url>/#ticket=<ticket>` with `open` (macOS) or `xdg-open`; `--print` prints that address instead.
  The ticket is good once and for 60 seconds, so it may be in a command line and in a browser's history, and the token may not: no link signs in with `#token=` any more (a browser keeps every fragment it has seen in its History database, and `open "...#token=$(cat file)"` puts the token in argv).
  The page clears a `#token=` from the address bar and does nothing else with it.
  An old link or bookmark, `http://127.0.0.1:8787/?token=<token>`, no longer signs in: the board answers every `/?token=` with a redirect to `/` without looking at the token, so it lands on the sign-in view (use the form or `sheepdog open`).
  Why: a GET that answered differently for a right token would be a guessing oracle that nothing can throttle (any page can make a GET), and the token in an address ends up in history and logs.
- A launcher (another program that holds the board's token, such as a page that lists your boards) opens a board the same way: it asks the board for a one-time ticket (`POST /api/tickets`, with the board's token) and sends the browser to `<board>/#ticket=<ticket>` (and `&task=<key>` to open a task).
  A ticket is good once and for 60 seconds, the board keeps only its hash, in memory (a restart forgets it), and at most 1000 are outstanding.
- A session is 64 random hex characters.
  The board stores its HMAC-SHA256 under the main token, with its creation and last use, in its database, and never the session.
  It ends when it has been idle for `--session-idle` (`SHEEPDOG_SESSION_IDLE`): whole hours, minutes and seconds, such as `720h` (the default), `90m` or `1h30m`, from 1 second to 87600 hours.
  A use renews that at most once a minute.
  It also ends at `--session-max` (`SHEEPDOG_SESSION_MAX`, written the same way, `720h` by default), counted from its creation however busy it was.
  `expires_in` in the answer of `POST /api/session` is the smaller of the two: what an unused session has left.
- To sign everyone out, rotate the token: start the board with a new `SHEEPDOG_TOKEN`.
  The stored sessions were keyed with the old token, so none of them is any use (a restart with the same token keeps everyone signed in).
  `POST /api/sessions/revoke` does the same without a restart.
- Sign out (the link under the board's name) ends the session at once: `POST /api/logout`, then the page forgets it.
  `POST /api/sessions/revoke` (main token) ends every session of the board.
- A session works on the routes the page calls and on no other: `GET /api/state`, `GET /api/standup`, `GET /api/task/<key>/events`, `POST /api/task`, `POST /api/task/<key>/decision`, `POST /api/archive` and `POST /api/logout`.
  Every other route takes the main token (and `POST /api/hook` also the hook-only token).
  A session cannot report through `POST /api/hook`, whose `UserPromptSubmit` claims the pending decisions of its folder (the reason `GET /api/decisions/wait` refuses sessions too), nor post a brief, an agent or an acknowledgement, nor make or end credentials (`POST /api/tickets`, `POST /api/sessions/revoke`).
  A wrong token at `POST /api/session` is counted per address: five a minute, then 429 with `Retry-After` (the right token is refused too while throttled).
  Nothing else is counted or throttled.
  A ticket is 256 random bits, good once and for 60 seconds, so there is nothing to guess, and a page that could use up the throttle with tickets would lock you out.
  A GET `/?token=` is never compared and never counted: it always answers a redirect to `/` (see the old link above).
- Why no cookies: a browser sends the cookies of a host name to every port on it, and any program on the machine (a preview, say) can listen on a port of its own and send the browser to `localhost:<port>`.
  The browser would then hand that page the board's cookie, and a board that accepts a POST on its cookie can be made to decide.
  The `localStorage` of `http://127.0.0.1:8787` is readable only by pages of that origin.
- A board still deletes what the versions before sessions set, whenever a browser brings it: the cookie named `board_token_<port>` (or by `--cookie-name`) and `board_token`, on whatever the board answers.
  `--cookie-name` is only that name now.
- API clients (the CLI, the hooks, a launcher) keep sending `Authorization: Bearer <main token>`.
- Every POST takes a JSON body and says so: `Content-Type: application/json`, in any case and with or without parameters such as `; charset=utf-8`.
  Anything else (text/plain, a form, no Content-Type) is a 415 before any credential is looked at, and a 415 never counts against the throttle.
  Why: a page of another origin can send text/plain and form posts without asking the board first, and everything on the machine is one address, so such posts could use up the throttle and lock you out; a JSON post makes the browser ask first, and the board refuses.
  With curl, add `-H 'Content-Type: application/json'`.

## Upgrading from the cookie sign-in

Older versions kept a sign-in cookie (`board_token`) in the browser.
This version sets no cookie and ignores the old one.
Sign in again once: run `sheepdog open`, or open the board and paste the token.
The board deletes the old cookie the first time the browser sends it.

These changes can also break a script:

- A link such as `http://127.0.0.1:8787/?token=<token>` no longer signs in. It redirects to `/`.
- `POST /login` is gone.
- Every POST needs `Content-Type: application/json`. Any other type gets 415. With curl, add `-H 'Content-Type: application/json'`.
- `GET /api/decisions/wait` takes the main token in the `Authorization` header only. A cookie or a browser session gets 401.
- The hook-only token (`SHEEPDOG_HOOK_TOKEN`) can report only. A prompt sent with it never takes a decision.
- A task can have the new status `dropped`. A client that lists the statuses must accept it.
- The board adds a `sessions` table to its database when it starts.

## Framing

Every answer of the board carries `Content-Security-Policy: frame-ancestors 'self'`: only a page of the board's own origin may frame it, so a page on another port of the same host cannot show it, signed in, under an overlay of its own.

## Several boards

One board per project is a normal setup: run one `sheepdog serve` per project, each with its own port, database, tokens and `--allow` folders.
Four settings name a board and keep it apart from the others; each is a flag with an environment variable (the flag wins), and none is needed for a single board.

- `--name NAME` (`SHEEPDOG_NAME`) is the board's name.
  It shows in the browser tab (`NAME - sheepdog`) and in the header, in place of "sheepdog", and on the sign-in page.
  1 to 64 characters, with no control characters and no `{` or `}`; it is HTML-escaped wherever it is shown.
  Unset, the pages look as they always did.
- `--home-url URL` (`SHEEPDOG_HOME_URL`) is the page that lists your boards.
  An absolute `http` or `https` URL; anything else is refused at start.
  It adds an "All boards" link under the name.
  On a phone the "All boards" link is a 44 px tall tap target and the header is no taller for it.
  Every board that asks for a token has a "Sign out" link under its name (next to "All boards" when the board has a home URL): it ends the session and shows the sign-in view.
  `GET /signout` is only an old link now: it goes to the front page.
- `--cookie-name NAME` (`SHEEPDOG_COOKIE`) is the name of the cookie the boards before sessions set: 1 to 64 letters, digits, `-`, `.` or `_`.
  The default is `board_token_<port>`, for example `board_token_8770`.
  No board sets a cookie any more; a board deletes this one (and `board_token`, the older name) when a browser still brings it, so you lose nothing when you upgrade, and no token stays in a cookie jar.
- `--canonical-url URL` (`SHEEPDOG_CANONICAL_URL`) is the one address the board answers at, for example `http://127.0.0.1:8770`.
  An absolute `http` or `https` URL, checked like `--home-url`; only its scheme, host and port count (a path, a query or a user name in it are ignored), and the default port (80 or 443) may be left out of the `Host` header.
  Before anything else, even before a sign-in, a request whose `Host` header is not that host and port is sent there.
  A GET or HEAD gets a 302 to the same path and query on the canonical URL, so an old bookmark such as `http://127.0.0.1:8770/?token=...` still reaches the board (at its sign-in view) (when the canonical URL is a name, say `localhost`, and that is where you are sent).
  Any other method gets 421, with the address in the message, because a client that posts to the wrong host is set up wrong, not following a link.
  Why: the page keeps its session in the storage of its origin, so a board reached by two host names would need two sign-ins, and a page on a host name that is not yours must not reach the board at all (a name that resolves to the board is the usual DNS rebinding trick).
  The redirect also carries the deletion of an old sign-in cookie that the browser holds for the wrong host.
  Clients of the board (`SHEEPDOG_URL`, the `url` of a hook route) must use the canonical address too: a request to another host name gets the 302 or the 421, not an answer.
  Unset, the board answers on any host name, as before.
  Prefer an IP literal: `http://127.0.0.1:<port>` is one address, which no name resolution can split.
  A canonical URL whose host is a name that resolves to loopback addresses (`localhost`: 127.0.0.1 and `::1`) makes the board listen on every one of them, at its port, in addition to `--host`, and `serve` refuses to start, in one line that names the address, when one is taken.
  Why: Chrome tries `[::1]` first for `localhost`, so a board that listened on 127.0.0.1 alone could be impersonated by any program on `[::1]:<port>`, which would be the board's origin for the browser, with its session and tickets.

A wrong value stops `sheepdog serve` before it opens the database.

## Hooks

Add this to `~/.claude/settings.json` (merge with existing `hooks`; use the full path to the binary if it is not on `PATH`).
Set `SHEEPDOG_URL` and `SHEEPDOG_TOKEN` in the environment Claude runs in.
A session that may report but never decide (spawned by a daemon, say) gets `SHEEPDOG_HOOK_TOKEN` and no `SHEEPDOG_TOKEN`.
`sheepdog hook` sends `SHEEPDOG_TOKEN` when it is set, so a normal session keeps getting decisions on its prompts, and `SHEEPDOG_HOOK_TOKEN` only when that is all it has (see Access).
The hook command always exits 0 with no output (apart from decisions waiting for you), even if the server is down, and gives up after 1 s.

```json
{
  "hooks": {
    "SessionStart": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "sheepdog hook",
            "timeout": 2
          }
        ]
      }
    ],
    "SessionEnd": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "sheepdog hook",
            "timeout": 2
          }
        ]
      }
    ],
    "UserPromptSubmit": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "sheepdog hook",
            "timeout": 2
          }
        ]
      }
    ],
    "PreToolUse": [
      {
        "matcher": "Agent|Task",
        "hooks": [
          {
            "type": "command",
            "command": "sheepdog hook",
            "timeout": 2
          }
        ]
      }
    ],
    "PostToolUse": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "sheepdog hook",
            "timeout": 2
          }
        ]
      }
    ],
    "PostToolUseFailure": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "sheepdog hook",
            "timeout": 2
          }
        ]
      }
    ],
    "SubagentStart": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "sheepdog hook",
            "timeout": 2
          }
        ]
      }
    ],
    "SubagentStop": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "sheepdog hook",
            "timeout": 2
          }
        ]
      }
    ],
    "Stop": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "sheepdog hook",
            "timeout": 2
          }
        ]
      }
    ],
    "Notification": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "sheepdog hook",
            "timeout": 2
          }
        ]
      }
    ]
  }
}
```

Ordinary tool calls (Bash, Edit, ...) are recorded once, on PostToolUse, as one compact line.
Set `SHEEPDOG_TOOL_EVENTS=0` on the server to skip them.
Tool output and file contents are never stored, except the last lines of a failed command (redacted).
Bash commands keep the first 200 characters after redaction (tokens, passwords, Authorization headers, AWS keys, URL passwords).

### One board per project: hook routes

With one board per project, your own Claude sessions should report to the board of the project they run in.
Point `SHEEPDOG_ROUTES` at a JSON file in the environment Claude runs in (for example the `env` block of `~/.claude/settings.json`), and `sheepdog hook` picks the board by the folder of the session:

```json
[
  {"dir": "~/work/alpha", "url": "http://127.0.0.1:8770", "token_file": "~/secrets/boards/alpha.token"},
  {"dir": "~/work/beta", "url": "http://127.0.0.1:8771", "token_file": "~/secrets/boards/beta.token"}
]
```

```json
{ "env": { "SHEEPDOG_ROUTES": "~/.config/sheepdog/routes.json" } }
```

- A hook goes to the route whose `dir` is the longest folder that holds the hook's folder: `~/work/alpha/app/src` goes to alpha, and `~/work/alphabet` goes to neither (folders match whole, so `/a/b` does not hold `/a/bc`).
  `~` is expanded and symlinks are resolved on both sides, like the allowlist; `dir` must be absolute after that.
  That route is the only one that can take the hook: if two routes name the same folder, the first in the file is the route.
- The token is read from the route's `token_file` on every hook, and sent as that board's `SHEEPDOG_TOKEN`: use the main token, so the session keeps getting decisions on its prompts.
  `token_file` must be an absolute path (after `~`) to a plain file with the token in it, readable by its owner only (`chmod 600`).
- `url` must be an `http` or `https` address.
- A folder that has a route belongs to that board.
  When the route cannot be used, the hook posts nothing, silently, and exits 0: it does not fall back to a shorter route, to `SHEEPDOG_URL` or to any other board, because what the sessions of one project say must not land on another project's board.
  A route cannot be used when its token file is missing, empty, readable by group or others, not an absolute path, or not a plain file (a folder, a FIFO), or when its `url` is not `http` or `https`.
  The other folders of the shorter route are not affected.
- A hook that no route's `dir` holds goes where it always went: `SHEEPDOG_URL` with `SHEEPDOG_TOKEN`, or with `SHEEPDOG_HOOK_TOKEN` when that is all there is.
- A missing or broken routes file means no routes (a routes file that is not a plain file counts as broken).
  The hook never waits for a file: the routes file and the token files are opened without blocking and refused unless they are plain files, so a FIFO cannot hold Claude up.
  The command stays quick and silent and exits 0 in every case, even when the routed board is down (it does not fall back to another board then).
- The routes file says where tokens are sent, so keep it as private as your settings.

`sheepdog task`, `brief`, `wait` and the other commands do not use routes; they talk to `SHEEPDOG_URL`.

## How hooks map to the board

An event links to a task when its `cwd` is inside a task worktree (longest prefix wins); there is no guessing by project name.
The folders are compared in the rewritten form described under Privacy.
Events from a subagent link to that agent's task.

Exact (documented payload fields):
- SessionStart, SessionEnd, UserPromptSubmit (first 120 chars), Stop, Notification, PostToolUseFailure become events.
- PreToolUse for the `Agent` tool (`Task` in older versions) gives `description`, `subagent_type`, `model`, `tool_use_id`.
- PostToolUse for `Agent` gives `tool_response.status`, `agentId`, `totalTokens`, `totalToolUseCount`; the agent becomes done with tokens and tool uses.
- PostToolUseFailure for `Agent` marks the agent failed.
- SubagentStop (`agent_id`, `agent_type`) marks that agent done.
- A background agent (`status: async_launched`) stays running until its SubagentStop.

Best guess:
- SubagentStart has only `agent_id` and `agent_type`, no `tool_use_id`, so it adopts the oldest running placeholder row of the same session and `subagent_type` that PreToolUse created.
  Several parallel agents of the same type may swap names and models.
- `tool_response.agentId` is assumed to equal the hook `agent_id`; if not, the row is still closed by `tool_use_id`, but SubagentStop creates a second row.
- A session killed mid-run never sends SubagentStop, so its agent stays "running".
- Per-agent tool counts are the number of recorded PostToolUse events inside that agent.
  With `SHEEPDOG_TOOL_EVENTS=0` they stay 0 until the final Agent response reports the total.

On the board, "failed" means an agent run that ended in failure (an agent with status failed, in the last 24 hours), never a single failed command.
The "N failed today" chip in the header and the "agent failed" chip on a card count those runs.
A command that exits non-zero inside a run (a search with no match, a process the run stopped itself) is normal work: it stays in the feed and in the "Failed commands" panel as a quiet line, and the feed's summary says "3 commands failed".
The panel and that summary list the failed commands of the last 24 hours that are among the last 100 events the page holds.

## CLI

All commands talk to the server over HTTP (`SHEEPDOG_URL`, default `http://127.0.0.1:8787`; `SHEEPDOG_TOKEN`), so they work against a remote server.

```sh
sheepdog task T2 --title "Add login" --status testing --project alpha \
  --branch feat/x --worktree /abs/path --mr https://git.example.com/alpha/app/-/merge_requests/1 --note "tests green"
sheepdog agent <id> --task T2 --name "reviewer" --model sonnet --status running   # or done / failed
sheepdog brief T2 --file review.md --option 'merge|Approve and merge|ships it' --option 'hold|Hold' --primary merge --cwd /abs/path
sheepdog wait --cwd /abs/path       # blocks until you decide on the board, prints the decision
sheepdog done <decision-id>         # acknowledge it
sheepdog archive T2
sheepdog version                    # the release, or the commit a checkout was built from
sheepdog open [--print]             # sign the browser in: open <SHEEPDOG_URL>/#ticket=<one-time ticket>, or print it
```

Statuses: planned, analysing, building, review, testing, done, blocked, dropped.
`dropped` is a task that ended without shipping: it never needs you, it is grey with a cross in its own column (the last 2 days), and it is not in the standup or the Finished list.
`task` creates the task if the key is new, otherwise updates only the given fields, and prints the task as JSON.
`brief` posts a review card (markdown plus up to 5 option buttons); you answer on the board, and exactly one of `wait` or the next prompt in that folder delivers the answer.
Card markdown can show pictures with `![alt](https://...)`.
Your browser loads a picture while the card is open (a tap opens it full size) only when its address is on this board or on a loopback host (`127.0.0.1`, `::1`, `localhost`); a picture from any other host is shown as a plain link and nothing is requested until you click it.

## systemd

```ini
[Unit]
Description=sheepdog
After=network.target

[Service]
User=sheepdog
Environment=SHEEPDOG_TOKEN=change-me
Environment=SHEEPDOG_DB=/var/lib/sheepdog/board.db
ExecStart=/usr/local/bin/sheepdog serve
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

## Access

The server binds to 127.0.0.1 and speaks plain HTTP; never expose it to the public internet.
SSH tunnel: `ssh -N -L 8787:127.0.0.1:8787 user@server`, then run `sheepdog open` (with `SHEEPDOG_URL=http://127.0.0.1:8787`) or open `http://127.0.0.1:8787/` and paste the token.
Tailscale: run with `--host <tailscale-ip>` (or `--host 0.0.0.0` behind a firewall) and open `http://<tailscale-name>:8787/`; a session lives in the page's own origin, so each address the board is opened by is a sign-in of its own.
Agents on the server use the default `SHEEPDOG_URL`; agents elsewhere point `SHEEPDOG_URL` at the tunnel or the Tailscale address.
Optionally set `SHEEPDOG_HOOK_TOKEN` (or `serve --hook-token`) to a second token, different from `SHEEPDOG_TOKEN`, that the server accepts on `POST /api/hook` only.
It is for sessions that may report but must not decide, such as the agents a daemon spawns.
Its holder can post hook payloads: they are stored as events and agent rows, and an `Agent` hook whose description starts with `Task <N>` also creates a minimal task row.
Its holder cannot answer, claim or acknowledge a decision, and cannot call any other API: every other route answers it with 401, so it cannot read the board, post or answer cards, or edit or archive a task.
A prompt hook sent with it is stored like any other, but the reply is always empty: a decision waiting for that folder stays pending for `sheepdog wait` or for the next prompt that comes with the main token.
Unset, the feature is off.

## Hook allowlist

Claude hooks in `~/.claude/settings.json` are global, so every session on the machine reports to the board.
Set `SHEEPDOG_ALLOW` to folder roots separated by the OS path list separator (`:` on macOS and Linux), for example `SHEEPDOG_ALLOW=~/work/alpha:~/work/beta`, and/or pass `serve --allow DIR` (repeatable; it adds to the env).
`~` is expanded and symlinks are resolved on both sides.
A hook whose folder is a root or inside one is stored; any other hook is dropped before anything changes and gets the normal empty reply, and a prompt from such a folder never delivers a decision.
A hook with no folder is accepted. Unset or empty allows every folder. The task, agent, brief, decision, done and archive calls are never filtered.
`sheepdog purge --outside-allow [--allow DIR ...] [--db PATH] [--dry-run]` (Go binary) deletes what other folders already left: their events, and the agents that only appear in them. It never touches tasks or decisions, runs in one transaction, and refuses to run with an empty allowlist.

## Privacy

Nothing that names the person or the machine is stored.
Before anything is written, paths and names are rewritten: a path under an allowed root becomes `<rootname>:<relative path>` (`alpha:src/main.go`), the home directory becomes `~`, temp dirs become `<tmp>/<file name>`, and the login user name and host name become `<user>` and `<host>`.
This covers hook events (folder, commands, output, prompts), tasks, notes, agents and the feed and timeline lines, and the folders that decision delivery compares are rewritten the same way, so delivery keeps working.
The one exception is the text a person or a program writes for a person to read and run: a review card (its text and its option labels and hints, posted with the main token) and a reply are stored as written, secrets redacted, so a command in them stays runnable.
The lines the board derives from them (the card's feed line, the timeline note, the next step) are rewritten like everything else.
Secrets are redacted separately (tokens, passwords, keys, bearer headers).
`sheepdog scrub [--db PATH] [--dry-run] [--allow DIR ...]` (Go) rewrites rows stored before this existed; stop the server first.
`scripts/privacy-scan.sh` checks the files you are about to publish for the same kinds of leaks.

## Python original

`sheepdog.py` is the original single-file implementation (Python 3, standard library only).
It is kept as the reference: it takes the same flags and environment, uses the same database, and the contract test records its behaviour and holds the Go binary to it.
`python3 sheepdog.py serve` works exactly like `sheepdog serve` (`purge`, `scrub` and `version` exist only in the binary), and `web/` and `brand/` must stay next to it.

## Tests

- `go test ./...` and `go vet ./...` for the Go code, `python3 -m unittest` for the Python original.
- `python3 contract/run.py --server "bin/sheepdog serve" --cli bin/sheepdog` replays a scripted scenario against a server and compares it with `contract/golden/` (Python is the reference; see `contract/README.md`).
- `python3 contract/bench.py` is the load benchmark (the fixture only, with a random token; `--live-db PATH` adds a copy of a board of yours).
- `scripts/privacy-scan.sh` checks the files you are about to publish for leaks.

The pages live in `web/` (see `web/README.md`); the board uses the Atlassian design tokens (light and dark).

## License

MIT, see LICENSE.
Security reports: see SECURITY.md. Contributing: see CONTRIBUTING.md.
