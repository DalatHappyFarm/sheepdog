# Security policy

## Reporting a vulnerability

Please report security problems privately.
Use GitHub private vulnerability reporting on this repository (Security tab, "Report a vulnerability").
Do not open a public issue for a vulnerability.
We aim to acknowledge a report within 7 days.

## In scope

- Token auth, one-time tickets, browser sessions and the canonical host check (`--canonical-url`; `internal/server`, `internal/store`, `sheepdog.py`).
- Hook ingest and the folder allowlist (`SHEEPDOG_ALLOW`).
- Hook routing and its token files (`SHEEPDOG_ROUTES`; `internal/cli`, `sheepdog.py`).
- Redaction of secrets and the rewriting of paths and names before storage.
- The pages in `web/` (XSS, CSP, how the page keeps and sends a session, the tokens and tickets in a link).
- The CLI (`task`, `agent`, `brief`, `wait`, `done`, `archive`, `hook`, `purge`, `scrub`).

## Out of scope

- Your own deployment's token, host or network setup.
- Reports that need the access token.
- Denial of service by volume beyond the documented body and rate limits.

## Security model in short

- Credentials are `Authorization: Bearer <x>` and nothing else; no cookie authenticates anything.
  The main token (`SHEEPDOG_TOKEN`) is for API clients and the farm, and is accepted everywhere.
  A browser session (below) is accepted on the routes the page calls and on no other: `GET /api/state`, `GET /api/standup`, `GET /api/task/<key>/events`, `POST /api/task`, `POST /api/task/<key>/decision`, `POST /api/archive` and `POST /api/logout`.
  Every other route takes the main token (and `POST /api/hook` also the hook-only token).
  A session cannot call `POST /api/hook`, because a `UserPromptSubmit` there with a `cwd` claims the pending decisions of that folder (the same reason `wait` refuses sessions), and it cannot post a brief, an agent or an acknowledgement, or make and end credentials.
  The server binds to 127.0.0.1 by default.
  Every route needs one of them except the public brand images, the board page (`GET /`), the architecture page (`GET /architecture`) and `POST /api/session` (the way in).
  The two pages hold no board data: the board page is the same bytes for everyone (the name, the home link, the code that signs in), and the architecture page lists routes, table columns and numbers about the code, never the board's contents.
- An optional second token (`SHEEPDOG_HOOK_TOKEN`, or `serve --hook-token`) is accepted on `POST /api/hook` only, for sessions that may report but must not decide; it must differ from the main token.
  Its holder can write events and agent rows, and create a minimal task row, from hook payloads.
  It cannot answer, claim or acknowledge a decision (a prompt hook sent with it never gets one, and never takes one from `sheepdog wait`), and it cannot call any other API: every other route answers it with 401.
  It is not a way to sign in either (`POST /api/session` takes the main token only).
- No cookies, because a browser sends the cookies of a host name to every port on it, and any program on the machine (a plot, a preview, anything an agent wrote) can listen on a port of its own and send the browser to `localhost:<port>`.
  The browser would hand that page the board's cookie (`SameSite=Strict` does not stop a request between ports of one host), and a board that accepts a POST on its cookie can be made to decide, a harvest included.
  A browser keeps a session in the `localStorage` of the page's own origin (scheme, host and port), which no page of another port can read, and the page sends it as `Authorization: Bearer <session>`.
- A session is 64 random hex characters (`crypto/rand`, `secrets`).
  The board stores only its HMAC-SHA256 under the main token, with its creation and last use; a copy of the database holds no session that works.
  Because the key is the main token, a board that starts with another token cannot use any stored row: rotating `SHEEPDOG_TOKEN` signs every browser out.
  A session ends after `--session-idle` (`SHEEPDOG_SESSION_IDLE`, default `720h`) without a use (a use renews it at most once a minute), after `--session-max` (`SHEEPDOG_SESSION_MAX`, default `720h`) from its creation however busy it was, when the page signs out (`POST /api/logout`) or when the main token revokes every session (`POST /api/sessions/revoke`).
  An expired session is deleted when it is met, and a new session deletes the expired ones.
- A page gets a session from `POST /api/session`, which takes exactly one of a one-time ticket or the main token.
  A ticket (`POST /api/tickets`, main token only) is 64 random hex characters, good once and for 60 seconds, kept in memory as a hash (a restart forgets it), at most 1000 outstanding (the oldest goes).
  A wrong token is 401 and counts against the address, five a minute, then 429 with `Retry-After` (the right token is refused too while throttled).
  A wrong, used or expired ticket is 401 and never counts, and the throttle never refuses a ticket: it is 256 random bits, good once and for 60 seconds, so there is nothing to guess, and a count that a page could drive up would lock the farmer out of the sign-in.
  The old `/?token=` link is no way to test a guess: it never compares the token (see the old link below).
  The farm opens a board with a ticket, so a board's token never reaches a browser.
- Every POST route takes JSON and nothing else: a `Content-Type` of `application/json` (any case, parameters such as `; charset=utf-8` allowed), or the answer is 415 before any credential is looked at.
  A page of another origin can send `text/plain` and form posts without asking the board first, and everything on the machine is one address; without this rule such posts could count as wrong attempts and lock the farmer out of `POST /api/session`.
  A JSON post makes the browser send a preflight first, and the board refuses it (it sets no `Access-Control-*` header).
  A 415 never counts against the throttle.
- A link carries a ticket in its fragment (`/#ticket=<t>`, optionally `&task=<key>`), which a browser never sends to a server.
  The page removes it from the address bar and the history entry before it does anything else, then exchanges it, and stores the session (and ends the one it had).
  The ways in are the form (the page posts the token by script, never in a URL) and `sheepdog open`, which makes a ticket from the running board (main token, no redirect followed) and opens or prints its link.
  No link signs in with the token (`#token=` is gone): a browser keeps every fragment it has seen in its History database, and `open "...#token=$(cat file)"` puts the token in argv; the page only clears a `#token=` from the address.
  An old link or bookmark, `/?token=<anything>`, is answered with a redirect to `/`, whatever the token: the board never compares it, never makes a ticket for it and never counts it, so the answer and its timing say nothing about a guess (any page can make a GET, and a GET that told a right token from a wrong one would be a guessing oracle that nothing can throttle).
  Such a bookmark lands on the sign-in view; the ways in are `sheepdog open` and the form.
- The page does not touch cookies; it sends its calls with `credentials: omit`.
  What the boards before sessions set is deleted whenever a browser still brings it (this board's `--cookie-name`, default `board_token_<port>`, and `board_token`), on whatever the board answers, a redirect to the canonical host included.
- `GET /signout` is only an old link (it goes to the front page); the page signs out by itself.
  A board with a home URL (one a farm runs) has no token form on its sign-in view, so nothing there asks a farmer to type or paste a token.
- Every answer carries `Content-Security-Policy: frame-ancestors 'self'`, so only a page of the board's own origin may frame it.
  Without it a page on another port of the same host (a plot, say) could frame the board, signed in (same site, so the storage is not partitioned), and collect the farmer's clicks, Approve included, under an invisible overlay.
  The board sends no other CSP; a header added later is enforced together with this one.
- The board's name (`--name`), home URL (`--home-url`) and canonical URL (`--canonical-url`) are operator settings, checked at start (a short name with no control characters or braces; absolute `http` or `https` URLs) and HTML-escaped wherever a page shows them.
  Both servers accept exactly the same URLs, and a URL with a non-numeric port, a `%` or a `\` before its path (`http://%41.com`, `http://evil.com\@example.com`, where a browser sees host `evil.com`) is refused.
- With `--canonical-url` a board answers only at that host and port.
  Use an IP literal (`http://127.0.0.1:<port>`): no name resolution can split it.
  When the host is a name that resolves to loopback addresses (`localhost` is 127.0.0.1 and `::1`) the board listens on every one of them and refuses to start, in one line naming the address, when one cannot be bound: Chrome tries `[::1]` first, so a board on 127.0.0.1 alone could be impersonated by any program on `[::1]:<port>`, which would be the board's origin for the browser, with its session and tickets.
  Before a sign-in or any other work, a request with another `Host` header gets a 302 to the same path and query on the canonical URL (GET, HEAD) or a 421 (other methods).
  A page keeps its session in the storage of one origin, so a board that answered under two host names would hold two sign-ins, and a page on another host name that resolves to the board (the usual DNS rebinding trick) must not reach it at all.
  The redirect only ever points at the canonical origin, so it cannot be turned into an open redirect, and the token in a `/?token=` query travels to the same machine.
  A request-target that starts with `//` is read with one slash (both servers), so a path like `//evil.example/x` is never taken for a host.
  The redirect carries the deletion of an old sign-in cookie that the browser holds for the wrong host (a board that ran on `127.0.0.1` left one there).
- `sheepdog hook` can send a session's hooks to the board of its folder (`SHEEPDOG_ROUTES`, a JSON file of folder, URL and token file).
  The token is read from the route's file on every hook and sent only to that route's URL, which must be `http` or `https`.
  The route whose folder is the longest that holds the session's is the route, and the only one: when it cannot be used (its token file is missing, empty, readable by group or others, not an absolute path or not a plain file, or its URL is not http or https) the hook posts nothing, silently, and never to a shorter route's board or to the default board.
  Falling back would put one project's prompts, commands and paths on another project's board.
  A folder no route holds goes to the default board, and a broken routes file means no routes; the command still exits 0 and prints nothing but a decision.
  The hook never waits for a file: the routes file and the token files are opened without blocking and refused unless they are plain files, so a FIFO cannot hang it (it runs on every event of a Claude session).
  The routes file says where tokens are sent, so keep it private.
- `GET /api/decisions/wait` claims decisions, so it accepts the main token in the `Authorization` header only: not a cookie (none authenticates), and not a browser session either.
  A card can hold a picture whose address is this very route, and the browser requests it when the farmer merely opens the card; the request carries no credential, and claims nothing.
- Hooks are accepted only from the folders in `SHEEPDOG_ALLOW` when it is set; anything else is dropped before it is stored.
- Secrets (tokens, passwords, keys, bearer headers) are redacted, and home, temp and root paths, the user name and the host name are rewritten, before anything is written to the database, except the text of a review card and of a reply, which is stored as written (secrets still redacted) so a command in it stays runnable; a card comes only with the main token, and the lines the board derives from it are rewritten.
- Card markdown is escaped before it is shown; links and pictures (`![alt](url)`) are made only from http and https addresses.
  Your browser loads a picture (no referrer is sent) while the card is open only when its address is on the board's own origin or a loopback host (`127.0.0.1`, `::1`, `localhost`); a picture from any other host is shown as a plain link and nothing is requested.
- The server does not run anything: it only stores events and shows them.
