# Security policy

## Reporting a vulnerability

Please report security problems privately.
Use GitHub private vulnerability reporting on this repository (Security tab, "Report a vulnerability").
Do not open a public issue for a vulnerability.
We aim to acknowledge a report within 7 days.

## In scope

- Token auth, the sign-in cookie and the canonical host check (`--canonical-url`; `internal/server`, `sheepdog.py`).
- Hook ingest and the folder allowlist (`SHEEPDOG_ALLOW`).
- Hook routing and its token files (`SHEEPDOG_ROUTES`; `internal/cli`, `sheepdog.py`).
- Redaction of secrets and the rewriting of paths and names before storage.
- The pages in `web/` (XSS, CSP, token handling).
- The CLI (`task`, `agent`, `brief`, `wait`, `done`, `archive`, `hook`, `purge`, `scrub`).

## Out of scope

- Your own deployment's token, host or network setup.
- Reports that need the access token.
- Denial of service by volume beyond the documented body and rate limits.

## Security model in short

- One bearer token (`SHEEPDOG_TOKEN`) guards every route except the public brand images and the sign-in page; the server binds to 127.0.0.1 by default.
- An optional second token (`SHEEPDOG_HOOK_TOKEN`, or `serve --hook-token`) is accepted on `POST /api/hook` only, for sessions that may report but must not decide; it must differ from the main token.
  Its holder can write events and agent rows, and create a minimal task row, from hook payloads.
  It cannot answer, claim or acknowledge a decision (a prompt hook sent with it never gets one, and never takes one from `sheepdog wait`), and it cannot call any other API: every other route answers it with 401.
- The sign-in cookie is `HttpOnly` and `SameSite=Strict`, and it is named for its instance: `board_token_<port>` (the port the server listens on), or the name given with `--cookie-name` / `SHEEPDOG_COOKIE`.
  A browser sends the cookies of a host to every port on it, so boards on one host that shared a cookie name would replace each other's sign-in; with their own names each board reads only its own.
  The name before this change, `board_token`, is still read, for one release; it is compared with this board's token like any other, so another board's cookie never signs in.
- `GET /signout` clears the board's sign-in cookie (and the old name `board_token`, which still signs in) and goes to the front page; it needs no token.
  A page that makes the browser load it can only sign the farmer out of that board (they open it again from the farm map), never in.
  A board with a home URL (one a farm runs) has a sign-in page with no token form, so nothing there asks a farmer to type or paste a token; `/?token=` and `POST /login` behave as before.
- The board's name (`--name`), home URL (`--home-url`) and canonical URL (`--canonical-url`) are operator settings, checked at start (a short name with no control characters or braces; absolute `http` or `https` URLs) and HTML-escaped wherever a page shows them.
  Both servers accept exactly the same URLs, and a URL with a non-numeric port, a `%` or a `\` before its path (`http://%41.com`, `http://evil.com\@example.com`, where a browser sees host `evil.com`) is refused.
- With `--canonical-url` a board answers only at that host and port.
  Before a sign-in, a cookie or any other work, a request with another `Host` header gets a 302 to the same path and query on the canonical URL (GET, HEAD) or a 421 (other methods), and sets no cookie.
  A browser shares cookies across the ports of one host, so a board signed in through `127.0.0.1` would hand its cookie to every page on `127.0.0.1` (a plot or a preview written by an agent could replay it).
  With the boards on `localhost` and the agent-written pages on `127.0.0.1`, those pages never see a board's cookie.
  A page on another host name that resolves to the board (the usual DNS rebinding trick) is not answered either.
  The redirect only ever points at the canonical origin, so it cannot be turned into an open redirect, and the token in a `/?token=` query travels to the same machine.
- `sheepdog hook` can send a session's hooks to the board of its folder (`SHEEPDOG_ROUTES`, a JSON file of folder, URL and token file).
  The token is read from the route's file on every hook and sent only to that route's URL, which must be `http` or `https`.
  The route whose folder is the longest that holds the session's is the route, and the only one: when it cannot be used (its token file is missing, empty, readable by group or others, not an absolute path or not a plain file, or its URL is not http or https) the hook posts nothing, silently, and never to a shorter route's board or to the default board.
  Falling back would put one project's prompts, commands and paths on another project's board.
  A folder no route holds goes to the default board, and a broken routes file means no routes; the command still exits 0 and prints nothing but a decision.
  The hook never waits for a file: the routes file and the token files are opened without blocking and refused unless they are plain files, so a FIFO cannot hang it (it runs on every event of a Claude session).
  The routes file says where tokens are sent, so keep it private.
- `GET /api/decisions/wait` claims decisions, so it accepts the main token in the `Authorization` header only; the sign-in cookie, which a browser sends with anything a page makes it load, is not enough.
- Hooks are accepted only from the folders in `SHEEPDOG_ALLOW` when it is set; anything else is dropped before it is stored.
- Secrets (tokens, passwords, keys, bearer headers) are redacted, and home, temp and root paths, the user name and the host name are rewritten, before anything is written to the database.
- Card markdown is escaped before it is shown; links and pictures (`![alt](url)`) are made only from http and https addresses.
  Your browser loads a picture (no referrer is sent) while the card is open only when its address is on the board's own origin or a loopback host (`127.0.0.1`, `::1`, `localhost`); a picture from any other host is shown as a plain link and nothing is requested.
- The server does not run anything: it only stores events and shows them.
