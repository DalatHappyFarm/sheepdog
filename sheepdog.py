#!/usr/bin/env python3
"""sheepdog: a tiny self-hosted task board for AI agent workflows. Standard library only.

  sheepdog.py serve                       run the server (needs SHEEPDOG_TOKEN, or --no-auth)
  sheepdog.py task T2 --title ... --status testing --note "..."
  sheepdog.py agent <id> --task T2 --status running|done|failed
  sheepdog.py archive T2
  sheepdog.py brief T2 --file review.md --option 'merge|Approve and merge|ships it' --primary merge [--cwd DIR]
  sheepdog.py wait [--cwd DIR]            block until the developer decides on the board, print it, exit 0
  sheepdog.py done <id>                   acknowledge a board decision
  sheepdog.py open [--print]              sign the browser in: open <SHEEPDOG_URL>/#ticket=<one-time ticket> (--print: print it)
  sheepdog.py hook                        Claude Code hook: JSON on stdin, always exits 0
"""
import argparse
import contextlib
import hashlib
import hmac
import html
import ipaddress
import json
import os
import re
import secrets
import select
import socket
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

def env(new, old, default=None):
    """SHEEPDOG_* setting; the old BOARD_* name still works while the new one is unset."""
    return os.environ.get(new) or os.environ.get(old) or default


def data_db():
    """the default database: ~/.local/share/sheepdog/board.db, or the old agent-board folder's file when only that exists."""
    new = os.path.expanduser("~/.local/share/sheepdog/board.db")
    old = os.path.expanduser("~/.local/share/agent-board/board.db")
    if not os.path.exists(new) and os.path.exists(old):
        print("sheepdog: using the old database %s; move it to %s" % (old, new), flush=True)
        return old
    os.makedirs(os.path.dirname(new), exist_ok=True)
    return new


STATUSES = ["planned", "analysing", "building", "review", "testing", "done", "blocked", "dropped"]
ENDED = ("done", "dropped")  # a task that is over: done shipped, dropped ended without shipping; neither needs you
AGENT_STATUSES = ["running", "done", "failed"]
AGENT_TOOLS = ("Agent", "Task")  # the subagent tool was called Task before it was renamed Agent
STALE_SECS = 2 * 3600
KEY_RE = re.compile(r"^[A-Za-z0-9_.-]{1,32}$")
WAITING = ["me", "agent", "qc", "po", "none"]  # who the next step waits on; '' = unset
TASK_RE = re.compile(r"^Task\s+(\d+)\b[\s:.-]*")  # the dev's rule: every agent description starts with "Task <N> ..."
MR_RE = re.compile(r"/merge_requests/(\d+)")

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks(
  key TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'planned',
  project TEXT NOT NULL DEFAULT '', branch TEXT NOT NULL DEFAULT '', worktree TEXT NOT NULL DEFAULT '',
  mr_url TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '[]', created_at INTEGER, updated_at INTEGER,
  last_event_at INTEGER, archived INTEGER NOT NULL DEFAULT 0, rev INTEGER NOT NULL DEFAULT 0,
  next TEXT NOT NULL DEFAULT '', waiting TEXT NOT NULL DEFAULT '', done_at INTEGER);
CREATE TABLE IF NOT EXISTS agents(
  id TEXT PRIMARY KEY, task_key TEXT, name TEXT NOT NULL DEFAULT '', model TEXT NOT NULL DEFAULT '',
  type TEXT NOT NULL DEFAULT '', session_id TEXT NOT NULL DEFAULT '', tool_use_id TEXT,
  status TEXT NOT NULL DEFAULT 'running', started_at INTEGER, ended_at INTEGER, last_event_at INTEGER,
  tool_uses INTEGER NOT NULL DEFAULT 0, tokens INTEGER, rev INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, session_id TEXT, cwd TEXT, project TEXT,
  task_key TEXT, agent_id TEXT, kind TEXT NOT NULL, summary TEXT NOT NULL DEFAULT '', data TEXT NOT NULL DEFAULT '{}',
  rev INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS decisions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_key TEXT NOT NULL, option_id TEXT NOT NULL DEFAULT '', label TEXT NOT NULL DEFAULT '',
  text TEXT NOT NULL DEFAULT '', cwd TEXT NOT NULL DEFAULT '', created_at INTEGER, status TEXT NOT NULL DEFAULT 'pending',
  delivered_at INTEGER, delivered_to TEXT, done_at INTEGER, rev INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS sessions(
  hash TEXT PRIMARY KEY, created_at INTEGER NOT NULL, last_used INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS decisions_status ON decisions(status);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
CREATE INDEX IF NOT EXISTS events_rev ON events(rev);
CREATE INDEX IF NOT EXISTS events_task ON events(task_key, id);
CREATE INDEX IF NOT EXISTS tasks_rev ON tasks(rev);
CREATE INDEX IF NOT EXISTS agents_rev ON agents(rev);
CREATE INDEX IF NOT EXISTS agents_tu ON agents(tool_use_id);
"""

# ---------------------------------------------------------------- redaction
_NAMES = r"(?:token|password|passwd|secret|api[_-]?key|access[_-]?key|private[_-]?key|pwd)"
_VAL = r"(\"[^\"]*\"|'[^']*'|[^\s\"']+)"
REDACTIONS = [
    (re.compile(r"(?i)(authorization[\"']?\s*[:=]\s*)(?:(?:bearer|basic|token)\s+)?[^\s\"']+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)\bbearer\s+[\w.~+/=-]{8,}"), "Bearer [REDACTED]"),
    # no leading [\w-]*: it made this pattern quadratic on a long run of word characters (3 MB of "x" froze the server for 8 s); the prefix stays outside the match
    (re.compile(r"(?i)(" + _NAMES + r"[\w-]{0,40}[\"']?\s*[=:]\s*)" + _VAL), r"\1[REDACTED]"),  # bounded: linear even on "passwordpassword..."
    (re.compile(r"(?i)(--[\w-]{0,40}" + _NAMES + r"[\w-]{0,40}\s+)" + _VAL), r"\1[REDACTED]"),
    (re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"), "[REDACTED]"),
    (re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|glpat-[\w-]{10,}|xox[baprs]-[\w-]{10,})"), "[REDACTED]"),
    (re.compile(r"\beyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]*"), "[REDACTED]"),
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]{0,20}://[^\s:/@]+:)[^\s@/]+@"), r"\1[REDACTED]@"),
]


def redact(s):
    s = str(s)
    for rx, rep in REDACTIONS:
        s = rx.sub(rep, s)
    return s


def clip(s, n=200):
    """Redact on the full text first, then cut, so a secret is never half-kept."""
    s = redact(s).replace("\n", " ")
    return s if len(s) <= n else s[: n - 1] + "..."


OPT_ID_RE = re.compile(r"^[a-z0-9-]{1,32}$")


def under(path, base):
    """path equals base or is inside it."""
    base = base.rstrip("/")
    if base.endswith(":"):  # a rewritten root itself ("alpha:"): its children are "alpha:sub"
        return path.startswith(base)
    return path == base or path.startswith(base + "/")


# ---------------------------------------------------------------- privacy: paths and names are rewritten before anything is stored
_NAMECH = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-")  # the characters of a path component
_WORDCH = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")  # the characters of a standalone token
_PATHEND = frozenset(" \t\r\n\"'`<>|;&,()[]{}:*?=\\")  # the characters that end a path in free text
_SKIP_TOKENS = frozenset(("user", "host", "tmp", "root", "localhost"))
# account names that identify nobody (and are ordinary words in paths): the user-name rule skips them; their home paths are still rewritten
_GENERIC_USERS = frozenset(("admin", "administrator", "root", "user", "ubuntu", "debian", "ec2-user", "centos", "fedora", "dev", "developer", "runner", "git",
                            "www-data", "node", "app", "vagrant", "pi", "guest", "test"))
_LOWER = {c: c + 32 for c in range(65, 91)}


def _lower(s):
    return s.translate(_LOWER)  # ASCII only: other characters keep their length and place


def _valid_token(t):
    return len(t) >= 3 and _lower(t) not in _SKIP_TOKENS and all(c in _NAMECH for c in t)


class Scrubber:
    """Rewrites every string that can carry a path or a name. Rules, in order: (a) a path under an allowed root -> <rootname>:<relative>
    (the root itself: <rootname>:); (b) the home directory (also /Users/<user>, /home/<user>, the real path of $HOME) -> ~, the rest
    kept; (c) temp dirs (/tmp, /private/tmp, /var/folders/..., $TMPDIR) -> <tmp>/<base name of the rest>; (d) the login user name and
    the host name as standalone tokens -> <user> / <host>. The Go server has the same rules (contract/rewrite-cases.json)."""

    def __init__(self, roots=(), home=None, user=None, host=None, tmpdir=None):
        self.roots = []
        for r in roots:
            r = r.rstrip("/")
            if len(r) > 1 and r.rsplit("/", 1)[1]:
                self.roots.append((r, r.rsplit("/", 1)[1]))
        self.roots.sort(key=lambda x: -len(x[0]))  # stable: longest first
        self.homes, self.tmps, self.tokens = [], [], []

        def add(lst, p):
            p = p.rstrip("/")
            if len(p) > 1 and p[0] == "/" and p not in lst:
                lst.append(p)
        if home:
            add(self.homes, home)
            add(self.homes, os.path.realpath(home))
        if user and all(c in _NAMECH for c in user):
            add(self.homes, "/Users/" + user)
            add(self.homes, "/home/" + user)
            if _valid_token(user) and _lower(user) not in _GENERIC_USERS:
                self.tokens.append((user, "<user>"))
        for h in ((host or ""), (host or "").split(".", 1)[0]):
            if _valid_token(h):
                self.tokens.append((h, "<host>"))
        add(self.tmps, "/private/tmp")
        add(self.tmps, "/tmp")
        if tmpdir:
            add(self.tmps, tmpdir)
            add(self.tmps, os.path.realpath(tmpdir))
        self.homes.sort(key=lambda x: -len(x))
        self.tmps.sort(key=lambda x: -len(x))
        self.tokens.sort(key=lambda x: -len(x[0]))
        enc = lambda p: p.replace("/", "-").replace(".", "-")  # how Claude Code names a folder in its own paths
        self.enc_roots = [(enc(path), name) for path, name in self.roots]
        self.enc_homes = [enc(h) for h in self.homes]

    @classmethod
    def from_env(cls, roots=()):
        home = os.environ.get("HOME") or os.path.expanduser("~")
        user = os.environ.get("USER") or os.environ.get("LOGNAME")
        if not user:
            try:
                import getpass
                user = getpass.getuser()
            except Exception:  # noqa: BLE001
                user = ""
        host = os.environ.get("SHEEPDOG_HOSTNAME")
        if not host:
            import socket
            host = socket.gethostname()
        return cls(roots, home, user, host, os.environ.get("TMPDIR"))

    @staticmethod
    def _left_ok(s, i):
        """a home, temp or root path may only start at a real path start: the beginning, whitespace, a quote, or one of > = ( [ { , ; | & :
        (also a URL's "file:///" and the JSON escapes \\n \\r \\t of stored JSON text). Never after a word character or - _ . ~ /, nor right
        after <user>, <host> or <tmp>, so "src/tmp", "~/tmp" and "org-<user>/tmp" are not paths to rewrite, and rewriting stays idempotent."""
        if i == 0:
            return True
        p = s[i - 1]
        if p == ">":  # after a tag or a redirect, but not right after one of our own placeholders (the end of a name, not a path start)
            return not (s.endswith("<tmp>", 0, i) or s.endswith("<user>", 0, i) or s.endswith("<host>", 0, i))
        if p in " \t\r\n\"'`=([{,;|&:":
            return True
        if p == "/" and i >= 3 and s[i - 2] == "/" and s[i - 3] == ":":  # file:///tmp/x
            return True
        return p in "nrt" and i >= 2 and s[i - 2] == "\\"

    @staticmethod
    def _right_ok(s, end):
        return end >= len(s) or s[end] == "/" or s[end] not in _NAMECH

    @staticmethod
    def _var_folders(s, i):
        """/var/folders/<a>/<b>[/<one char>] (also behind /private) at i: the end of that prefix, or -1."""
        for pre in ("/private/var/folders/", "/var/folders/"):
            if s.startswith(pre, i):
                i += len(pre)
                break
        else:
            return -1

        def comp(i):
            j = i
            while j < len(s) and s[j] in _NAMECH:
                j += 1
            return j
        j = comp(i)
        if j == i or j >= len(s) or s[j] != "/":
            return -1
        i = j + 1
        j = comp(i)
        if j == i:
            return -1
        i = j
        if i + 2 <= len(s) and s[i] == "/" and s[i + 1] in _NAMECH and (i + 2 == len(s) or s[i + 2] not in _NAMECH) and s[i + 1] not in ".-":
            i += 2  # the single-character level (T, C, 0) that holds the temp files
        return i

    def _match(self, s, i):
        """the path rules at s[i] (a slash): (end, replacement, swallow a following slash) or None."""
        for path, name in self.roots:
            if s.startswith(path, i) and self._right_ok(s, i + len(path)):
                return i + len(path), name + ":", True
        for h in self.homes:
            if s.startswith(h, i) and self._right_ok(s, i + len(h)):
                return i + len(h), "~", False
        tmp_end = self._var_folders(s, i)
        for t in self.tmps:
            if s.startswith(t, i) and i + len(t) > tmp_end:
                tmp_end = i + len(t)
        if tmp_end >= 0 and self._right_ok(s, tmp_end):
            if tmp_end < len(s) and s[tmp_end] == "/":  # keep only the base name of what follows
                j = tmp_end + 1
                while j < len(s) and s[j] not in _PATHEND:
                    j += 1
                base = s[tmp_end + 1:j].rsplit("/", 1)[-1]
                if self.enc_roots or self.enc_homes:
                    base = self._paths(base)  # a clipped dash-encoded folder name can be what is left of the path
                return j, "<tmp>/" + base, False
            return tmp_end, "<tmp>", False
        return None

    def _match_enc(self, s, i):
        """the dash-encoded rules at s[i] (a "-"): an encoded root becomes <rootname>:, an encoded home ~, the rest kept. It starts at a path
        start or right after a "/" and ends at "-", "/" or any other non-name character (so -Users-jdoe2 is not -Users-jdoe)."""
        if not (self._left_ok(s, i) or s[i - 1] == "/"):
            return None

        def right(end):
            return end >= len(s) or s[end] == "-" or s[end] not in _NAMECH
        for path, name in self.enc_roots:
            if s.startswith(path, i) and right(i + len(path)):
                return i + len(path), name + ":"
        for h in self.enc_homes:
            if s.startswith(h, i) and right(i + len(h)):
                return i + len(h), "~"
        return None

    def _paths(self, s):
        out, last, i = [], 0, 0
        enc = bool(self.enc_roots or self.enc_homes)
        while True:
            k = s.find("/", i)
            if enc:
                k2 = s.find("-", i)
                if k2 >= 0 and (k < 0 or k2 < k):
                    k = k2
            if k < 0:
                break
            i = k
            if s[i] == "-":
                m = self._match_enc(s, i)
                if m is None:
                    i += 1
                    continue
                out.append(s[last:i])
                out.append(m[1])
                last = i = m[0]
                continue
            if not self._left_ok(s, i):
                i += 1
                continue
            m = self._match(s, i)
            if m is None:
                i += 1
                continue
            end, rep, swallow = m
            out.append(s[last:i])
            out.append(rep)
            if swallow and end < len(s) and s[end] == "/":
                end += 1
            last = i = end
        if last == 0:
            return s
        out.append(s[last:])
        return "".join(out)

    @staticmethod
    def _token(s, tok, rep):
        if len(s) < len(tok):
            return s
        low, t = _lower(s), _lower(tok)
        out, last, i = [], 0, 0
        while True:
            j = low.find(t, i)
            if j < 0:
                break
            e = j + len(t)
            if (j == 0 or s[j - 1] not in _WORDCH) and (e >= len(s) or s[e] not in _WORDCH):
                out.append(s[last:j])
                out.append(rep)
                last = i = e
            else:
                i = j + 1
        if last == 0:
            return s
        out.append(s[last:])
        return "".join(out)

    def _names(self, s):
        for tok, rep in self.tokens:
            s = self._token(s, tok, rep)
        return s

    def text(self, s):
        """paths and names in free text."""
        return self._names(self._paths(s))

    def cwd(self, raw):
        """a folder: symlinks resolved first, so a brief's folder and a hook's folder end up in the same form and delivery still matches by prefix."""
        if not raw.startswith("/"):
            return self.text(raw)
        real = os.path.realpath(raw)
        for path, name in self.roots:
            if under(real, path):
                return self._names(name + ":" + real[len(path):].lstrip("/"))
        return self.text(real)

    _IDENT = frozenset(("hook_event_name", "tool_name", "session_id", "tool_use_id", "agent_id", "notification_type"))

    def _value(self, v):
        if isinstance(v, str):
            return self.text(v)
        if isinstance(v, list):
            return [self._value(x) for x in v]
        if isinstance(v, dict):
            return {k: self._value(x) for k, x in v.items()}
        return v

    def payload(self, p):
        """a copy of a hook payload with every string rewritten (not the identifiers); the top-level cwd goes through cwd()."""
        out = {}
        for k, v in p.items():
            if k in self._IDENT:
                out[k] = v
            elif k == "cwd" and isinstance(v, str):
                out[k] = self.cwd(v)[:500]
            else:
                out[k] = self._value(v)
        return out


def base_of(cwd):
    """the project name for a stored folder: its last component ("alpha:" is the root itself, named alpha)."""
    c = cwd.rstrip("/")
    if c.endswith(":"):
        return c[:-1].rsplit("/", 1)[-1]
    return c[max(c.rfind("/"), c.rfind(":")) + 1:]


def parse_allow(value, extra=()):
    """the hook allowlist: folder roots from SHEEPDOG_ALLOW (separated by os.pathsep) plus --allow flags, ~ expanded, symlinks resolved."""
    parts = (value or "").split(os.pathsep) + list(extra or [])
    return [os.path.realpath(os.path.expanduser(x)) for x in (p.strip() for p in parts) if x]


def allowed(roots, cwd):
    """a hook from this folder is accepted: no allowlist, no cwd at all, or the real cwd is a root or inside one (never by base name)."""
    if not roots or not cwd:
        return True
    return cwd.startswith("/") and any(under(os.path.realpath(cwd), r) for r in roots)


def decision_block(d):
    """the text a Claude session sees for one decision (same for `wait` and the hook)."""
    return "\n".join(["BOARD DECISION #%d %s: %s" % (d["id"], d["task_key"], d["label"])] + ([d["text"]] if d["text"] else []) +
                     ["(ack: sheepdog.py done %d)" % d["id"]])


def parse_options(opts, primary=None):
    """CLI --option 'id|Label|hint' (hint optional) -> the brief_options list."""
    out = []
    for o in opts or []:
        parts = (o.split("|", 2) + ["", ""])[:3]
        out.append({"id": parts[0].strip(), "label": parts[1].strip(), "hint": parts[2].strip(), "primary": parts[0].strip() == primary})
    if primary and not any(o["primary"] for o in out):
        raise ValueError("--primary %s is not one of the options" % primary)
    return out


BODY_MAX, HOOK_MAX, WAIT_MAX = 1 << 20, 8 << 20, 55  # request body caps (a failed Write can carry a whole file) and the longest long-poll
# The router: (method, path regex, handler Handler.r_<name>, what it does). /architecture is generated from this table.
ROUTES = [
    ("GET", r"/", "page", "the board page: the same for everyone, it holds no board data (the page signs in by itself)"),
    ("GET", r"/architecture", "arch", "this page (public: routes, tables and numbers, no board data)"),
    ("GET", r"/api/state", "state", "tasks, agents and events changed since ?since=rev; the page polls it every 3 s"),
    ("GET", r"/api/standup", "standup", "plain-text standup (Copy standup)"),
    ("GET", r"/api/task/(?P<key>[^/]+)/events", "events", "one task's timeline events"),
    ("GET", r"/api/decisions/wait", "wait", "long-poll (up to 55 s) for decisions under ?cwd=; claims each exactly once; the main token only, as a header"),
    ("POST", r"/api/hook", "hook", "the raw Claude Code hook payload; empty reply, or the hook JSON when decisions wait"),
    ("POST", r"/api/task", "task", "create or update a task"),
    ("POST", r"/api/task/(?P<key>[^/]+)/brief", "brief", "post a review card (markdown + option buttons)"),
    ("POST", r"/api/task/(?P<key>[^/]+)/decision", "decision", "the developer's answer: option, reply or approve (a reply needs no card)"),
    ("POST", r"/api/decision/(?P<id>\d+)/done", "done", "Claude acknowledges a decision"),
    ("POST", r"/api/agent", "agent", "create or update an agent row"),
    ("POST", r"/api/archive", "archive", "hide a task from the board"),
    ("POST", r"/api/tickets", "tickets", "main token only: a one-time ticket (60 s) that signs a browser in"),
    ("POST", r"/api/session", "session", "a ticket or the main token, for a browser session; wrong tokens are throttled"),
    ("POST", r"/api/logout", "logout", "a browser session: ends it"),
    ("POST", r"/api/sessions/revoke", "revoke", "main token only: ends every browser session"),
    ("GET", r"/brand/(?P<name>[^/]+)", "brand", "the four brand PNGs (fixed list, no sign-in: the sign-in view uses them)"),
    ("GET", r"/signout", "signout", "an old link: goes to the front page (the page signs out by itself)"),
]
# the routes the page calls: a browser session is good on these and on no other, so a stolen session cannot report through the hook route (a UserPromptSubmit claims pending decisions)
# or touch an agent, a brief or a credential; the main token is good everywhere
SESSION_ROUTES = ("state", "standup", "events", "task", "decision", "archive", "logout")
HOOK_EVENTS = {  # the hook events DB.ingest handles; a test keeps this in step with the code
    "SessionStart": "logged", "SessionEnd": "logged", "Stop": "turn finished, logged", "Notification": "logged",
    "UserPromptSubmit": "logged; also hands over waiting decisions for the prompt's folder (not to the hook-only token)",
    "SubagentStart": "agent starts, or is resumed (status running)", "SubagentStop": "agent done",
    "PreToolUse": "Agent spawns an agent row; SendMessage re-links a resumed agent; other tools ignored",
    "PostToolUse": "agent finished, or an ordinary tool counted and logged (SHEEPDOG_TOOL_EVENTS=0 skips it)",
    "PostToolUseFailure": "failed command: command, last 40 output lines (redacted), exit code, duration",
}
WEB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")  # the page files shared with the Go server; see web/README.md


def web(name):
    with open(os.path.join(WEB, name), encoding="utf-8", newline="") as f:
        return f.read()


def fill(tpl, **vals):
    """replace each {{NAME}} that is a key of vals, in one pass (inserted text is never rescanned); any other {{...}} stays as is."""
    return re.sub(r"\{\{(%s)\}\}" % "|".join(vals), lambda m: vals[m.group(1)], tpl)


THEME_JS = web("theme.js")  # the stored System/Light/Dark choice, applied before first paint; every page wraps it in <script>
ARCH_DIAGRAM = web("arch-diagram.html")
ARCH_TPL = web("arch.html").replace("\n", "")  # arch.html: its newlines are formatting only, not part of the page
BASE_CSS = web("base.css")  # the board's own tokens and base type, shared by the board and architecture pages
BOARD_TPL, SIGNIN_FORM_TPL, SIGNIN_FARM_TPL = web("board.html"), web("signin-form.html"), web("signin-farm.html")


_URL_RE = re.compile(r"(?i:https?)://(?:([A-Za-z0-9\-._:~!$&'()*+,;=@]*)@)?([^/?#@]*)(/[^?#]*)?(?:\?[^#]*)?(?:#(.*))?")  # scheme://[user@]host[:port][/path][?query][#fragment]
_HOST_RE = re.compile(r"(?:\[([^\]%]*)\]|([A-Za-z0-9\-._~!$&'()*+,;=<>\]\"\u0080-\U0010ffff]+))(?::([0-9]*))?")  # a name, or an IPv6 address in brackets, then an optional :port


def is_http_url(u):
    """an absolute http or https URL with a host, at most 2048 characters, no spaces or control characters. The part before the path is held to what Go's url.Parse takes
    (user and host characters, a port of digits, an IPv6 address in brackets) and may have no %: a % can hide a character from a check, and a \\ is a / to a browser.
    The Go server's IsHTTPURL accepts exactly the same URLs; contract/board-cases.json holds the cases both read."""
    if len(u) > 2048 or re.search(r"[\x00-\x20\x7f]", u):
        return False
    m = _URL_RE.fullmatch(u)
    host = m and _HOST_RE.fullmatch(m.group(2))
    if not host or re.search(r"%(?![0-9A-Fa-f]{2})", (m.group(3) or "") + "#" + (m.group(4) or "")):  # a bad %-escape in the path or fragment (the query is not checked, like Go's)
        return False
    try:
        return host.group(1) is None or isinstance(ipaddress.ip_address(host.group(1)), ipaddress.IPv6Address)
    except ValueError:
        return False


def canon_of(url):
    """(origin, the Host header values that mean the canonical host) of a canonical URL: scheme, host and port count, a path, a query or a user name in it do not.
    None when it is not an http or https URL with a port in range."""
    m = is_http_url(url) and _URL_RE.fullmatch(url)
    host = m and _HOST_RE.fullmatch(m.group(2))
    if not host:
        return None
    scheme = url[:url.index(":")].lower()
    name = ("[%s]" % host.group(1) if host.group(1) is not None else host.group(2)).lower()
    default = 80 if scheme == "http" else 443
    port = int(host.group(3) or default)
    if not 1 <= port <= 65535:
        return None
    return "%s://%s%s" % (scheme, name, "" if port == default else ":%d" % port), {"%s:%d" % (name, port)} | ({name} if port == default else set())  # a browser leaves the default port out of the Host header


DEFAULT_SESSION, SESSION_MAX_SECS, MAX_TICKETS = "720h", 87600 * 3600, 1000  # the session idle time and lifetime unless set, their upper limit (ten years, in seconds), and how many tickets may be outstanding


def parse_duration(s):
    """a session idle time or lifetime in seconds: whole hours, minutes and seconds written as in a Go duration ("720h", "90m", "1h30m"), from 1 s to ten years; None for anything else."""
    s = s or DEFAULT_SESSION
    if len(s) > 64 or not re.fullmatch(r"(?:[0-9]+[hms])+", s):
        return None
    secs = sum(int(n) * {"h": 3600, "m": 60, "s": 1}[u] for n, u in re.findall(r"([0-9]+)([hms])", s))
    return secs if 1 <= secs <= SESSION_MAX_SECS else None


def check_board(name, home_url, cookie, canonical, session_idle="", session_max=""):
    """the board's name, home URL, sign-in cookie name, canonical URL, session idle time and session lifetime, trimmed and validated; "" means not set. ValueError says what is wrong."""
    name, home_url, cookie, canonical, session_idle, session_max = ((x or "").strip(" \t\r\n") for x in (name, home_url, cookie, canonical, session_idle, session_max))
    if name and not re.fullmatch(r"[^\x00-\x1f\x7f-\x9f{}\ud800-\udfff]{1,64}", name):  # braces: a name must never look like a placeholder to a fill
        raise ValueError("the board name (--name or SHEEPDOG_NAME) must be 1 to 64 characters, with no control characters or braces")
    if home_url and not is_http_url(home_url):
        raise ValueError("the home URL (--home-url or SHEEPDOG_HOME_URL) must be an absolute http or https URL")
    if cookie and not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", cookie):
        raise ValueError("the cookie name (--cookie-name or SHEEPDOG_COOKIE) must be 1 to 64 letters, digits, - . or _")
    if canonical and not canon_of(canonical):
        raise ValueError("the canonical URL (--canonical-url or SHEEPDOG_CANONICAL_URL) must be an absolute http or https URL")
    for what, v in (("the session idle time (--session-idle or SHEEPDOG_SESSION_IDLE)", session_idle), ("the session lifetime (--session-max or SHEEPDOG_SESSION_MAX)", session_max)):
        if v and parse_duration(v) is None:
            raise ValueError(what + " must be whole hours, minutes and seconds, such as 720h, 90m or 1h30m (1s to 87600h)")
    return name, home_url, cookie, canonical, session_idle, session_max


def cookie_name(port):
    """the name the sign-in cookie of the board on this port had before D30 (browsers share cookies across ports, so each board had a name of its own): the board deletes it when a browser still brings it."""
    return "board_token_%d" % port


def brand(name="", home_url="", signout=False):
    """TITLE, BOARD and HOME of web/board.html (web/README.md). With no name and no home URL they are the plain sheepdog page. HOME is the links under the name: All boards (a board a farm
    runs) and Sign out (a board that asks for a token)."""
    e = lambda s: html.escape(s, quote=True)
    links = ('<a href="%s">All boards</a>' % e(home_url) if home_url else "") + ("<a href=/signout id=so>Sign out</a>" if signout else "")
    return {"TITLE": e(name) + " - sheepdog" if name else "sheepdog", "BOARD": e(name) if name else "sheepdog", "HOME": "<div class=hl>%s</div>" % links if links else ""}


def board_page(name="", home_url="", signout=False):
    """the page every browser gets, signed in or not (it holds no board data). A board a farm runs (it has a home URL) is opened from the farm map, so its sign-in view says so instead of asking for a token."""
    signin = fill(SIGNIN_FARM_TPL, HOME_URL=html.escape(home_url, quote=True)) if home_url else SIGNIN_FORM_TPL
    return fill(BOARD_TPL, THEME_JS=THEME_JS, BASE_CSS=BASE_CSS, SIGNIN=signin, **brand(name, home_url, signout))


BRAND = {"icon-126.png", "icon-64.png", "favicon-32.png", "hero.png"}
TEXT_MAX = 20000  # briefs, notes and replies; a reply over it is refused, never cut


def hook_json(decisions):
    """the exact JSON Claude Code reads from a UserPromptSubmit hook (curl prints the reply body verbatim)."""
    return json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                              "additionalContext": "Board decisions waiting for you:\n\n" + "\n\n".join(map(decision_block, decisions))}})


def arch_page(db, page=None):
    """GET /architecture: a hand-written diagram and prose, plus parts generated from ROUTES, the live tables and HOOK_EVENTS. `page` is the board page the server serves."""
    page = page or PAGE
    e = html.escape
    show = lambda rx: re.sub(r"\(\?P<(\w+)>[^)]*\)", r"<\1>", rx)
    routes = "".join("<tr><td>%s</td><td><code>%s</code></td><td>%s</td></tr>" % (m, e(show(rx)), e(doc)) for m, rx, _n, doc in ROUTES)
    with db.lock:
        tabs = [r["name"] for r in db.q("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        tables = "".join("<tr><td><code>%s</code></td><td>%s</td></tr>" % (t, e(", ".join(c["name"] for c in db.q("PRAGMA table_info(%s)" % t)))) for t in tabs)
    events = "".join("<tr><td><code>%s</code></td><td>%s</td></tr>" % (k, e(v)) for k, v in HOOK_EVENTS.items())
    poll = (re.search(r"setTimeout\(loop,(\d+)\)", page) or [0, 0])[1]
    nums = ["board page %.1f KB of the 90 KB budget" % (len(page.encode()) / 1000), "page polls /api/state every %g s" % (int(poll) / 1000),
            "board state: cached per revision, rebuilt after a write or after 2 s",
            "hook: curl gives up after 2 s (sheepdog hook: 1 s); the reply is empty unless decisions wait",
            "request bodies: JSON only (415 otherwise), %d MB on /api/hook, %d MB elsewhere" % (HOOK_MAX >> 20, BODY_MAX >> 20), "long-poll: at most %d s per call" % WAIT_MAX,
            "an agent silent for %d h shows as stale; events are pruned after 30 days" % (STALE_SECS // 3600)]
    return fill(ARCH_TPL, THEME_JS=THEME_JS, BASE_CSS=BASE_CSS, DIAGRAM=ARCH_DIAGRAM, NUMBERS="".join("<li>%s</li>" % e(n) for n in nums),
                ROUTES=routes, TABLES=tables, EVENTS=events)


def _int(x):
    try:
        return int(x)
    except (TypeError, ValueError):
        return None


def fail_data(ti, p):
    """What the failed-command drawer shows: redacted command, last 40 output lines (<= 8 KB, each redacted), exit code, duration."""
    tr = p.get("tool_response")
    parts = [p.get("error")] + ([tr.get(k) for k in ("stderr", "stdout", "output")] if isinstance(tr, dict) else [tr])
    text = "\n".join(str(x) for x in parts if x)[-65536:]
    out = "\n".join(redact(ln) for ln in text.splitlines()[-40:])[-8192:]
    m = re.match(r"\s*Exit code (\d+)", str(p.get("error") or ""))
    ex = _int(p.get("exit_code")) if p.get("exit_code") is not None else _int(tr.get("exit_code")) if isinstance(tr, dict) else None
    return {"cmd": redact(str(ti.get("command") or ""))[:2048] or None, "out": out or None,
            "exit": ex if ex is not None else int(m.group(1)) if m else None, "dur_ms": _int(p.get("duration_ms"))}


# ---------------------------------------------------------------- database
class DB:
    # ponytail: one connection + one global lock; fine for a single-user board, add a pool if it ever matters
    def __init__(self, path):
        self.c = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.c.row_factory = sqlite3.Row
        self.c.execute("PRAGMA journal_mode=WAL")
        self.c.execute("PRAGMA synchronous=NORMAL")
        self.c.executescript(SCHEMA)
        have = {r["name"] for r in self.q("PRAGMA table_info(tasks)")}
        for col, typ in (("next", "TEXT NOT NULL DEFAULT ''"), ("waiting", "TEXT NOT NULL DEFAULT ''"), ("done_at", "INTEGER"),
                         ("brief", "TEXT NOT NULL DEFAULT ''"), ("brief_options", "TEXT NOT NULL DEFAULT '[]'"), ("brief_at", "INTEGER"),
                         ("brief_cwd", "TEXT NOT NULL DEFAULT ''"), ("parent", "TEXT"), ("task_cwd", "TEXT")):
            if col not in have:  # old DB: add the column, backfill done_at from the last update
                self.c.execute("ALTER TABLE tasks ADD COLUMN %s %s" % (col, typ))
                if col == "done_at":
                    self.c.execute("UPDATE tasks SET done_at=updated_at WHERE status IN ('done','dropped')")
        self.c.execute("CREATE INDEX IF NOT EXISTS tasks_parent ON tasks(parent)")  # after the loop: an old DB gets the column first
        self.lock = threading.RLock()
        self.scrub = Scrubber.from_env()  # rewrites paths and names before anything is stored
        self.allow = []  # hook allowlist (real folder roots); empty = every folder
        self.wait_seen = {}  # cwd -> last time a `sheepdog.py wait` long-poll for it was alive
        self.rev =max(self.q1("SELECT COALESCE(MAX(rev),0) m FROM " + t)["m"] for t in ("tasks", "agents", "events"))

    def close(self):
        with self.lock:
            self.c.close()

    def q(self, sql, a=()):
        return [dict(r) for r in self.c.execute(sql, a)]

    def q1(self, sql, a=()):
        r = self.q(sql, a)
        return r[0] if r else None

    @contextlib.contextmanager
    def tx(self):
        with self.lock:
            self.c.execute("BEGIN")
            try:
                yield
            except BaseException:
                self.c.execute("ROLLBACK")
                raise
            self.c.execute("COMMIT")

    def bump(self):
        self.rev += 1
        return self.rev

    # -- helpers
    def event(self, kind, summary, task=None, sid="", cwd="", project="", agent=None, data=None, ts=None):
        ts = ts or int(time.time())
        r = self.bump()
        self.c.execute(
            "INSERT INTO events(ts,session_id,cwd,project,task_key,agent_id,kind,summary,data,rev) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (ts, sid, cwd, project, task, agent, kind, summary, json.dumps(data or {}, separators=(",", ":")), r))
        if task:
            self.c.execute("UPDATE tasks SET last_event_at=?, rev=? WHERE key=?", (ts, r, task))

    def link(self, cwd, agent_id=None):
        """task key for an event: the agent's task, else the longest worktree prefix of cwd, else a unique project name in cwd."""
        if agent_id:
            a = self.q1("SELECT task_key FROM agents WHERE id=?", (agent_id,))
            if a and a["task_key"]:
                return a["task_key"]
        if not cwd:
            return None
        best = None
        for t in self.q("SELECT key,worktree FROM tasks WHERE archived=0"):
            w = t["worktree"].rstrip("/")
            if w and under(cwd, w) and (best is None or len(w) > len(best[0])):
                best = (w, t["key"])
        return best[1] if best else None  # no guessing by project name: it linked every agent to the wrong task

    def desc_task(self, desc, now):
        """task key from an agent description "Task <N> title"; creates a minimal task row if it is new."""
        m = TASK_RE.match(desc or "")
        if not m:
            return None
        key = "T" + m.group(1)
        if not self.q1("SELECT 1 x FROM tasks WHERE key=?", (key,)):
            self.c.execute("INSERT INTO tasks(key,title,status,notes,created_at,updated_at,rev) VALUES(?,?,?,?,?,?,?)",
                           (key, clip(desc[m.end():].strip(), 200) or key, "building", "[]", now, now, self.bump()))
        return key

    def project_of(self, task, cwd):
        t = self.q1("SELECT project FROM tasks WHERE key=?", (task,)) if task else None
        return (t["project"] if t and t["project"] else base_of(cwd)) if (t or cwd) else ""

    # -- tasks
    def task_out(self, t):
        t.pop("task_cwd", None)  # delivery plumbing, not part of the task the API shows
        t["notes"] = json.loads(t["notes"] or "[]")
        t["brief_options"] = json.loads(t.get("brief_options") or "[]")
        with self.lock:  # the developer's latest answer, so the page can say pending / delivered / done
            t["decision"] = self.q1("SELECT id,option_id,label,text,status,created_at,delivered_at,done_at FROM decisions WHERE task_key=?"
                                    " ORDER BY id DESC LIMIT 1", (t["key"],))
        # A done task never needs you, whatever "waiting" was left at.
        t["end_at"] = (t["done_at"] or t["updated_at"]) if t["status"] in ENDED else None  # total = end_at - created_at; null while running
        t["needs_you"] = t["status"] not in ENDED and (
            t["waiting"] == "me" or (not t["waiting"] and t["status"] in ("review", "testing")))
        with self.lock:  # sub-task derivations: a child knows its parent, a parent rolls its children up
            pt = self.q1("SELECT title FROM tasks WHERE key=?", (t["parent"],)) if t.get("parent") else None
            kids = self.q("SELECT key,status,waiting,created_at,done_at,updated_at FROM tasks WHERE parent=? AND archived=0 ORDER BY created_at,key", (t["key"],))
        t["parent_title"] = pt["title"] if pt else ("" if t.get("parent") else None)
        t["children"], t["progress"] = [k["key"] for k in kids], None
        if kids:
            self.rollup(t, kids)
        return t

    def rollup(self, t, kids):
        """a parent has no status of its own: it is derived from its sub-tasks (all over and one done -> done; all dropped -> dropped; any blocked -> blocked; any
        review/testing -> review; any building/analysing -> building; else planned). It needs you when any child does."""
        st = [k["status"] for k in kids]
        by = {s: st.count(s) for s in STATUSES if s in st}
        t["status"] = ("done" if by.get("done", 0) + by.get("dropped", 0) == len(st) and "done" in by else "dropped" if by.get("dropped") == len(st)
                       else "blocked" if "blocked" in by else "review" if "review" in by or "testing" in by
                       else "building" if "building" in by or "analysing" in by else "planned")
        t["progress"] = {"total": len(st), "by_status": by, "done": by.get("done", 0)}
        t["needs_you"] = any(k["status"] not in ENDED and (k["waiting"] == "me" or (not k["waiting"] and k["status"] in ("review", "testing"))) for k in kids)
        t["created_at"] = min([k["created_at"] for k in kids if k["created_at"]] or [t["created_at"]])  # started = the earliest child
        t["end_at"] = max(k["done_at"] or k["updated_at"] or 0 for k in kids) if t["status"] in ENDED else None  # total runs until the last child is over

    def get_task(self, key):
        t = self.q1("SELECT * FROM tasks WHERE key=?", (key,))
        return self.task_out(t) if t else None

    def task_upsert(self, d):
        key = str(d.get("key") or "")
        if not KEY_RE.match(key):
            raise ValueError("bad task key (use letters, digits, _ . -)")
        f = {}
        for k in ("title", "project", "branch", "worktree", "mr_url", "next"):
            if d.get(k) is not None:
                # nothing that names the person or the machine is stored: rewrite first, cut after, so a path is never cut where the rules cannot see it
                f[k] = str(d[k]) if k == "worktree" else self.scrub.text(str(d[k]))[:500]  # the worktree is checked raw, then rewritten and cut below
        if "next" in f:
            f["next"] = redact(f["next"])
        if d.get("waiting") is not None:
            if d["waiting"] not in WAITING + [""]:
                raise ValueError("waiting must be one of " + ", ".join(WAITING))
            f["waiting"] = d["waiting"]
        if f.get("worktree") and not f["worktree"].startswith("/"):
            raise ValueError("worktree must be an absolute path")
        if f.get("mr_url") and not re.match(r"^https?://", f["mr_url"]):
            raise ValueError("mr_url must be http(s)")
        if f.get("worktree"):
            f["worktree"] = self.scrub.cwd(f["worktree"])[:500]
        if d.get("cwd") and str(d["cwd"]).startswith("/"):  # where the caller works: never overwritten by an empty or relative value
            f["task_cwd"] = self.scrub.cwd(str(d["cwd"]))[:500]
        status = d.get("status")
        status = "building" if status == "running" else status  # alias
        if status is not None and status not in STATUSES:
            raise ValueError("status must be one of " + ", ".join(STATUSES))
        note = d.get("note")
        now = int(time.time())
        with self.tx():
            row = self.get_task(key)
            newp = oldp = None
            if d.get("parent") is not None:  # "" clears it
                newp = str(d["parent"]).strip()
                oldp = row["parent"] if row else None
                if newp:
                    prow = self.q1("SELECT parent FROM tasks WHERE key=? AND archived=0", (newp,))
                    if newp == key:
                        raise ValueError("a task cannot be its own parent")
                    if not prow:
                        raise ValueError("no such parent task " + newp)
                    if prow["parent"]:
                        raise ValueError("one level only: %s is itself a sub-task" % newp)
                    if self.q1("SELECT 1 x FROM tasks WHERE parent=? AND archived=0 LIMIT 1", (key,)):
                        raise ValueError("a task with sub-tasks cannot become a sub-task")
                f["parent"] = newp or None
            r = self.bump()
            if row is None:
                f.setdefault("title", key)
                f.update(status=status or "planned", done_at=now if status in ENDED else None, notes="[]", created_at=now, updated_at=now, archived=0, rev=r, key=key)
                self.c.execute("INSERT INTO tasks(%s) VALUES(%s)" % (",".join(f), ",".join("?" * len(f))), list(f.values()))
                self.event("status", "%s created (%s): %s" % (key, f["status"], f["title"]), task=key, ts=now)
            else:
                if status and status != row["status"]:
                    f.update(status=status, done_at=now if status in ENDED else None)
                    self.event("status", "%s: %s -> %s" % (key, row["status"], status), task=key, ts=now)
                if f:
                    f.update(updated_at=now, rev=r)
                    self.c.execute("UPDATE tasks SET %s WHERE key=?" % ",".join(k + "=?" for k in f), list(f.values()) + [key])
            for pk in {newp, oldp} - {None, ""}:  # both parents re-send their roll-up
                self.c.execute("UPDATE tasks SET rev=? WHERE key=?", (self.bump(), pk))
            if note:
                self.add_note(key, str(note), now)
        return self.get_task(key)

    def add_note(self, key, text, now):
        text = redact(self.scrub.text(text))[:TEXT_MAX]
        notes = self.get_task(key)["notes"] + [{"ts": now, "text": text}]
        self.c.execute("UPDATE tasks SET notes=?, updated_at=?, rev=? WHERE key=?", (json.dumps(notes), now, self.bump(), key))
        self.event("note", clip(text), task=key, ts=now)

    def set_brief(self, key, d):
        """a review card: markdown + up to 5 option buttons. Replaces the previous one and hands the task to the developer."""
        # a card is the farm speaking to the farmer (main token only): its text is stored as written, so a command in it stays runnable; secrets are still redacted
        brief = redact(str(d.get("brief") or "")).strip()[:TEXT_MAX]
        if not brief:
            raise ValueError("brief required")
        opts = d.get("options") or []
        if not isinstance(opts, list) or len(opts) > 5:
            raise ValueError("options must be a list of at most 5")
        clean = []
        for o in opts:
            if not isinstance(o, dict) or not OPT_ID_RE.match(str(o.get("id") or "")) or not str(o.get("label") or "").strip():
                raise ValueError("each option needs an id ([a-z0-9-], max 32) and a label")
            if any(c["id"] == o["id"] for c in clean):
                raise ValueError("duplicate option id " + o["id"])
            clean.append({"id": o["id"], "label": redact(str(o["label"]).strip())[:80], "hint": redact(str(o.get("hint") or "").strip())[:200],
                          "primary": bool(o.get("primary"))})
        cwd = str(d.get("cwd") or "")
        if cwd and not cwd.startswith("/"):
            raise ValueError("cwd must be an absolute path")
        cwd = self.scrub.cwd(cwd)[:500]  # stored in the same form a hook's folder is compared in
        with self.tx():
            # The board tells "answered" from "new card" by decision.created_at >= brief_at at second precision, so a card posted in the same
            # second as the answer to the previous one would look answered: a card is stamped after the task's last decision.
            now = max(int(time.time()), (self.q1("SELECT MAX(created_at) m FROM decisions WHERE task_key=?", (key,))["m"] or 0) + 1)
            # a review card means the work is waiting for review: the column and the next step follow (a done task keeps both)
            self.c.execute("UPDATE tasks SET brief=?, brief_options=?, brief_at=?, brief_cwd=?, waiting='me', updated_at=?, rev=?,"
                           " status=CASE WHEN status IN ('done','dropped') THEN status ELSE 'review' END,"
                           " next=CASE WHEN status IN ('done','dropped') THEN next ELSE 'Review card ready' END WHERE key=?",
                           (brief, json.dumps(clean), now, cwd, now, self.bump(), key))
            self.event("brief", "review ready: " + clip(self.scrub.text(brief.lstrip("# ").split("\n")[0]), 100), task=key, ts=now, data={"options": [c["id"] for c in clean]})
        return self.get_task(key)

    def decide(self, key, d):
        """the developer's answer to a needs-you task: a timeline note, the ball goes back to the agent, and (when the task has a
        review brief with a cwd, or a worktree; a reply needs neither a brief) a pending decision row for the Claude session that owns it. Runs nothing."""
        act, text = d.get("action"), redact(str(d.get("text") or "").strip())  # a reply goes to the agent as written (a path in it must stay a path); the copies shown on the board are rewritten
        if len(text) > TEXT_MAX:
            raise ValueError("Too long: %d / %d characters" % (len(text), TEXT_MAX))
        if act not in ("approve", "reply", "option"):
            raise ValueError("action must be approve, reply or option")
        if act == "reply" and not text:
            raise ValueError("reply needs text")
        now = int(time.time())
        with self.tx():
            t = self.get_task(key)
            if act != "reply" and not t["brief"]:
                raise ValueError("brief required")  # options and approve answer a review card; only a reply works without one
            now = max(now, t["brief_at"] or 0)  # never before its card, or the board would not see the answer as this card's (see set_brief)
            oid = label = ""
            if act == "option":
                o = next((o for o in t["brief_options"] if o["id"] == d.get("option")), None)
                if not o:
                    raise ValueError("unknown option")
                oid, label, note = o["id"], o["label"], "Decision: " + self.scrub.text(o["label"])
            elif act == "reply":
                label, note = "Reply", "Reply: " + self.scrub.text(text)
            else:
                note = "Decision: approve and merge"
            what = self.scrub.text(label) if act == "option" else "your reply" if act == "reply" else "approve and merge"
            # the ball goes back to the agent, so the column follows the work (a done task keeps its status and next)
            self.c.execute("UPDATE tasks SET notes=?, waiting='agent', updated_at=?, rev=?,"
                           " status=CASE WHEN status IN ('done','dropped') THEN status ELSE 'building' END,"
                           " next=CASE WHEN status IN ('done','dropped') THEN next ELSE ? END WHERE key=?",
                           (json.dumps(t["notes"] + [{"ts": now, "text": note}]), now, self.bump(), "Acting on: " + what, key))
            cwd = self.decision_cwd(t)
            if act != "approve" and cwd:
                self.c.execute("INSERT INTO decisions(task_key,option_id,label,text,cwd,created_at,rev) VALUES(?,?,?,?,?,?,?)",
                               (key, oid, label, text if act == "reply" else "", cwd, now, self.bump()))
            self.event("decision", clip(note), task=key, ts=now, data=dict(action=act, **({"option": oid} if oid else {})))
        t = self.get_task(key)
        t["waiter"] = self.waiter_for(self.decision_cwd(t))
        return t

    def decision_cwd(self, t):
        """the folder a decision is delivered to: the review card's, else the task's worktree, else where `sheepdog task` last ran"""
        return t["brief_cwd"] or t["worktree"] or (self.q1("SELECT task_cwd FROM tasks WHERE key=?", (t["key"],)) or {})["task_cwd"] or ""

    def waiter_for(self, cwd):
        """is a `sheepdog.py wait` for this folder alive (a long-poll runs up to 55 s; 70 s of silence = gone)?"""
        return bool(cwd) and any(time.time() - ts < 70 and under(cwd, w) for w, ts in list(self.wait_seen.items()))

    def claim(self, cwd, to, hook=False):
        """mark pending decisions for this folder delivered, each exactly once (one transaction, status guard in the UPDATE)."""
        now, out = int(time.time()), []
        with self.tx():
            for d in self.q("SELECT * FROM decisions WHERE status='pending' ORDER BY id"):
                if not (under(cwd, d["cwd"]) if hook else under(d["cwd"], cwd)):  # hook: prompt folder is the project or inside it; waiter: decision is inside the waiter's folder
                    continue
                if self.c.execute("UPDATE decisions SET status='delivered', delivered_at=?, delivered_to=?, rev=? WHERE id=? AND status='pending'",
                                  (now, to, self.bump(), d["id"])).rowcount:
                    self.c.execute("UPDATE tasks SET rev=? WHERE key=?", (self.bump(), d["task_key"]))
                    out.append(dict(d, status="delivered", delivered_at=now, delivered_to=to))
        return out

    def finish_decision(self, did):
        with self.tx():
            d = self.q1("SELECT task_key FROM decisions WHERE id=?", (did,))
            if not d:
                return None
            self.c.execute("UPDATE decisions SET status='done', done_at=?, rev=? WHERE id=?", (int(time.time()), self.bump(), did))
            self.c.execute("UPDATE tasks SET rev=? WHERE key=?", (self.bump(), d["task_key"]))
        return self.q1("SELECT * FROM decisions WHERE id=?", (did,))

    def archive(self, key):
        with self.tx():
            if not self.get_task(key):
                raise ValueError("no such task")
            self.c.execute("UPDATE tasks SET archived=1, updated_at=?, rev=? WHERE key=?", (int(time.time()), self.bump(), key))
            self.event("status", "%s archived" % key, task=key)
        return self.get_task(key)

    # -- agents
    def agent_upsert(self, d):
        aid = str(d.get("id") or "")[:100]
        if not aid:
            raise ValueError("agent id required")
        st = d.get("status")
        if st is not None and st not in AGENT_STATUSES:
            raise ValueError("status must be one of " + ", ".join(AGENT_STATUSES))
        task = d.get("task") or d.get("task_key")
        if task and not self.get_task(task):
            raise ValueError("no such task " + str(task))
        now = int(time.time())
        with self.tx():
            self.agent_set(aid, now, task_key=task, name=d.get("name"), model=d.get("model"), status=st, tokens=d.get("tokens"))
            a = self.q1("SELECT * FROM agents WHERE id=?", (aid,))
            self.event("status", "agent %s %s%s" % (aid[:12], a["status"], " (%s)" % TASK_RE.sub("", a["name"]) if a["name"] else ""),
                       task=a["task_key"], agent=aid, ts=now)
        return a

    def agent_set(self, aid, now, **f):
        """create-or-update an agent row; only non-None fields are written."""
        f = {k: v for k, v in f.items() if v is not None}
        for k in ("name", "model", "type"):
            if k in f:
                f[k] = self.scrub.text(str(f[k]))[:200]
        if f.get("status") in ("done", "failed"):
            f["ended_at"] = now
        elif f.get("status") == "running":
            f["ended_at"] = None
        f.update(last_event_at=now, rev=self.bump())
        if self.q1("SELECT 1 x FROM agents WHERE id=?", (aid,)):
            self.c.execute("UPDATE agents SET %s WHERE id=?" % ",".join(k + "=?" for k in f), list(f.values()) + [aid])
        else:
            f.update(id=aid, started_at=now)
            f.setdefault("status", "running")
            self.c.execute("INSERT INTO agents(%s) VALUES(%s)" % (",".join(f), ",".join("?" * len(f))), list(f.values()))

    # -- hook ingest
    def ingest(self, p, deliver=True):
        """store one hook payload; deliver=False (the hook-only token) never claims or returns a decision, whatever the event."""
        ev = str(p.get("hook_event_name") or "")
        if not ev:
            raise ValueError("hook_event_name missing")
        raw_cwd = str(p.get("cwd") or "")
        if not allowed(self.allow, raw_cwd):
            return []  # outside the allowlist: dropped before anything is stored or changed, the reply is the normal empty one
        # from here on nothing holds a raw path or name; the folder is compared and stored in its rewritten form. The strings are cut only
        # after the rewrite, so a path is never cut where the rules cannot recognise it.
        p = reduce_hook(self.scrub.payload(reduce_hook(p, cut=False)))
        ti = p.get("tool_input") if isinstance(p.get("tool_input"), dict) else {}
        tr = p.get("tool_response") if isinstance(p.get("tool_response"), dict) else {}
        tool = str(p.get("tool_name") or "")
        is_agent_tool = tool in AGENT_TOOLS
        if tool and not is_agent_tool:
            if ev == "PreToolUse":
                if tool == "SendMessage":
                    self.resume_relink(ti, int(time.time()))
                return  # ordinary tools are recorded once, on PostToolUse
            if ev == "PostToolUse" and env("SHEEPDOG_TOOL_EVENTS", "BOARD_TOOL_EVENTS", "1") == "0":
                return
        sid = str(p.get("session_id") or "")[:100]
        cwd = str(p.get("cwd") or "")[:500]
        aid = p.get("agent_id") if isinstance(p.get("agent_id"), str) else None
        now = int(time.time())
        data = {}
        with self.tx():
            task = self.link(cwd, aid)
            if is_agent_tool:
                task = self.desc_task(ti.get("description"), now) or task
            summary = ev
            if ev == "SessionStart":
                summary = "session start (%s)" % (p.get("source") or "?")
                data = {"source": p.get("source"), "model": p.get("model")}
            elif ev == "SessionEnd":
                summary = "session end (%s)" % (p.get("reason") or "?")
            elif ev == "UserPromptSubmit":
                summary = "prompt: " + clip(p.get("prompt") or "", 120)
            elif ev == "Stop":
                summary = "turn finished"
            elif ev == "Notification":
                summary = "notification: " + clip(p.get("message") or "")
                data = {"type": p.get("notification_type")}
            elif ev == "SubagentStart":
                summary = "subagent start" + (" (%s)" % p["agent_type"] if p.get("agent_type") else "")
                self.subagent_start(aid, str(p.get("agent_type") or ""), sid, task, now)
                task = self.link(cwd, aid) or task  # the adopted "Task N" row wins over the worktree guess
            elif ev == "SubagentStop":
                summary = "subagent stop" + (" (%s)" % p["agent_type"] if p.get("agent_type") else "")
                if aid:
                    self.agent_set(aid, now, status="done", type=p.get("agent_type"), session_id=sid or None, task_key=task)
            elif is_agent_tool:
                summary = self.agent_tool_event(ev, ti, tr, p, sid, task, now)
            elif tool:  # ordinary PostToolUse / PostToolUseFailure
                what = clip(ti.get("command") or ti.get("file_path") or ti.get("pattern") or ti.get("path") or "")
                summary = "%s: %s" % (tool, what) if what else tool
                data = {"tool": tool}
                if ev == "PostToolUseFailure":
                    summary = "%s failed: %s (%s)" % (tool, what, clip(str(p.get("error") or "").split("\n")[0], 100))
                    data.update(fail_data(ti, p))
                elif aid:
                    self.c.execute("UPDATE agents SET tool_uses=tool_uses+1, last_event_at=?, rev=? WHERE id=?", (now, self.bump(), aid))
            if aid and not is_agent_tool and ev not in ("SubagentStart", "SubagentStop"):
                self.c.execute("UPDATE agents SET last_event_at=?, rev=? WHERE id=?", (now, self.bump(), aid))
            self.event(ev, summary, task=task, sid=sid, cwd=cwd, project=self.project_of(task, cwd), agent=aid,
                       data={k: v for k, v in data.items() if v is not None}, ts=now)
        # fallback delivery: a prompt typed in the owning folder picks up decisions no waiter took (only from the project folder or a subfolder/worktree of it, never a parent or sibling)
        return self.claim(cwd, "hook:" + sid, hook=True) if deliver and ev == "UserPromptSubmit" and raw_cwd.startswith("/") else []

    def subagent_start(self, aid, atype, sid, task, now):
        if not aid:
            return
        # best guess: adopt the oldest running placeholder row made by PreToolUse(Agent) in this session
        ph = self.q1("SELECT id FROM agents WHERE status='running' AND id LIKE 'tu:%' AND session_id=? AND (type=? OR type='')"
                     " ORDER BY started_at LIMIT 1", (sid, atype))
        if ph and not self.q1("SELECT 1 x FROM agents WHERE id=?", (aid,)):
            self.c.execute("UPDATE agents SET id=?, rev=? WHERE id=?", (aid, self.bump(), ph["id"]))
        row = self.q1("SELECT task_key FROM agents WHERE id=?", (aid,))
        # status=running also revives a finished agent that was resumed with SendMessage (SubagentStop sets it back to done)
        self.agent_set(aid, now, type=atype, session_id=sid, task_key=None if row and row["task_key"] else task, status="running")

    def resume_relink(self, ti, now):
        """SendMessage {to, message}: a message that starts with "Task N" moves the addressed agent (by id or name) to task TN; no prefix, no move."""
        to = str(ti.get("to") or "")
        if not to or not TASK_RE.match(str(ti.get("message") or "")):
            return
        with self.tx():
            a = self.q1("SELECT id FROM agents WHERE id=? OR name=? ORDER BY COALESCE(last_event_at,0) DESC LIMIT 1", (to, to))
            key = self.desc_task(str(ti["message"]), now) if a else None
            if key:
                self.c.execute("UPDATE agents SET task_key=?, rev=? WHERE id=?", (key, self.bump(), a["id"]))

    def agent_tool_event(self, ev, ti, tr, p, sid, task, now):
        desc = clip(ti.get("description") or "", 120)
        kind = ti.get("model") or ti.get("subagent_type")
        what = TASK_RE.sub("", desc) + (" (%s)" % kind if kind else "")  # feed text: no "Task N" prefix, no "(?)"
        tuid = str(p.get("tool_use_id") or "")
        row = self.q1("SELECT id FROM agents WHERE tool_use_id=?", (tuid,)) if tuid else None
        if ev == "PreToolUse":
            if not row:
                aid = "tu:" + (tuid or "%s:%d" % (sid, now))
                self.agent_set(aid, now, name=desc, model=ti.get("model"), type=ti.get("subagent_type"), session_id=sid,
                               task_key=task, status="running")
                if tuid:
                    self.c.execute("UPDATE agents SET tool_use_id=? WHERE id=?", (tuid, aid))
            return "agent start: " + what
        failed = ev == "PostToolUseFailure"
        if ev in ("PostToolUse", "PostToolUseFailure"):
            if not row:  # no Pre seen (hook installed mid-flight): create it already finished
                aid = str(tr.get("agentId") or "tu:" + (tuid or "%s:%d" % (sid, now)))
                self.agent_set(aid, now, name=desc, model=ti.get("model"), type=ti.get("subagent_type"), session_id=sid, task_key=task)
                row = {"id": aid}
            if tr.get("status") == "async_launched":
                return "agent launched in background: " + what
            self.agent_set(row["id"], now, status="failed" if failed else "done", tokens=tr.get("totalTokens"),
                           model=tr.get("resolvedModel") or ti.get("model") or None)
            if tr.get("totalToolUseCount") is not None:
                self.c.execute("UPDATE agents SET tool_uses=? WHERE id=?", (int(tr["totalToolUseCount"]), row["id"]))
            return "agent %s: %s" % ("failed" if failed else "done", TASK_RE.sub("", desc))
        return "agent: " + what

    # -- reads
    def state(self, since):
        with self.lock:
            cur = self.rev
            if since <= 0:
                tasks = self.q("SELECT * FROM tasks WHERE archived=0")
                agents = self.q("SELECT a.* FROM agents a LEFT JOIN tasks t ON t.key=a.task_key WHERE t.archived=0"
                                " OR (a.task_key IS NULL AND a.last_event_at>?)", (int(time.time()) - 2 * 86400,))
                events = self.q("SELECT * FROM events ORDER BY id DESC LIMIT 100")
            else:
                tasks = self.q("SELECT * FROM tasks WHERE rev>?", (since,))
                have, par, more = {t["key"] for t in tasks}, {t["parent"] for t in tasks if t["parent"]}, []
                if have:  # a changed child changes its parent's roll-up; a changed parent changes its children's chip
                    more += self.q("SELECT * FROM tasks WHERE parent IN (%s)" % ",".join("?" * len(have)), list(have))
                if par:
                    more += self.q("SELECT * FROM tasks WHERE key IN (%s)" % ",".join("?" * len(par)), list(par))
                tasks += [t for t in more if t["key"] not in have and not have.add(t["key"])]
                agents = self.q("SELECT * FROM agents WHERE rev>?", (since,))
                events = self.q("SELECT * FROM events WHERE rev>? ORDER BY id DESC LIMIT 200", (since,))
        for a in agents:  # read-time only: running with no event for 2 h is shown as stale
            if a["status"] == "running" and (a["last_event_at"] or a["started_at"] or 0) < time.time() - STALE_SECS:
                a["status"] = "stale"
        # failed commands (ordinary tools only) in the last 24 h per task; "" = unlinked. Sent whole every poll: tiny, and the window slides without any rev bump.
        failed = {r["k"]: r["n"] for r in self.q("SELECT COALESCE(task_key,'') k, COUNT(*) n FROM events WHERE kind='PostToolUseFailure'"
                                                 " AND ts>? AND data LIKE '%\"tool\"%' GROUP BY k", (int(time.time()) - 86400,))}
        return {"cursor": cur, "tasks": [self.task_out(t) for t in tasks], "agents": agents, "events": events, "failed": failed}

    def standup(self, now=None, off=None):
        """plain-text standup; off = seconds east of UTC for the day boundaries (default: server local time)."""
        now = int(now or time.time())
        off = time.localtime(now).tm_gmtoff if off is None else off
        d = (now + off) // 86400
        p = d - 1
        while (p + 3) % 7 >= 5:  # epoch day 0 was a Thursday; skip Sat/Sun
            p -= 1
        span = lambda a, b: "SELECT * FROM tasks WHERE status='done' AND done_at>=%d AND done_at<%d ORDER BY done_at" % (a * 86400 - off, b * 86400 - off)
        ref = lambda t: t["key"] + " " + t["title"] + "".join(" (!%s)" % m.group(1) for m in [MR_RE.search(t["mr_url"])] if m)
        live = {r["task_key"] for r in self.q("SELECT task_key FROM agents WHERE status='running' AND COALESCE(last_event_at,started_at)>=?", (now - STALE_SECS,))}
        today = [ref(t) for t in self.q(span(d, d + 1))]
        for t in self.q("SELECT * FROM tasks WHERE archived=0 AND status NOT IN ('done','dropped')"):
            if t["status"] in ("analysing", "building", "review", "testing") or t["key"] in live:
                today.append(ref(t))
        blocked = [ref(t) for t in self.q("SELECT * FROM tasks WHERE archived=0 AND status='blocked'")]
        line = lambda name, xs: "%s: %s" % (name, "; ".join(xs) or "None")
        return "\n".join([line("Yesterday", [ref(t) for t in self.q(span(p, p + 1))]), line("Today", today), line("Blockers", blocked)])

    def task_events(self, key, limit=200):
        with self.lock:
            return self.q("SELECT * FROM events WHERE task_key=? AND kind NOT IN ('note','decision') ORDER BY id DESC LIMIT ?", (key, limit))

    def prune(self, days=30, cap=200000):
        with self.tx():
            self.c.execute("DELETE FROM events WHERE ts<?", (int(time.time()) - days * 86400,))
            mx = self.q1("SELECT MAX(id) m FROM events")["m"]
            if mx:
                self.c.execute("DELETE FROM events WHERE id<=?", (mx - cap,))

    # -- browser sessions: a session is stored by its hash (the server's keyed hash of it), never by itself
    def session_new(self, h, idle, life):
        """store a new session (by its hash); sessions that have been idle for longer than `idle` seconds, or have lived for longer than `life` seconds, go with it."""
        now = int(time.time())
        with self.tx():
            self.c.execute("DELETE FROM sessions WHERE last_used<? OR created_at<?", (now - idle, now - life))
            self.c.execute("INSERT INTO sessions(hash,created_at,last_used) VALUES(?,?,?)", (h, now, now))

    def session_use(self, h, idle, life):
        """is this a good session: stored, idle for at most `idle` seconds and no more than `life` seconds old? A good one gets its last use refreshed, at most once a minute;
        an expired one is deleted when met."""
        now = int(time.time())
        with self.lock:
            r = self.q1("SELECT created_at, last_used FROM sessions WHERE hash=?", (h,))
            if not r:
                return False
            age = now - r["last_used"]
            if age > idle or now - r["created_at"] > life:
                self.c.execute("DELETE FROM sessions WHERE hash=?", (h,))
                return False
            if age >= min(60, idle // 4):  # an idle time under four minutes (a test's) refreshes more often, or a session in use would run out
                self.c.execute("UPDATE sessions SET last_used=? WHERE hash=?", (now, h))
            return True

    def session_end(self, h):
        with self.lock:
            self.c.execute("DELETE FROM sessions WHERE hash=?", (h,))

    def sessions_revoke(self):
        """delete every browser session; how many there were."""
        with self.lock:
            return self.c.execute("DELETE FROM sessions").rowcount


# ---------------------------------------------------------------- http server
def _eq(a, b):
    return hmac.compare_digest(a.encode(), b.encode())


def _sha(s):
    """what the board keeps of a ticket (in memory): its SHA-256, never the ticket itself."""
    return hashlib.sha256(s.encode()).hexdigest()


class Handler(BaseHTTPRequestHandler):
    timeout = 10
    server_version = "sheepdog"
    _session = None  # parse_request resets it for every request

    def log_message(self, *a):
        pass

    def parse_request(self):
        """--canonical-url comes first, before any sign-in or cookie: a request that did not arrive by the canonical host and port is sent there (302 for GET and HEAD, the same
        path and query; 421 for any other method, since a client that posts to the wrong host is misconfigured, not following a link)."""
        if not super().parse_request():
            return False
        if self.path.startswith("//"):  # read with one slash (http.server does it since 3.12; older ones must not differ from the Go server): no open redirect through //host, and <board>//#ticket= still opens the page
            self.path = "/" + self.path.lstrip("/")
        self._session = None  # whether the request carries a live browser session: asked once
        c = self.server.canon
        if not c or self.headers.get("Host", "").strip().lower() in c[1]:
            return True
        if self.command in ("GET", "HEAD"):
            self.send(302, b"", "text/plain", [("Location", c[0] + (self.path if self.path.startswith("/") else "/"))])  # a request-target that is not a path goes to the front page
        else:
            self.drain(_int(self.headers.get("Content-Length")) or 0)
            self.send(421, {"error": "this board answers at " + c[0]})
        return False

    def end_headers(self):
        """what every answer gets. frame-ancestors: only a page of the board's own origin may frame it. Without it a page on another port of the same host could frame the board, signed in
        (same site, so its storage is not partitioned), and collect the farmer's clicks, Approve included, under an invisible overlay. It is added, not set: a CSP sent before it stays, and a
        browser enforces every CSP header it gets, so the two are merged."""
        self.send_header("Content-Security-Policy", "frame-ancestors 'self'")
        # ponytail: the sign-in cookie of the boards before D30 (this board's name, and board_token) is deleted when a browser still brings it, on whatever it is answered, a redirect to the
        # canonical host included; drop this after one release.
        cookies = self.headers.get("Cookie", "") if getattr(self, "headers", None) else ""
        brought = {part.strip().partition("=")[0] for part in cookies.split(";")}
        for name in dict.fromkeys([self.server.cookie, "board_token"]):
            if name in brought:
                self.send_header("Set-Cookie", "%s=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict" % name)
        super().end_headers()

    def drain(self, n):
        """read what the client is sending (up to a limit) and drop it, so it can read our answer instead of a reset."""
        left = min(max(n, 0), 2 * HOOK_MAX)
        while left > 0:
            chunk = self.rfile.read(min(left, 1 << 16))
            if not chunk:
                break
            left -= len(chunk)

    def bearer_value(self):
        """what follows "Bearer " in the Authorization header (the word in any case), or ""."""
        h = self.headers.get("Authorization", "")
        return h[7:].strip() if h[:7].lower() == "bearer " else ""

    def bearer(self):
        """the main token in the Authorization header. The cookie does not count: a browser sends it with anything a page makes it load
        (a picture in a card, say), so a GET that changes state must not accept it."""
        tok = self.server.token
        return tok is None or _eq(self.bearer_value(), tok)

    def session(self):
        """a live browser session in the Authorization header (a session is only ever sent that way)."""
        if self._session is None:
            v = self.bearer_value()
            self._session = bool(v) and self.server.db.session_use(self.server.session_hash(v), self.server.idle, self.server.life)
        return self._session

    def allowed(self, fn):
        """whether the request carries the credential the route fn takes (None: no route): the main token, or on a route of the page (SESSION_ROUTES) a browser session, in the
        Authorization header and nowhere else. A cookie authenticates nothing: a browser sends the cookies of a host name to every port on it, so a program that listens on another port
        (a plot, say) could have the browser hand it the farmer's."""
        return self.bearer() or (fn is not None and fn.__name__[2:] in SESSION_ROUTES and self.session())

    def hook_authed(self):
        """the hook-only token (Authorization header only, no cookie); allowed on POST /api/hook and nowhere else."""
        tok = self.server.hook_token
        return bool(tok) and _eq(self.bearer_value(), tok)

    def send(self, code, body, ctype="application/json", extra=()):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(u.query)
        if u.path == "/" and self.server.token is not None and "token" in qs:
            return self.token_link()
        if u.path.startswith("/brand/"):
            return self.r_brand(qs, name=urllib.parse.unquote(u.path[7:]))
        fn, g = self.find("GET", u.path)
        if fn not in (self.r_page, self.r_arch, self.r_signout) and not self.allowed(fn):  # the board page and this page hold no board data: anyone may load them
            return self.send(401, {"error": "unauthorized"})
        if fn is None:
            return self.send(404, {"error": "not found"})
        fn(qs, **g)

    def token_link(self):
        """an old link, /?token=<anything>: a redirect to the front page, whatever the token. It never compares it (so the answer and its timing say nothing about a guess: any page can make
        a GET, and a GET that tells a right token from a wrong one would be a guessing oracle that nothing throttles), never mints a ticket and never counts. Old bookmarks land on the
        sign-in view: the form, or `sheepdog open`."""
        self.send(302, b"", "text/plain", [("Location", "/")])

    def find(self, method, path):
        """the ROUTES table is the only router: (handler, named groups) or (None, None)."""
        for m, rx, name, _doc in ROUTES:
            mt = m == method and re.fullmatch(rx, path)
            if mt:
                return getattr(self, "r_" + name), {k: urllib.parse.unquote(v) for k, v in mt.groupdict().items()}
        return None, None

    # -- GET handlers: (self, query string dict, **path groups); each sends its own reply
    def r_page(self, qs):
        self.send(200, self.server.page.encode(), "text/html")

    def r_brand(self, qs, name):
        if name not in BRAND:  # a fixed list, so no path can leave the folder
            return self.send(404, {"error": "not found"})
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "brand", name), "rb") as f:
            body = f.read()
        self.send_response(200)
        for k, v in (("Content-Type", "image/png"), ("Content-Length", str(len(body))), ("Cache-Control", "max-age=86400"), ("X-Content-Type-Options", "nosniff")):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def r_signout(self, qs):
        """an old link (the Sign out of the boards before D30): the front page. The page signs out by itself."""
        self.send(302, b"", "text/plain", [("Location", "/")])

    def r_arch(self, qs):
        self.send(200, arch_page(self.server.db, self.server.page).encode(), "text/html")

    def r_standup(self, qs):
        o = qs.get("off", [""])[0]
        self.send(200, {"text": self.server.db.standup(off=int(o) if o.lstrip("-").isdigit() else None)})

    def r_state(self, qs):
        try:
            since = int(qs.get("since", ["0"])[0])
        except ValueError:
            since = 0
        self.send(200, self.server.db.state(since))

    def r_events(self, qs, key):
        self.send(200, self.server.db.task_events(key))

    def r_wait(self, qs):  # long-poll; this is a thread per request, so other requests are not blocked
        if not self.bearer():  # it claims decisions, and the board itself never calls it: only a client that holds the token and sends it as a header may
            return self.send(401, {"error": "unauthorized"})
        db, cwd = self.server.db, qs.get("cwd", [""])[0]
        if not cwd.startswith("/"):
            return self.send(400, {"error": "cwd must be an absolute path"})
        cwd = db.scrub.cwd(cwd)  # the form briefs and hooks are stored and compared in
        try:
            end = time.time() + max(0, min(WAIT_MAX, int(qs.get("timeout", ["25"])[0])))
        except ValueError:
            end = time.time() + 25
        while True:
            db.wait_seen[cwd] = time.time()
            if select.select([self.connection], [], [], 0)[0]:
                return  # the waiter hung up: claiming now would lose the decision
            got = db.claim(cwd, "waiter")
            if got or time.time() >= end:
                break
            time.sleep(0.5)
        self.send(200, got)  # ponytail: a hang-up between claim and send still loses it; the board shows "Claude is on it", `done` never comes

    def throttled(self):
        """this address has already failed five times in the last minute: a wrong token at POST /api/session is the one thing a stranger may try, so it is counted."""
        fails = self.server.fails  # ponytail: in-memory, per remote address, resets on restart
        ip, now = self.client_address[0], time.time()
        fails[ip] = [t for t in fails.get(ip, []) if now - t < 60]
        return len(fails[ip]) >= 5

    def failed(self):
        self.server.fails.setdefault(self.client_address[0], []).append(time.time())

    def too_many(self):
        self.send(429, {"error": "too many attempts, wait a minute"}, extra=[("Retry-After", "60")])

    def do_POST(self):
        # Every POST route takes JSON and nothing else, and says so before any credential is looked at or the throttle is touched.
        # A page of another origin can send text/plain and form posts with no preflight (and so burn the per-address throttle of /api/session, which locks the farmer out);
        # JSON makes the browser ask first, and the board refuses the preflight.
        if self.headers.get("Content-Type", "").partition(";")[0].strip().lower() != "application/json":
            self.drain(_int(self.headers.get("Content-Length")) or 0)  # so the client can read the 415 instead of a reset
            return self.send(415, {"error": "send the body as JSON, with Content-Type: application/json"})
        path = urllib.parse.urlparse(self.path).path
        fn, g = self.find("POST", path)
        if fn is None or fn != self.r_session:  # the way in needs nothing: nothing to show yet
            if not self.allowed(fn) and not (fn == self.r_hook and self.hook_authed()):  # the hook route also takes the hook-only token; a session is good on the routes of the page only
                return self.send(401, {"error": "unauthorized"})
        if fn is None:
            return self.send(404, {"error": "not found"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            cap = HOOK_MAX if fn == self.r_hook else 4096 if fn == self.r_session else BODY_MAX  # a ticket or a token is a few hundred bytes
            if n > cap:
                self.drain(n)  # so the client can read the 413 instead of a reset
                return self.send(413, {"error": "too large"})
            d = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(d, dict):
                raise ValueError("JSON object expected")
            out = fn(d, **g)
            if out is not None:
                self.send(200, out)
        except (ValueError, KeyError) as e:  # json.JSONDecodeError is a ValueError
            self.send(400, {"error": str(e)})
        except Exception as e:  # noqa: BLE001
            self.send(500, {"error": "%s: %s" % (type(e).__name__, e)})

    # -- POST handlers: (self, JSON body dict, **path groups); return the JSON reply, or None after sending it themselves
    def r_hook(self, d):
        """the raw Claude Code hook payload (curl posts it as is). Reply: empty body, unless decisions are waiting for this prompt."""
        got = self.server.db.ingest(d, deliver=self.bearer())  # only the hook-only token got in: it reports, it never receives (or claims) a decision
        self.send(200, hook_json(got).encode() if got else b"")

    def r_task(self, d):
        return self.server.db.task_upsert(d)

    def r_agent(self, d):
        return self.server.db.agent_upsert(d)

    def r_archive(self, d):
        return self.server.db.archive(str(d.get("key") or ""))

    def r_decision(self, d, key):
        if not self.server.db.get_task(key):
            return self.send(404, {"error": "no such task"})
        return self.server.db.decide(key, d)

    def r_brief(self, d, key):
        if not self.server.db.get_task(key):
            return self.send(404, {"error": "no such task"})
        return self.server.db.set_brief(key, d)

    def r_done(self, d, id):
        out = self.server.db.finish_decision(int(id))
        return out if out else self.send(404, {"error": "no such decision"})

    def r_tickets(self, d):
        return {"ticket": self.server.mint_ticket(), "expires_in": int(self.server.ticket_ttl)}

    def r_session(self, d):
        """exactly one of {"ticket": "..."} or {"token": "<main token>"} for a browser session. Anything else is a 400. A wrong token is a 401 and counts against the address (five a minute, then 429,
        the right token too); a ticket is never counted or held back by the throttle (256 random bits, used once, good for 60 s: nothing to guess), so no page can lock a valid ticket out."""
        if len(d) != 1 or not isinstance(next(iter(d.values())), str) or next(iter(d)) not in ("ticket", "token"):
            return self.send(400, {"error": 'send exactly one of "ticket" or "token", as text'})
        kind, val = next(iter(d.items()))
        if kind == "token" and self.throttled():
            return self.too_many()
        if kind == "ticket" and not self.server.take_ticket(val):
            return self.send(401, {"error": "the ticket is unknown, used or expired"})
        if kind == "token" and (self.server.token is None or not _eq(val, self.server.token)):
            self.failed()
            return self.send(401, {"error": "wrong token"})
        session = secrets.token_hex(32)
        self.server.db.session_new(self.server.session_hash(session), self.server.idle, self.server.life)
        return {"session": session, "expires_in": min(self.server.idle, self.server.life)}  # what an unused session has left

    def r_logout(self, d):
        if self.bearer_value():
            self.server.db.session_end(self.server.session_hash(self.bearer_value()))  # a main token hashes to nothing stored
        return {}

    def r_revoke(self, d):
        return {"revoked": self.server.db.sessions_revoke()}


class Server(ThreadingHTTPServer):
    canon = None  # (origin, Host header values) of --canonical-url, see Handler.parse_request
    ticket_ttl = 60  # seconds a ticket stays good (a test may shorten it)

    def session_hash(self, session):
        """what the database holds of a session: its HMAC-SHA256 with the main token as the key, so a board that starts with another token finds no session it can use:
        rotating the token signs every browser out. A board with no token (--no-auth) makes no sessions, and keys with nothing."""
        return hmac.new((self.token or "").encode(), session.encode(), hashlib.sha256).hexdigest()

    def mint_ticket(self):
        """a one-time ticket: good for ticket_ttl seconds, kept in memory only (a restart forgets it); at most MAX_TICKETS are outstanding, and the oldest goes."""
        t, now = secrets.token_hex(32), time.time()
        with self.ticket_lock:
            for k in [k for k, exp in self.tickets.items() if exp <= now]:  # the expired ones are the oldest
                del self.tickets[k]
            while len(self.tickets) >= MAX_TICKETS:
                del self.tickets[next(iter(self.tickets))]
            self.tickets[_sha(t)] = now + self.ticket_ttl
        return t

    def take_ticket(self, t):
        """use a ticket up: True when it was made here, is not used yet and has not expired."""
        with self.ticket_lock:
            exp = self.tickets.pop(_sha(t), None)
        return exp is not None and exp > time.time()

    also = ()  # the other listening addresses of the board (see listen_also)

    def serve_forever(self, *a, **k):
        for o in self.also:
            threading.Thread(target=o.serve_forever, daemon=True).start()
        super().serve_forever(*a, **k)

    def shutdown(self):
        for o in self.also:
            o.shutdown()
        super().shutdown()

    def server_close(self):  # closing the server closes its database
        for o in self.also:
            o.server_close()
        super().server_close()
        if getattr(self, "db", None):
            self.db.close()


class Also(ThreadingHTTPServer):
    """one more listening address of a board (see listen_also): it accepts the connections, and the board's own Server answers them"""

    def __init__(self, addr, main):
        self.main = main
        if ":" in addr[0]:
            self.address_family = socket.AF_INET6
        super().__init__(addr, Handler)

    def finish_request(self, request, client_address):
        self.RequestHandlerClass(request, client_address, self.main)


def listen_also(srv, host, canonical):
    """when the canonical URL's host is a name (not an IP literal) that resolves to loopback addresses, listen on every one of them too, at the port the board has. Chrome tries [::1]
    before 127.0.0.1 for localhost: a board that listens on 127.0.0.1 alone, addressed as localhost:<port>, could be impersonated by any program that listens on [::1]:<port>, which would
    then be the board's origin for the browser, with its session and tickets. ValueError, one line that names the address, when one cannot be bound (srv stays as it was, closed by the
    caller). An IP literal canonical URL, or none, is only host:port. ponytail: with port 0 the extra addresses must be free at the port the first one got; a clash is an error, run again."""
    name = canonical_name(canonical)
    if not name:
        return
    try:
        found = {ai[4][0].split("%")[0] for ai in socket.getaddrinfo(name, None, type=socket.SOCK_STREAM)}
    except OSError:  # a name that does not resolve has no address to guard
        return
    try:
        own = ipaddress.ip_address(host)
    except ValueError:
        own = None
    bound, port = {ipaddress.ip_address(srv.server_address[0])}, srv.server_address[1]
    also = []
    for ip in sorted((ipaddress.ip_address(a) for a in found), key=lambda i: (i.version, str(i))):
        if not ip.is_loopback or ip in bound or (own is not None and own.is_unspecified and own.version == ip.version):  # the address of --host, or covered by its wildcard
            continue
        where = ("[%s]:%d" if ip.version == 6 else "%s:%d") % (ip, port)
        try:
            also.append(Also((str(ip), port), srv))
        except OSError as e:
            for o in also:
                o.server_close()
            raise ValueError("cannot listen on %s (an address of %s, the canonical host): %s" % (where, name, os.strerror(e.errno).lower() if e.errno else e))
    srv.also = also


def canonical_name(canonical):
    """the host of the canonical URL, "" when it has none or is an IP literal (an address needs no name resolution, and nothing can split it)"""
    try:
        h = urllib.parse.urlsplit(canonical or "").hostname or ""
        ipaddress.ip_address(h)
        return ""
    except ValueError:
        return h


def make_server(db_path, host="127.0.0.1", port=8787, token=None, allow=None, hook_token=None, name="", home_url="", cookie=None, canonical="", session_idle="", session_max=""):
    srv = Server((host, port), Handler)
    srv.idle = parse_duration(session_idle)  # seconds a browser session may sit unused
    srv.life = parse_duration(session_max)  # seconds a browser session may live, from its creation
    srv.tickets, srv.ticket_lock = {}, threading.Lock()
    srv.db = DB(db_path)
    srv.db.allow = list(allow or [])
    srv.db.scrub = Scrubber.from_env(srv.db.allow)
    srv.token = token
    srv.hook_token = hook_token  # a second token, accepted on POST /api/hook only (None: off)
    srv.fails = {}
    srv.page = board_page(name, home_url, token is not None)  # name and home URL as check_board left them
    srv.cookie = cookie or cookie_name(srv.server_address[1])  # the port it really got, also for port 0
    srv.canon = canon_of(canonical) if canonical else None  # (origin, Host values): answer only there, see Handler.parse_request; None: any host
    return srv


def cmd_serve(a):
    token = env("SHEEPDOG_TOKEN", "BOARD_TOKEN")
    if token is None and not a.no_auth:
        sys.exit("SHEEPDOG_TOKEN is required (or pass --no-auth for local dev)")
    hook_token = a.hook_token or os.environ.get("SHEEPDOG_HOOK_TOKEN") or None
    if hook_token and hook_token == token:  # a hook-only token that equals the main token would let a hook-only session decide
        sys.exit("SHEEPDOG_HOOK_TOKEN must differ from SHEEPDOG_TOKEN")
    try:
        name, home_url, cookie, canonical, session_idle, session_max = check_board(a.name or os.environ.get("SHEEPDOG_NAME"), a.home_url or os.environ.get("SHEEPDOG_HOME_URL"),
                                                                                   a.cookie_name or os.environ.get("SHEEPDOG_COOKIE"), a.canonical_url or os.environ.get("SHEEPDOG_CANONICAL_URL"),
                                                                                   a.session_idle or os.environ.get("SHEEPDOG_SESSION_IDLE"), a.session_max or os.environ.get("SHEEPDOG_SESSION_MAX"))
    except ValueError as e:
        sys.exit("sheepdog: %s" % e)
    dbp = a.db or env("SHEEPDOG_DB", "BOARD_DB") or data_db()
    allow = parse_allow(os.environ.get("SHEEPDOG_ALLOW"), a.allow)
    srv = make_server(dbp, a.host, a.port, None if a.no_auth else token, allow, None if a.no_auth else hook_token, name, home_url, cookie, canonical, session_idle, session_max)
    try:
        listen_also(srv, a.host, canonical)
    except ValueError as e:
        srv.server_close()
        sys.exit("sheepdog: %s" % e)
    srv.db.prune()
    stop = threading.Event()

    def hourly():
        while not stop.wait(3600):
            try:
                srv.db.prune()
            except Exception:  # noqa: BLE001
                pass

    threading.Thread(target=hourly, daemon=True).start()
    print("sheepdog on http://%s:%d (db %s, auth %s)" % (a.host, srv.server_address[1], dbp, "off" if a.no_auth else "token"), flush=True)
    if srv.canon:
        print("sheepdog: answering only at %s (a request on another host name is sent there)" % srv.canon[0], flush=True)
    for o in srv.also:
        print("sheepdog: also listening on %s (an address of %s, the canonical host)" % (("[%s]:%d" if ":" in o.server_address[0] else "%s:%d") % o.server_address[:2], canonical_name(canonical)), flush=True)
    if srv.hook_token:
        print("sheepdog: a hook-only token is accepted on POST /api/hook", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


# ---------------------------------------------------------------- client side (CLI + hook)
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a):  # the token goes to the address given and nowhere else: a redirect is an error
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def call(path, payload, timeout=10):
    url = env("SHEEPDOG_URL", "BOARD_URL", "http://127.0.0.1:8787").rstrip("/") + path
    h = {"Content-Type": "application/json"}
    if env("SHEEPDOG_TOKEN", "BOARD_TOKEN"):
        h["Authorization"] = "Bearer " + env("SHEEPDOG_TOKEN", "BOARD_TOKEN")
    req = urllib.request.Request(url, json.dumps(payload).encode(), h)
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read()).get("error")
        except Exception:  # noqa: BLE001
            msg = None
        sys.exit("error %d: %s" % (e.code, msg or e.reason))
    except OSError as e:
        sys.exit("cannot reach %s: %s" % (url, e))


def cmd_open(print_only):
    """sign the farmer's browser in: ask the running board for a one-time ticket (the main token, read like serve reads it, and no redirect followed) and open <url>/#ticket=<ticket> with `open`
    (macOS) or `xdg-open`, or print that address. The ticket is good once, for 60 s: a fragment holding the token itself would stay in the browser's history, and `open` would put it in argv."""
    t = call("/api/tickets", {}).get("ticket")
    if not t:
        sys.exit("the board gave no ticket")
    link = "%s/#ticket=%s" % (env("SHEEPDOG_URL", "BOARD_URL", "http://127.0.0.1:8787").rstrip("/"), t)
    if print_only:
        print(link)
        return
    opener = "open" if sys.platform == "darwin" else "xdg-open"
    try:
        subprocess.run([opener, link], check=True)
    except (OSError, subprocess.CalledProcessError) as e:
        sys.exit("cannot open the browser with %s (%s); run it with --print and open the address yourself" % (opener, e))


def reduce_hook(p, cut=True):
    """Shrink a hook payload client-side: no tool output, no transcript, only the fields the server uses. With cut=False no string is cut:
    the server rewrites paths and names first and cuts after, so a path is never cut where the rewrite rules cannot recognise it."""
    keep = ("session_id", "cwd", "hook_event_name", "tool_name", "tool_use_id", "agent_id", "agent_type", "source", "model",
            "reason", "message", "notification_type", "duration_ms", "exit_code")
    out = {k: p[k] for k in keep if k in p}
    if "prompt" in p:
        out["prompt"] = str(p["prompt"])[:600] if cut else str(p["prompt"])  # server redacts, then keeps 120
    if "error" in p:
        e = str(p["error"])  # keep the first line (summary, "Exit code N") plus the tail; the server keeps the last 40 lines (redacted, <= 8 KB)
        out["error"] = e if len(e) <= 20000 or not cut else e.split("\n", 1)[0][:300] + "\n" + e[-20000:]
    ti = p.get("tool_input")
    if isinstance(ti, dict):
        out["tool_input"] = {k: ((str(v)[:2000] if cut else str(v)) if k in ("command", "message", "to") else v) for k, v in ti.items()
                             if k in ("command", "file_path", "description", "subagent_type", "model", "pattern", "path", "to", "message")}
    tr = p.get("tool_response")
    if isinstance(tr, dict) and p.get("tool_name") in AGENT_TOOLS:
        out["tool_response"] = {k: tr[k] for k in ("status", "agentId", "totalTokens", "totalToolUseCount", "resolvedModel") if k in tr}
    elif isinstance(tr, dict) and p.get("hook_event_name") == "PostToolUseFailure":  # only a failure ships its output
        out["tool_response"] = {k: (str(tr[k])[-20000:] if cut else str(tr[k])) for k in ("stderr", "stdout", "output", "exit_code") if k in tr}
    return out


def read_plain(path, limit, owner_only=False):
    """up to `limit` bytes of a plain file; OSError for anything else (a folder, a device, a FIFO; with owner_only, a file group or others can access). It never waits: a FIFO with
    no writer would block open() for ever and a hook must not hold Claude up, so the file is opened non-blocking and refused unless it is regular."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or (owner_only and st.st_mode & 0o077):
            raise OSError("not a plain file%s: %s" % (" only its owner can read" if owner_only else "", path))
        with os.fdopen(fd, "rb", closefd=False) as f:
            return f.read(limit)
    finally:
        os.close(fd)


def hook_route(cwd):
    """SHEEPDOG_ROUTES names a JSON file, [{"dir": "/abs/path", "url": "http://127.0.0.1:8770", "token_file": "/abs/token"}, ...]. A hook from cwd belongs to the route whose dir is the
    longest prefix of cwd (folder boundaries; ~ expanded, symlinks resolved, like the allowlist; a tie goes to the first in the file), and to that one only. Returns None when no route
    holds cwd (no file, a broken one, no dir above cwd): the hook goes where it always went. Else (url, token) of that route, or ("", "") when it cannot be used: a url that is not
    http or https, a token_file that is not an absolute path, or a file that is missing, empty, not a plain file or readable by group or others. The hook then posts nothing, to no
    board: the folder belongs to that board and no other may get what its sessions say. Never raises, never waits."""
    try:
        path = os.path.expanduser(os.environ.get("SHEEPDOG_ROUTES") or "")
        if not path or not isinstance(cwd, str) or not cwd.startswith("/"):
            return None
        routes, real, hits = json.loads(read_plain(path, 1 << 20).decode("utf-8")), os.path.realpath(cwd), []
        for r in routes:
            try:
                d = os.path.expanduser(r["dir"])
                if d.startswith("/"):
                    d = os.path.realpath(d)
                    if under(real, d):
                        hits.append((len(d), r))
            except (KeyError, TypeError, ValueError, AttributeError):  # an entry that is not an object, or has no usable dir
                pass
        if not hits:
            return None
        r = max(hits, key=lambda h: h[0])[1]  # the longest dir; max() keeps the first of equals, so a tie keeps file order
    except Exception:  # noqa: BLE001
        return None
    try:
        tf = os.path.expanduser(r["token_file"])
        tok = read_plain(tf, 4096, owner_only=True).decode("utf-8", "replace").strip() if tf.startswith("/") and is_http_url(r["url"]) else ""
        if tok:
            return r["url"].rstrip("/"), tok
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        pass
    return "", ""


def cmd_hook():
    """Never raises, never blocks Claude for more than ~1 s. Prints (valid hook JSON) only when the server hands back board decisions
    for this folder on a UserPromptSubmit; ponytail: if the print fails after the server claimed them, they show as delivered but are lost."""
    try:
        p = reduce_hook(json.loads(sys.stdin.read(4_000_000)), cut=False)  # the server skips what it ignores (ordinary PreToolUse, SHEEPDOG_TOOL_EVENTS=0)
        url = env("SHEEPDOG_URL", "BOARD_URL", "http://127.0.0.1:8787").rstrip("/")
        h = {"Content-Type": "application/json"}
        tok = env("SHEEPDOG_TOKEN", "BOARD_TOKEN") or os.environ.get("SHEEPDOG_HOOK_TOKEN")  # the main token when set (a normal session keeps getting decisions on its prompts), else the hook-only one: a spawned session holds only that
        route = hook_route(p.get("cwd"))  # SHEEPDOG_ROUTES gives the folder a board, and that board alone
        if route:
            if not route[1]:  # whose token cannot be used: post nothing, and not to another board
                return
            url, tok = route
        if tok:
            h["Authorization"] = "Bearer " + tok
        resp = urllib.request.urlopen(urllib.request.Request(url + "/api/hook", json.dumps(p).encode(), h), timeout=1).read()
        if resp:  # the server's reply is empty, or exactly the hook JSON
            sys.stdout.write(resp.decode("utf-8", "replace"))
            sys.stdout.flush()
    except BaseException:  # noqa: BLE001
        pass


def fetch(path, timeout):
    h = {"Authorization": "Bearer " + env("SHEEPDOG_TOKEN", "BOARD_TOKEN")} if env("SHEEPDOG_TOKEN", "BOARD_TOKEN") else {}
    url = env("SHEEPDOG_URL", "BOARD_URL", "http://127.0.0.1:8787").rstrip("/") + path
    with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout) as r:
        return json.loads(r.read())


def cmd_wait(cwd):
    """Long-poll for this folder's decisions; print them and exit 0 on the first answer. Errors only slow it down (backoff up to 30 s)."""
    delay = 1
    while True:
        try:
            got = fetch("/api/decisions/wait?" + urllib.parse.urlencode({"cwd": cwd, "timeout": 50}), 65)
            delay = 1
        except BaseException as e:  # noqa: BLE001
            if isinstance(e, KeyboardInterrupt):
                raise
            time.sleep(delay)
            delay = min(30, delay * 2)
            continue
        if got:
            print("\n\n".join(decision_block(d) for d in got), flush=True)
            return
        time.sleep(0.2)


def main():
    if sys.argv[1:2] == ["hook"]:
        cmd_hook()
        sys.exit(0)
    ap = argparse.ArgumentParser(description="sheepdog: tiny task board for AI agent workflows",
                                 epilog="Env: SHEEPDOG_TOKEN, SHEEPDOG_HOOK_TOKEN (server: a second token accepted only on /api/hook, report only; hook: sent only when SHEEPDOG_TOKEN is unset), SHEEPDOG_URL (client, default http://127.0.0.1:8787), SHEEPDOG_DB, SHEEPDOG_TOOL_EVENTS=0, SHEEPDOG_ALLOW (server: folder roots separated by %s, hooks from elsewhere are dropped), SHEEPDOG_NAME, SHEEPDOG_HOME_URL, SHEEPDOG_COOKIE, SHEEPDOG_CANONICAL_URL, SHEEPDOG_SESSION_IDLE, SHEEPDOG_SESSION_MAX (server: see serve --help), SHEEPDOG_ROUTES (hook: a JSON file that sends hooks to a board by folder; the old BOARD_* names still work)" % os.pathsep)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="run the server")
    s.add_argument("--db", help="database file (default: $SHEEPDOG_DB, else ~/.local/share/sheepdog/board.db)")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8787)
    s.add_argument("--no-auth", action="store_true", help="no token (local dev only)")
    s.add_argument("--hook-token", metavar="TOKEN", help="a second token accepted only on POST /api/hook (default: $SHEEPDOG_HOOK_TOKEN; must differ from the main token)")
    s.add_argument("--allow", action="append", default=[], metavar="DIR", help="accept hooks only from DIR and below (repeatable; adds to $SHEEPDOG_ALLOW; none = every folder)")
    s.add_argument("--name", help="the board's name, shown in the page title and the header (default: $SHEEPDOG_NAME)")
    s.add_argument("--home-url", metavar="URL", help='an "All boards" link in the header, an http or https URL (default: $SHEEPDOG_HOME_URL)')
    s.add_argument("--cookie-name", metavar="NAME", help="the name of the old sign-in cookie this board deletes when a browser still brings it; no cookie is set any more (default: $SHEEPDOG_COOKIE, else board_token_<port>)")
    s.add_argument("--canonical-url", metavar="URL", help="the only URL the board answers at, an http or https URL; a request on another host name is sent there before any sign-in (default: $SHEEPDOG_CANONICAL_URL; none = any host)")
    s.add_argument("--session-idle", metavar="DURATION", help="how long a browser session may sit unused before it ends: whole hours, minutes and seconds, such as 720h, 90m or 1h30m (default: $SHEEPDOG_SESSION_IDLE, else 720h)")
    s.add_argument("--session-max", metavar="DURATION", help="how long a browser session may live in all, counted from its creation, however busy it is: written like --session-idle (default: $SHEEPDOG_SESSION_MAX, else 720h)")
    t = sub.add_parser("task", help="create or update a task")
    t.add_argument("key")
    t.add_argument("--title")
    t.add_argument("--status", choices=STATUSES + ["running"], help="running = building")
    for k in ("project", "branch", "worktree", "mr", "note", "next"):
        t.add_argument("--" + k)
    t.add_argument("--parent", help='make this a sub-task of a big task (one level); --parent "" clears it')
    t.add_argument("--waiting", choices=WAITING, help="who the next step waits on")
    g = sub.add_parser("agent", help="create or update an agent row")
    g.add_argument("id")
    g.add_argument("--task")
    g.add_argument("--name")
    g.add_argument("--model")
    g.add_argument("--status", choices=AGENT_STATUSES)
    r = sub.add_parser("archive", help="archive a task")
    r.add_argument("key")
    sub.add_parser("hook", help="Claude Code hook: JSON on stdin, always exits 0")
    b = sub.add_parser("brief", help="post a review card (markdown + option buttons) to a task")
    b.add_argument("key")
    b.add_argument("--file", required=True, help="markdown file, or - for stdin")
    b.add_argument("--option", action="append", default=[], metavar="'id|Label|hint'", help="repeat up to 5 times")
    b.add_argument("--primary", help="id of the option drawn as the main button")
    b.add_argument("--cwd", default=os.environ.get("PWD") or os.getcwd(), help="folder of the session that owns the task (default $PWD)")
    w = sub.add_parser("wait", help="block until the developer decides on the board, print the decision(s), exit 0")
    w.add_argument("--cwd", default=os.environ.get("PWD") or os.getcwd())
    dn = sub.add_parser("done", help="acknowledge a board decision")
    dn.add_argument("id", type=int)
    op = sub.add_parser("open", help="sign the browser in: open <SHEEPDOG_URL>/#ticket=<one-time ticket>")
    op.add_argument("--print", action="store_true", dest="print_url", help="print the address instead of opening it (good once, for 60 s)")
    a = ap.parse_args()
    if a.cmd == "serve":
        return cmd_serve(a)
    if a.cmd == "wait":
        return cmd_wait(a.cwd)
    if a.cmd == "brief":
        try:
            opts = parse_options(a.option, a.primary)
        except ValueError as e:
            sys.exit(str(e))
        md = sys.stdin.read() if a.file == "-" else open(a.file, encoding="utf-8").read()
        print(json.dumps(call("/api/task/%s/brief" % urllib.parse.quote(a.key, safe=""), {"brief": md, "options": opts, "cwd": a.cwd}), indent=2))
        return
    if a.cmd == "done":
        print(json.dumps(call("/api/decision/%d/done" % a.id, {}), indent=2))
        return
    if a.cmd == "open":
        return cmd_open(a.print_url)
    if a.cmd == "task":
        out = call("/api/task", {"key": a.key, "title": a.title, "status": a.status, "project": a.project, "branch": a.branch,
                                 "worktree": a.worktree, "mr_url": a.mr, "note": a.note,
                                 "next": a.next, "waiting": a.waiting, "parent": a.parent,
                                 "cwd": os.environ.get("PWD") or os.getcwd()})  # lets a reply on a task with no review card find this folder's `sheepdog wait`
    elif a.cmd == "agent":
        out = call("/api/agent", {"id": a.id, "task": a.task, "name": a.name, "model": a.model, "status": a.status})
    else:
        out = call("/api/archive", {"key": a.key})
    print(json.dumps(out, indent=2))


# ---------------------------------------------------------------- the page (web/board.html)
PAGE = board_page(signout=True)  # the page of a board with no name and no home link that asks for a token; each server fills its own (make_server)

if __name__ == "__main__":
    main()
