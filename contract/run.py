#!/usr/bin/env python3
"""Contract test for a sheepdog server (Python today, Go next). Standard library only.

  python3 contract/run.py --server "python3 sheepdog.py serve" --record     write contract/golden/*.json
  python3 contract/run.py --server "python3 sheepdog.py serve"              compare with the golden files; exit 1 on any difference
  python3 contract/run.py --server "./sheepdog-go serve" --cli "python3 sheepdog.py"

It starts the server on a free port with a fresh copy of the fixture database, drives one scripted scenario over HTTP and through
the CLI, records {status, content-type, a few headers, normalized body} per step, then dumps the database. Normalization rules:
contract/README.md. The CLI is always a client; by default the Python one next to this folder.
"""
import argparse
import difflib
import hashlib
import http.client
import json
import os
import re
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from harness import LOCAL_OFF, ROOT, TOKEN, Server, free_port  # noqa: E402
import fixture  # noqa: E402

TS_KEYS = {"ts", "created_at", "updated_at", "started_at", "ended_at", "last_event_at", "done_at", "brief_at", "delivered_at", "end_at", "last_used"}
HEX64 = re.compile(r"[0-9a-f]{64}")
REV_KEYS = {"rev", "cursor"}
JSON_COLS = {"notes", "data", "brief_options"}  # columns that hold JSON text
KEEP_HEADERS = ("Cache-Control", "X-Content-Type-Options", "Content-Security-Policy", "Location", "Set-Cookie", "Retry-After")
SYNTAX = "<json syntax error>"


def norm(v):
    """rules 1 to 3 and 8 of contract/README.md: timestamps and revs become placeholders, events' data is compared parsed, a ticket or a session (64 hex characters, random) is written
    "<64 hex>" and a stored session hash "<hash>"; nothing else changes."""
    if isinstance(v, dict):
        return {k: (norm(jsonish(x)) if k == "data" and isinstance(x, str) and isinstance(jsonish(x), dict) else
                    "<ts>" if k in TS_KEYS and isinstance(x, int) and not isinstance(x, bool) else
                    "<rev>" if k in REV_KEYS and isinstance(x, int) and not isinstance(x, bool) else
                    "<64 hex>" if k in ("ticket", "session") and isinstance(x, str) and HEX64.fullmatch(x) else
                    "<hash>" if k == "hash" and isinstance(x, str) and HEX64.fullmatch(x) else norm(x)) for k, x in v.items()}
    if isinstance(v, list):
        return [norm(x) for x in v]
    return v


def jsonish(text):
    try:
        return json.loads(text)
    except ValueError:
        return text


class Rec:
    def __init__(self, server, cli, tmp):
        self.srv, self.cli_cmd, self.tmp = server, cli, tmp
        self.http_steps, self.cli_steps, self.page_diffs, self.n = [], [], [], 0

    def name(self, name):
        self.n += 1
        return "%03d-%s" % (self.n, name)

    @property
    def cookie(self):
        """the name the sign-in cookie of the server under test had before D30 (and the server still deletes): named after its port, which differs on every run"""
        return "board_token_%d" % self.srv.port

    def note(self, name, **facts):
        """a step that records facts about what a page holds (a title, a link), for pages that are otherwise only recorded as a hash"""
        self.http_steps.append(dict(step=self.name(name), **facts))

    # -- HTTP
    def h(self, name, method, path, body=None, auth=True, hdr=None, page=None, syntax=False, token=TOKEN, addr="127.0.0.1"):
        headers = dict(hdr or {})
        if auth:
            headers["Authorization"] = "Bearer " + token
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        if method == "POST":
            headers.setdefault("Content-Type", "application/json")  # every POST route takes JSON; a step that sends something else says so ("" sends no Content-Type)
        headers = {k: v for k, v in headers.items() if v != ""}
        c = http.client.HTTPConnection(addr, self.srv.port, timeout=60)
        c.request(method, path, body, headers)
        r = c.getresponse()
        data = r.read()
        c.close()
        ct = r.getheader("Content-Type") or ""
        if ct.startswith("application/json"):
            parsed = json.loads(data) if data else ""
            if syntax and r.status == 400 and isinstance(parsed, dict) and "error" in parsed:
                parsed = dict(parsed, error=SYNTAX)  # rule 4
            shown = norm(parsed)
            if r.status == 421 and isinstance(shown, dict) and isinstance(shown.get("error"), str):
                shown["error"] = shown["error"].replace(":%d" % self.srv.port, ":<port>")  # rule 7: the canonical URL in the answer names the port of the server under test
        elif ct.startswith("text/html") or ct.startswith("image/"):
            shown = {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
            if page:
                with open(os.path.join(HERE, "baseline-pages", page), "rb") as f:
                    want = f.read()
                if want != data:
                    self.page_diffs.append("%s differs from baseline-pages/%s (%d vs %d bytes, first difference at byte %d)" % (
                        name, page, len(data), len(want), next((i for i, (a, b) in enumerate(zip(data, want)) if a != b), min(len(data), len(want)))))
            parsed = data
        else:
            parsed = data.decode("utf-8", "replace")
            shown = parsed
        self.last = r  # for a stage that needs a header the record leaves out (the value of a Set-Cookie)
        # the zone shift (LOCAL_OFF) is not part of the contract: it is recorded as off=0
        step = {"step": self.name(name), "request": ("%s %s" % (method, path)).replace("off=%d" % LOCAL_OFF, "off=0"), "status": r.status, "content_type": ct,
                "headers": {k: re.sub(r"#ticket=[0-9a-f]{64}", "#ticket=<64 hex>", r.getheader(k).replace(self.cookie, "board_token_<port>").replace(":%d" % self.srv.port, ":<port>")) for k in KEEP_HEADERS if r.getheader(k) is not None}, "body": shown}
        self.http_steps.append(step)
        return r.status, parsed

    def post(self, name, path, body=None, **kw):
        return self.h(name, "POST", path, {} if body is None else body, **kw)

    def get(self, name, path, **kw):
        return self.h(name, "GET", path, **kw)

    # -- CLI
    def cli_env(self):
        return dict(os.environ, SHEEPDOG_URL=self.srv.url, SHEEPDOG_TOKEN=TOKEN, SHEEPDOG_HOOK_TOKEN="", SHEEPDOG_ROUTES="", TZ="UTC", PWD="/work/cli")

    def cli(self, name, args, stdin=None):
        p = subprocess.run(self.cli_cmd + args, env=self.cli_env(), input=stdin, capture_output=True, text=True, timeout=60)
        return self.cli_record(name, args, p.returncode, p.stdout, p.stderr, stdin)

    def cli_record(self, name, args, code, out, err, stdin=None):
        shown = re.sub(r"#ticket=[0-9a-f]{64}", "#ticket=<64 hex>", out).replace(":%d" % self.srv.port, ":<port>")  # an address `open --print` gives: the port and the ticket differ on every run
        step = {"step": self.name(name), "args": " ".join(args).replace(self.tmp, "<tmp>"), "stdin": stdin and stdin[:80], "exit": code,
                "stdout": norm(jsonish(shown)) if shown.strip() else "", "stderr": err.strip()}
        self.cli_steps.append(step)
        return jsonish(out)

    def md(self, text):
        p = os.path.join(self.tmp, "m%d.md" % self.n)
        with open(p, "w") as f:
            f.write(text)
        return p


def hook(sid="sess-e2e", cwd="/work/e2e", **p):
    return dict({"session_id": sid, "cwd": cwd}, **p)


def scenario(r):
    # ---------------------------------------------------------------- pages and auth
    r.get("board-page", "/", page="board.html")
    r.get("board-page-no-token", "/", auth=False, hdr={"Accept": "text/html"}, page="board.html")  # the same bytes for everyone: it holds no board data
    r.get("board-page-no-token-plain", "/", auth=False, page="board.html")
    r.get("board-page-bad-token", "/", token="nope", page="board.html")
    r.get("state-no-token", "/api/state", auth=False)
    r.get("state-bad-token", "/api/state", token="nope")
    r.get("standup-lowercase-bearer", "/api/standup?off=0", auth=False, hdr={"Authorization": "bearer " + TOKEN})
    r.get("token-query-right-token-goes-to-the-front-page", "/?token=" + TOKEN, auth=False)  # an old link: the front page whatever the token, never compared: no ticket, no cookie, the same answer as a wrong one
    r.get("token-query-wrong", "/?token=wrong", auth=False)  # to the front page; it never counts against the throttle at the end
    r.get("token-query-wrong-html", "/?token=wrong", auth=False, hdr={"Accept": "text/html"})
    r.get("cookie-signs-nobody-in", "/api/standup?off=0", auth=False, hdr={"Cookie": "other=1; %s=%s" % (r.cookie, urllib.parse.quote(TOKEN))})  # no cookie authenticates anything; the old one is deleted
    r.get("cookie-wrong-value", "/api/standup?off=0", auth=False, hdr={"Cookie": r.cookie + "=wrong"})
    r.post("post-no-token", "/api/task", {"key": "X"}, auth=False)
    r.post("post-unknown-no-token", "/api/nope", auth=False)
    r.get("architecture", "/architecture", page="architecture.html")
    r.get("architecture-no-token", "/architecture", auth=False, page="architecture.html")  # public: routes, tables and numbers are no board data
    for n in ("icon-126.png", "icon-64.png", "favicon-32.png", "hero.png"):
        r.get("brand-" + n, "/brand/" + n, auth=False)
    r.get("brand-with-token-too", "/brand/icon-64.png", auth=True)
    r.get("brand-unknown", "/brand/nope.png", auth=False)
    r.get("brand-not-listed-file", "/brand/brand-sheet.png", auth=False)
    r.get("brand-traversal-dots", "/brand/../sheepdog.py", auth=False)
    r.get("brand-traversal-encoded", "/brand/..%2Fsheepdog.py", auth=False)
    r.get("brand-traversal-encoded-dots", "/brand/%2e%2e/README.md", auth=False)
    r.get("brand-empty-name", "/brand/", auth=False)
    r.post("login-is-gone-no-token", "/login", {"token": "wrong"}, auth=False, hdr={"Accept": "text/html"})
    r.post("login-is-gone", "/login", {})
    r.post("login-form-of-an-old-page", "/login", b"token=wrong", auth=False, hdr={"Content-Type": "application/x-www-form-urlencoded", "Accept": "text/html"})  # not JSON: refused before the route is looked at
    r.get("signout-is-an-old-link", "/signout", auth=False)  # the page signs out by itself
    # a request-target that starts with // is read with one slash, by both servers (<board>//#ticket= still opens the page)
    r.get("board-page-double-slash", "//", auth=False, hdr={"Accept": "text/html"}, page="board.html")
    r.get("board-page-double-slash-and-query", "//?x=1", auth=False, page="board.html")
    r.get("standup-double-slash", "//api/standup?off=0")
    r.get("unknown-triple-slash", "///nope", auth=False)

    # ---------------------------------------------------------------- reads on the fixture
    _, st = r.get("state-full", "/api/state")
    cursor = st["cursor"]
    r.get("state-empty-delta", "/api/state?since=%d" % cursor)
    r.get("state-since-garbage", "/api/state?since=abc")
    r.get("state-since-negative", "/api/state?since=-5")
    r.get("standup-utc", "/api/standup?off=%d" % LOCAL_OFF)
    r.get("standup-default-tz", "/api/standup")
    r.get("standup-garbage-off", "/api/standup?off=abc")
    r.get("events-f3", "/api/task/F3/events")
    r.get("events-t3-from-hook", "/api/task/T3/events")
    r.get("events-unknown-task", "/api/task/NOPE/events")
    r.get("events-escaped-key", "/api/task/F%203/events")
    r.get("unknown-get", "/api/nope")
    r.get("get-on-post-route", "/api/hook")
    r.post("post-on-get-route", "/api/state")
    r.post("post-root", "/")
    r.post("post-unknown", "/api/nope")

    # ---------------------------------------------------------------- tasks
    r.post("task-create", "/api/task", {"key": "N1", "title": "New task", "project": "gamma", "branch": "feat/n1", "worktree": "/work/gamma/n1",
                                        "mr_url": "https://gitlab.example.com/g/p/-/merge_requests/9", "next": "start", "waiting": "agent", "note": "first note"})
    r.post("task-update-status-alias", "/api/task", {"key": "N1", "status": "running"})
    r.post("task-update-same-status", "/api/task", {"key": "N1", "status": "building", "title": "Renamed"})
    r.post("task-done", "/api/task", {"key": "N1", "status": "done", "note": "token=abc123secret all good"})
    r.post("task-reopen", "/api/task", {"key": "N1", "status": "testing"})
    r.post("task-dropped-create", "/api/task", {"key": "N4", "title": "Dropped job", "status": "dropped", "waiting": "me"})  # over, never needs you, has an end
    r.post("task-drop-running", "/api/task", {"key": "N5", "title": "Dropped later", "status": "building", "waiting": "me"})
    r.post("task-drop-running-then", "/api/task", {"key": "N5", "status": "dropped"})
    r.post("task-secrets-redacted", "/api/task", {"key": "N1", "next": "use Authorization: Bearer abcdefghijkl123 and password=hunter22", "note": "AKIA" + "ABCDEFGHIJKLMNOP key"})
    r.post("task-minimal", "/api/task", {"key": "N2"})
    r.post("task-title-clip-500", "/api/task", {"key": "N3", "title": "t" * 600})
    r.post("task-notes-clip", "/api/task", {"key": "N3", "note": "n" * 20100})
    r.post("task-waiting-clear", "/api/task", {"key": "N1", "waiting": ""})
    r.post("task-bad-key", "/api/task", {"key": "bad key!"})
    r.post("task-no-key", "/api/task", {})
    r.post("task-bad-waiting", "/api/task", {"key": "N1", "waiting": "nobody"})
    r.post("task-bad-status", "/api/task", {"key": "N1", "status": "flying"})
    r.post("task-relative-worktree", "/api/task", {"key": "N1", "worktree": "rel/path"})
    r.post("task-bad-mr", "/api/task", {"key": "N1", "mr_url": "ftp://x"})
    r.post("task-parent-set", "/api/task", {"key": "N2", "parent": "N1"})
    r.post("task-parent-self", "/api/task", {"key": "N1", "parent": "N1"})
    r.post("task-parent-missing", "/api/task", {"key": "N3", "parent": "ZZZ"})
    r.post("task-parent-is-child", "/api/task", {"key": "N3", "parent": "N2"})
    r.post("task-parent-with-kids-cannot-be-child", "/api/task", {"key": "N1", "parent": "F1"})
    r.post("task-parent-clear", "/api/task", {"key": "N2", "parent": ""})
    r.post("task-new-child-of-fixture-parent", "/api/task", {"key": "C4", "title": "Another sub-task", "status": "analysing", "parent": "P1"})
    r.post("task-empty-body", "/api/task", None)
    r.get("task-get-after", "/api/task/N1/events")

    # ---------------------------------------------------------------- agents
    r.post("agent-create", "/api/agent", {"id": "ag-n1", "task": "N1", "name": "Task 1 worker", "model": "sonnet", "status": "running", "tokens": 100})
    r.post("agent-update-done", "/api/agent", {"id": "ag-n1", "status": "done", "tokens": 250})
    r.post("agent-task-key-alias", "/api/agent", {"id": "ag-n2", "task_key": "N3"})
    r.post("agent-no-task", "/api/agent", {"id": "ag-n3", "name": "Task 5 loose"})
    r.post("agent-failed", "/api/agent", {"id": "ag-n3", "status": "failed"})
    r.post("agent-long-id-and-name", "/api/agent", {"id": "i" * 150, "name": "x" * 300})
    r.post("agent-bad-status", "/api/agent", {"id": "ag-n1", "status": "sleeping"})
    r.post("agent-no-id", "/api/agent", {})
    r.post("agent-unknown-task", "/api/agent", {"id": "ag-n4", "task": "NOPE"})

    # ---------------------------------------------------------------- archive
    r.post("archive-ok", "/api/archive", {"key": "N3"})
    r.post("archive-unknown", "/api/archive", {"key": "NOPE"})
    r.post("archive-no-key", "/api/archive", {})

    # ---------------------------------------------------------------- briefs
    r.post("brief-ok", "/api/task/N1/brief", {"brief": "# Review N1\n\nAll good, token=zzzzzzzz1\n", "cwd": "/work/n1",
                                              "options": [{"id": "merge", "label": "Approve and merge", "hint": "ships it", "primary": True}, {"id": "hold", "label": "Hold"}]})
    r.post("brief-on-done-task-keeps-status", "/api/task/F6/brief", {"brief": "late card"})
    r.post("brief-on-dropped-task-keeps-status", "/api/task/N4/brief", {"brief": "late card"})
    r.post("brief-empty", "/api/task/N1/brief", {"brief": "   "})
    r.post("brief-too-many-options", "/api/task/N1/brief", {"brief": "x", "options": [{"id": "o%d" % i, "label": "L"} for i in range(6)]})
    r.post("brief-options-not-list", "/api/task/N1/brief", {"brief": "x", "options": "merge"})
    r.post("brief-bad-option-id", "/api/task/N1/brief", {"brief": "x", "options": [{"id": "Bad Id", "label": "L"}]})
    r.post("brief-option-no-label", "/api/task/N1/brief", {"brief": "x", "options": [{"id": "ok"}]})
    r.post("brief-duplicate-option", "/api/task/N1/brief", {"brief": "x", "options": [{"id": "a", "label": "A"}, {"id": "a", "label": "B"}]})
    r.post("brief-relative-cwd", "/api/task/N1/brief", {"brief": "x", "cwd": "rel"})
    r.post("brief-unknown-task", "/api/task/NOPE/brief", {"brief": "x"})
    r.post("brief-clipped-to-20000", "/api/task/N2/brief", {"brief": "b" * 20500, "cwd": "/work/n2", "options": [{"id": "go", "label": "L" * 100, "hint": "h" * 300}]})

    # ---------------------------------------------------------------- decisions, wait, done
    _, d = r.post("decision-option", "/api/task/N1/decision", {"action": "option", "option": "hold"})
    _, d = r.post("decision-approve-no-row", "/api/task/F12/decision", {"action": "approve"})
    r.post("decision-unknown-option", "/api/task/N1/decision", {"action": "option", "option": "zzz"})
    r.post("decision-reply-empty", "/api/task/N1/decision", {"action": "reply", "text": "  "})
    r.post("decision-bad-action", "/api/task/N1/decision", {"action": "dance"})
    r.post("decision-no-action", "/api/task/N1/decision", {})
    r.post("decision-reply-too-long", "/api/task/N1/decision", {"action": "reply", "text": "r" * 20001})
    r.post("decision-reply-exactly-max", "/api/task/N2/decision", {"action": "reply", "text": "m" * 20000})
    r.post("decision-unknown-task", "/api/task/NOPE/decision", {"action": "approve"})
    r.post("decision-no-cwd-reply", "/api/task/F1/decision", {"action": "reply", "text": "no brief cwd, only a note"})
    r.get("wait-relative-cwd", "/api/decisions/wait?cwd=rel")
    r.get("wait-no-cwd", "/api/decisions/wait")
    _, got = r.get("wait-claims-under-folder", "/api/decisions/wait?cwd=/work/alpha&timeout=0")  # F4's pending decision from the fixture
    r.get("wait-nothing-left", "/api/decisions/wait?cwd=/work/alpha&timeout=-5")
    r.post("decision-after-waiter-seen", "/api/task/F13/decision", {"action": "reply", "text": "rename it, then merge"})  # waiter is true now
    r.get("wait-claims-second", "/api/decisions/wait?cwd=/work/alpha/f13&timeout=0")
    r.get("events-f13-has-no-notes", "/api/task/F13/events")
    ids = [x["id"] for x in got] + [1]
    r.post("done-ok", "/api/decision/%d/done" % ids[0], {})
    r.post("done-again", "/api/decision/%d/done" % ids[0], {})
    r.post("done-unknown", "/api/decision/99999/done", {})
    r.post("done-fixture-delivered", "/api/decision/2/done", {})

    # ---------------------------------------------------------------- raw hook payloads, one per event type
    r.post("hook-session-start", "/api/hook", hook(hook_event_name="SessionStart", source="startup", model="claude-opus"))
    r.post("hook-session-start-bare", "/api/hook", hook(hook_event_name="SessionStart"))
    r.post("hook-session-end", "/api/hook", hook(hook_event_name="SessionEnd", reason="clear"))
    r.post("hook-prompt-no-decisions", "/api/hook", hook(hook_event_name="UserPromptSubmit", prompt="hello token=abcd1234 world " + "p" * 300))
    r.post("hook-prompt-no-cwd", "/api/hook", {"hook_event_name": "UserPromptSubmit", "session_id": "s-nocwd", "prompt": "x"})
    r.post("task-for-hook-link", "/api/task", {"key": "E1", "title": "Linked by worktree", "worktree": "/work/e2e/e1", "status": "building"})
    r.post("hook-notification", "/api/hook", hook(cwd="/work/e2e/e1/sub", hook_event_name="Notification", message="Claude needs your permission", notification_type="permission_prompt"))
    r.post("hook-stop", "/api/hook", hook(cwd="/work/e2e/e1", hook_event_name="Stop"))
    r.post("hook-pre-agent", "/api/hook", hook(hook_event_name="PreToolUse", tool_name="Agent", tool_use_id="tu-77",
                                                tool_input={"description": "Task 77 Build the widget", "subagent_type": "general-purpose", "model": "sonnet", "prompt": "ignored"}))
    r.post("hook-pre-agent-repeat", "/api/hook", hook(hook_event_name="PreToolUse", tool_name="Agent", tool_use_id="tu-77",
                                                       tool_input={"description": "Task 77 Build the widget", "subagent_type": "general-purpose"}))
    r.post("hook-subagent-start-adopts", "/api/hook", hook(hook_event_name="SubagentStart", agent_id="ag-77", agent_type="general-purpose"))
    r.post("hook-subagent-start-no-id", "/api/hook", hook(hook_event_name="SubagentStart", agent_type="Explore"))
    r.post("hook-post-bash-counts", "/api/hook", hook(hook_event_name="PostToolUse", agent_id="ag-77", tool_name="Bash", tool_input={"command": "make test token=secretvalue1"},
                                                       tool_response={"stdout": "ok"}))
    r.post("hook-post-edit", "/api/hook", hook(cwd="/work/e2e/e1", hook_event_name="PostToolUse", tool_name="Edit", tool_input={"file_path": "/work/e2e/e1/a.go"}))
    r.post("hook-post-grep", "/api/hook", hook(cwd="/work/e2e/e1", hook_event_name="PostToolUse", tool_name="Grep", tool_input={"pattern": "TODO"}))
    r.post("hook-post-glob-path", "/api/hook", hook(cwd="/work/e2e/e1", hook_event_name="PostToolUse", tool_name="Glob", tool_input={"path": "/work/e2e/e1/src"}))
    r.post("hook-post-no-detail", "/api/hook", hook(cwd="/work/e2e/e1", hook_event_name="PostToolUse", tool_name="TodoWrite"))
    r.post("hook-pre-ordinary-ignored", "/api/hook", hook(hook_event_name="PreToolUse", tool_name="Bash", tool_input={"command": "ls"}))
    r.post("hook-pre-sendmessage-relinks", "/api/hook", hook(hook_event_name="PreToolUse", tool_name="SendMessage", tool_input={"to": "ag-77", "message": "Task 78 now do the other thing"}))
    r.post("hook-pre-sendmessage-no-prefix", "/api/hook", hook(hook_event_name="PreToolUse", tool_name="SendMessage", tool_input={"to": "ag-77", "message": "just talk"}))
    r.post("hook-failure-bash", "/api/hook", hook(hook_event_name="PostToolUseFailure", agent_id="ag-77", tool_name="Bash", tool_input={"command": "make build password=swordfish99"},
                                                   error="Exit code 2\n" + "\n".join("line %d token=tok%08d" % (i, i) for i in range(60)),
                                                   tool_response={"stderr": "boom\nsecret=s3cr3tvalue", "stdout": "partial", "exit_code": 2}, duration_ms=4321))
    r.post("hook-failure-exit-from-error", "/api/hook", hook(cwd="/work/e2e/e1", hook_event_name="PostToolUseFailure", tool_name="Bash", tool_input={"command": "false"}, error="Exit code 1"))
    r.post("hook-failure-exit-code-top-level", "/api/hook", hook(cwd="/work/e2e/e1", hook_event_name="PostToolUseFailure", tool_name="Bash", tool_input={"command": "x"}, error="oops", exit_code="9"))
    r.post("hook-failure-string-response", "/api/hook", hook(cwd="/work/e2e/e1", hook_event_name="PostToolUseFailure", tool_name="Read", tool_input={"file_path": "/nope"}, tool_response="no such file"))
    r.post("hook-failure-huge-output", "/api/hook", hook(cwd="/work/e2e/e1", hook_event_name="PostToolUseFailure", tool_name="Bash", tool_input={"command": "c" * 3000},
                                                          error="Exit code 3", tool_response={"stderr": "L" * 90000}))
    r.post("hook-pre-agent-bg", "/api/hook", hook(hook_event_name="PreToolUse", tool_name="Agent", tool_use_id="tu-79", tool_input={"description": "Task 79 background job", "subagent_type": "Explore"}))
    r.post("hook-post-agent-async", "/api/hook", hook(hook_event_name="PostToolUse", tool_name="Agent", tool_use_id="tu-79", tool_input={"description": "Task 79 background job", "subagent_type": "Explore"},
                                                       tool_response={"status": "async_launched", "agentId": "ag-79"}))
    r.post("hook-post-agent-done", "/api/hook", hook(hook_event_name="PostToolUse", tool_name="Agent", tool_use_id="tu-79", tool_input={"description": "Task 79 background job", "subagent_type": "Explore"},
                                                      tool_response={"status": "completed", "agentId": "ag-79", "totalTokens": 4242, "totalToolUseCount": 7, "resolvedModel": "claude-sonnet"}))
    r.post("hook-pre-agent-fails", "/api/hook", hook(hook_event_name="PreToolUse", tool_name="Task", tool_use_id="tu-80", tool_input={"description": "Task 80 doomed", "model": "haiku"}))
    r.post("hook-post-agent-failure", "/api/hook", hook(hook_event_name="PostToolUseFailure", tool_name="Task", tool_use_id="tu-80", tool_input={"description": "Task 80 doomed", "model": "haiku"}, error="boom"))
    r.post("hook-post-agent-without-pre", "/api/hook", hook(hook_event_name="PostToolUse", tool_name="Agent", tool_use_id="tu-81", tool_input={"description": "Task 81 late hook", "subagent_type": "general-purpose"},
                                                             tool_response={"status": "completed", "agentId": "ag-late", "totalTokens": 5}))
    r.post("hook-subagent-stop", "/api/hook", hook(hook_event_name="SubagentStop", agent_id="ag-77", agent_type="general-purpose"))
    r.post("hook-unknown-event", "/api/hook", hook(cwd="/work/e2e/e1", hook_event_name="PreCompact", trigger="auto"))
    r.post("hook-tool-input-not-dict", "/api/hook", hook(hook_event_name="PostToolUse", tool_name="Bash", tool_input="ls", tool_response=[1]))
    r.post("hook-agent-id-not-string", "/api/hook", hook(hook_event_name="PostToolUse", tool_name="Bash", agent_id=5, tool_input={"command": "x"}))
    r.post("hook-missing-event-name", "/api/hook", hook(tool_name="Bash"))
    r.post("hook-empty-body", "/api/hook", None)
    r.post("task-for-hook-delivery", "/api/task", {"key": "E2", "title": "Decision by prompt hook", "worktree": "/work/e3/e2"})
    r.post("brief-for-hook-delivery", "/api/task/E2/brief", {"brief": "## E2\nship it?", "cwd": "/work/e3", "options": [{"id": "ship", "label": "Ship", "primary": True}]})
    r.post("decision-for-hook-delivery", "/api/task/E2/decision", {"action": "option", "option": "ship"})
    r.post("hook-prompt-parent-folder-no-delivery", "/api/hook", hook(sid="s-up", cwd="/work", hook_event_name="UserPromptSubmit", prompt="from the parent folder"))
    r.post("hook-prompt-sibling-no-delivery", "/api/hook", hook(sid="s-sib", cwd="/work/e3x", hook_event_name="UserPromptSubmit", prompt="from a sibling folder"))
    r.post("hook-prompt-delivers-decision", "/api/hook", hook(sid="s-deliver", cwd="/work/e3/sub/dir", hook_event_name="UserPromptSubmit", prompt="do the next thing"))
    r.post("hook-prompt-delivers-only-once", "/api/hook", hook(sid="s-deliver-2", cwd="/work/e3", hook_event_name="UserPromptSubmit", prompt="again"))
    r.get("events-t77", "/api/task/T77/events")
    r.get("events-t78", "/api/task/T78/events")
    r.get("events-e1", "/api/task/E1/events")
    r.get("events-e2", "/api/task/E2/events")

    # ---------------------------------------------------------------- request body limits and syntax errors
    r.post("bad-json", "/api/task", b"{not json", syntax=True)
    r.post("bad-json-hook", "/api/hook", b"nope", syntax=True)
    r.post("json-array-body", "/api/task", [1, 2])
    r.post("json-scalar-body", "/api/agent", b"5")
    r.post("body-over-1mb", "/api/task", b'{"key":"BIG","title":"' + b"x" * (1 << 20) + b'"}')
    r.post("hook-body-1mb-ok", "/api/hook", hook(cwd="/work/e2e/e1", hook_event_name="PostToolUseFailure", tool_name="Bash", tool_input={"command": "x"}, error="y" * (1 << 20)))
    r.post("hook-body-over-8mb", "/api/hook", b'{"hook_event_name":"Stop","pad":"' + b"x" * (8 << 20) + b'"}')

    # ---------------------------------------------------------------- the state after all that
    _, st2 = r.get("state-delta-since-first-cursor", "/api/state?since=%d" % cursor)
    r.get("state-full-end", "/api/state")
    r.get("standup-end", "/api/standup?off=%d" % LOCAL_OFF)
    r.get("architecture-end", "/architecture")

    # ---------------------------------------------------------------- the CLI (client side of the same routes)
    cli_scenario(r)

    # ---------------------------------------------------------------- sign-in throttle (last: only a wrong token at /api/session counts, five per address per minute)
    r.post("session-wrong-ticket-is-not-counted", "/api/session", {"ticket": "0" * 64}, auth=False)  # a wrong ticket: 401, never counted
    r.get("token-query-wrong-again", "/?token=wrong", auth=False)  # nor is a wrong /?token= link: four uncounted failures by now (three wrong links and a wrong ticket)
    for n in range(1, 6):
        r.post("session-wrong-token-%d-of-5" % n, "/api/session", {"token": "wrong"}, auth=False)
    r.post("session-sixth-wrong-token-throttled", "/api/session", {"token": "wrong"}, auth=False)
    r.post("session-right-token-also-throttled", "/api/session", {"token": TOKEN}, auth=False)
    r.get("token-query-right-token-is-not-throttled", "/?token=" + TOKEN, auth=False)  # the old link is not the form: the front page, throttle or not
    r.post("session-ticket-is-not-throttled", "/api/session", {"ticket": r.post("ticket-while-throttled", "/api/tickets")[1]["ticket"]}, auth=False)
    r.post("session-wrong-ticket-is-not-throttled", "/api/session", {"ticket": "0" * 64}, auth=False)  # a 401, not a 429
    r.post("session-bad-body-is-not-throttled", "/api/session", {}, auth=False)  # a 400: it is no guess


def cli_scenario(r):
    # the long-poll of the wait step starts here, long before the decision is made: starting a process and having it connect took longer than a fixed sleep on a busy machine
    wait = subprocess.Popen(r.cli_cmd + ["wait", "--cwd", "/work/gamma"], env=r.cli_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        cli_steps(r, wait)
    finally:
        if wait.poll() is None:  # a step failed before it delivered: `wait` would retry for ever against a server that is gone
            wait.kill()
            wait.wait()


def cli_steps(r, wait):
    r.cli("task-create", ["task", "G1", "--title", "CLI task", "--project", "gamma", "--branch", "feat/g1", "--worktree", "/work/gamma/g1",
                          "--mr", "https://gitlab.example.com/g/p/-/merge_requests/11", "--next", "begin", "--waiting", "agent", "--note", "created by the CLI"])
    r.cli("task-status-running", ["task", "G1", "--status", "running"])
    r.cli("task-parent", ["task", "G2", "--title", "CLI sub-task", "--parent", "G1"])
    r.cli("task-parent-clear", ["task", "G2", "--parent", ""])
    r.cli("task-server-error", ["task", "G1", "--worktree", "relative"])
    r.cli("agent-create", ["agent", "cli-ag", "--task", "G1", "--name", "Task 1 cli agent", "--model", "opus", "--status", "running"])
    r.cli("agent-done", ["agent", "cli-ag", "--status", "done"])
    r.cli("agent-server-error", ["agent", "cli-ag2", "--task", "NOPE"])
    brief = r.md("# Review G1\n\nLooks fine.\n\n- [ ] item\n")
    r.cli("brief-options", ["brief", "G1", "--file", brief, "--option", "go|Go ahead|ships it", "--option", "stop|Stop", "--option", "rework|Rework|needs changes",
                            "--primary", "go", "--cwd", "/work/gamma/g1"])
    r.cli("brief-stdin", ["brief", "G2", "--file", "-", "--cwd", "/work/gamma/g2"], stdin="## from stdin\nbody\n")
    r.cli("brief-bad-primary", ["brief", "G1", "--file", brief, "--option", "go|Go", "--primary", "nope"])
    r.cli("brief-too-many", ["brief", "G1", "--file", brief] + sum([["--option", "o%d|L" % i] for i in range(6)], []))
    r.cli("brief-unknown-task", ["brief", "NOPE", "--file", brief])
    # wait: the long-poll started first (see the top), the developer then decides on the board, the poll delivers it
    time.sleep(1.5)
    _, dec = r.post("cli-wait-decision-while-waiting", "/api/task/G1/decision", {"action": "option", "option": "go"})
    out, err = wait.communicate(timeout=30)
    r.cli_record("wait-delivers-decision", ["wait", "--cwd", "/work/gamma"], wait.returncode, out, err)
    did = int(out.split("#", 1)[1].split()[0])
    r.cli("done", ["done", str(did)])
    r.cli("done-unknown", ["done", "99999"])
    r.cli("archive", ["archive", "G2"])
    r.cli("archive-unknown", ["archive", "NOPE"])
    link = r.cli("open-print-gives-a-ticket-address", ["open", "--print"])  # `open` itself starts a browser: --print is what a contract can run
    r.post("open-ticket-signs-in", "/api/session", {"ticket": link.strip().split("#ticket=")[1]}, auth=False)
    # the hook command: reduces the payload, posts it, prints the reply only when decisions wait, always exits 0
    r.post("cli-hook-task", "/api/task", {"key": "H1", "title": "Hook CLI task", "worktree": "/work/hk/h1"})
    r.post("cli-hook-brief", "/api/task/H1/brief", {"brief": "## H1\ngo?", "cwd": "/work/hk", "options": [{"id": "yes", "label": "Yes"}]})
    r.post("cli-hook-decision", "/api/task/H1/decision", {"action": "reply", "text": "yes, and add a test"})
    r.cli("hook-prompt-delivers", ["hook"], stdin=json.dumps(hook(sid="s-cli", cwd="/work/hk/h1", hook_event_name="UserPromptSubmit", prompt="next", transcript_path="/x")))
    r.cli("hook-prompt-second-time-empty", ["hook"], stdin=json.dumps(hook(sid="s-cli", cwd="/work/hk/h1", hook_event_name="UserPromptSubmit", prompt="next")))
    r.cli("hook-session-start", ["hook"], stdin=json.dumps(hook(cwd="/work/hk/h1", hook_event_name="SessionStart", source="resume", model="m", transcript_path="/x")))
    r.cli("hook-post-bash", ["hook"], stdin=json.dumps(hook(cwd="/work/hk/h1", hook_event_name="PostToolUse", tool_name="Bash", tool_input={"command": "go test ./...", "timeout": 5, "junk": 1},
                                                           tool_response={"stdout": "x" * 5000})))
    r.cli("hook-failure-bash", ["hook"], stdin=json.dumps(hook(cwd="/work/hk/h1", hook_event_name="PostToolUseFailure", tool_name="Bash", tool_input={"command": "go vet"},
                                                              error="Exit code 4\n" + "e" * 25000, tool_response={"stderr": "s" * 30000, "exit_code": 4}, duration_ms=88)))
    r.cli("hook-pre-agent", ["hook"], stdin=json.dumps(hook(cwd="/work/hk/h1", hook_event_name="PreToolUse", tool_name="Agent", tool_use_id="tu-cli",
                                                           tool_input={"description": "Task 90 via cli hook", "subagent_type": "general-purpose", "prompt": "dropped"})))
    r.cli("hook-post-agent", ["hook"], stdin=json.dumps(hook(cwd="/work/hk/h1", hook_event_name="PostToolUse", tool_name="Agent", tool_use_id="tu-cli",
                                                            tool_input={"description": "Task 90 via cli hook"}, tool_response={"status": "completed", "agentId": "ag-cli", "totalTokens": 9, "extra": "dropped"})))
    r.cli("hook-pre-ordinary-ignored", ["hook"], stdin=json.dumps(hook(hook_event_name="PreToolUse", tool_name="Read", tool_input={"file_path": "/x"})))
    r.cli("hook-subagent-stop", ["hook"], stdin=json.dumps(hook(hook_event_name="SubagentStop", agent_id="ag-cli", agent_type="general-purpose")))
    r.cli("hook-garbage-stdin-exits-0", ["hook"], stdin="not json at all")
    r.cli("hook-empty-stdin-exits-0", ["hook"], stdin="")
    r.get("cli-state-end", "/api/state")


# ---------------------------------------------------------------- database dump
def dump_db(path):
    """schema (sql with whitespace collapsed) and every table's rows in rowid order, JSON columns parsed, timestamps and revs normalized."""
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    out = {"schema": {}, "rows": {}}
    for row in c.execute("SELECT type, name, tbl_name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_autoindex%' ORDER BY type, name"):
        out["schema"]["%s %s" % (row["type"], row["name"])] = " ".join((row["sql"] or "").split())
    for t in [r["name"] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]:
        rows = []
        for rw in c.execute("SELECT * FROM %s ORDER BY rowid" % t):
            d = dict(rw)
            for k in JSON_COLS & set(d):
                d[k] = jsonish(d[k]) if d[k] is not None else None
            rows.append(norm(d))
        out["rows"][t] = rows
    c.close()
    return out


# ---------------------------------------------------------------- stages
def alt_stage(cmd, tmp, cli_cmd):
    """no auth, SHEEPDOG_TOOL_EVENTS=0, a fresh empty database: the config switches, and the schema a new database gets."""
    db = os.path.join(tmp, "alt.db")
    srv = Server(cmd, db, no_auth=True, env={"SHEEPDOG_TOOL_EVENTS": "0"})
    r = Rec(srv, cli_cmd, tmp)
    try:
        r.get("state-without-token", "/api/state", auth=False)
        r.get("board-without-token", "/", auth=False)
        r.get("token-query-ignored", "/?token=anything", auth=False)
        r.post("login-is-gone-when-no-auth", "/login", {"token": "x"}, auth=False)
        r.post("task-without-token", "/api/task", {"key": "A1", "title": "no auth"}, auth=False)
        r.post("hook-ordinary-tool-skipped", "/api/hook", hook(hook_event_name="PostToolUse", tool_name="Bash", tool_input={"command": "ls"}), auth=False)
        r.post("hook-ordinary-failure-still-logged", "/api/hook", hook(hook_event_name="PostToolUseFailure", tool_name="Bash", tool_input={"command": "ls"}, error="Exit code 1"), auth=False)
        r.post("hook-agent-tool-still-logged", "/api/hook", hook(hook_event_name="PostToolUse", tool_name="Agent", tool_use_id="tu-a", tool_input={"description": "Task 5 alt"}, tool_response={"status": "completed"}), auth=False)
        r.get("state-end", "/api/state", auth=False)
        r.get("wait-without-token", "/api/decisions/wait?cwd=/work/x&timeout=0", auth=False)  # no token to send, so none is asked for
    finally:
        srv.stop()
    return {"steps": r.http_steps, "db": dump_db(db)}, r.page_diffs


def allow_stage(cmd, tmp, cli_cmd):
    """hooks accepted only from SHEEPDOG_ALLOW (/work/inside) plus --allow (/work/also): outside hooks are dropped with the normal empty
    reply and change nothing, a prompt from outside never delivers, a hook with no cwd is accepted, API and CLI calls are not filtered."""
    db = os.path.join(tmp, "allow.db")
    srv = Server(cmd, db, env={"SHEEPDOG_ALLOW": "/work/inside"}, args=["--allow", "/work/also"])
    r = Rec(srv, cli_cmd, tmp)
    try:
        _, st = r.get("state-empty", "/api/state")
        r.post("task-outside-folder-not-filtered", "/api/task", {"key": "A1", "title": "api calls are not filtered", "worktree": "/work/elsewhere/wt"})
        r.post("brief-for-allowed-folder", "/api/task/A1/brief", {"brief": "## A1\nok?", "cwd": "/work/inside", "options": [{"id": "go", "label": "Go"}]})
        r.post("decision-pending", "/api/task/A1/decision", {"action": "option", "option": "go"})
        _, cur = r.get("state-before-hooks", "/api/state")
        r.post("hook-outside-dropped", "/api/hook", hook(cwd="/work/elsewhere/wt", hook_event_name="SessionStart", source="startup"))
        r.post("hook-sibling-prefix-dropped", "/api/hook", hook(cwd="/work/inside-old", hook_event_name="SessionStart", source="startup"))
        r.post("hook-relative-cwd-dropped", "/api/hook", hook(cwd="work/inside", hook_event_name="SessionStart", source="startup"))
        r.post("hook-outside-agent-dropped", "/api/hook", hook(cwd="/work/elsewhere", hook_event_name="PreToolUse", tool_name="Agent", tool_use_id="tu-o", tool_input={"description": "Task 9 outside"}))
        r.post("hook-outside-prompt-never-delivers", "/api/hook", hook(cwd="/work/elsewhere/wt", hook_event_name="UserPromptSubmit", prompt="hi"))
        r.get("state-unchanged-by-outside-hooks", "/api/state?since=%d" % cur["cursor"])
        r.post("hook-inside-stored", "/api/hook", hook(cwd="/work/inside/app", hook_event_name="SessionStart", source="startup"))
        r.post("hook-second-root-stored", "/api/hook", hook(cwd="/work/also", hook_event_name="SessionStart", source="resume"))
        r.post("hook-no-cwd-accepted", "/api/hook", {"hook_event_name": "Stop", "session_id": "no-cwd"})
        r.post("hook-missing-event-name-still-400", "/api/hook", hook(cwd="/work/elsewhere", tool_name="Bash"))
        r.post("hook-inside-prompt-delivers", "/api/hook", hook(cwd="/work/inside/app", hook_event_name="UserPromptSubmit", prompt="next"))
        r.get("state-end", "/api/state")
        r.cli("cli-task-outside-folder", ["task", "A2", "--title", "cli is not filtered", "--worktree", "/work/elsewhere/wt2"])
    finally:
        srv.stop()
    return {"steps": r.http_steps + r.cli_steps, "db": dump_db(db)}, r.page_diffs


HOOK_TOKEN = "contract-hook-token-9876543210"
TOKEN2 = "contract-token-rotated-0123456789"  # the main token a board is restarted with when the token is rotated


def hook_token_stage(cmd, tmp, cli_cmd):
    """SHEEPDOG_HOOK_TOKEN (env) and --hook-token (flag): a second token that is accepted on POST /api/hook and on no other route, so a session that holds
    only it can report but not read the board, answer a card or change a task, and a prompt it sends never claims a decision. The main token keeps working
    everywhere. Run with a card waiting for the farmer; the same server holds the wait route to the Authorization header (a cookie alone is refused)."""
    db = os.path.join(tmp, "hooktoken.db")
    srv = Server(cmd, db, env={"SHEEPDOG_HOOK_TOKEN": HOOK_TOKEN})
    r = Rec(srv, cli_cmd, tmp)
    try:
        r.post("task-with-main-token", "/api/task", {"key": "K1", "title": "A card waits", "status": "review"})
        r.post("brief-with-main-token", "/api/task/K1/brief", {"brief": "## K1\nship it?", "cwd": "/work/k1", "options": [{"id": "ship", "label": "Ship"}]})
        _, st = r.get("state-before", "/api/state")
        r.post("hook-with-hook-token", "/api/hook", hook(cwd="/work/k1", hook_event_name="Notification", message="from a spawned session"), token=HOOK_TOKEN)
        for name, path in (("state", "/api/state"), ("standup", "/api/standup?off=0"), ("events", "/api/task/K1/events"), ("wait", "/api/decisions/wait?cwd=/work/k1&timeout=0"),
                           ("get-on-the-hook-route", "/api/hook")):
            r.get(name + "-with-hook-token-401", path, token=HOOK_TOKEN)
        r.get("board-page-with-hook-token", "/", token=HOOK_TOKEN, page="board.html")  # the pages hold no board data: anyone may load them
        r.get("architecture-with-hook-token", "/architecture", token=HOOK_TOKEN, page="architecture.html")
        for name, path, body in (("task", "/api/task", {"key": "K1", "next": "changed"}), ("brief", "/api/task/K1/brief", {"brief": "overwritten"}),
                                 ("decision", "/api/task/K1/decision", {"action": "option", "option": "ship"}), ("done", "/api/decision/1/done", {}),
                                 ("agent", "/api/agent", {"id": "a1"}), ("archive", "/api/archive", {"key": "K1"})):
            r.post(name + "-with-hook-token-401", path, body, token=HOOK_TOKEN)
        r.get("token-query-with-hook-token-does-not-sign-in", "/?token=" + HOOK_TOKEN, auth=False)  # to the front page, like any token
        r.post("session-with-hook-token-does-not-sign-in", "/api/session", {"token": HOOK_TOKEN}, auth=False)
        for name, cookie in (("cookie-never-carries-the-hook-token", r.cookie), ("old-cookie-name-never-carries-the-hook-token", "board_token")):
            r.post(name, "/api/hook", hook(hook_event_name="Stop"), auth=False, hdr={"Cookie": cookie + "=" + HOOK_TOKEN})
        r.post("hook-with-wrong-token-401", "/api/hook", hook(hook_event_name="Stop"), token="wrong")
        r.post("hook-with-no-token-401", "/api/hook", hook(hook_event_name="Stop"), auth=False)
        r.post("hook-with-main-token", "/api/hook", hook(cwd="/work/k1", hook_event_name="Stop"))
        r.get("state-delta-only-the-hooks-changed-anything", "/api/state?since=%d" % st["cursor"])
        r.get("state-with-main-token", "/api/state")
        # the farmer answers the card while nobody waits: the decision is pending, and only the waiter or a prompt that comes with the main token may take it
        r.post("decision-with-main-token", "/api/task/K1/decision", {"action": "option", "option": "ship"})
        r.post("prompt-hook-with-hook-token-delivers-nothing", "/api/hook", hook(sid="forged", cwd="/work/k1", hook_event_name="UserPromptSubmit", prompt="forged"), token=HOOK_TOKEN)
        r.get("state-decision-still-pending", "/api/state")
        for name, cookie in (("wait-with-cookie-only-401", r.cookie), ("wait-with-old-cookie-only-401", "board_token")):
            r.get(name, "/api/decisions/wait?cwd=/work/k1&timeout=0", auth=False, hdr={"Cookie": cookie + "=" + urllib.parse.quote(TOKEN)})
        r.get("wait-with-main-token-still-gets-the-decision", "/api/decisions/wait?cwd=/work/k1&timeout=0")
    finally:
        srv.stop()
    db2 = os.path.join(tmp, "hooktoken-flag.db")
    r.srv = srv = Server(cmd, db2, args=["--hook-token", HOOK_TOKEN])  # the flag, with no SHEEPDOG_HOOK_TOKEN in the environment
    try:
        r.post("flag-hook-with-hook-token", "/api/hook", hook(hook_event_name="Stop"), token=HOOK_TOKEN)
        r.get("flag-state-with-hook-token-401", "/api/state", token=HOOK_TOKEN)
        r.get("flag-state-with-main-token", "/api/state")
    finally:
        srv.stop()
    return {"steps": r.http_steps, "db": dump_db(db)}, r.page_diffs


def page_facts(page):
    """what is recorded about a board page besides its hash: the <title>, and the brand block of the header (the name, and the links under it)"""
    text = page.decode()
    brand = re.search(r'<div class="brand">.*?</div></div>', text)
    return {"title": re.search(r"<title>(.*?)</title>", text).group(1), "brand": brand and brand.group(0)}


def sign_in_view(page):
    """the sign-in view of a board page: the markup, as the server filled it"""
    text = page.decode()
    return text[text.index("<div id=si"):text.index("</div>\n<script>")]


def refused(r, cmd, tmp, name, args, env=None, port=None):
    """record that `serve` with these flags and environment ends with exit 1, the message, and no database created (a `port` of the test's own is written <port>)"""
    db = os.path.join(tmp, "boards-refused-%s.db" % name)
    e = dict(os.environ, SHEEPDOG_TOKEN=TOKEN, SHEEPDOG_HOOK_TOKEN="", SHEEPDOG_NAME="", SHEEPDOG_HOME_URL="", SHEEPDOG_COOKIE="", SHEEPDOG_CANONICAL_URL="", SHEEPDOG_SESSION_IDLE="", SHEEPDOG_SESSION_MAX="", TZ="UTC")
    e.update(env or {})
    p = subprocess.run(shlex.split(cmd) + ["--host", "127.0.0.1", "--port", str(port or free_port()), "--db", db] + args, cwd=ROOT, env=e, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    hide = lambda text: text.replace(":%d" % port, ":<port>") if port else text
    r.http_steps.append({"step": r.name("refused-" + name), "args": hide(" ".join(args)), "env": sorted((env or {}).items()), "exit": p.returncode, "stdout": p.stdout.strip(), "stderr": hide(p.stderr.strip()),
                         "database_created": os.path.exists(db)})


def boards_stage(cmd, tmp, cli_cmd):
    """a farm runs one board per project, side by side on one host: the board's name (page title, header and sign-in view, escaped), a link home, and nothing that a browser shares
    between the ports of a host: no cookie, a session of its own in each page. A flag beats the environment. Bad settings are refused before the database is opened.
    The cookie name setting is what the board deletes when a browser still brings the cookie of the boards before D30."""
    r = Rec(None, cli_cmd, tmp)
    started = []
    signed = urllib.parse.quote(TOKEN)

    def start(name, **kw):
        srv = Server(cmd, os.path.join(tmp, "boards-%s.db" % name), **kw)
        started.append(srv)
        r.srv = srv
        return srv
    try:
        start("named", env={"SHEEPDOG_NAME": "from the environment", "SHEEPDOG_HOME_URL": "http://127.0.0.1:1/"}, args=["--name", "so-tay-vuon", "--home-url", "http://127.0.0.1:8792/?a=1&b=2"])
        page = r.get("named-board-page", "/", auth=False)[1]  # the same page with or without a token
        r.note("named-board-page-facts", under_90000_bytes=len(page) < 90000, **page_facts(page))  # the budget holds for a board with a name and a link, not only for the plain page
        r.note("named-sign-in-view", view=sign_in_view(page))
        r.get("named-token-query-goes-to-the-front-page", "/?token=" + TOKEN, auth=False)
        r.get("named-cookie-signs-nobody-in", "/api/standup?off=0", auth=False, hdr={"Cookie": r.cookie + "=" + signed})  # and it is deleted
        r.get("named-old-cookie-name-is-deleted-too", "/api/standup?off=0", auth=False, hdr={"Cookie": "board_token=" + signed})
        r.get("named-old-cookie-name-wrong-value-is-deleted-too", "/api/standup?off=0", auth=False, hdr={"Cookie": "board_token=wrong"})
        r.get("named-cookie-of-another-board-is-left-alone", "/api/standup?off=0", auth=False, hdr={"Cookie": "board_token_1=" + signed})
        start("escaped", args=["--name", "<b>\"x\" & 'y'</b>", "--home-url", 'http://127.0.0.1:8792/?a=1&b="2"'])
        page = r.get("escaped-board-page", "/", auth=False)[1]
        r.note("escaped-board-page-facts", **page_facts(page))
        r.note("escaped-sign-in-view", view=sign_in_view(page))
        start("env", env={"SHEEPDOG_NAME": "from-env", "SHEEPDOG_HOME_URL": "https://farm.example.com/boards", "SHEEPDOG_COOKIE": "from.env"})
        r.note("env-board-page-facts", **page_facts(r.get("env-board-page", "/", auth=False)[1]))
        r.get("env-chosen-cookie-name-is-deleted", "/api/standup?off=0", auth=False, hdr={"Cookie": "from.env=" + signed})
        r.get("env-default-cookie-name-is-not-deleted", "/api/standup?off=0", auth=False, hdr={"Cookie": r.cookie + "=" + signed})
        r.get("env-old-cookie-name-is-deleted", "/api/standup?off=0", auth=False, hdr={"Cookie": "board_token=" + signed})
        start("flag", env={"SHEEPDOG_COOKIE": "from.env"}, args=["--cookie-name", "from-flag"])
        r.get("flag-cookie-name-of-the-flag-is-deleted", "/api/standup?off=0", auth=False, hdr={"Cookie": "from-flag=" + signed})
        r.get("flag-cookie-name-of-the-environment-is-left-alone", "/api/standup?off=0", auth=False, hdr={"Cookie": "from.env=" + signed})
        # two boards on one host, one browser: no cookie to share, and a session of one board is nothing to the other
        t1, t2 = "board-one-token-0123456789", "board-two-token-9876543210"
        one, two = start("one", token=t1), start("two", token=t2)
        sessions = {}
        for label, srv, tok in (("one", one, t1), ("two", two, t2)):
            r.srv = srv
            r.get("board-%s-token-query" % label, "/?token=" + tok, auth=False)  # no Set-Cookie in the recording
            sessions[label] = r.post("board-%s-session" % label, "/api/session", {"token": tok}, auth=False)[1]["session"]
        for label, srv, sess, other in (("one", one, sessions["one"], sessions["two"]), ("two", two, sessions["two"], sessions["one"])):
            r.srv = srv
            r.get("board-%s-with-its-own-session" % label, "/api/standup?off=0", token=sess)
            r.get("board-%s-with-the-session-of-the-other" % label, "/api/standup?off=0", token=other)
            r.get("board-%s-with-the-token-of-the-other" % label, "/api/standup?off=0", token=t2 if label == "one" else t1)
        r.srv = two
        r.post("board-two-logout-with-the-session-of-one", "/api/logout", token=sessions["one"])
        r.srv = one
        r.get("board-one-session-after-that", "/api/standup?off=0", token=sessions["one"])
    finally:
        for srv in started:
            srv.stop()

    def refuse(name, args, env=None):
        refused(r, cmd, tmp, name, args, env)
    refuse("name-flag", ["--name", "x{y"])
    refuse("name-too-long", ["--name", "n" * 65])
    refuse("home-url-flag", ["--home-url", "javascript:alert(1)"])
    refuse("home-url-no-host", ["--home-url", "http:///boards"])
    refuse("cookie-name-flag", ["--cookie-name", "a b"])
    refuse("name-env", [], {"SHEEPDOG_NAME": "x}y"})
    refuse("home-url-env", [], {"SHEEPDOG_HOME_URL": "ftp://example.com/"})
    refuse("cookie-name-env", [], {"SHEEPDOG_COOKIE": "a;b"})
    refuse("bad-flag-over-a-good-env", ["--name", "tab\there"], {"SHEEPDOG_NAME": "fine"})
    refuse("home-url-bad-port", ["--home-url", "http://example.com:abc"])  # the URLs Python used to take and Go never did
    refuse("home-url-escaped-host", ["--home-url", "http://%41.com"])
    refuse("home-url-backslash", ["--home-url", "http://evil.com\\@example.com"])
    return r.http_steps


def canonical_stage(cmd, tmp, cli_cmd):
    """--canonical-url: the board answers at its canonical host and port only. A request with any other Host header is sent there before a sign-in or a cookie (302 for GET and HEAD,
    with the same path and query; 421 for any other method), and the canonical host answers as always. Only the scheme, host and port of the URL count, the default port may be left out,
    a flag beats the environment, and a bad URL ends `serve` before the database is created."""
    r = Rec(None, cli_cmd, tmp)
    started = []
    html_ = {"Accept": "text/html"}
    signed = urllib.parse.quote(TOKEN)

    def start(name, **kw):
        srv = Server(cmd, os.path.join(tmp, "canonical-%s.db" % name), **kw)
        started.append(srv)
        r.srv = srv
        return srv
    try:
        port = free_port()  # the canonical URL names the port the board will listen on
        start("flag", port=port, env={"SHEEPDOG_CANONICAL_URL": "http://localhost:1"}, args=["--canonical-url", "http://localhost:%d/ignored/path?x=1" % port])  # a flag beats the environment
        here, other = {"Host": "localhost:%d" % port}, {"Host": "127.0.0.1:%d" % port}
        r.get("canonical-host-board-page", "/", hdr=here)
        r.get("canonical-host-over-ipv6", "/", hdr=here, addr="::1")  # localhost has two addresses and the board holds both: a program on [::1]:<port> cannot be its origin
        r.get("canonical-host-api-over-ipv6", "/api/state", hdr=here, addr="::1")
        r.get("canonical-host-token-query-goes-to-the-front-page", "/?token=" + TOKEN, auth=False, hdr=here)
        r.get("canonical-host-written-in-capitals", "/api/standup?off=0", hdr={"Host": "LOCALHOST:%d" % port})
        r.get("other-host-double-slash-is-one-slash", "//x?y=1", auth=False, hdr=other)  # the redirect never starts with //
        for label, host in (("other-host", other), ("no-port", {"Host": "localhost"}), ("other-name", {"Host": "evil.example:%d" % port})):
            r.get(label + "-front-page", "/", auth=False, hdr=host)
            r.get(label + "-token-query-is-sent-on-and-sets-no-cookie", "/?token=" + TOKEN + "&x=a%20b", auth=False, hdr=host)
        r.get("other-host-api-with-the-token-in-the-header", "/api/state?since=3", hdr=other)
        r.get("other-host-sign-in-page", "/", auth=False, hdr=dict(other, **html_))
        r.get("other-host-brand-image", "/brand/icon-64.png", auth=False, hdr=other)
        r.h("other-host-head", "HEAD", "/?token=" + TOKEN, auth=False, hdr=other)
        r.post("other-host-session", "/api/session", {"token": TOKEN}, auth=False, hdr=other)
        r.get("other-host-old-cookie-is-deleted-by-the-redirect", "/", auth=False, hdr=dict(other, Cookie=r.cookie + "=" + signed + "; board_token=x"))  # the deletion rides the redirect
        r.post("other-host-task", "/api/task", {"key": "X1", "title": "never stored"}, hdr=other)
        r.post("other-host-hook", "/api/hook", {}, hdr=other)
        r.get("canonical-host-nothing-was-stored", "/api/state", hdr=here)
        start("env", env={"SHEEPDOG_CANONICAL_URL": "https://Farm.Example.com:443/"})  # from the environment; the default port is left out
        r.get("env-other-host", "/x", auth=False)
        r.get("env-default-port-may-be-left-out", "/", hdr={"Host": "farm.example.com"})
        r.get("env-default-port-written-out", "/", hdr={"Host": "farm.example.com:443"})
    finally:
        for srv in started:
            srv.stop()
    for name, args, env in (("flag", ["--canonical-url", "localhost:8770"], None), ("port-out-of-range", ["--canonical-url", "http://localhost:99999"], None),
                            ("env", [], {"SHEEPDOG_CANONICAL_URL": "ftp://localhost/"}), ("escaped-host", ["--canonical-url", "http://%6Cocalhost:8770"], None),
                            ("bad-flag-over-a-good-env", ["--canonical-url", "http://localhost:abc"], {"SHEEPDOG_CANONICAL_URL": "http://localhost:8770"})):
        refused(r, cmd, tmp, "canonical-url-" + name, args, env)
    held = socket.socket(socket.AF_INET6)  # a program on [::1]:<port>: the board must refuse to start, in one line that names the address
    try:
        held.bind(("::1", 0))
        held_port = held.getsockname()[1]
        refused(r, cmd, tmp, "canonical-url-localhost-with-ipv6-taken", ["--canonical-url", "http://localhost:%d" % held_port], port=held_port)
    finally:
        held.close()
    return r.http_steps


def routes_stage(cmd, tmp, cli_cmd):
    """SHEEPDOG_ROUTES: `sheepdog hook` posts to the board whose dir is the longest prefix of the session's folder (whole folders, ~ expanded), with that board's token. That route is the
    only one that can take the hook: when its token file cannot be used (others can read it, it is missing, it is a FIFO) the hook posts nothing, to no board, and never waits. With no
    route that holds the folder it posts to SHEEPDOG_URL; a broken, missing or FIFO routes file is no routes at all; whatever happens the hook exits 0 and prints nothing but a
    decision. The folders are made up (/work/...): a folder under the temp dir would be rewritten before the board compares it with a card's."""
    root = os.path.realpath(tmp) + "/routes"

    def token_file(name, content, mode):
        p = os.path.join(root, name)
        os.makedirs(root, exist_ok=True)
        with open(p, "w") as f:
            f.write(content)
        os.chmod(p, mode)
        return p
    def fifo(name):
        p = os.path.join(root, name)
        os.makedirs(root, exist_ok=True)
        os.mkfifo(p, 0o600)
        return p
    toks = {"alpha": "token-alpha-0123456789", "inner": "token-inner-0123456789", "beta": "token-beta-0123456789", "default": TOKEN}
    boards = {n: Server(cmd, os.path.join(tmp, "routes-%s.db" % n), token=t) for n, t in toks.items()}
    r = Rec(boards["default"], cli_cmd, tmp)

    def api(n, method, path, body=None):
        c = http.client.HTTPConnection("127.0.0.1", boards[n].port, timeout=30)
        c.request(method, path, json.dumps(body) if body is not None else None, {"Authorization": "Bearer " + toks[n], "Content-Type": "application/json"})
        data = c.getresponse().read()
        c.close()
        return json.loads(data) if data else None
    try:
        routes = [{"dir": "/work/alpha", "url": boards["alpha"].url, "token_file": token_file("alpha.token", toks["alpha"] + "\n", 0o600)},
                  {"dir": "~/alpha/inner", "url": boards["inner"].url + "/", "token_file": token_file("inner.token", toks["inner"], 0o600)},  # ~ is /work below
                  {"dir": "/work/beta", "url": boards["beta"].url, "token_file": token_file("beta.token", toks["beta"], 0o400)},
                  {"dir": "/work/beta/secret", "url": boards["default"].url, "token_file": token_file("open.token", toks["default"], 0o644)},  # readable by others: that route cannot be used, and beta's does not take its place
                  {"dir": "/work/beta/gone", "url": boards["default"].url, "token_file": os.path.join(root, "missing.token")},  # a token file that is not there
                  {"dir": "/work/beta/empty", "url": boards["default"].url, "token_file": token_file("empty.token", "", 0o600)},
                  {"dir": "/work/beta/pipe", "url": boards["default"].url, "token_file": fifo("token.fifo")}]  # a FIFO: opening it would wait for ever
        routes_file = os.path.join(root, "routes.json")
        with open(routes_file, "w") as f:
            json.dump(routes, f)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("SHEEPDOG_", "BOARD_"))}
        env.update(HOME="/work", TZ="UTC", SHEEPDOG_URL=boards["default"].url, SHEEPDOG_TOKEN=TOKEN, SHEEPDOG_ROUTES=routes_file)  # where the hook goes when no route applies

        def send(name, cwd, event="Notification", env=env, timeout=60, **extra):
            payload = dict({"hook_event_name": event, "session_id": "s-" + name, "message": "marker-" + name, "prompt": "marker-" + name}, **extra)  # the marker is what the board stores of it
            if cwd is not None:
                payload["cwd"] = cwd
            p = subprocess.run(cli_cmd + ["hook"], input=json.dumps(payload), env=env, capture_output=True, text=True, timeout=timeout)  # a hook that waits for a FIFO times out and fails the run
            went = sorted(n for n in boards if boards[n].p.poll() is None and "marker-" + name in json.dumps(api(n, "GET", "/api/state")["events"]))
            r.http_steps.append({"step": r.name(name), "cwd": cwd, "event": event, "exit": p.returncode, "stdout": p.stdout, "stderr": p.stderr, "went_to": went})
        send("alpha-subfolder", "/work/alpha/src")
        send("alpha-itself", "/work/alpha")
        send("the-longest-dir-wins", "/work/alpha/inner/deep/er")
        send("alpha-is-not-a-prefix-of-alphabet", "/work/alphabet")
        send("beta", "/work/beta/x")
        send("a-token-file-others-can-read-posts-nothing", "/work/beta/secret/x")
        send("elsewhere", "/elsewhere")
        send("the-root-folder", "/")
        send("no-folder-at-all", None)
        send("relative-folder", "work/alpha")
        api("alpha", "POST", "/api/task", {"key": "R1", "title": "routed card", "status": "review"})  # a card waits on alpha for this folder, and the farmer has answered it
        api("alpha", "POST", "/api/task/R1/brief", {"brief": "## R1\ngo?", "cwd": "/work/alpha", "options": [{"id": "go", "label": "Go ahead"}]})
        api("alpha", "POST", "/api/task/R1/decision", {"action": "option", "option": "go"})
        send("a-prompt-from-elsewhere-gets-nothing", "/elsewhere", event="UserPromptSubmit")
        send("a-prompt-gets-the-decision-of-its-board", "/work/alpha/src", event="UserPromptSubmit")
        boards["inner"].stop()  # a routed board that is down: the hook stays quiet and does not fall back to another board
        send("a-routed-board-that-is-down", "/work/alpha/inner/x")
        for name, raw in (("broken-routes-file", "{not json"), ("empty-routes-file", ""), ("no-routes", "[]")):
            with open(routes_file, "w") as f:
                f.write(raw)
            send(name, "/work/alpha/src")
        os.remove(routes_file)
        send("missing-routes-file", "/work/alpha/src")
        with open(routes_file, "w") as f:
            json.dump(routes, f)
        send("routes-unset", "/work/alpha/src", env=dict(env, SHEEPDOG_ROUTES=""))
        # a route that cannot be used takes the folder and posts nothing, to no board; a hook never waits for a FIFO
        send("a-token-file-that-is-missing-posts-nothing", "/work/beta/gone/x")
        send("an-empty-token-file-posts-nothing", "/work/beta/empty/x")
        send("a-token-file-that-is-a-fifo-posts-nothing-and-does-not-wait", "/work/beta/pipe/x", timeout=5)
        send("the-rest-of-beta-is-not-affected", "/work/beta/other")
        send("a-routes-file-that-is-a-fifo-is-no-routes-and-does-not-wait", "/work/alpha/src", env=dict(env, SHEEPDOG_ROUTES=fifo("routes.fifo")), timeout=5)
    finally:
        for b in boards.values():
            b.stop()
    return r.http_steps


def sessions_stage(cmd, tmp, cli_cmd):
    """what a browser signs in with instead of a cookie: a one-time ticket (made with the main token) or the main token itself, exchanged at POST /api/session for a session.
    A session is accepted wherever the main token is, except the routes that claim decisions or make and end credentials; logout ends one, revoke ends all; wrong tickets and tokens
    are throttled (five a minute); the idle time is a flag or a variable and a bad one ends `serve`. A board with no token needs no session."""
    db = os.path.join(tmp, "sessions.db")
    srv = Server(cmd, db)
    r = Rec(srv, cli_cmd, tmp)
    started = []

    def start(name, **kw):
        s = Server(cmd, os.path.join(tmp, "sessions-%s.db" % name), **kw)
        started.append(s)
        r.srv = s
        return s
    try:
        _, t = r.post("ticket-with-the-main-token", "/api/tickets")
        r.post("ticket-with-an-empty-body", "/api/tickets", b"")
        r.post("ticket-with-no-credential", "/api/tickets", auth=False)
        r.post("ticket-with-a-wrong-token", "/api/tickets", token="nope")
        _, a = r.post("session-from-a-ticket", "/api/session", {"ticket": t["ticket"]}, auth=False)
        r.post("the-ticket-is-used-up", "/api/session", {"ticket": t["ticket"]}, auth=False)  # a 401, never counted: only wrong tokens count
        _, b = r.post("session-from-the-main-token", "/api/session", {"token": TOKEN}, auth=False)
        sa, sb = a["session"], b["session"]
        # a session works on the routes the page calls (state, standup, a task's events, task, decision, archive, and logout below)
        r.get("state-with-a-session", "/api/state", token=sa)
        r.get("standup-with-a-session", "/api/standup?off=0", token=sa)
        r.post("task-with-a-session", "/api/task", {"key": "S1", "title": "made with a session"}, token=sa)
        r.get("events-with-a-session", "/api/task/S1/events", token=sa)
        r.post("brief-with-the-main-token", "/api/task/S1/brief", {"brief": "## S1\nship it?", "cwd": "/work/s1", "options": [{"id": "go", "label": "Go"}]})  # the agent's route
        r.post("decision-with-a-session", "/api/task/S1/decision", {"action": "option", "option": "go"}, token=sa)
        # and on no other: not the hook route (a prompt there claims the pending decision), the brief, done and agent routes, the wait, tickets and revoke routes, nor an unknown route
        r.post("hook-with-a-session", "/api/hook", hook(hook_event_name="Stop", cwd="/work/s1"), token=sa)
        r.post("prompt-hook-with-a-session-claims-nothing", "/api/hook", hook(hook_event_name="UserPromptSubmit", cwd="/work/s1", prompt="next"), token=sa)
        r.post("brief-with-a-session", "/api/task/S1/brief", {"brief": "overwritten"}, token=sa)
        r.post("done-with-a-session", "/api/decision/1/done", {}, token=sa)
        r.post("agent-with-a-session", "/api/agent", {"id": "a1"}, token=sa)
        r.get("wait-with-a-session", "/api/decisions/wait?cwd=/work/s1&timeout=0", token=sa)
        r.post("ticket-with-a-session", "/api/tickets", token=sa)
        r.post("revoke-with-a-session", "/api/sessions/revoke", token=sa)
        r.get("unknown-route-with-a-session", "/api/nope", token=sa)
        r.get("wait-with-the-main-token-finds-the-decision-pending", "/api/decisions/wait?cwd=/work/s1&timeout=0")
        r.post("archive-with-a-session", "/api/archive", {"key": "S1"}, token=sa)
        r.get("state-with-an-unknown-session", "/api/state", token="0" * 64)
        # the body of /api/session: exactly one of the two, as text
        for name, body in (("empty", b""), ("empty-object", {}), ("both", {"ticket": "a", "token": "b"}), ("not-text", {"ticket": 5}), ("null", {"token": None}), ("other-key", {"password": "x"}), ("array", ["x"])):
            r.post("session-body-" + name, "/api/session", body, auth=False)
        r.post("session-body-bad-json", "/api/session", b'{"token":', auth=False, syntax=True)
        r.post("session-body-over-4096-bytes", "/api/session", b'{"token":"' + b"x" * 5000 + b'"}', auth=False)
        # JSON and nothing else: another content type is a 415 before any credential is looked at, and it never counts against the throttle (a page of another origin can send
        # text/plain and form posts without asking first, and everything local is one address); five of them here, before the first wrong token
        for name, ct in (("text-plain", "text/plain"), ("a-form", "application/x-www-form-urlencoded"), ("no-content-type", ""), ("multipart", "multipart/form-data; boundary=x"), ("a-json-lookalike", "application/jsonx")):
            r.post("session-as-" + name, "/api/session", {"token": TOKEN}, auth=False, hdr={"Content-Type": ct})
        r.post("task-as-text-plain", "/api/task", {"key": "S2", "title": "never made"}, hdr={"Content-Type": "text/plain"})
        r.post("hook-as-a-form", "/api/hook", hook(hook_event_name="Stop", cwd="/work/s1"), hdr={"Content-Type": "application/x-www-form-urlencoded"})
        r.post("ticket-as-text-plain", "/api/tickets", hdr={"Content-Type": "text/plain"})
        r.post("unknown-post-route-as-text-plain", "/nowhere", {}, hdr={"Content-Type": "text/plain"})
        r.post("logout-as-text-plain", "/api/logout", token=sa, hdr={"Content-Type": "text/plain"})  # the session is not ended
        r.get("state-after-the-refused-logout", "/api/standup?off=0", token=sa)
        for name, ct in (("a-charset", "application/json; charset=utf-8"), ("upper-case", "Application/JSON")):  # parameters and case are fine
            r.post("session-with-" + name, "/api/session", {"token": TOKEN}, auth=False, hdr={"Content-Type": ct})
        r.post("session-from-an-unknown-ticket", "/api/session", {"ticket": "0" * 64}, auth=False)  # a 401, never counted
        r.post("session-from-a-wrong-token", "/api/session", {"token": "wrong"}, auth=False)  # a wrong token: 1 of 5
        # logout ends that session only
        r.post("logout-with-a-session", "/api/logout", token=sa)
        r.get("state-with-the-ended-session", "/api/state", token=sa)
        r.post("logout-again", "/api/logout", token=sa)
        r.post("logout-with-no-credential", "/api/logout", auth=False)
        r.get("state-with-the-other-session", "/api/standup?off=0", token=sb)
        r.post("logout-with-the-main-token", "/api/logout")  # it has no session to end
        r.get("state-with-the-other-session-still", "/api/standup?off=0", token=sb)
        # revoke ends every session and not the main token
        _, c = r.post("session-for-the-revoke", "/api/session", {"ticket": r.post("ticket-for-the-revoke", "/api/tickets")[1]["ticket"]}, auth=False)
        r.post("revoke-with-the-main-token", "/api/sessions/revoke", {})
        r.get("state-with-a-revoked-session", "/api/state", token=c["session"])
        r.get("state-with-the-main-token-after-revoke", "/api/standup?off=0")
        r.post("revoke-with-no-session-left", "/api/sessions/revoke")
        # the throttle: five wrong tokens a minute, then 429 for a token, the right one too; a ticket is never counted or held back
        r.post("session-from-a-wrong-token-again", "/api/session", {"token": "wrong"}, auth=False)  # 2 of 5
        r.post("session-from-a-wrong-token-third", "/api/session", {"token": "wrong"}, auth=False)  # 3 of 5
        r.post("session-from-a-wrong-token-fourth", "/api/session", {"token": "wrong"}, auth=False)  # 4 of 5
        r.post("session-from-a-wrong-token-last", "/api/session", {"token": "wrong"}, auth=False)  # 5 of 5
        r.post("session-throttled", "/api/session", {"token": "wrong"}, auth=False)
        r.post("session-right-token-throttled", "/api/session", {"token": TOKEN}, auth=False)
        r.post("session-ticket-not-throttled", "/api/session", {"ticket": r.post("ticket-while-throttled", "/api/tickets")[1]["ticket"]}, auth=False)
        r.post("session-wrong-ticket-not-throttled", "/api/session", {"ticket": "wrong"}, auth=False)  # a 401, not a 429
        r.post("session-bad-body-not-throttled", "/api/session", {}, auth=False)  # a 400: it is no guess
        r.get("token-query-not-throttled", "/?token=" + TOKEN, auth=False)  # the old link is not the form
    finally:
        srv.stop()
    out = {"steps": r.http_steps, "db": dump_db(db)}
    try:
        # the idle time: the flag beats the environment, the default is 720 h
        s = start("default")
        r.post("expires-in-by-default", "/api/session", {"token": TOKEN}, auth=False)
        s = start("env", env={"SHEEPDOG_SESSION_IDLE": "1h30m"})
        r.post("expires-in-from-the-environment", "/api/session", {"token": TOKEN}, auth=False)
        s = start("flag", env={"SHEEPDOG_SESSION_IDLE": "1h30m"}, args=["--session-idle", "45m"])
        r.post("expires-in-from-the-flag", "/api/session", {"token": TOKEN}, auth=False)
        # the lifetime, counted from the creation however busy the session is: the same two ways, 720 h by default, and what an unused session has left is the smaller of it and the idle time
        s = start("max-env", env={"SHEEPDOG_SESSION_MAX": "2h"})
        r.post("expires-in-with-a-lifetime-from-the-environment", "/api/session", {"token": TOKEN}, auth=False)
        s = start("max-flag", env={"SHEEPDOG_SESSION_MAX": "2h"}, args=["--session-max", "45m"])
        r.post("expires-in-with-a-lifetime-from-the-flag", "/api/session", {"token": TOKEN}, auth=False)
        s = start("idle-under-max", args=["--session-idle", "1h", "--session-max", "2h"])
        r.post("expires-in-idle-time-under-the-lifetime", "/api/session", {"token": TOKEN}, auth=False)
        s = start("max-under-idle", args=["--session-idle", "2h", "--session-max", "1h"])
        r.post("expires-in-lifetime-under-the-idle-time", "/api/session", {"token": TOKEN}, auth=False)
        # a session ends at its lifetime (here 3 s, in real time) though it was in use a moment ago
        s = start("short-life", args=["--session-max", "3s"])
        _, short = r.post("lifetime-session", "/api/session", {"token": TOKEN}, auth=False)
        r.get("lifetime-state-at-once", "/api/standup?off=0", token=short["session"])
        time.sleep(4.2)
        r.get("lifetime-state-after-the-lifetime", "/api/standup?off=0", token=short["session"])
        # restarting keeps the browsers signed in; restarting with another main token signs every one of them out (the database holds an HMAC of each session under the main token)
        s = start("rotate")
        _, old = r.post("rotate-session", "/api/session", {"token": TOKEN}, auth=False)
        r.get("rotate-state-with-the-session", "/api/standup?off=0", token=old["session"])
        s.stop()
        s = start("rotate")  # the same database, the same token
        r.get("rotate-state-after-a-restart", "/api/standup?off=0", token=old["session"])
        s.stop()
        s = start("rotate", token=TOKEN2)  # the same database, another token
        r.get("rotate-state-with-the-old-session", "/api/standup?off=0", token=old["session"])
        r.post("rotate-the-old-token-is-no-token", "/api/session", {"token": TOKEN}, auth=False)
        _, new = r.post("rotate-session-with-the-new-token", "/api/session", {"token": TOKEN2}, auth=False)
        r.get("rotate-state-with-the-new-session", "/api/standup?off=0", token=new["session"])
        r.get("rotate-state-with-the-new-token", "/api/standup?off=0", token=TOKEN2)
        c = sqlite3.connect(os.path.join(tmp, "sessions-rotate.db"))
        stored = [h for (h,) in c.execute("SELECT hash FROM sessions ORDER BY rowid")]
        c.close()
        for h in stored:  # a copy of the database holds no session that works: what it stores is not a credential
            r.get("rotate-state-with-a-stored-hash", "/api/standup?off=0", token=h)
        # a board with no token needs no session; the tickets and the session routes still answer
        s = start("noauth", no_auth=True)
        r.get("no-token-state", "/api/state", auth=False)
        r.get("no-token-state-with-a-stale-session", "/api/standup?off=0", token="0" * 64)
        r.post("no-token-ticket", "/api/tickets", auth=False)
        r.post("no-token-session-from-a-token", "/api/session", {"token": "x"}, auth=False)
        out["steps"] = r.http_steps
    finally:
        for s in started:
            s.stop()
    for name, args, env in (("flag-not-a-duration", ["--session-idle", "1d"], None), ("flag-zero", ["--session-idle", "0s"], None), ("flag-fraction", ["--session-idle", "1.5h"], None),
                            ("flag-too-long", ["--session-idle", "87601h"], None), ("env", [], {"SHEEPDOG_SESSION_IDLE": "ninety minutes"}), ("bad-flag-over-a-good-env", ["--session-idle", "abc"], {"SHEEPDOG_SESSION_IDLE": "1h"})):
        refused(r, cmd, tmp, "session-idle-" + name, args, env)
    for name, args, env in (("flag-not-a-duration", ["--session-max", "1d"], None), ("flag-zero", ["--session-max", "0s"], None), ("flag-fraction", ["--session-max", "1.5h"], None),
                            ("flag-too-long", ["--session-max", "87601h"], None), ("env", [], {"SHEEPDOG_SESSION_MAX": "ninety minutes"}), ("bad-flag-over-a-good-env", ["--session-max", "abc"], {"SHEEPDOG_SESSION_MAX": "1h"})):
        refused(r, cmd, tmp, "session-max-" + name, args, env)
    out["steps"] = r.http_steps
    return out, r.page_diffs


def signin_stage(cmd, tmp, cli_cmd):
    """what a browser is given before it has a session: the board page, the same for everyone, with a sign-in view. A board a farm runs (it has a home URL) is opened from the farm map: the
    view says so in plain words and links to the map, with no token form and no jargon, and the header has Sign out next to All boards (when the board asks for a token). A board with no
    home URL keeps a token form (the page posts it by script) and has Sign out alone. GET /signout is an old link: the front page, no cookie. A cookie signs nobody in and what the
    boards before D30 set is deleted when a browser still brings it: this board's cookie name and board_token."""
    r = Rec(None, cli_cmd, tmp)
    started = []

    def start(name, **kw):
        srv = Server(cmd, os.path.join(tmp, "signin-%s.db" % name), **kw)
        started.append(srv)
        r.srv = srv
        return srv

    def says(page):
        """what a person reads in the sign-in view, and whether it has a form or jargon"""
        view = sign_in_view(page)
        link, lead = re.search(r'<a class="bt p" href="([^"]*)"', view), re.search(r"<p class=lead>(.*?)</p>", view)
        label, hint, button = re.search(r"<label class=fl>(.*?)<input", view), re.search(r"<p class=sm>(The token.*?)</p>", view), re.search(r'<button class="bt p">(.*?)</button>', view)
        return {"title": re.search(r"<title>(.*?)</title>", page.decode()).group(1), "heading": re.search(r"<h1>(.*?)</h1>", view).group(1), "says": lead and lead.group(1), "link": link and link.group(1),
                "token_form": "<input" in view and "id=tk" in view, "label": label and label.group(1), "hint": hint and hint.group(1), "button": button and button.group(1),
                "jargon": [w for w in ("SHEEPDOG_TOKEN", "token", "Token", ".token") if w in view]}

    def header(page):
        return re.search(r'<div class="col2"><span>.*?</span>(.*?)</div></div>\n<nav', page.decode()).group(1)  # what sits under the name: nothing, or the links
    try:
        start("farm", args=["--name", "so-tay-vuon", "--home-url", "http://127.0.0.1:8792/?a=1&b=2"])
        page = r.get("farm-board-page", "/", auth=False, hdr={"Accept": "text/html"})[1]  # no token, no session: the page is the same
        r.note("farm-sign-in-view-says", **says(page))
        r.note("farm-board-header", header=header(page))
        r.get("farm-signout-is-an-old-link", "/signout", auth=False)
        r.get("farm-signout-with-a-query", "/signout?x=1", auth=False)
        r.post("farm-signout-is-not-a-post", "/signout", {})
        r.post("farm-signout-is-not-a-post-without-a-token", "/signout", {}, auth=False)
        start("alone", args=["--name", "alpha"])
        page = r.get("alone-board-page", "/", auth=False)[1]
        r.note("alone-sign-in-view-says", **says(page))
        r.note("alone-board-header", header=header(page))
        start("noauth", no_auth=True, args=["--name", "gamma", "--home-url", "http://127.0.0.1:8792/"])
        r.note("no-token-board-header", header=header(r.get("no-token-board-page", "/", auth=False)[1]))
        start("plain-noauth", no_auth=True)
        r.note("no-token-no-home-board-header", header=header(r.get("no-token-no-home-board-page", "/", auth=False)[1]))
        start("oldname", args=["--cookie-name", "board_token", "--home-url", "http://127.0.0.1:8792/"])
        r.get("old-cookie-name-is-deleted-once", "/", auth=False, hdr={"Cookie": "board_token=x"})
        start("chosen", args=["--cookie-name", "farm.one-1", "--home-url", "http://127.0.0.1:8792/"])
        r.get("chosen-cookie-name-and-board-token-are-both-deleted", "/", auth=False, hdr={"Cookie": "farm.one-1=x; board_token=y; other=1"})
        r.get("chosen-cookie-name-is-deleted-on-an-api-answer", "/api/state", auth=False, hdr={"Cookie": "farm.one-1=x"})
        r.get("chosen-cookie-name-is-deleted-on-an-error-too", "/nope", auth=False, hdr={"Cookie": "board_token=y"})
        r.get("a-cookie-of-another-name-is-left-alone", "/", auth=False, hdr={"Cookie": "other=1; board_token_1=x"})
    finally:
        for srv in started:
            srv.stop()
    return r.http_steps


PRIVACY_ENV = {"HOME": "/Users/jdoe", "USER": "jdoe", "LOGNAME": "jdoe", "SHEEPDOG_HOSTNAME": "jdoes-mbp.local", "TMPDIR": "/private/var/folders/xy/abc123/T/",
               "SHEEPDOG_ALLOW": "/Users/jdoe/dev/alpha"}
LEAKS = ("jdoe", "jdoes-mbp", "/Users/", "/home/", "/private/var/folders", "var/folders", "/tmp/", "abc123")


def privacy_stage(cmd, tmp, cli_cmd):
    """nothing identifying is stored: paths under the allowed root, the home, the temp dirs and the user and host names are rewritten on
    the way in, by every write path, and delivery still matches a brief's folder with a hook's. Run with a fake user, home and host."""
    db = os.path.join(tmp, "privacy.db")
    srv = Server(cmd, db, env=PRIVACY_ENV)
    r = Rec(srv, cli_cmd, tmp)
    a, home, tmpd = "/Users/jdoe/dev/alpha", "/Users/jdoe", "/private/var/folders/xy/abc123/T"
    try:
        r.cli("task", ["task", "P1", "--title", "fix %s/x.go for jdoe" % a, "--project", "jdoes-mbp", "--branch", "jdoe/fix", "--worktree", a + "/wt",
                       "--next", "ask jdoe@example.com about %s/.ssh" % home, "--note", "ran in %s/run1 on jdoes-mbp.local" % tmpd])
        r.cli("agent", ["agent", "ag-1", "--task", "P1", "--name", "jdoe's helper in " + a, "--model", "model-jdoe"])
        card = "## Review %s/web/a.go\nrun by jdoe on jdoes-mbp, logs /home/jdoe/logs/x.log and %s/out.txt" % (a, tmpd)
        md = r.md(card + "\n")
        r.cli("brief", ["brief", "P1", "--file", md, "--option", "go|Go for jdoe|%s/hint" % home, "--cwd", a + "/web"])
        reply = "use %s/other and ask jdoe" % a
        r.post("decision-reply", "/api/task/P1/decision", {"action": "reply", "text": reply})
        for name, extra in (("SessionStart", {"source": "startup in /Users/jdoe", "model": "m-jdoe"}), ("SessionEnd", {"reason": "done at /Users/jdoe/x"}), ("Stop", {}),
                            ("UserPromptSubmit", {"prompt": "look at %s/z.go, jdoe@example.com, token=abc123secret, %s/f" % (a, tmpd)}),
                            ("Notification", {"message": "jdoe needs %s/perm" % a, "notification_type": "permission_prompt"}),
                            ("SubagentStart", {"agent_id": "ag-1", "agent_type": "type-jdoe"}), ("SubagentStop", {"agent_id": "ag-1", "agent_type": "type-jdoe"}),
                            ("PostToolUse", {"tool_name": "Bash", "agent_id": "ag-1", "tool_input": {"command": "cd %s && make && cat /home/jdoe/.zshrc %s/o" % (a, tmpd), "description": "jdoes-mbp"}}),
                            ("PostToolUseFailure", {"tool_name": "Bash", "agent_id": "ag-1", "tool_input": {"command": "go test %s/..." % a},
                                                    "error": "Exit code 2\n%s/a.go:3: jdoe broke it\nat %s/b" % (a, tmpd),
                                                    "tool_response": {"stderr": "/home/jdoe/go/pkg/mod/x\n/Users/jdoe/Library/y", "stdout": "host jdoes-mbp.local"}}),
                            ("PreToolUse", {"tool_name": "Agent", "tool_use_id": "tu-1", "tool_input": {"description": "Task 5 edit %s/q.go as jdoe" % a, "subagent_type": "t-jdoe", "prompt": "x"}}),
                            ("PreCompact", {"trigger": "jdoe"})):
            r.post("hook-" + name, "/api/hook", hook(cwd=a + "/web", hook_event_name=name, **extra))
        r.post("hook-edit", "/api/hook", hook(cwd=a + "/web", hook_event_name="PostToolUse", tool_name="Edit", tool_input={"file_path": a + "/web/e.go"}))
        r.post("hook-grep", "/api/hook", hook(cwd=home + "/other", hook_event_name="PostToolUse", tool_name="Grep", tool_input={"pattern": "jdoe", "path": home + "/src"}))
        r.post("hook-agent-done", "/api/hook", hook(cwd=a + "/web", hook_event_name="PostToolUse", tool_name="Agent", tool_use_id="tu-1", tool_input={"description": "Task 5 edit %s/q.go" % a},
                                                  tool_response={"status": "completed", "agentId": "ag-9", "totalTokens": 5}))
        r.post("hook-sendmessage", "/api/hook", hook(cwd=a + "/web", hook_event_name="PreToolUse", tool_name="SendMessage", tool_input={"to": "ag-1", "message": "Task 6 go to %s/x, jdoe" % a}))
        r.post("hook-tmp-cwd", "/api/hook", hook(cwd=tmpd + "/run/sub", hook_event_name="SessionStart", source="startup"))
        r.post("hook-prompt-delivers-from-subfolder", "/api/hook", hook(cwd=a + "/web/deep", hook_event_name="UserPromptSubmit", prompt="deliver"))
        r.cli("brief-for-the-waiter", ["brief", "P1", "--file", md, "--option", "go|Go", "--cwd", a + "/web"])
        r.post("decision-for-the-waiter", "/api/task/P1/decision", {"action": "option", "option": "go"})
        r.get("wait-for-the-root", "/api/decisions/wait?cwd=%s&timeout=0" % a)
        r.get("state", "/api/state")
        r.get("standup", "/api/standup?off=%d" % LOCAL_OFF)
        r.get("events-p1", "/api/task/P1/events")
        r.get("board-page", "/", page="board.html")
        r.get("architecture-page", "/architecture", page="architecture.html")
    finally:
        srv.stop()
    out = {"steps": r.http_steps + r.cli_steps, "db": dump_db(db)}
    answers = [{k: v for k, v in s.items() if k not in ("request", "args", "stdin")} for s in out["steps"]]  # what the server and the CLI said, not what was sent
    blob = json.dumps([answers, out["db"]])
    # what is written for a person to read and run is stored as written: the card, its option and the reply (the lines derived from them are rewritten and checked below)
    written = [json.dumps(x)[1:-1] for x in (card, "Go for jdoe", home + "/hint", reply)]
    kept = [w for w in written if w in blob]
    for w in written:
        blob = blob.replace(w, "")
    found = [m for m in LEAKS if m in blob]
    if len(kept) != len(written):
        found.append("a card, option or reply that was not stored as written")
    return out, r.page_diffs + (["privacy: %s found in the recorded privacy stage" % found] if found else [])


def migrate_stage(cmd, tmp, cli_cmd):
    """a database from before the later columns existed: the server adds them, backfills done_at, and keeps the rows."""
    db = os.path.join(tmp, "old.db")
    c = sqlite3.connect(db)
    c.executescript("CREATE TABLE tasks(key TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'planned',"
                    " project TEXT NOT NULL DEFAULT '', branch TEXT NOT NULL DEFAULT '', worktree TEXT NOT NULL DEFAULT '',"
                    " mr_url TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '[]', created_at INTEGER, updated_at INTEGER,"
                    " last_event_at INTEGER, archived INTEGER NOT NULL DEFAULT 0, rev INTEGER NOT NULL DEFAULT 0);"
                    "INSERT INTO tasks(key,title,status,created_at,updated_at,rev) VALUES('O1','old done','done',900,1000,3),('O2','old review','review',900,1000,4);")
    c.close()
    srv = Server(cmd, db)
    r = Rec(srv, cli_cmd, tmp)
    try:
        r.get("state-after-migration", "/api/state")
        r.post("update-migrated-task", "/api/task", {"key": "O2", "next": "go", "waiting": "me"})
        r.get("state-end", "/api/state")
    finally:
        srv.stop()
    return {"steps": r.http_steps, "db": dump_db(db)}, r.page_diffs


def run_all(cmd, cli_cmd, tmp):
    day0 = (int(time.time()) + LOCAL_OFF) // 86400
    fx = os.path.join(tmp, "fixture.db")
    fixture.build(fx, off=LOCAL_OFF)
    db = os.path.join(tmp, "board.db")
    shutil.copy(fx, db)
    srv = Server(cmd, db)
    r = Rec(srv, cli_cmd, tmp)
    try:
        scenario(r)
    finally:
        srv.stop()
    diffs = list(r.page_diffs)
    alt, d2 = alt_stage(cmd, tmp, cli_cmd)
    mig, d3 = migrate_stage(cmd, tmp, cli_cmd)
    alw, d4 = allow_stage(cmd, tmp, cli_cmd)
    prv, d5 = privacy_stage(cmd, tmp, cli_cmd)
    hkt, d6 = hook_token_stage(cmd, tmp, cli_cmd)
    brd, rts, cnl, sgn = boards_stage(cmd, tmp, cli_cmd), routes_stage(cmd, tmp, cli_cmd), canonical_stage(cmd, tmp, cli_cmd), signin_stage(cmd, tmp, cli_cmd)
    ses, d7 = sessions_stage(cmd, tmp, cli_cmd)
    if (int(time.time()) + LOCAL_OFF) // 86400 != day0:
        sys.exit("the local date changed during the run (standup depends on it); run again")
    return {"http.json": r.http_steps, "cli.json": r.cli_steps, "db.json": dump_db(db), "alt-server.json": alt, "migrate.json": mig, "allow.json": alw, "privacy.json": prv, "hook-token.json": hkt,
            "boards.json": brd, "routes.json": rts, "canonical.json": cnl, "signin.json": sgn, "sessions.json": ses}, diffs + d2 + d3 + d4 + d5 + d6 + d7


# ---------------------------------------------------------------- compare
def pretty(x):
    return json.dumps(x, indent=1, sort_keys=True, ensure_ascii=False).splitlines()


def compare(name, want, got, out):
    """readable differences between two golden documents; returns the number of differing parts."""
    n = 0
    if isinstance(want, list) and all(isinstance(x, dict) and "step" in x for x in want + got):
        w, g = {x["step"]: x for x in want}, {x["step"]: x for x in got}
        parts = [(k, w.get(k), g.get(k)) for k in list(w) + [k for k in g if k not in w]]
    elif isinstance(want, dict) and "steps" in want:  # a stage: steps plus a db dump
        return compare(name + ":steps", want["steps"], got["steps"], out) + compare(name + ":db", want["db"], got["db"], out)
    elif isinstance(want, dict) and set(want) == {"schema", "rows"}:  # a database dump: one part per schema object and per table
        return sum(compare("%s %s" % (name, sec), want[sec], got[sec], out) for sec in ("schema", "rows"))
    elif isinstance(want, dict):
        parts = [(k, want.get(k), got.get(k)) for k in list(want) + [k for k in got if k not in want]]
    else:
        parts = [("", want, got)]
    for k, a, b in parts:
        if a != b:
            n += 1
            out.append("--- %s %s" % (name, k))
            d = list(difflib.unified_diff(pretty(a), pretty(b), "golden", "actual", lineterm="", n=2))
            out.extend(d[:60] + (["... (%d more diff lines)" % (len(d) - 60)] if len(d) > 60 else []))
    return n


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--server", default="python3 sheepdog.py serve", help="command that starts a server; --host --port --db [--no-auth] are appended, SHEEPDOG_TOKEN is in the env")
    ap.add_argument("--cli", default="python3 sheepdog.py", help="the CLI used as client (task, agent, hook, brief, wait, done, archive)")
    ap.add_argument("--golden", default=os.path.join(HERE, "golden"))
    ap.add_argument("--record", action="store_true", help="write the golden files instead of comparing")
    a = ap.parse_args()
    cli_cmd = shlex.split(a.cli)
    with tempfile.TemporaryDirectory() as tmp:
        results, page_diffs = run_all(a.server, cli_cmd, tmp)
    if a.record:
        os.makedirs(a.golden, exist_ok=True)
        for fn, doc in results.items():
            with open(os.path.join(a.golden, fn), "w") as f:
                json.dump(doc, f, indent=1, sort_keys=True, ensure_ascii=False)
                f.write("\n")
        steps = sum(len(v) if isinstance(v, list) else len(v["steps"]) for k, v in results.items() if k != "db.json")
        print("recorded %d files in %s (%d steps)" % (len(results), a.golden, steps))
        print("\n".join(page_diffs))
        return 1 if page_diffs else 0
    out, bad = [], 0
    for fn, got in results.items():
        with open(os.path.join(a.golden, fn)) as f:
            bad += compare(fn, json.load(f), json.loads(json.dumps(got, ensure_ascii=False)), out)
    out += page_diffs
    bad += len(page_diffs)
    print("\n".join(out))
    print("contract: %s (%d differing parts)" % ("FAIL" if bad else "ok", bad))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
