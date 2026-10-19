import http.client
import http.cookiejar
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
import urllib.error
import urllib.request

import sheepdog

HERE = os.path.dirname(os.path.abspath(__file__))
TOKEN = "test-token-123"


class BoardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.srv = sheepdog.make_server(os.path.join(cls.tmp.name, "t.db"), "127.0.0.1", 0, TOKEN)
        cls.port = cls.srv.server_address[1]
        cls.url = "http://127.0.0.1:%d" % cls.port
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.env = dict(os.environ, SHEEPDOG_URL=cls.url, SHEEPDOG_TOKEN=TOKEN, SHEEPDOG_HOOK_TOKEN="")  # an ambient hook-only token must not change what `hook` sends

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.tmp.cleanup()

    # helpers
    def get(self, path, token=TOKEN):
        c = http.client.HTTPConnection("127.0.0.1", self.port)
        c.request("GET", path, headers={"Authorization": "Bearer " + token} if token else {})
        r = c.getresponse()
        return r.status, r.read(), r

    def state(self, since=0):
        st, body, _ = self.get("/api/state?since=%d" % since)
        self.assertEqual(st, 200)
        return json.loads(body)

    def cli(self, *args, env=None):
        return subprocess.run([sys.executable, os.path.join(HERE, "sheepdog.py")] + list(args), env=env or self.env,
                              capture_output=True, text=True, timeout=20)

    def hook(self, payload):
        r = urllib.request.Request(self.url + "/api/hook", json.dumps(payload).encode(),
                                   {"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json"})
        urllib.request.urlopen(r).read()

    # tests
    def test_auth(self):
        self.assertEqual(self.get("/api/state", token=None)[0], 401)
        self.assertEqual(self.get("/api/state", token="wrong")[0], 401)
        self.assertEqual(self.get("/")[0], 200)
        self.assertEqual(self.get("/", token=None)[0], 401)
        c = http.client.HTTPConnection("127.0.0.1", self.port)  # POST without token is refused
        c.request("POST", "/api/task", b"{}", {"Content-Type": "application/json"})
        self.assertEqual(c.getresponse().status, 401)
        st, _, r = self.get("/?token=" + TOKEN, token=None)
        self.assertEqual(st, 302)
        cookie = r.getheader("Set-Cookie")
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        c = http.client.HTTPConnection("127.0.0.1", self.port)
        c.request("GET", "/api/state", headers={"Cookie": cookie.split(";")[0]})
        self.assertEqual(c.getresponse().status, 200)

    def test_login_page(self):
        def req(method, body=None):
            c = http.client.HTTPConnection("127.0.0.1", self.port)
            c.request(method, "/" if method == "GET" else "/login", body,
                      {"Accept": "text/html", "Content-Type": "application/x-www-form-urlencoded"})
            r = c.getresponse()
            return r.status, r.read().decode(), r
        st, html, _ = req("GET")
        self.assertEqual(st, 200)
        self.assertIn("Sign in", html)
        self.assertEqual(self.get("/", token=None)[0], 401)  # non-HTML clients keep 401
        st, html, _ = req("POST", "token=wrong")
        self.assertEqual((st, "Wrong token" in html), (401, True))
        st, _, r = req("POST", "token=" + TOKEN)
        self.assertEqual((st, r.getheader("Location")), (303, "/"))
        cookie = r.getheader("Set-Cookie")
        self.assertIn("HttpOnly", cookie)
        c = http.client.HTTPConnection("127.0.0.1", self.port)
        c.request("GET", "/api/state", headers={"Cookie": cookie.split(";")[0]})
        self.assertEqual(c.getresponse().status, 200)
        self.srv.fails.clear()
        codes = [req("POST", "token=wrong")[0] for _ in range(6)]
        self.assertEqual(codes, [401] * 5 + [429])
        self.assertEqual(req("POST", "token=" + TOKEN)[0], 429)
        self.srv.fails.clear()

    def test_hook_links_to_task_by_worktree(self):
        self.assertEqual(self.cli("task", "L1", "--title", "link me", "--worktree", "/work/wt/L1", "--project", "alpha").returncode, 0)
        sid = "sess-1"
        cwd = "/work/wt/L1/apps/web"
        self.hook({"hook_event_name": "SessionStart", "session_id": sid, "cwd": cwd, "source": "startup"})
        self.hook({"hook_event_name": "PreToolUse", "session_id": sid, "cwd": cwd, "tool_name": "Agent", "tool_use_id": "toolu_1",
                   "tool_input": {"description": "Find endpoints", "prompt": "SECRET PROMPT", "subagent_type": "Explore", "model": "sonnet"}})
        self.hook({"hook_event_name": "SubagentStart", "session_id": sid, "cwd": cwd, "agent_id": "ag-1", "agent_type": "Explore"})
        self.hook({"hook_event_name": "PostToolUse", "session_id": sid, "cwd": cwd, "agent_id": "ag-1", "tool_name": "Bash",
                   "tool_input": {"command": "ls"}, "tool_response": {"stdout": "OUTPUT"}})
        s = self.state()
        mine = [e for e in s["events"] if e["task_key"] == "L1"]
        kinds = [e["kind"] for e in mine]
        for k in ("SessionStart", "PreToolUse", "SubagentStart", "PostToolUse"):
            self.assertIn(k, kinds)
        ag = [a for a in s["agents"] if a["id"] == "ag-1"][0]
        self.assertEqual((ag["task_key"], ag["status"], ag["name"], ag["model"]), ("L1", "running", "Find endpoints", "sonnet"))
        self.assertEqual(ag["tool_uses"], 1)
        self.assertFalse(any("SECRET PROMPT" in json.dumps(e) or "OUTPUT" in json.dumps(e) for e in s["events"]))
        # agent event inside the subagent links through the agent even from an unrelated cwd
        self.hook({"hook_event_name": "PostToolUse", "session_id": sid, "cwd": "/elsewhere", "agent_id": "ag-1", "tool_name": "Edit",
                   "tool_input": {"file_path": "/x/y.ts"}})
        self.hook({"hook_event_name": "SubagentStop", "session_id": sid, "cwd": cwd, "agent_id": "ag-1", "agent_type": "Explore"})
        self.hook({"hook_event_name": "PostToolUse", "session_id": sid, "cwd": cwd, "tool_name": "Agent", "tool_use_id": "toolu_1",
                   "tool_input": {"description": "Find endpoints"},
                   "tool_response": {"status": "completed", "agentId": "ag-1", "totalTokens": 1234, "totalToolUseCount": 7}})
        s = self.state()
        ag = [a for a in s["agents"] if a["id"] == "ag-1"][0]
        self.assertEqual((ag["status"], ag["tokens"], ag["tool_uses"]), ("done", 1234, 7))
        self.assertTrue(any(e["summary"].startswith("Edit: /x/y.ts") and e["task_key"] == "L1" for e in s["events"]))
        # unrelated cwd -> unlinked
        self.hook({"hook_event_name": "SessionStart", "session_id": "s2", "cwd": "/nowhere", "source": "startup"})
        self.assertTrue(any(e["cwd"] == "/nowhere" and e["task_key"] is None for e in self.state()["events"]))
        # failed agent
        self.hook({"hook_event_name": "PreToolUse", "session_id": sid, "cwd": cwd, "tool_name": "Agent", "tool_use_id": "toolu_2",
                   "tool_input": {"description": "Doomed"}})
        self.hook({"hook_event_name": "PostToolUseFailure", "session_id": sid, "cwd": cwd, "tool_name": "Agent", "tool_use_id": "toolu_2",
                   "tool_input": {"description": "Doomed"}, "error": "boom"})
        self.assertTrue(any(a["name"] == "Doomed" and a["status"] == "failed" for a in self.state()["agents"]))

    def test_cli_task_lifecycle(self):
        r = self.cli("task", "C1", "--title", "first", "--status", "building", "--project", "p", "--branch", "feat/x",
                     "--worktree", "/work/wt/C1", "--mr", "https://example.com/mr/1", "--note", "hello")
        self.assertEqual(r.returncode, 0, r.stderr)
        t = json.loads(r.stdout)
        self.assertEqual((t["key"], t["status"], t["branch"], t["notes"][0]["text"]), ("C1", "building", "feat/x", "hello"))
        t = json.loads(self.cli("task", "C1", "--status", "testing", "--note", "second").stdout)
        self.assertEqual((t["title"], t["status"], len(t["notes"])), ("first", "testing", 2))
        self.assertNotEqual(self.cli("task", "C1", "--mr", "javascript:alert(1)").returncode, 0)
        r = self.cli("agent", "cli-agent", "--task", "C1", "--name", "builder", "--model", "opus", "--status", "running")
        self.assertEqual(json.loads(r.stdout)["status"], "running")
        r = self.cli("archive", "C1")
        self.assertEqual(json.loads(r.stdout)["archived"], 1)
        self.assertNotIn("C1", [x["key"] for x in self.state()["tasks"]])
        self.assertIn("C1", [x["key"] for x in self.state(1)["tasks"] if x["archived"]])

    def test_incremental_state(self):
        cur = self.state()["cursor"]
        self.assertEqual(self.state(cur)["tasks"], [])
        self.cli("task", "I1", "--title", "inc")
        s = self.state(cur)
        self.assertEqual([t["key"] for t in s["tasks"]], ["I1"])
        self.assertTrue(s["cursor"] > cur)

    def test_redaction(self):
        cases = ["curl -H 'Authorization: Bearer abcdefghij123456' https://x", "export GITLAB_TOKEN=glpat" + "-abcdef1234567890",
                 "mysql --password hunter2 -u root", "AWS_SECRET_ACCESS_KEY=" + "wJalrXUtnFEMI/K7MDENG/bPxRfiCY", "key AKIA" + "IOSFODNN7EXAMPLE",
                 "psql postgres://user:s3cr3tpw@db.host:5432/app", 'echo {"password": "p4ss"}', "sk" + "-abcdefghijklmnopqrstuv"]
        secrets = ["abcdefghij123456", "glpat" + "-abcdef1234567890", "hunter2", "wJalrXUtn", "AKIA" + "IOSFODNN7EXAMPLE", "s3cr3tpw", "p4ss",
                   "sk" + "-abcdefghijklmnopqrstuv"]
        for c, s in zip(cases, secrets):
            self.assertNotIn(s, sheepdog.redact(c), c)
        self.assertIn("db.host", sheepdog.redact(cases[5]))
        self.hook({"hook_event_name": "PostToolUse", "session_id": "r", "cwd": "/r", "tool_name": "Bash",
                   "tool_input": {"command": "x" * 150 + " TOKEN=topsecretvalue1234 " + "y" * 400}})
        self.hook({"hook_event_name": "UserPromptSubmit", "session_id": "r", "cwd": "/r", "prompt": "my password=abc12345 " + "z" * 300})
        evs = self.state()["events"]
        blob = json.dumps(evs)
        self.assertNotIn("topsecretvalue1234", blob)
        self.assertNotIn("abc12345", blob)
        bash = [e for e in evs if e["summary"].startswith("Bash:") and e["cwd"] == "/r"][0]
        self.assertLessEqual(len(bash["summary"]), 210)
        prompt = [e for e in evs if e["kind"] == "UserPromptSubmit" and e["cwd"] == "/r"][0]
        self.assertLessEqual(len(prompt["summary"]), 140)

    def test_hook_cli_server_down(self):
        env = dict(os.environ, SHEEPDOG_URL="http://127.0.0.1:1", SHEEPDOG_TOKEN="x")
        for stdin in (json.dumps({"hook_event_name": "SessionStart", "session_id": "a", "cwd": "/"}), "not json", ""):
            t0 = time.time()
            r = subprocess.run([sys.executable, os.path.join(HERE, "sheepdog.py"), "hook"], input=stdin, env=env,
                               capture_output=True, text=True, timeout=10)
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))
            self.assertLess(time.time() - t0, 3)

    def test_hook_cli_delivers_and_tool_toggle(self):
        p = json.dumps({"hook_event_name": "PostToolUse", "session_id": "h", "cwd": "/hk", "tool_name": "Bash",
                        "tool_input": {"command": "echo viahook"}, "tool_response": {"stdout": "x" * 10000}})
        r = subprocess.run([sys.executable, os.path.join(HERE, "sheepdog.py"), "hook"], input=p, env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0)
        self.assertTrue(any("echo viahook" in e["summary"] for e in self.state()["events"]))
        self.assertEqual(r.stdout, "")  # nothing waiting: the hook prints nothing
        os.environ["SHEEPDOG_TOOL_EVENTS"] = "0"  # the toggle lives on the server now (the curl hook has no client logic)
        try:
            self.hook(json.loads(p.replace("viahook", "server-skipped")))
        finally:
            del os.environ["SHEEPDOG_TOOL_EVENTS"]
        self.assertFalse(any("server-skipped" in e["summary"] for e in self.state()["events"]))

    def test_agent_links_by_task_description(self):
        self.cli("task", "T7", "--title", "Seven", "--project", "alpha")
        sid, cwd = "sd", "/work/proj"  # project name in cwd must NOT link anything
        def pre(tuid, desc):
            self.hook({"hook_event_name": "PreToolUse", "session_id": sid, "cwd": cwd, "tool_name": "Agent", "tool_use_id": tuid,
                       "tool_input": {"description": desc, "subagent_type": "general-purpose"}})
        pre("tu_a", "Task 7 Build the thing")
        pre("tu_b", "Task 91 Brand new task")
        pre("tu_c", "no number here")
        self.hook({"hook_event_name": "SubagentStart", "session_id": sid, "cwd": cwd, "agent_id": "sa-1", "agent_type": "general-purpose"})
        s = self.state()
        ag = {a["tool_use_id"]: a for a in s["agents"] if a["session_id"] == sid}
        self.assertEqual((ag["tu_a"]["task_key"], ag["tu_a"]["name"]), ("T7", "Task 7 Build the thing"))
        self.assertEqual(ag["tu_a"]["id"], "sa-1")  # SubagentStart adopted the oldest placeholder and kept its link
        self.assertEqual(ag["tu_b"]["task_key"], "T91")
        self.assertIsNone(ag["tu_c"]["task_key"])
        t91 = [t for t in s["tasks"] if t["key"] == "T91"][0]
        self.assertEqual((t91["title"], t91["status"]), ("Brand new task", "building"))
        self.assertTrue(any(e["kind"] == "SubagentStart" and e["task_key"] == "T7" for e in s["events"]))
        starts = [e["summary"] for e in s["events"] if e["kind"] == "PreToolUse" and e["session_id"] == sid]
        self.assertIn("agent start: Build the thing (general-purpose)", starts)
        self.assertIn("agent start: no number here (general-purpose)", starts)
        self.assertEqual(json.loads(self.cli("task", "T7", "--status", "running").stdout)["status"], "building")
        self.assertIsNone(self.srv.db.link(cwd))  # no "only open task of the project" fallback

    def test_next_waiting_and_needs_you(self):
        r = self.cli("task", "N1", "--title", "n", "--next", "Test at http://localhost:3000", "--waiting", "me")
        t = json.loads(r.stdout)
        self.assertEqual((t["next"], t["waiting"], t["needs_you"]), ("Test at http://localhost:3000", "me", True))
        self.assertNotEqual(self.cli("task", "N1", "--waiting", "bogus").returncode, 0)
        up = lambda **d: self.srv.db.task_upsert(dict(key="N1", **d))
        self.assertTrue(up(status="review", waiting="")["needs_you"])  # unset waiting: review/testing needs you
        self.assertFalse(up(waiting="qc")["needs_you"])
        self.assertFalse(up(waiting="none")["needs_you"])
        self.assertFalse(up(status="building", waiting="")["needs_you"])
        self.assertTrue(up(waiting="me")["needs_you"])
        self.assertEqual(up(next="")["next"], "")
        with self.assertRaises(ValueError):
            up(waiting="x")

    def test_migrates_old_db(self):
        import sqlite3
        p = os.path.join(self.tmp.name, "old.db")
        c = sqlite3.connect(p)
        c.executescript("CREATE TABLE tasks(key TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'planned',"
                        " project TEXT NOT NULL DEFAULT '', branch TEXT NOT NULL DEFAULT '', worktree TEXT NOT NULL DEFAULT '',"
                        " mr_url TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '[]', created_at INTEGER, updated_at INTEGER,"
                        " last_event_at INTEGER, archived INTEGER NOT NULL DEFAULT 0, rev INTEGER NOT NULL DEFAULT 0);"
                        "INSERT INTO tasks(key,title,status,updated_at) VALUES('O1','old','done',1000),('O2','old2','review',1000);")
        c.close()
        db = sheepdog.DB(p)
        self.addCleanup(db.close)
        db.task_upsert({"key": "O2", "next": "go", "waiting": "me"})
        o1, o2 = db.get_task("O1"), db.get_task("O2")
        self.assertEqual((o1["next"], o1["waiting"], o1["done_at"], o1["needs_you"]), ("", "", 1000, False))
        self.assertEqual((o2["next"], o2["waiting"], o2["needs_you"]), ("go", "me", True))
        sheepdog.DB(p).close()  # second start is a no-op

    def test_standup_fixed_clock(self):
        db = sheepdog.DB(os.path.join(self.tmp.name, "su.db"))
        self.addCleanup(db.close)
        mon = 1792800000 - 1792800000 % 86400 + 3 * 86400  # find a Monday 12:00 UTC below
        while (mon // 86400 + 3) % 7 != 0:
            mon += 86400
        now = mon + 12 * 3600
        fri, sun = mon - 3 * 86400 + 10 * 3600, mon - 86400 + 10 * 3600
        for k, title, st, mr, at in (("A1", "friday", "done", "https://gl/x/-/merge_requests/57", fri), ("A2", "sunday", "done", "", sun),
                                     ("A3", "today", "done", "", mon + 3600), ("A4", "building", "building", "", None),
                                     ("A5", "stuck", "blocked", "", None), ("A6", "idle", "planned", "", None)):
            db.task_upsert({"key": k, "title": title, "status": st, "mr_url": mr or None})
            db.c.execute("UPDATE tasks SET done_at=? WHERE key=?", (at, k))
        self.assertEqual(db.standup(now=now, off=0).split("\n"),
                         ["Yesterday: A1 friday (!57)", "Today: A3 today; A4 building", "Blockers: A5 stuck"])
        self.assertEqual(db.standup(now=now + 3 * 86400, off=0).split("\n")[:2], ["Yesterday: None", "Today: A4 building"])  # Thursday: yesterday = Wed
        self.assertEqual(db.standup(now=mon + 3600, off=-2 * 3600).split("\n")[0], "Yesterday: A1 friday (!57)")  # still Sunday there
        db2 = sheepdog.DB(os.path.join(self.tmp.name, "su2.db"))
        self.addCleanup(db2.close)
        self.assertEqual(db2.standup(now=now, off=0), "Yesterday: None\nToday: None\nBlockers: None")
        st, body, _ = self.get("/api/standup?off=0")
        self.assertEqual(st, 200)
        self.assertIn("Blockers:", json.loads(body)["text"])

    def test_failed_commands(self):
        self.cli("task", "T9", "--title", "fails")
        self.cli("agent", "ag9", "--task", "T9", "--status", "running")
        self.hook({"hook_event_name": "PostToolUseFailure", "session_id": "s9", "cwd": "/x", "agent_id": "ag9", "tool_name": "Bash",
                   "tool_input": {"command": "false"}, "error": "boom\nsecond line"})
        st = self.state()
        self.assertEqual(st["failed"]["T9"], 1)
        self.assertNotIn("second line", [e for e in st["events"] if e["task_key"] == "T9"][0]["summary"])

    def test_failure_output_stored(self):
        self.cli("task", "T10", "--title", "fails loudly")
        self.cli("agent", "ag10", "--task", "T10", "--status", "running")
        err = "Exit code 2\n" + "\n".join("line %d password=hunter2 " % i + "x" * 300 for i in range(100))
        self.hook({"hook_event_name": "PostToolUseFailure", "session_id": "s10", "cwd": "/x", "agent_id": "ag10", "tool_name": "Bash",
                   "tool_input": {"command": "make test TOKEN=topsecretvalue1234 " + "y" * 3000}, "error": err, "duration_ms": 1234})
        ev = [e for e in self.state()["events"] if e["task_key"] == "T10" and e["kind"] == "PostToolUseFailure"][0]
        d = json.loads(ev["data"])
        lines = d["out"].split("\n")
        self.assertLessEqual(len(lines), 40)
        self.assertLessEqual(len(d["out"]), 8192)  # 40 lines of ~320 chars would be 12.8 KB: the size cap bites
        self.assertTrue(lines[-1].startswith("line 99 "))  # the LAST lines are kept
        self.assertNotIn("hunter2", ev["data"])
        self.assertNotIn("topsecretvalue1234", ev["data"])
        self.assertIn("[REDACTED]", d["out"])
        self.assertLessEqual(len(d["cmd"]), 2048)
        self.assertEqual((d["exit"], d["dur_ms"], d["tool"]), (2, 1234, "Bash"))
        self.assertEqual(self.state()["failed"]["T10"], 1)
        self.hook({"hook_event_name": "PostToolUseFailure", "session_id": "s10", "cwd": "/x", "agent_id": "ag10", "tool_name": "Bash",
                   "tool_input": {"command": "false"}, "error": "a\nb\nc"})  # short output is kept whole
        ev = [e for e in self.state()["events"] if e["task_key"] == "T10" and e["kind"] == "PostToolUseFailure"][0]
        self.assertEqual(json.loads(ev["data"])["out"], "a\nb\nc")

    def post(self, path, body, token=TOKEN):
        c = http.client.HTTPConnection("127.0.0.1", self.port)
        h = {"Content-Type": "application/json"}
        if token:
            h["Authorization"] = "Bearer " + token
        c.request("POST", path, json.dumps(body), h)
        r = c.getresponse()
        return r.status, json.loads(r.read() or b"{}")

    def test_decision_endpoint(self):
        self.cli("task", "D1", "--title", "decide me", "--status", "review", "--waiting", "me", "--next", "Check http://localhost:3000/x")
        p = "/api/task/D1/decision"
        self.assertEqual(self.post(p, {"action": "approve"}, token=None)[0], 401)  # token required
        self.assertEqual(self.post(p, {"action": "approve"}, token="wrong")[0], 401)
        self.assertEqual(self.post("/api/task/NOPE/decision", {"action": "approve"})[0], 404)
        self.assertEqual(self.post(p, {"action": "merge-it"})[0], 400)
        self.assertEqual(self.post(p, {"action": "reply", "text": "  "})[0], 400)
        self.assertTrue(self.srv.db.get_task("D1")["needs_you"])  # nothing changed by the refused calls
        st, t = self.post(p, {"action": "approve"})
        self.assertEqual(st, 200)
        self.assertEqual((t["waiting"], t["status"], t["needs_you"]), ("agent", "building", False))  # the ball is back with the agent: the column follows
        self.assertEqual(t["notes"][-1]["text"], "Decision: approve and merge")
        self.cli("task", "D1", "--waiting", "me")
        st, t = self.post(p, {"action": "reply", "text": "Use the new flag, password=hunter2"})
        self.assertEqual((st, t["waiting"], len(t["notes"])), (200, "agent", 2))
        self.assertTrue(t["notes"][-1]["text"].startswith("Reply: Use the new flag"))
        self.assertNotIn("hunter2", json.dumps(t))
        evs = [e for e in self.state()["events"] if e["task_key"] == "D1" and e["kind"] == "decision"]
        self.assertEqual(len(evs), 2)
        self.assertEqual(json.loads(evs[0]["data"]), {"action": "reply"})
        self.assertFalse(any(e["kind"] == "decision" for e in self.srv.db.task_events("D1")))  # the timeline shows the note, not a second row
        self.assertIn("D1", [x["key"] for x in self.state(1)["tasks"]])

    def api_get(self, path):
        st, body, _ = self.get(path)
        return st, json.loads(body)

    def test_brief_moves_to_review_and_decision_back_to_building(self):
        opts = [{"id": "go", "label": "Go ahead"}]
        self.cli("task", "ST1", "--title", "work", "--status", "building", "--next", "writing code")
        st, t = self.post("/api/task/ST1/brief", {"brief": "## r", "cwd": "/work/st1", "options": opts})
        self.assertEqual((st, t["status"], t["next"], t["waiting"]), (200, "review", "Review card ready", "me"))  # waiting for review, not building
        self.assertEqual(json.loads(self.cli("task", "ST1", "--status", "testing").stdout)["status"], "testing")  # a later explicit status still wins
        self.post("/api/task/ST1/brief", {"brief": "## again", "cwd": "/work/st1", "options": opts})
        st, t = self.post("/api/task/ST1/decision", {"action": "option", "option": "go"})
        self.assertEqual((st, t["status"], t["next"], t["waiting"]), (200, "building", "Acting on: Go ahead", "agent"))
        self.post("/api/task/ST1/brief", {"brief": "## third", "cwd": "/work/st1", "options": opts})
        st, t = self.post("/api/task/ST1/decision", {"action": "reply", "text": "use the flag"})
        self.assertEqual((t["status"], t["next"]), ("building", "Acting on: your reply"))
        self.cli("task", "ST2", "--title", "shipped", "--status", "done", "--next", "merged")
        for call in (("brief", {"brief": "x", "cwd": "/work/st2", "options": opts}), ("decision", {"action": "option", "option": "go"})):
            st, t = self.post("/api/task/ST2/" + call[0], call[1])
            self.assertEqual((st, t["status"], t["next"]), (200, "done", "merged"), call[0])  # a done task keeps its status and next step

    def test_follow_up_card_posted_in_the_same_second_as_the_answer_shows_as_pending(self):
        # the board calls a card answered when its task's latest decision has created_at >= brief_at in whole seconds (`decided` in web/board.html)
        decided = lambda t: bool(t["decision"]) and t["decision"]["created_at"] >= t["brief_at"]
        opts = [{"id": "go", "label": "Go"}]
        for n in range(5):  # the race needs one wall-clock second: run again if the sequence straddled a boundary
            key, cwd = "SS%d" % n, "/work/ss%d" % n
            self.cli("task", key, "--title", "t", "--status", "review")
            s0 = int(time.time())
            self.post("/api/task/%s/brief" % key, {"brief": "## A", "cwd": cwd, "options": opts})
            a = self.post("/api/task/%s/decision" % key, {"action": "option", "option": "go"})[1]
            b = self.post("/api/task/%s/brief" % key, {"brief": "## B", "cwd": cwd, "options": opts})[1]
            b2 = self.post("/api/task/%s/decision" % key, {"action": "option", "option": "go"})[1]  # and the farmer answers B at once
            if int(time.time()) == s0:
                break
        self.assertTrue(decided(a))
        self.assertFalse(decided(b), "card B shows as already answered: brief_at %s, the answer to card A is at %s" % (b["brief_at"], a["decision"]["created_at"]))
        self.assertGreater(b["brief_at"], a["decision"]["created_at"])  # a card is stamped after the last answer of its task
        self.assertTrue(decided(b2))
        self.assertNotEqual(b2["decision"]["id"], a["decision"]["id"])
        self.assertEqual(b2["decision"]["status"], "pending")  # the answer to B, given at once, is B's decision

    def brief(self, key, cwd, text="## Review\nAll good", options=None):
        self.cli("task", key, "--title", "t " + key, "--status", "review")
        opts = [{"id": "merge", "label": "Approve and merge", "hint": "ships", "primary": True}, {"id": "hold", "label": "Hold"}]
        return self.post("/api/task/%s/brief" % key, {"brief": text, "cwd": cwd, "options": opts if options is None else options})

    def run_hook(self, payload):
        r = subprocess.run([sys.executable, os.path.join(HERE, "sheepdog.py"), "hook"], input=json.dumps(payload), env=self.env,
                           capture_output=True, text=True, timeout=20)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        return r.stdout

    def test_brief_endpoint_and_cli(self):
        st, t = self.brief("BR1", "/work/br1", text="## Plan\npassword=hunter2 ok")
        self.assertEqual(st, 200)
        self.assertEqual((t["waiting"], t["brief_cwd"], [o["id"] for o in t["brief_options"]], t["brief_options"][0]["primary"]),
                         ("me", "/work/br1", ["merge", "hold"], True))
        self.assertNotIn("hunter2", t["brief"])
        self.assertTrue(any(e["kind"] == "brief" and e["task_key"] == "BR1" for e in self.state()["events"]))
        p = "/api/task/BR1/brief"
        self.assertEqual(self.post(p, {"brief": "second", "options": [], "cwd": "/work/br1"})[1]["brief"], "second")  # replaces
        too_many = [{"id": "a%d" % i, "label": "l"} for i in range(6)]
        for bad in ({"brief": ""}, {"brief": "x", "options": [{"id": "Bad Id", "label": "x"}]}, {"brief": "x", "options": too_many},
                    {"brief": "x", "cwd": "relative"}):
            self.assertEqual(self.post(p, bad)[0], 400, bad)
        self.assertEqual(self.post("/api/task/NOPE/brief", {"brief": "x"})[0], 404)
        self.assertEqual(self.post(p, {"brief": "x"}, token=None)[0], 401)
        f = os.path.join(self.tmp.name, "b.md")
        with open(f, "w") as fh:
            fh.write("## From CLI\n- [ ] one")
        r = self.cli("brief", "BR1", "--file", f, "--option", "merge|Approve and merge|ships it", "--option", "hold|Hold",
                     "--primary", "merge", "--cwd", "/work/cli")
        self.assertEqual(r.returncode, 0, r.stderr)
        t = json.loads(r.stdout)
        o = t["brief_options"]
        self.assertEqual((t["brief_cwd"], o[0]["hint"], o[0]["primary"], o[1]["primary"]), ("/work/cli", "ships it", True, False))
        self.assertNotEqual(self.cli("brief", "BR1", "--file", f, "--option", "a|A", "--primary", "zzz").returncode, 0)
        self.assertEqual(sheepdog.parse_options(["a|A|h", "b|B"], "b"),
                         [{"id": "a", "label": "A", "hint": "h", "primary": False}, {"id": "b", "label": "B", "hint": "", "primary": True}])

    def test_env_falls_back_to_the_old_board_names(self):
        keep = {k: os.environ.pop(k, None) for k in ("SHEEPDOG_TOKEN", "BOARD_TOKEN")}
        try:
            self.assertIsNone(sheepdog.env("SHEEPDOG_TOKEN", "BOARD_TOKEN"))
            os.environ["BOARD_TOKEN"] = "old"
            self.assertEqual(sheepdog.env("SHEEPDOG_TOKEN", "BOARD_TOKEN"), "old")
            os.environ["SHEEPDOG_TOKEN"] = "new"
            self.assertEqual(sheepdog.env("SHEEPDOG_TOKEN", "BOARD_TOKEN"), "new")
        finally:
            for k, v in keep.items():
                os.environ.pop(k, None)
                if v is not None:
                    os.environ[k] = v
        env = {k: v for k, v in self.env.items() if k not in ("SHEEPDOG_TOKEN", "SHEEPDOG_URL")}
        env.update(BOARD_TOKEN=TOKEN, BOARD_URL=self.url)  # a client with only the old names still reaches the server
        r = self.cli("task", "ENV1", "--title", "old names", env=env)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_default_data_dir_falls_back_to_the_old_folder(self):
        home = os.environ.get("HOME")
        with tempfile.TemporaryDirectory() as h:
            os.environ["HOME"] = h
            try:
                new, old = [os.path.join(h, ".local/share", d, "board.db") for d in ("sheepdog", "agent-board")]
                self.assertEqual(sheepdog.data_db(), new)  # nothing yet: the new folder is made
                self.assertTrue(os.path.isdir(os.path.dirname(new)))
                os.makedirs(os.path.dirname(old))
                open(old, "w").close()
                self.assertEqual(sheepdog.data_db(), old)  # only the old file exists
                open(new, "w").close()
                self.assertEqual(sheepdog.data_db(), new)  # the new one wins once it exists
            finally:
                os.environ["HOME"] = home

    def test_brand_files_and_name(self):
        st, body, r = self.get("/brand/icon-64.png", token=None)  # no sign-in needed
        self.assertEqual((st, r.getheader("Content-Type").split(";")[0], r.getheader("Cache-Control"), body[:4]), (200, "image/png", "max-age=86400", b"\x89PNG"))
        for bad in ("/brand/../sheepdog.py", "/brand/brand-sheet.png", "/brand/%2e%2e/sheepdog.py", "/brand/"):
            self.assertEqual(self.get(bad, token=None)[0], 404, bad)
        for page in ("/", "/architecture"):
            html_ = self.get(page)[1].decode()
            self.assertIn("/brand/favicon-32.png", html_)
            self.assertIn("sheepdog", html_)

    def test_long_reply_is_stored_whole_or_refused(self):
        db = self.srv.db
        self.brief("L1", "/work/l1")
        p = "/api/task/L1/decision"
        big = "x" * 25000
        st, t = self.post(p, {"action": "reply", "text": big})
        self.assertEqual(st, 400)
        self.assertIn("Too long: 25000 / 20000", t["error"])
        self.assertEqual(db.q1("SELECT COUNT(*) n FROM decisions WHERE task_key='L1'")["n"], 0)
        self.assertFalse(any(n["text"].startswith("Reply") for n in db.get_task("L1")["notes"]))
        ten = "ab" * 5000
        st, t = self.post(p, {"action": "reply", "text": ten})
        self.assertEqual(st, 200)
        self.assertEqual(t["notes"][-1]["text"], "Reply: " + ten)
        self.assertEqual(db.q1("SELECT text FROM decisions WHERE task_key='L1'")["text"], ten)

    def test_decision_exactly_once_and_scoping(self):
        db = self.srv.db
        self.brief("W1", "/work/w1/app")
        p = "/api/task/W1/decision"
        self.assertEqual(self.post(p, {"action": "option", "option": "nope"})[0], 400)
        self.assertEqual(db.q1("SELECT COUNT(*) n FROM decisions WHERE task_key='W1'")["n"], 0)
        st, t = self.post(p, {"action": "option", "option": "hold"})
        self.assertEqual((st, t["waiting"], t["notes"][-1]["text"], t["decision"]["status"], t["waiter"]), (200, "agent", "Decision: Hold", "pending", False))
        rows = db.q("SELECT * FROM decisions WHERE task_key='W1'")
        self.assertEqual([(r["option_id"], r["label"], r["cwd"], r["status"]) for r in rows], [("hold", "Hold", "/work/w1/app", "pending")])
        for other in ("/work/other", "/work/w1/app2", "/work/w1/app/sub"):  # another folder, a sibling prefix, a deeper folder: nothing
            self.assertEqual(self.api_get("/api/decisions/wait?cwd=%s&timeout=0" % other)[1], [], other)
        self.assertEqual(self.run_hook({"hook_event_name": "UserPromptSubmit", "session_id": "o", "cwd": "/elsewhere", "prompt": "hi"}), "")
        st, got = self.api_get("/api/decisions/wait?cwd=/work/w1&timeout=0")  # a parent folder owns the app folder
        self.assertEqual((len(got), got[0]["delivered_to"], got[0]["status"]), (1, "waiter", "delivered"))
        self.assertEqual(self.api_get("/api/decisions/wait?cwd=/work/w1&timeout=0")[1], [])  # second wait: nothing
        self.assertEqual(self.run_hook({"hook_event_name": "UserPromptSubmit", "session_id": "s1", "cwd": "/work/w1/app", "prompt": "hi"}), "")
        st, t = self.post(p, {"action": "reply", "text": "use the flag"})
        self.assertTrue(t["waiter"])  # a wait for this folder was seen a moment ago
        for no in ("/work/w1", "/work", "/work/w1/app2"):  # hook is one-way: a parent or a sibling-prefix folder never gets it
            self.assertEqual(self.run_hook({"hook_event_name": "UserPromptSubmit", "session_id": "p", "cwd": no, "prompt": "hi"}), "", no)
        out = self.run_hook({"hook_event_name": "UserPromptSubmit", "session_id": "s1", "cwd": "/work/w1/app/wt", "prompt": "hi"})  # a worktree under the project does
        ctx =json.loads(out)["hookSpecificOutput"]
        self.assertEqual(ctx["hookEventName"], "UserPromptSubmit")
        did = db.q1("SELECT id FROM decisions WHERE task_key='W1' AND label='Reply'")["id"]
        self.assertIn("BOARD DECISION #%d W1: Reply\nuse the flag\n(ack: sheepdog.py done %d)" % (did, did), ctx["additionalContext"])
        self.assertEqual(db.q1("SELECT delivered_to FROM decisions WHERE id=?", (did,))["delivered_to"], "hook:s1")
        self.assertEqual(self.api_get("/api/decisions/wait?cwd=/work/w1&timeout=0")[1], [])  # claimed by the hook: the waiter gets nothing
        self.assertEqual(self.run_hook({"hook_event_name": "UserPromptSubmit", "session_id": "s1", "cwd": "/work/w1/app", "prompt": "again"}), "")
        self.assertEqual(self.post("/api/decision/%d/done" % did, {}, token=None)[0], 401)
        self.assertEqual(self.post("/api/decision/999999/done", {})[0], 404)
        self.assertEqual(self.post("/api/decision/%d/done" % did, {})[1]["status"], "done")
        self.assertEqual(db.get_task("W1")["decision"]["status"], "done")
        r = self.cli("done", str(did))
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_wait_long_poll_does_not_block_server(self):
        self.brief("W2", "/work/w2")
        res = []
        th = threading.Thread(target=lambda: res.append(self.api_get("/api/decisions/wait?cwd=/work/w2&timeout=10")))
        th.start()
        time.sleep(0.5)
        t0 = time.time()
        self.state()
        self.assertLess(time.time() - t0, 1)  # other requests are served while a waiter is parked
        self.post("/api/task/W2/decision", {"action": "option", "option": "merge"})
        th.join(5)
        self.assertFalse(th.is_alive())
        self.assertEqual(res[0][1][0]["task_key"], "W2")

    def test_wait_cli_prints_block(self):
        self.brief("W3", "/work/w3")
        self.post("/api/task/W3/decision", {"action": "reply", "text": "line one"})
        r = self.cli("wait", "--cwd", "/work/w3")
        did = self.srv.db.q1("SELECT id FROM decisions WHERE task_key='W3'")["id"]
        self.assertEqual((r.returncode, r.stdout), (0, "BOARD DECISION #%d W3: Reply\nline one\n(ack: sheepdog.py done %d)\n" % (did, did)))

    def test_wait_needs_the_token_as_header_not_cookie(self):
        # the route claims decisions; a card can hold a picture whose address is this very route, and the browser sends the cookie with it
        self.brief("WC", "/work/wc")
        self.post("/api/task/WC/decision", {"action": "option", "option": "merge"})

        def get(path, headers):
            c = http.client.HTTPConnection("127.0.0.1", self.port)
            c.request("GET", path, headers=headers)
            r = c.getresponse()
            return r.status, json.loads(r.read())
        wait = "/api/decisions/wait?cwd=/work/wc&timeout=0"
        cookie = self.srv.cookie + "=" + TOKEN
        for headers in ({"Cookie": cookie}, {"Cookie": cookie, "Authorization": "Bearer wrong"}, {}, {"Cookie": self.srv.cookie + "=wrong"}, {"Cookie": "board_token=" + TOKEN}):
            self.assertEqual(get(wait, headers), (401, {"error": "unauthorized"}), headers)
        self.assertEqual(self.srv.db.q1("SELECT status FROM decisions WHERE task_key='WC'")["status"], "pending")  # nothing was claimed
        self.assertEqual(get("/api/state", {"Cookie": cookie})[0], 200)  # the board itself keeps working on the cookie
        st, got = get(wait, {"Authorization": "bearer " + TOKEN})  # any case of "bearer"
        self.assertEqual((st, [(d["task_key"], d["delivered_to"]) for d in got]), (200, [("WC", "waiter")]))

    def test_wait_without_auth_needs_no_header(self):  # --no-auth: there is no token to send
        with tempfile.TemporaryDirectory() as tmp:
            srv = sheepdog.make_server(os.path.join(tmp, "n.db"), "127.0.0.1", 0, None)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1])
                c.request("GET", "/api/decisions/wait?cwd=/work&timeout=0")
                r = c.getresponse()
                self.assertEqual((r.status, r.read()), (200, b"[]"))
            finally:
                srv.shutdown()
                srv.server_close()

    def test_resumed_agent_runs_again_and_relinks(self):
        sid, cwd = "sr", "/work/resume"
        base = {"session_id": sid, "cwd": cwd}
        self.hook(dict(base, hook_event_name="PreToolUse", tool_name="Agent", tool_use_id="tu_r1",
                       tool_input={"description": "Task 41 Build it", "subagent_type": "general-purpose"}))
        self.hook(dict(base, hook_event_name="SubagentStart", agent_id="ra-1", agent_type="general-purpose"))
        self.hook(dict(base, hook_event_name="SubagentStop", agent_id="ra-1", agent_type="general-purpose"))
        ag = lambda: [a for a in self.state()["agents"] if a["id"] == "ra-1"][0]
        self.assertEqual((ag()["status"], ag()["task_key"]), ("done", "T41"))
        self.assertIsNotNone(ag()["ended_at"])
        self.hook(dict(base, hook_event_name="SubagentStart", agent_id="ra-1", agent_type="general-purpose"))  # resumed
        self.assertEqual((ag()["status"], ag()["ended_at"]), ("running", None))
        self.assertIn("ra-1", [a["id"] for a in self.state()["agents"] if a["status"] == "running"])
        msg = lambda to, text: self.hook(dict(base, hook_event_name="PreToolUse", tool_name="SendMessage", tool_input={"to": to, "message": text}))
        msg("ra-1", "carry on, no prefix")
        self.assertEqual(ag()["task_key"], "T41")  # no "Task N" prefix: the link stays
        msg("ra-1", "Task 42 now review the other thing")
        self.assertEqual(ag()["task_key"], "T42")
        self.assertIn("T42", [t["key"] for t in self.state()["tasks"]])  # created like a spawn would
        msg("Task 41 Build it", "Task 43 and again")  # addressed by name
        self.assertEqual(ag()["task_key"], "T43")
        msg("nobody", "Task 44 lost message")  # unknown target: nothing moves, nothing is created
        self.assertEqual(ag()["task_key"], "T43")
        self.assertNotIn("T44", [t["key"] for t in self.state()["tasks"]])
        self.hook(dict(base, hook_event_name="SubagentStop", agent_id="ra-1", agent_type="general-purpose"))
        self.assertEqual(ag()["status"], "done")  # start/stop cycles stay correct

    def post_raw(self, path, body, token=TOKEN):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        h = {"Content-Type": "application/json"}
        if token:
            h["Authorization"] = "Bearer " + token
        c.request("POST", path, body if isinstance(body, bytes) else json.dumps(body), h)
        r = c.getresponse()
        return r.status, r.read()

    def test_raw_hook_payload_is_trimmed_redacted_and_stored(self):
        self.cli("task", "RH1", "--title", "raw hook")
        self.cli("agent", "rh-ag", "--task", "RH1", "--status", "running")
        raw = {"hook_event_name": "PostToolUseFailure", "session_id": "rh", "cwd": "/x", "agent_id": "rh-ag", "tool_name": "Bash",
               "transcript_path": "/secret/transcript.jsonl", "permission_mode": "default", "tool_use_id": "tu",
               "tool_input": {"command": "make", "description": "d", "timeout": 5, "huge": "y" * 100000},
               "tool_response": {"content": "o" * 3_000_000, "stderr": "boom\npassword=hunter2\nlast line", "interrupted": False},
               "error": "Exit code 3\nboom\npassword=hunter2\nlast line"}
        st, body = self.post_raw("/api/hook", raw)
        self.assertEqual((st, body), (200, b""))  # nothing waiting: an EMPTY reply (curl prints the body into Claude)
        ev = [e for e in self.state()["events"] if e["task_key"] == "RH1" and e["kind"] == "PostToolUseFailure"][0]
        self.assertNotIn("hunter2", ev["data"])
        self.assertNotIn("transcript", json.dumps(ev))
        d = json.loads(ev["data"])
        self.assertLessEqual(len(d["out"]), 8192)
        self.assertLessEqual(len(d["out"].split("\n")), 40)
        self.assertIn("last line", d["out"])
        self.assertEqual(d["exit"], 3)
        once = sheepdog.reduce_hook(raw)
        self.assertEqual(sheepdog.reduce_hook(once), once)  # idempotent: an already reduced payload (old `sheepdog.py hook` client) is fine
        self.assertLess(len(json.dumps(once)), 100000)
        self.assertEqual(self.post_raw("/api/hook", once)[1], b"")
        self.assertEqual(self.post_raw("/api/hook", {"hook_event_name": "Stop"}, token=None)[0], 401)  # curl -f then prints nothing
        self.assertEqual(self.post_raw("/api/hook", {"tool_name": "Bash"})[0], 400)  # no hook_event_name

    def test_hook_reply_is_empty_or_exact_json(self):
        self.brief("H1", "/work/h1")
        self.post("/api/task/H1/decision", {"action": "option", "option": "hold"})
        prompt = {"hook_event_name": "UserPromptSubmit", "session_id": "sh", "prompt": "hi"}
        st, body = self.post_raw("/api/hook", dict(prompt, cwd="/work/other"))
        self.assertEqual((st, body), (200, b""))  # another folder: nothing
        self.assertEqual(self.post_raw("/api/hook", {"hook_event_name": "Stop", "session_id": "sh", "cwd": "/work/h1"}), (200, b""))  # only prompts deliver
        st, body = self.post_raw("/api/hook", dict(prompt, cwd="/work/h1/sub"))
        did = self.srv.db.q1("SELECT id FROM decisions WHERE task_key='H1'")["id"]
        want = sheepdog.hook_json([dict(self.srv.db.q1("SELECT * FROM decisions WHERE id=?", (did,)))])
        self.assertEqual((st, body.decode()), (200, want))
        self.assertEqual(json.loads(body), {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext":
                         "Board decisions waiting for you:\n\nBOARD DECISION #%d H1: Hold\n(ack: sheepdog.py done %d)" % (did, did)}})
        self.assertEqual(self.post_raw("/api/hook", dict(prompt, cwd="/work/h1/sub")), (200, b""))  # delivered once

    def test_body_caps(self):
        big = json.dumps({"hook_event_name": "Stop", "session_id": "big", "cwd": "/big", "pad": "x" * (5 << 20)}).encode()
        self.assertEqual(self.post_raw("/api/hook", big), (200, b""))  # 5 MB is fine on /api/hook
        self.assertEqual(self.post_raw("/api/task", big)[0], 413)  # 1 MB everywhere else
        self.assertEqual(self.post_raw("/api/hook", b" " * (9 << 20))[0], 413)  # and 8 MB is the ceiling

    def test_big_failure_payload_does_not_stall_the_server(self):
        big = json.dumps({"hook_event_name": "PostToolUseFailure", "session_id": "bf", "cwd": "/x", "tool_name": "Bash",
                          "tool_input": {"command": "cat big"}, "tool_response": {"stdout": "x" * (5 << 20)}, "error": "Exit code 1"}).encode()
        res = {}

        def go():
            t0 = time.perf_counter()
            res["st"] = self.post_raw("/api/hook", big)[0]
            res["dt"] = time.perf_counter() - t0
        th = threading.Thread(target=go)
        th.start()
        time.sleep(0.02)
        t0 = time.perf_counter()
        self.post_raw("/api/hook", {"hook_event_name": "Stop", "session_id": "bf2", "cwd": "/y"})
        small = time.perf_counter() - t0
        th.join(20)
        self.assertEqual(res["st"], 200)
        self.assertLess(res["dt"], 0.6)  # a 5 MB failure is reduced and stored quickly
        self.assertLess(small, 0.25)  # and a concurrent small hook is not held up (regexes hold the GIL)
        for hostile in ("x" * 200000, ".".join(["ab"] * 30000), "password" * 5000):  # redaction is linear on long unbroken runs
            t0 = time.perf_counter()
            sheepdog.redact(hostile)
            self.assertLess(time.perf_counter() - t0, 0.5)

    def test_board_page_size_budget(self):
        st, body, _ = self.get("/")  # the rendered page as served, not the template files
        self.assertEqual(st, 200)
        self.assertEqual(body, sheepdog.PAGE.encode())
        self.assertLess(len(body), 90 * 1000)
        self.assertNotRegex(body.decode(), r"\{\{(?:THEME_JS|BASE_CSS)\}\}")  # every placeholder was filled

    def test_architecture_page_covers_routes_tables_and_events(self):
        import html
        import inspect
        import re
        self.assertEqual(self.get("/architecture", token=None)[0], 401)
        st, body, _ = self.get("/architecture")
        page = body.decode()
        self.assertEqual(st, 200)
        self.assertLess(len(body), 17 * 1024)  # its own budget (the drawn diagram and the generated tables are most of it; 16 KB before the session routes)
        self.assertIn("<svg", page)
        self.assertRegex(page, r"<code>tasks</code></td><td>[^<]*\bparent\b")  # the generated table lists tasks.parent
        self.assertIn("Parents and sub-tasks", page)  # and the hand-written rule is there
        self.assertLess(page.index("<svg"), page.index("<h2>"))  # the diagram comes first, right under the title
        for _m, rx, name, _doc in sheepdog.ROUTES:
            self.assertTrue(hasattr(sheepdog.Handler, "r_" + name), name)
            self.assertIn(html.escape(re.sub(r"\(\?P<(\w+)>[^)]*\)", r"<\1>", rx)), page, rx)
        live = [r["name"] for r in self.srv.db.q("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        for t in set(live) | set(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", sheepdog.SCHEMA)):
            self.assertIn("<code>%s</code>" % t, page)
            for col in self.srv.db.q("PRAGMA table_info(%s)" % t):
                self.assertIn(col["name"], page)
        for ev in set(re.findall(r'ev == "(\w+)"', inspect.getsource(sheepdog.DB.ingest))) | set(sheepdog.HOOK_EVENTS):
            self.assertIn(ev, sheepdog.HOOK_EVENTS)  # a handled event nobody documented fails here
            self.assertIn("<code>%s</code>" % ev, page)
        groups = {"/".join(rx.split("/")[:3]) for _m, rx, _n, _d in sheepdog.ROUTES if rx.startswith("/api/")}
        self.assertTrue({"/api/hook", "/api/state", "/api/task", "/api/decisions", "/api/agent"} <= groups)
        for g in groups:
            self.assertIn(g, sheepdog.ARCH_DIAGRAM, "the hand-written diagram does not mention " + g)
        self.assertNotIn('"/api/', inspect.getsource(sheepdog.Handler))  # every route lives in ROUTES, so none can hide from this page

    def test_parent_validation(self):
        up = lambda k, **d: self.srv.db.task_upsert(dict(key=k, **d))
        up("PV1", title="big one")
        up("PV2", title="another big one")
        with self.assertRaises(ValueError):
            up("PV1", parent="PV1")  # not its own parent
        with self.assertRaises(ValueError):
            up("PVX", parent="NOPE-PARENT")  # the parent must exist
        self.assertIsNone(self.srv.db.get_task("PVX"))  # and the refused create left nothing behind
        c = up("PVC", title="kid", parent="PV1")
        self.assertEqual((c["parent"], c["parent_title"]), ("PV1", "big one"))
        with self.assertRaises(ValueError):
            up("PVG", parent="PVC")  # one level only: a sub-task cannot be a parent
        with self.assertRaises(ValueError):
            up("PV1", parent="PV2")  # a task with sub-tasks cannot become a sub-task
        self.assertIsNone(up("PVC", parent="")["parent"])  # "" clears
        self.assertEqual(self.srv.db.get_task("PV1")["children"], [])
        self.assertIsNone(self.srv.db.get_task("PV1")["progress"])
        self.assertEqual(self.srv.db.get_task("PV1")["status"], "planned")  # no children: its own status

    def test_parent_rollup_progress_and_needs_you(self):
        db = self.srv.db
        up = lambda k, **d: db.task_upsert(dict(key=k, **d))

        def parent(p, *statuses):
            up(p, title="parent " + p)
            for i, s in enumerate(statuses):
                up("%s-%d" % (p, i), title="kid %d" % i, status=s, parent=p, waiting="agent")
            return db.get_task(p)
        cases = [(("done", "done"), "done"), (("done", "blocked", "building"), "blocked"), (("building", "testing", "planned"), "review"),
                 (("planned", "review"), "review"), (("analysing", "planned"), "building"), (("planned", "planned"), "planned")]
        for n, (kids, want) in enumerate(cases):
            self.assertEqual(parent("RU%d" % n, *kids)["status"], want, kids)
        p = db.get_task("RU1")
        self.assertEqual(p["children"], ["RU1-0", "RU1-1", "RU1-2"])  # in creation order
        self.assertEqual(p["progress"], {"total": 3, "by_status": {"building": 1, "blocked": 1, "done": 1}, "done": 1})
        d = db.get_task("RU0")  # all done: started = the earliest child, total runs until the last child is done
        kids = [db.get_task(k) for k in d["children"]]
        self.assertEqual((d["created_at"], d["end_at"]), (min(k["created_at"] for k in kids), max(k["end_at"] for k in kids)))
        self.assertFalse(db.get_task("RU2")["needs_you"])  # nobody waits on me
        up("RU2-0", waiting="me")  # a sub-task that needs you makes the parent need you
        self.assertTrue(db.get_task("RU2")["needs_you"])
        up("RU2-0", waiting="agent")
        self.assertFalse(db.get_task("RU2")["needs_you"])
        up("RU2-1", status="review", waiting="")  # review with no waiting set counts as needing you
        self.assertTrue(db.get_task("RU2")["needs_you"])
        cur = self.state()["cursor"]
        up("RU4-0", status="done")  # a changed child re-sends its parent (the page only polls what changed)
        self.assertIn("RU4", [t["key"] for t in self.state(cur)["tasks"]])
        child = [t for t in self.state()["tasks"] if t["key"] == "RU4-0"][0]
        self.assertEqual((child["parent"], child["parent_title"]), ("RU4", "parent RU4"))

    def test_cli_parent_set_and_clear(self):
        self.cli("task", "CP1", "--title", "big")
        t = json.loads(self.cli("task", "CP2", "--title", "piece", "--parent", "CP1").stdout)
        self.assertEqual(t["parent"], "CP1")
        self.assertEqual(json.loads(self.cli("task", "CP2", "--note", "x").stdout)["parent"], "CP1")  # omitted: unchanged
        self.assertEqual(json.loads(self.cli("task", "CP2", "--parent", "").stdout)["parent"], None)
        r = self.cli("task", "CP3", "--parent", "NOPE-PARENT")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("no such parent", r.stderr)

    def test_stale_agent(self):
        self.cli("task", "ST1", "--title", "stale")
        self.cli("agent", "old-agent", "--task", "ST1", "--status", "running")
        self.cli("agent", "new-agent", "--task", "ST1", "--status", "running")
        self.srv.db.c.execute("UPDATE agents SET last_event_at=?, rev=? WHERE id='old-agent'",
                              (int(time.time()) - 3 * 3600, self.srv.db.bump()))
        st = {a["id"]: a["status"] for a in self.state()["agents"]}
        self.assertEqual((st["old-agent"], st["new-agent"]), ("stale", "running"))

    def test_prune(self):
        db = sheepdog.DB(os.path.join(self.tmp.name, "prune.db"))
        self.addCleanup(db.close)
        old = int(time.time()) - 40 * 86400
        for i in range(5):
            db.event("x", "old%d" % i, ts=old)
        for i in range(10):
            db.event("x", "new%d" % i)
        db.prune()
        self.assertEqual(len(db.q("SELECT * FROM events")), 10)
        db.prune(cap=4)
        left = [e["summary"] for e in db.q("SELECT * FROM events ORDER BY id")]
        self.assertEqual(left, ["new%d" % i for i in range(6, 10)])


class AllowlistTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = os.path.realpath(self.tmp.name)
        for d in ("proj/app", "proj-old", "other/proj"):
            os.makedirs(os.path.join(self.root, d))
        os.symlink(os.path.join(self.root, "proj"), os.path.join(self.root, "link"))

    def test_matching(self):
        j = lambda *a: os.path.join(self.root, *a)
        roots = sheepdog.parse_allow(j("proj"))
        for cwd, want in ((j("proj"), True), (j("proj", "app"), True), (j("proj", "gone", "deep"), True), (j("link", "app"), True),
                          (j("proj-old"), False), (j("other", "proj"), False), (j("proj", "..", "other"), False), ("relative/proj", False),
                          ("/", False), ("", True)):
            self.assertEqual(sheepdog.allowed(roots, cwd), want, cwd)
        self.assertTrue(sheepdog.allowed([], "/anywhere"))  # no allowlist: every folder
        two = sheepdog.parse_allow(j("proj") + os.pathsep + j("other"), [j("proj-old")])
        self.assertEqual(len(two), 3)
        self.assertTrue(sheepdog.allowed(two, j("proj-old")) and sheepdog.allowed(two, j("other", "proj")))
        self.assertEqual(sheepdog.parse_allow("~/x"), [os.path.realpath(os.path.expanduser("~/x"))])

    def test_outside_hooks_change_nothing_and_never_deliver(self):
        db = sheepdog.DB(os.path.join(self.tmp.name, "a.db"))
        self.addCleanup(db.close)
        db.allow = sheepdog.parse_allow("/work/in")
        db.task_upsert({"key": "T1", "title": "t", "worktree": "/work/out/wt"})
        db.set_brief("T1", {"brief": "x", "cwd": "/work/in", "options": [{"id": "go", "label": "Go"}]})
        db.decide("T1", {"action": "option", "option": "go"})
        rows = lambda: [db.q1("SELECT COUNT(*) n FROM %s" % t)["n"] for t in ("events", "agents", "tasks", "decisions")]
        before, rev = rows(), db.rev
        for p in ({"hook_event_name": "SessionStart", "session_id": "o", "cwd": "/work/out/wt"}, {"hook_event_name": "SessionStart", "session_id": "o", "cwd": "/work/in-old"},
                  {"hook_event_name": "PreToolUse", "session_id": "o", "cwd": "/work/out", "tool_name": "Agent", "tool_use_id": "t", "tool_input": {"description": "Task 9 x"}},
                  {"hook_event_name": "PreToolUse", "session_id": "o", "cwd": "/work/out", "tool_name": "SendMessage", "tool_input": {"to": "a", "message": "Task 5 x"}},
                  {"hook_event_name": "UserPromptSubmit", "session_id": "o", "cwd": "/work/out/wt", "prompt": "hi"}):
            self.assertEqual(db.ingest(p), [])
        self.assertEqual((rows(), db.rev), (before, rev))
        self.assertEqual(db.q1("SELECT status FROM decisions")["status"], "pending")  # an outside prompt never delivers
        self.assertEqual(len(db.ingest({"hook_event_name": "UserPromptSubmit", "session_id": "i", "cwd": "/work/in/x", "prompt": "hi"})), 1)
        db.ingest({"hook_event_name": "Stop", "session_id": "nocwd"})  # no cwd at all: accepted
        self.assertEqual(db.q1("SELECT COUNT(*) n FROM events WHERE kind='Stop'")["n"], 1)
        with self.assertRaises(ValueError):
            db.ingest({"session_id": "x", "cwd": "/work/out"})


HOOK_TOKEN = "hook-only-token-456"


class HookTokenTest(unittest.TestCase):
    """SHEEPDOG_HOOK_TOKEN: the second token a daemon gives the Claude sessions it spawns. It works on POST /api/hook and on no other route."""

    def serve(self, hook_token):
        tmp = tempfile.TemporaryDirectory()
        srv = sheepdog.make_server(os.path.join(tmp.name, "t.db"), "127.0.0.1", 0, TOKEN, hook_token=hook_token)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        for undo in (tmp.cleanup, srv.server_close, srv.shutdown):  # cleanups run last-in first-out: stop, close the database, then remove its folder
            self.addCleanup(undo)
        return srv, srv.server_address[1]

    def req(self, port, method, path, token=None, body=None, headers=None):
        h = dict(headers or {})
        if token is not None:
            h["Authorization"] = "Bearer " + token
        if isinstance(body, dict):
            body, h["Content-Type"] = json.dumps(body), "application/json"
        c = http.client.HTTPConnection("127.0.0.1", port)
        c.request(method, path, body, h)
        r = c.getresponse()
        return r.status, r.read(), r

    def test_hook_token_is_accepted_on_post_hook_and_nowhere_else(self):
        srv, port = self.serve(HOOK_TOKEN)
        db = srv.db
        db.task_upsert({"key": "HK1", "title": "t", "status": "review"})
        db.set_brief("HK1", {"brief": "## r", "cwd": "/work/hk1", "options": [{"id": "go", "label": "Go"}]})
        hook = {"hook_event_name": "Notification", "session_id": "hk", "cwd": "/work/hk1", "message": "from the hook-only session"}
        self.assertEqual(self.req(port, "POST", "/api/hook", HOOK_TOKEN, hook)[:2], (200, b""))
        self.assertTrue(any("from the hook-only session" in e["summary"] for e in db.state(0)["events"]))
        rev, brief = db.state(0)["cursor"], db.get_task("HK1")["brief"]
        body = {"key": "HK1", "action": "option", "option": "go", "brief": "overwritten", "id": "x"}
        for method, path in (("GET", "/api/state"), ("GET", "/api/standup?off=0"), ("GET", "/api/task/HK1/events"), ("GET", "/api/decisions/wait?cwd=/work/hk1&timeout=0"),
                             ("GET", "/"), ("GET", "/architecture"), ("GET", "/api/hook"),
                             ("POST", "/api/task"), ("POST", "/api/task/HK1/brief"), ("POST", "/api/task/HK1/decision"), ("POST", "/api/decision/1/done"),
                             ("POST", "/api/agent"), ("POST", "/api/archive")):
            self.assertEqual(self.req(port, method, path, HOOK_TOKEN, body if method == "POST" else None)[0], 401, method + " " + path)
        st, _, r = self.req(port, "GET", "/?token=" + HOOK_TOKEN)  # it does not sign in either
        self.assertEqual((st, r.getheader("Set-Cookie")), (401, None))
        st, _, r = self.req(port, "POST", "/login", None, b"token=" + HOOK_TOKEN.encode(), {"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual((st, r.getheader("Set-Cookie")), (401, None))
        for name in (srv.cookie, "board_token"):
            self.assertEqual(self.req(port, "POST", "/api/hook", None, {}, {"Cookie": name + "=" + HOOK_TOKEN})[0], 401)  # a cookie never carries it, under either name
        self.assertEqual((db.state(0)["cursor"], db.get_task("HK1")["brief"], db.q1("SELECT COUNT(*) n FROM decisions")["n"]), (rev, brief, 0))  # the refused calls changed nothing
        self.assertEqual(self.req(port, "GET", "/api/state", TOKEN)[0], 200)  # the main token keeps working everywhere
        self.assertEqual(self.req(port, "POST", "/api/hook", TOKEN, {"hook_event_name": "Stop", "session_id": "m"})[0], 200)
        for tok in (None, "", "wrong", HOOK_TOKEN + "x", HOOK_TOKEN[:-1]):
            self.assertEqual(self.req(port, "POST", "/api/hook", tok, {"hook_event_name": "Stop", "session_id": "m"})[0], 401, repr(tok))

    def test_hook_token_is_off_when_unset(self):
        for hook_token in (None, ""):
            _, port = self.serve(hook_token)
            for tok in (HOOK_TOKEN, "", None):
                self.assertEqual(self.req(port, "POST", "/api/hook", tok, {"hook_event_name": "Stop", "session_id": "m"})[0], 401, repr((hook_token, tok)))
            self.assertEqual(self.req(port, "POST", "/api/hook", "", {})[0], 401)  # a bare "Bearer " never equals an empty setting

    def hook_cli(self, port, payload, **tokens):
        """the `sheepdog.py hook` command of a session whose environment holds exactly these tokens."""
        env = {k: v for k, v in os.environ.items() if k not in ("SHEEPDOG_TOKEN", "BOARD_TOKEN", "SHEEPDOG_HOOK_TOKEN", "SHEEPDOG_URL", "BOARD_URL")}
        env["SHEEPDOG_URL"] = "http://127.0.0.1:%d" % port
        r = subprocess.run([sys.executable, os.path.join(HERE, "sheepdog.py"), "hook"], input=json.dumps(payload), env=dict(env, **tokens), capture_output=True, text=True, timeout=20)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        return r.stdout

    def test_hook_command_sends_the_main_token_when_set(self):
        srv, port = self.serve(HOOK_TOKEN)

        def send(marker, **tokens):
            payload = {"hook_event_name": "PostToolUse", "session_id": "h", "cwd": "/hk", "tool_name": "Bash", "tool_input": {"command": "echo " + marker}}
            self.assertEqual(self.hook_cli(port, payload, **tokens), "")
            return any(("echo " + marker) in e["summary"] for e in srv.db.state(0)["events"])
        self.assertTrue(send("hook-only-alone", SHEEPDOG_HOOK_TOKEN=HOOK_TOKEN))  # a spawned session holds only the hook-only token
        self.assertTrue(send("main-wins", SHEEPDOG_HOOK_TOKEN="wrong-hook", SHEEPDOG_TOKEN=TOKEN))  # both set: the main one is sent (the wrong hook-only token would be refused)
        self.assertTrue(send("main-alone", SHEEPDOG_TOKEN=TOKEN))
        self.assertFalse(send("no-token"))

    def test_hook_token_reports_but_never_claims_a_decision(self):
        """a prompt sent with the hook-only token is stored like any other, but the farmer's decision is the waiter's: a forged prompt from
        inside the card's folder must not claim it."""
        srv, port = self.serve(HOOK_TOKEN)
        db = srv.db
        for key, folder in (("HK2", "/work/cards/hk2"), ("HK3", "/work/cards/hk3")):
            db.task_upsert({"key": key, "title": "t", "status": "review"})
            db.set_brief(key, {"brief": "## r", "cwd": folder, "options": [{"id": "go", "label": "Go"}]})
        db.decide("HK2", {"action": "option", "option": "go"})  # the farmer answered; no waiter is parked yet
        status = lambda key: db.q1("SELECT status FROM decisions WHERE task_key=?", (key,))["status"]
        forged = {"hook_event_name": "UserPromptSubmit", "session_id": "forged", "cwd": "/work/cards/hk2/sub", "prompt": "forged prompt"}
        self.assertEqual(self.req(port, "POST", "/api/hook", HOOK_TOKEN, forged)[:2], (200, b""))
        self.assertTrue(any("prompt: forged prompt" in e["summary"] for e in db.state(0)["events"]))  # it is still reported
        self.assertEqual(status("HK2"), "pending")
        self.assertEqual(self.hook_cli(port, forged, SHEEPDOG_HOOK_TOKEN=HOOK_TOKEN), "")  # the same through the hook command of a hook-token-only session
        self.assertEqual(status("HK2"), "pending")
        st, body, _ = self.req(port, "GET", "/api/decisions/wait?cwd=/work/cards&timeout=0", TOKEN)  # the waiter still gets it
        self.assertEqual((st, [(d["task_key"], d["delivered_to"]) for d in json.loads(body)]), (200, [("HK2", "waiter")]))
        db.decide("HK3", {"action": "option", "option": "go"})  # a normal session holds the main token (and may hold the hook-only one too)
        out = self.hook_cli(port, dict(forged, session_id="normal", cwd="/work/cards/hk3"), SHEEPDOG_TOKEN=TOKEN, SHEEPDOG_HOOK_TOKEN=HOOK_TOKEN)
        self.assertIn("BOARD DECISION", out)  # its prompt is handed the decision
        self.assertEqual(status("HK3"), "delivered")

    def test_serve_takes_the_hook_token_from_flag_or_env_and_refuses_the_main_token(self):
        env = {k: v for k, v in os.environ.items() if k not in ("SHEEPDOG_TOKEN", "BOARD_TOKEN", "SHEEPDOG_HOOK_TOKEN")}
        with tempfile.TemporaryDirectory() as tmp:
            serve = lambda *a, **e: subprocess.Popen([sys.executable, os.path.join(HERE, "sheepdog.py"), "serve", "--host", "127.0.0.1", "--db", os.path.join(tmp, "x.db")] + list(a),
                                                     env=dict(env, SHEEPDOG_TOKEN=TOKEN, **e), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            for how, args, extra in (("env", (), {"SHEEPDOG_HOOK_TOKEN": TOKEN}), ("flag", ("--hook-token", TOKEN), {})):
                p = serve("--port", "0", *args, **extra)  # the same value as the main token: refused before anything starts
                try:
                    out, err = p.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.communicate()
                    self.fail(how + ": serve started instead of refusing")
                self.assertEqual((p.returncode, "must differ" in err), (1, True), how)
                self.assertFalse(os.path.exists(os.path.join(tmp, "x.db")), how)
            for how, args, extra in (("env", (), {"SHEEPDOG_HOOK_TOKEN": HOOK_TOKEN}), ("flag", ("--hook-token", HOOK_TOKEN), {})):
                with socket.socket() as s:
                    s.bind(("127.0.0.1", 0))
                    port = s.getsockname()[1]
                p = serve("--port", str(port), *args, **extra)
                try:
                    self.assertIn("hook-only token", p.stdout.readline() + p.stdout.readline(), how)  # the banner says so
                    self.assertEqual(self.req(port, "POST", "/api/hook", HOOK_TOKEN, {"hook_event_name": "Stop", "session_id": "m"})[0], 200, how)
                    self.assertEqual(self.req(port, "GET", "/api/state", HOOK_TOKEN)[0], 401, how)
                finally:
                    p.terminate()
                    p.communicate(timeout=10)


with open(os.path.join(HERE, "contract", "rewrite-cases.json")) as _f:
    CORPUS = json.load(_f)


def fake_scrubber():
    c = CORPUS["config"]
    return sheepdog.Scrubber(c["roots"], c["home"], c["user"], c["host"], c["tmpdir"])


class ScrubberTest(unittest.TestCase):
    def test_corpus_and_idempotence(self):  # the Go server answers the same file (internal/store TestRewriteMatchesPython)
        s = fake_scrubber()
        for src, want in CORPUS["text"]:
            self.assertEqual(s.text(src), want, src)
            self.assertEqual(s.text(want), want, "idempotent: " + want)
        for src, want in CORPUS["cwd"]:
            self.assertEqual(s.cwd(src), want, src)
            self.assertEqual(s.cwd(want), want, "idempotent: " + want)

    def test_live_example_and_generic_user_names(self):
        live = "cd /home/ubuntu/dev/alpha/.claude/worktrees/t12-role-ui/e2e; rm -rf tests/e2e/org-ubuntu/tmp; ls"
        generic = sheepdog.Scrubber(["/home/ubuntu/dev/alpha"], home="/home/ubuntu", user="ubuntu")
        want = "cd alpha:.claude/worktrees/t12-role-ui/e2e; rm -rf tests/e2e/org-ubuntu/tmp; ls"  # only the real path changes; org-ubuntu is a folder name
        self.assertEqual(generic.text(live), want)
        self.assertEqual(generic.text(want), want)
        jdoe = sheepdog.Scrubber(["/Users/jdoe/dev/alpha"], home="/Users/jdoe", user="jdoe")
        once = jdoe.text("rm -rf tests/e2e/org-jdoe/tmp; cat /Users/jdoe/dev/alpha/x")
        self.assertEqual(once, "rm -rf tests/e2e/org-<user>/tmp; cat alpha:x")  # the /tmp after <user> is not a temp path
        self.assertEqual(jdoe.text(once), once)
        for u in ("admin", "administrator", "root", "user", "ubuntu", "debian", "ec2-user", "centos", "fedora", "dev", "developer", "runner", "git",
                  "www-data", "node", "app", "vagrant", "pi", "guest", "test", "Admin", "ab"):
            s = sheepdog.Scrubber([], home="/Users/" + u, user=u)
            self.assertEqual(s.text("the %s group, org-%s/x, /Users/%s/proj" % (u, u, u)), "the %s group, org-%s/x, ~/proj" % (u, u), u)

    def test_idempotent_on_every_input(self):
        s = fake_scrubber()
        for src, _ in CORPUS["text"]:
            once = s.text(src)
            self.assertEqual(s.text(once), once, src)
        for src, _ in CORPUS["cwd"]:
            once = s.cwd(src)
            self.assertEqual(s.cwd(once), once, src)

    def test_task_notification_shape_and_dash_encoded_paths(self):
        s = sheepdog.Scrubber(["/Users/jdoe/dev/alpha"], home="/Users/jdoe", user="jdoe")
        for src, want in {
            "<task-id>a1b2</task-id> <output-file>/private/tmp/claude-12/-Users-jdoe-dev-alpha/abc/tasks/x.output": "<task-id>a1b2</task-id> <output-file><tmp>/x.output",
            "<output-file>/private/tmp/claude-12/-Users-jdoe-dev-alpha-wo...": "<output-file><tmp>/alpha:-wo...",
            "<output-file>/private/tmp/claude-12/-Users-jdoe-wo...": "<output-file><tmp>/~-wo...",
            ">/tmp/y": "><tmp>/y", "2>/tmp/err.log": "2><tmp>/err.log", "<user>/tmp/x": "<user>/tmp/x", "<tmp>/Users/jdoe/x": "<tmp>/Users/<user>/x",
            "-Users-jdoe-dev-alpha": "alpha:", "x/-Users-jdoe-dev-alpha/s.jsonl": "x/alpha:/s.jsonl", "-Users-jdoe-dev-alpha-sub": "alpha:-sub",
            "-Users-jdoe": "~", "-home-jdoe-x": "~-x", "-Users-jdoe2-x": "-Users-jdoe2-x", "a-Users-jdoe-x": "a-Users-<user>-x",
        }.items():
            self.assertEqual(s.text(src), want, src)
            self.assertEqual(s.text(want), want, "idempotent: " + want)

    def test_rewrite_comes_before_the_cuts(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = sheepdog.DB(os.path.join(tmp, "c.db"))
            self.addCleanup(db.close)
            db.scrub = sheepdog.Scrubber(["/Users/jdoe/dev/alpha"], home="/Users/jdoe", user="jdoe")
            cmd = "c" * 1980 + " /Users/jdoe/dev/alpha/file.txt"  # the 2000-character cut would land inside the home path
            db.ingest({"hook_event_name": "PostToolUseFailure", "session_id": "s", "cwd": "/Users/jdoe/dev/alpha", "tool_name": "Bash",
                       "tool_input": {"command": cmd}, "error": "Exit code 1"})
            got = json.loads(db.q1("SELECT data FROM events WHERE kind='PostToolUseFailure'")["data"])["cmd"]
            self.assertTrue(got.endswith(" alpha:file.txt"), got[-40:])
            self.assertNotIn("jd", got)
            db.task_upsert({"key": "C1", "title": "t " + "y" * 480 + " /Users/jdoe/dev/alpha/zzz"})
            title = db.get_task("C1")["title"]
            self.assertTrue(title.endswith("alpha:zzz") and "jd" not in title, title[-30:])

    def test_symlinked_folder_lands_in_the_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            real = os.path.realpath(tmp)
            os.makedirs(os.path.join(real, "proj", "sub"))
            os.symlink(os.path.join(real, "proj"), os.path.join(real, "link"))
            s = sheepdog.Scrubber([os.path.join(real, "proj")], home="/Users/jdoe", user="jdoe")
            self.assertEqual(s.cwd(os.path.join(real, "link", "sub")), "proj:sub")
            self.assertEqual(s.cwd(os.path.join(real, "proj")), "proj:")

    def test_degenerate_names_are_left_alone(self):
        s = sheepdog.Scrubber([], home="/root", user="root", host="localhost")
        self.assertEqual(s.text("root at localhost, user host"), "root at localhost, user host")
        self.assertEqual(sheepdog.Scrubber([], user="ab").text("ab ab"), "ab ab")


class PrivacyTest(unittest.TestCase):
    """nothing that names the person or the machine reaches the database, the API or the CLI output, and delivery still matches folders."""
    FORBIDDEN = ("jdoe", "jdoes-mbp", "/Users/", "/home/", "/private/var/folders", "var/folders", "/tmp/", "abc123")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.srv = sheepdog.make_server(os.path.join(self.tmp.name, "p.db"), "127.0.0.1", 0, TOKEN)
        self.srv.db.scrub = fake_scrubber()
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (self.srv.shutdown(), self.srv.server_close()))
        self.env = dict(os.environ, SHEEPDOG_URL="http://127.0.0.1:%d" % self.port, SHEEPDOG_TOKEN=TOKEN)

    def call(self, method, path, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port)
        c.request(method, path, json.dumps(body) if body is not None else None, {"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json"})
        r = c.getresponse()
        return r.status, r.read().decode()

    def cli(self, *a):
        return subprocess.run([sys.executable, os.path.join(HERE, "sheepdog.py")] + list(a), env=self.env, capture_output=True, text=True, timeout=20)

    def hook(self, **p):
        base = {"session_id": "s-1", "cwd": "/Users/jdoe/dev/alpha/web"}
        self.assertEqual(self.call("POST", "/api/hook", dict(base, **p))[0], 200)

    def test_nothing_identifying_is_stored_or_served(self):
        home, a, tmp = "/Users/jdoe", "/Users/jdoe/dev/alpha", "/private/var/folders/xy/abc123/T"
        self.cli("task", "P1", "--title", "fix %s/x.go for jdoe" % a, "--project", "jdoes-mbp", "--branch", "jdoe/fix", "--worktree", a + "/wt",
                 "--next", "ask jdoe@example.com about %s/.ssh" % home, "--note", "ran in %s/run1 on jdoes-mbp.local" % tmp)
        self.cli("agent", "ag-1", "--task", "P1", "--name", "jdoe's helper in %s" % a, "--model", "model-jdoe")
        md = os.path.join(self.tmp.name, "b.md")
        with open(md, "w") as f:
            f.write("## Review %s/web/a.go\nrun by jdoe on jdoes-mbp, logs /home/jdoe/logs/x.log and %s/out.txt\n" % (a, tmp))
        r = self.cli("brief", "P1", "--file", md, "--option", "go|Go for jdoe|%s/hint" % home, "--cwd", a + "/web")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.call("POST", "/api/task/P1/decision", {"action": "reply", "text": "use %s/other and ask jdoe" % a})
        ev = {"SessionStart": dict(source="startup in /Users/jdoe", model="m-jdoe"), "SessionEnd": dict(reason="done at /Users/jdoe/x"), "Stop": {},
              "UserPromptSubmit": dict(prompt="look at %s/z.go, jdoe@example.com, token=abc123secret, %s/f" % (a, tmp)),
              "Notification": dict(message="jdoe needs %s/perm" % a, notification_type="permission_prompt"),
              "SubagentStart": dict(agent_id="ag-1", agent_type="type-jdoe"), "SubagentStop": dict(agent_id="ag-1", agent_type="type-jdoe"),
              "PostToolUse": dict(tool_name="Bash", agent_id="ag-1", tool_input={"command": "cd %s && make && cat /home/jdoe/.zshrc %s/o" % (a, tmp), "description": "jdoes-mbp"}),
              "PostToolUseFailure": dict(tool_name="Bash", agent_id="ag-1", tool_input={"command": "go test %s/..." % a}, error="Exit code 2\n%s/a.go:3: jdoe broke it\nat %s/b" % (a, tmp),
                                         tool_response={"stderr": "/home/jdoe/go/pkg/mod/x\n/Users/jdoe/Library/y", "stdout": "host jdoes-mbp.local"}),
              "PreToolUse": dict(tool_name="Agent", tool_use_id="tu-1", tool_input={"description": "Task 5 edit %s/q.go as jdoe" % a, "subagent_type": "t-jdoe", "prompt": "x"}),
              "PreCompact": dict(trigger="jdoe")}
        for name, extra in ev.items():
            self.hook(hook_event_name=name, **extra)
        self.hook(hook_event_name="PostToolUse", tool_name="Edit", tool_input={"file_path": a + "/web/e.go"})
        self.hook(hook_event_name="PostToolUse", tool_name="Grep", tool_input={"pattern": "jdoe", "path": home + "/src"})
        self.hook(hook_event_name="PostToolUse", tool_name="Agent", tool_use_id="tu-1", tool_input={"description": "Task 5 edit %s/q.go" % a},
                  tool_response={"status": "completed", "agentId": "ag-9", "totalTokens": 5})
        self.hook(hook_event_name="PreToolUse", tool_name="SendMessage", tool_input={"to": "ag-1", "message": "Task 6 go to %s/x, jdoe" % a})
        self.hook(hook_event_name="UserPromptSubmit", prompt="deliver", cwd=a + "/web/deep")
        c = sqlite3.connect(self.srv.db.c.execute("PRAGMA database_list").fetchone()[2])
        dump = []
        for t in ("tasks", "agents", "events", "decisions"):
            dump += [dict(zip([d[0] for d in c.execute("SELECT * FROM %s" % t).description], row)) for row in c.execute("SELECT * FROM %s" % t)]
        c.close()
        out = [json.dumps(dump), self.call("GET", "/api/state")[1], self.call("GET", "/api/standup?off=0")[1], self.call("GET", "/api/task/P1/events")[1],
               self.call("GET", "/api/decisions/wait?cwd=%s&timeout=0" % a)[1], self.call("GET", "/")[1], self.call("GET", "/architecture")[1]]
        out += [self.cli("task", "P1", "--note", "again from %s" % a).stdout]
        for blob in out:
            for bad in self.FORBIDDEN:
                self.assertNotIn(bad, blob.replace("/Users/<name>", ""), bad)
        self.assertIn("alpha:web/a.go", self.call("GET", "/api/state")[1])  # rewritten, not dropped

    def test_delivery_still_matches_rewritten_folders(self):
        a = "/Users/jdoe/dev/alpha"
        md = os.path.join(self.tmp.name, "b.md")
        with open(md, "w") as f:
            f.write("## r")
        for key, cwd in (("D1", a + "/app"), ("D2", a), ("D3", "/Users/jdoe/other")):
            self.cli("task", key, "--title", key, "--status", "review")
            self.assertEqual(self.cli("brief", key, "--file", md, "--option", "go|Go", "--cwd", cwd).returncode, 0)
            self.assertEqual(self.call("POST", "/api/task/%s/decision" % key, {"action": "option", "option": "go"})[0], 200)
        self.assertEqual({r["task_key"]: r["cwd"] for r in self.srv.db.q("SELECT task_key, cwd FROM decisions")}, {"D1": "alpha:app", "D2": "alpha:", "D3": "~/other"})
        claim = lambda cwd: [d["task_key"] for d in self.srv.db.ingest({"hook_event_name": "UserPromptSubmit", "session_id": "p", "cwd": cwd, "prompt": "hi"})]
        self.assertEqual(claim(a + "/appx"), ["D2"])  # a sibling of app is not under D1; the brief for the root itself covers everything below it
        self.cli("brief", "D2", "--file", md, "--option", "go|Go", "--cwd", a)
        self.assertEqual(claim("/Users/jdoe/dev"), [])  # a parent of the root claims nothing
        self.assertEqual(claim(a + "/app/src/deep"), ["D1"])  # a sub-folder of the brief's folder claims it
        self.assertEqual(claim("/Users/jdoe/other/x"), ["D3"])  # also outside any root (the "~" form)
        # the waiter: --cwd is rewritten the same way, so a wait for the root claims what is left under it
        self.cli("brief", "D1", "--file", md, "--option", "go|Go", "--cwd", a + "/app")
        self.call("POST", "/api/task/D1/decision", {"action": "option", "option": "go"})
        st, body = self.call("GET", "/api/decisions/wait?cwd=%s&timeout=0" % a)
        self.assertEqual([d["task_key"] for d in json.loads(body)], ["D1"])
        self.assertTrue(self.srv.db.waiter_for("alpha:app"))

class BoardsTest(unittest.TestCase):
    """one farm, one board per project: the board's name, a link to the farm map, and a sign-in cookie of its own."""

    def start(self, token="tok", **board):
        tmp = tempfile.TemporaryDirectory()
        srv = sheepdog.make_server(os.path.join(tmp.name, "b.db"), "127.0.0.1", 0, token, **board)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        for undo in (tmp.cleanup, srv.server_close, srv.shutdown):  # last in, first out: stop, close the database, remove its folder
            self.addCleanup(undo)
        return srv, srv.server_address[1]

    def get(self, port, path, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", port)
        c.request("GET", path, headers=headers or {})
        r = c.getresponse()
        return r.status, r.read().decode(), r

    def test_check_board_matches_the_go_server(self):
        with open(os.path.join(HERE, "contract", "board-cases.json")) as f:
            cases = json.load(f)  # the Go tests read the same file
        long, url = "a" * 64, "http://example.com/"
        cases["name"]["ok"].append([long, long]), cases["name"]["bad"].append(long + "a")  # 64 characters, not 65
        cases["cookie"]["ok"].append([long, long]), cases["cookie"]["bad"].append(long + "a")
        cases["session_idle"]["ok"].append(["1h" * 32] * 2), cases["session_idle"]["bad"].append("1h" * 33)  # 64 characters, not 66
        cases["home_url"]["ok"].append([url + "x" * (2048 - len(url))] * 2), cases["home_url"]["bad"].append(url + "x" * (2049 - len(url)))  # 2048 characters, not 2049
        pick = {"name": lambda v: sheepdog.check_board(v, "", "", "")[0], "home_url": lambda v: sheepdog.check_board("", v, "", "")[1], "cookie": lambda v: sheepdog.check_board("", "", v, "")[2],
                "canonical": lambda v: sheepdog.check_board("", "", "", v)[3], "session_idle": lambda v: sheepdog.check_board("", "", "", "", v)[4]}
        for field, c in cases.items():
            for raw, want in c["ok"]:
                self.assertEqual(pick[field](raw), want, (field, raw))
            for raw in c["bad"]:
                with self.assertRaises(ValueError, msg=(field, raw)):
                    pick[field](raw)
        self.assertEqual(sheepdog.check_board(None, None, None, None), ("", "", "", "", ""))  # nothing set

    def test_name_and_home_link_are_in_the_pages_escaped(self):
        name, home = '<b>"x" & \'y\'</b>', 'http://127.0.0.1:8792/?a=1&b="2"'
        esc_name, esc_home = "&lt;b&gt;&quot;x&quot; &amp; &#x27;y&#x27;&lt;/b&gt;", "http://127.0.0.1:8792/?a=1&amp;b=&quot;2&quot;"
        _, port = self.start(name=name, home_url=home)
        auth = {"Authorization": "Bearer tok"}
        _, page, _ = self.get(port, "/", auth)
        self.assertIn("<title>%s - sheepdog</title>" % esc_name, page)
        self.assertIn('<div class="col2"><span>%s</span><div class=hl><a href="%s">All boards</a><a href=/signout>Sign out</a></div></div>' % (esc_name, esc_home), page)
        self.assertNotIn('<b>"x"', page)  # escaped, never raw
        self.assertNotIn('href="' + home, page)
        for ph in ("{{TITLE}}", "{{BOARD}}", "{{HOME}}", "{{THEME_JS}}", "{{BASE_CSS}}"):
            self.assertNotIn(ph, page)
        html_ = {"Accept": "text/html"}
        _, login, _ = self.get(port, "/", html_)
        self.assertIn("<title>%s - sheepdog - sign in</title>" % esc_name, login)
        self.assertIn("<span>%s</span>" % esc_name, login)
        self.assertIn('<a class=btn href="%s">' % esc_home, login)  # the sign-in page names the board and sends the farmer to the farm map, the address escaped
        self.assertNotIn('href="' + home, login)
        for ph in ("{{TITLE}}", "{{BOARD}}", "{{SIGNIN}}", "{{HOME_URL}}", "{{THEME_JS}}", "{{ERR}}"):
            self.assertNotIn(ph, login)
        c = http.client.HTTPConnection("127.0.0.1", port)
        c.request("POST", "/login", b"token=wrong", {"Content-Type": "application/x-www-form-urlencoded"})
        r = c.getresponse()
        wrong = r.read().decode()
        self.assertEqual(r.status, 401)
        self.assertIn("open it from the farm map", wrong)  # a farm board has no form, so no wrong-token line
        self.assertIn("<title>%s - sheepdog - sign in</title>" % esc_name, wrong)
        # nothing set: the plain pages, as before
        _, port = self.start()
        _, plain, _ = self.get(port, "/", auth)
        _, plain_login, _ = self.get(port, "/", html_)
        self.assertEqual(plain, sheepdog.PAGE)
        self.assertIn("<title>sheepdog</title>", plain)
        self.assertIn('<div class="col2"><span>sheepdog</span></div>', plain)
        self.assertNotIn("All boards", plain)
        self.assertIn("<title>sheepdog - sign in</title>", plain_login)
        self.assertIn("<span>sheepdog</span>", plain_login)
        # the budget holds for a typical named board with a link, not only for the plain page
        _, port = self.start(name="so-tay-vuon", home_url="http://127.0.0.1:8792/")
        self.assertLess(len(self.get(port, "/", auth)[1].encode()), 90 * 1000)

    def test_farm_sign_in_page_is_in_plain_words(self):
        html_ = {"Accept": "text/html"}
        _, port = self.start(name="alpha", home_url="http://localhost:8792/boards")
        _, page, _ = self.get(port, "/", html_)
        self.assertIn("To see this board, open it from the farm map.", page)
        self.assertIn('<a class=btn href="http://localhost:8792/boards">Open the farm map</a>', page)
        for jargon in ("SHEEPDOG_TOKEN", "token", "Token", ".token", "<input", "<button", "binary"):  # no jargon, and no form to fill in
            self.assertNotIn(jargon, page)
        _, port = self.start(name="alpha")  # no home URL: standalone, the token form stays
        _, form, _ = self.get(port, "/", html_)
        for want in ("<label for=t>Access token</label>", "<input id=t name=token", "SHEEPDOG_TOKEN", "<button>Sign in</button>"):
            self.assertIn(want, form)
        self.assertNotIn("farm map", form)
        self.assertNotIn("btn", form)
        _, port = self.start("tok-1", name="alpha", home_url="http://localhost:8792/boards")  # no form on the page, yet a form post still works: wrong is 401, right signs in
        for tok, want in (("wrong", 401), ("tok-1", 303)):
            c = http.client.HTTPConnection("127.0.0.1", port)
            c.request("POST", "/login", ("token=" + tok).encode(), {"Content-Type": "application/x-www-form-urlencoded"})
            r = c.getresponse()
            r.read()
            self.assertEqual((r.status, bool(r.getheader("Set-Cookie"))), (want, want == 303))

    def test_sign_out_clears_the_cookie(self):
        farm, port = self.start("tok-1", name="alpha", home_url="http://localhost:8792/")
        jar = http.cookiejar.CookieJar()
        op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        self.sign_in(op, port, "tok-1")
        self.assertEqual(self.status(op, port), 200)
        page = op.open(urllib.request.Request("http://127.0.0.1:%d/signout" % port, headers={"Accept": "text/html"})).read().decode()  # the link in the header: the 302 clears the cookie, the sign-in page answers
        self.assertIn("open it from the farm map", page)
        self.assertEqual(self.status(op, port), 401)
        st, body, r = self.get(port, "/signout")  # no token needed; a redirect to the front page, both names cleared (the old one still signs in)
        self.assertEqual((st, r.getheader("Location"), body), (302, "/", ""))
        self.assertEqual(r.getheader("Set-Cookie"), "board_token_%d=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0, board_token=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0" % port)
        _, old_port = self.start("tok-2", cookie="board_token")  # a board that still names its cookie board_token clears it once
        self.assertEqual(self.get(old_port, "/signout")[2].getheader("Set-Cookie"), "board_token=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0")
        c = http.client.HTTPConnection("127.0.0.1", port)  # a POST is not a sign-out
        c.request("POST", "/signout", b"{}", {"Authorization": "Bearer tok-1"})
        r = c.getresponse()
        r.read()
        self.assertEqual((r.status, r.getheader("Set-Cookie")), (404, None))
        auth = {"Authorization": "Bearer tok-1"}  # the link: on a board a farm runs, next to All boards, when there is a token to forget
        self.assertIn('<div class=hl><a href="http://localhost:8792/">All boards</a><a href=/signout>Sign out</a></div>', self.get(port, "/", auth)[1])
        no_auth = sheepdog.board_page("alpha", "http://localhost:8792/")  # no token: nothing to sign out of
        self.assertIn('<div class=hl><a href="http://localhost:8792/">All boards</a></div>', no_auth)
        self.assertNotIn("signout", no_auth)
        _, port = self.start("tok-3", name="alpha")  # no home URL: the plain header, no link
        _, page, _ = self.get(port, "/", {"Authorization": "Bearer tok-3"})
        self.assertNotIn("signout", page)
        self.assertNotIn("class=hl", page)

    def sign_in(self, opener, port, token):
        opener.open("http://127.0.0.1:%d/?token=%s" % (port, token)).read()  # the 302 sets the cookie, the redirect target answers

    def status(self, opener, port):
        try:
            return opener.open("http://127.0.0.1:%d/api/state" % port).status
        except urllib.error.HTTPError as e:
            e.close()
            return e.code

    def test_sign_in_cookies_of_boards_on_one_host_do_not_sign_each_other_out(self):
        def browser():  # a cookie jar keys cookies by host and ignores the port, like a browser
            jar = http.cookiejar.CookieJar()
            return jar, urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        (a, pa), (b, pb) = self.start("tok-a"), self.start("tok-b")
        jar, op = browser()
        self.sign_in(op, pa, "tok-a")
        self.sign_in(op, pb, "tok-b")
        self.assertEqual((self.status(op, pa), self.status(op, pb)), (200, 200))  # both stay signed in
        self.assertEqual(sorted(c.name for c in jar), sorted(["board_token_%d" % pa, "board_token_%d" % pb]))
        self.assertEqual((a.cookie, b.cookie), ("board_token_%d" % pa, "board_token_%d" % pb))  # named after the port it really got
        # without names of their own the later sign-in replaces the earlier one: the bug this prevents
        (o1, p1), (o2, p2) = self.start("tok-a", cookie="board_token"), self.start("tok-b", cookie="board_token")
        jar, op = browser()
        self.sign_in(op, p1, "tok-a")
        self.sign_in(op, p2, "tok-b")
        self.assertEqual((self.status(op, p1), self.status(op, p2)), (401, 200))
        # the form sets the same named cookie
        c = http.client.HTTPConnection("127.0.0.1", pa)
        c.request("POST", "/login", b"token=tok-a", {"Content-Type": "application/x-www-form-urlencoded"})
        r = c.getresponse()
        self.assertEqual((r.status, r.getheader("Set-Cookie").startswith("board_token_%d=" % pa)), (303, True))

    def test_cookie_name_can_be_chosen_and_the_old_name_still_signs_in(self):
        _, port = self.start("tok-a", cookie="farm.one-1")
        st, _, r = self.get(port, "/?token=tok-a")
        cookie = r.getheader("Set-Cookie")
        self.assertTrue(cookie.startswith("farm.one-1=tok-a;") and "HttpOnly" in cookie and "SameSite=Strict" in cookie, cookie)
        for name, c in (("its own name", "farm.one-1=tok-a"), ("the name from before boards had their own", "board_token=tok-a"), ("among others", "x=1; farm.one-1=tok-a; y=2")):
            self.assertEqual(self.get(port, "/api/state", {"Cookie": c})[0], 200, name)
        for name, c in (("another board's name", "board_token_1=tok-a"), ("a wrong value", "farm.one-1=nope"), ("a wrong value, old name", "board_token=nope"),
                        ("another name", "other=tok-a"), ("no value", "farm.one-1=")):
            self.assertEqual(self.get(port, "/api/state", {"Cookie": c})[0], 401, name)
        for c in ("farm.one-1=tok-a", "board_token=tok-a"):  # the wait route claims decisions: a cookie, whatever its name, is never enough
            self.assertEqual(self.get(port, "/api/decisions/wait?cwd=/work&timeout=0", {"Cookie": c})[0], 401, c)
        _, port = self.start("tok-main", cookie="farm.one-1", hook_token="tok-hook-only")  # the hook-only token never rides a cookie, under either name
        for name in ("farm.one-1", "board_token"):
            c = http.client.HTTPConnection("127.0.0.1", port)
            c.request("POST", "/api/hook", b"{}", {"Cookie": name + "=tok-hook-only"})
            self.assertEqual(c.getresponse().status, 401, name)

    def serve_cmd(self, *args, **env):
        e = {k: v for k, v in os.environ.items() if not k.startswith(("SHEEPDOG_", "BOARD_"))}
        e.update(SHEEPDOG_TOKEN="a-token", **env)
        return [sys.executable, os.path.join(HERE, "sheepdog.py"), "serve", "--port", "0"] + list(args), e

    def test_serve_refuses_bad_board_settings(self):
        for args, env in ((["--name", "x{y"], {}), (["--home-url", "javascript:alert(1)"], {}), (["--cookie-name", "a b"], {}), ([], {"SHEEPDOG_NAME": "x}y"}),
                          ([], {"SHEEPDOG_HOME_URL": "ftp://example.com/"}), ([], {"SHEEPDOG_COOKIE": "a;b"}), (["--name", "tab\there"], {"SHEEPDOG_NAME": "fine"}),
                          (["--home-url", "http://example.com:abc"], {}), (["--canonical-url", "localhost:8770"], {}), (["--canonical-url", "http://localhost:99999"], {}),
                          ([], {"SHEEPDOG_CANONICAL_URL": "ftp://localhost/"}), (["--canonical-url", "http://%6Cocalhost:8770"], {"SHEEPDOG_CANONICAL_URL": "http://localhost:8770"})):
            with tempfile.TemporaryDirectory() as tmp:
                db = os.path.join(tmp, "x.db")
                cmd, env = self.serve_cmd("--db", db, *args, **env)
                r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=20)
                self.assertEqual(r.returncode, 1, (args, env, r.stderr))
                self.assertIn("sheepdog: the ", r.stderr)
                self.assertFalse(os.path.exists(db), "the refusal must come before the database is opened")

    def test_serve_takes_the_settings_from_flags_and_environment(self):
        def run(*args, **env):
            tmp = tempfile.TemporaryDirectory()
            self.addCleanup(tmp.cleanup)
            cmd, env = self.serve_cmd("--db", os.path.join(tmp.name, "s.db"), *args, **env)
            p = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            for undo in (p.stdout.close, p.wait, p.terminate):  # last in, first out: stop it, wait for it, close its pipe
                self.addCleanup(undo)
            port = int(p.stdout.readline().split("http://127.0.0.1:")[1].split()[0])  # "sheepdog on http://127.0.0.1:PORT (db ..."
            _, page, _ = self.get(port, "/", {"Authorization": "Bearer a-token"})
            return port, page, self.get(port, "/?token=a-token")[2].getheader("Set-Cookie")
        port, page, cookie = run("--name", "from flag", "--home-url", "http://127.0.0.1:1/", SHEEPDOG_NAME="from env", SHEEPDOG_HOME_URL="http://127.0.0.1:2/")  # a flag beats the environment
        self.assertIn("<title>from flag - sheepdog</title>", page)
        self.assertIn('<a href="http://127.0.0.1:1/">All boards</a>', page)
        self.assertTrue(cookie.startswith("board_token_%d=" % port), cookie)  # the default: named after the port
        port, page, cookie = run(SHEEPDOG_NAME="from env", SHEEPDOG_HOME_URL="http://127.0.0.1:2/", SHEEPDOG_COOKIE="from.env")
        self.assertIn("<title>from env - sheepdog</title>", page)
        self.assertIn('<a href="http://127.0.0.1:2/">All boards</a>', page)
        self.assertTrue(cookie.startswith("from.env="), cookie)
        port, page, cookie = run("--cookie-name", "from-flag", SHEEPDOG_COOKIE="from.env")
        self.assertTrue(cookie.startswith("from-flag="), cookie)
        self.assertIn("<title>sheepdog</title>", page)  # nothing set: the plain page


class CanonicalTest(unittest.TestCase):
    """--canonical-url: browsers share cookies across the ports of one host, so a board that signed a farmer in on 127.0.0.1 would hand its cookie to every page on 127.0.0.1;
    it answers only at its canonical host and port, and sends everything else there before any sign-in or cookie."""

    def start(self, canonical, token="tok"):
        tmp = tempfile.TemporaryDirectory()
        srv = sheepdog.make_server(os.path.join(tmp.name, "c.db"), "127.0.0.1", 0, token, canonical=canonical)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        for undo in (tmp.cleanup, srv.server_close, srv.shutdown):
            self.addCleanup(undo)
        return srv.server_address[1]

    def ask(self, port, method, path, host=None, body=None, headers=None):
        """one request to 127.0.0.1:port with the Host header of the test's choice (a real browser's comes from the address it was given)"""
        c = http.client.HTTPConnection("127.0.0.1", port)
        h = dict(headers or {})
        if host is not None:
            h["Host"] = host
        c.request(method, path, body, h)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, data, r

    def test_another_host_is_sent_to_the_canonical_one_before_anything_else(self):
        port = self.start("http://localhost:8770/ignored/path?x=1")  # only its scheme, host and port count
        auth = {"Authorization": "Bearer tok"}
        for host in ("localhost:8770", "LOCALHOST:8770", " localhost:8770 "):  # the canonical host answers as always, however it is written
            self.assertEqual(self.ask(port, "GET", "/", host, headers=auth)[0], 200, host)
        st, _, r = self.ask(port, "GET", "/?token=tok", "localhost:8770")
        self.assertEqual((st, r.getheader("Location"), r.getheader("Set-Cookie").startswith("board_token_%d=tok;" % port)), (302, "/", True))  # sign-in still works there
        for host in ("127.0.0.1:%d" % port, "127.0.0.1", "localhost", "localhost:8771", "evil.example:8770", "localhost.:8770", "[::1]:8770", ""):
            for path in ("/", "/?token=tok&x=a%20b", "/api/state?since=3", "/brand/icon-64.png", "/architecture", "/nope//x", "/signout"):
                st, body, r = self.ask(port, "GET", path, host, headers=auth)  # even with a valid token in the header: no host, no answer
                self.assertEqual((st, r.getheader("Location"), r.getheader("Set-Cookie"), body), (302, "http://localhost:8770" + path, None, b""), (host, path))
                self.assertEqual(r.getheader("Cache-Control"), "no-store")
            st, body, r = self.ask(port, "HEAD", "/?token=tok", host)
            self.assertEqual((st, r.getheader("Location"), r.getheader("Set-Cookie"), body), (302, "http://localhost:8770/?token=tok", None, b""), host)
            for method, path, data in (("POST", "/login", b"token=tok"), ("POST", "/api/task", b'{"key":"T1"}'), ("POST", "/api/hook", b"{}"), ("PUT", "/api/task", b"{}"), ("DELETE", "/", None)):
                st, body, r = self.ask(port, method, path, host, data, dict(auth, **{"Content-Type": "application/x-www-form-urlencoded"}))
                self.assertEqual((st, r.getheader("Set-Cookie"), r.getheader("Location")), (421, None, None), (host, method, path))
                self.assertEqual(json.loads(body), {"error": "this board answers at http://localhost:8770"})
        st, body, _ = self.ask(port, "POST", "/api/hook", "127.0.0.1", b"x" * 6000000, auth)  # a body the client is still sending is read and dropped, so the answer arrives, not a reset
        self.assertEqual((st, json.loads(body)), (421, {"error": "this board answers at http://localhost:8770"}))
        self.assertEqual(json.loads(self.ask(port, "GET", "/api/state", "localhost:8770", headers=auth)[1])["tasks"], [])  # nothing was stored by the refused requests

    def test_a_request_target_that_is_not_a_path_goes_to_the_front_page(self):
        port = self.start("http://localhost:8770")
        for target in ("http://evil.example/x?y", "*"):
            with socket.create_connection(("127.0.0.1", port), 5) as c:
                c.sendall(("GET %s HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nConnection: close\r\n\r\n" % (target, port)).encode())
                head = b""
                while b"\r\n\r\n" not in head:
                    chunk = c.recv(4096)
                    if not chunk:
                        break
                    head += chunk
            self.assertTrue(head.startswith(b"HTTP/1.0 302") and b"\r\nLocation: http://localhost:8770/\r\n" in head, (target, head))
        with socket.create_connection(("127.0.0.1", port), 5) as c:  # no Host header at all (HTTP/1.0): not the canonical host
            c.sendall(b"GET /x HTTP/1.0\r\n\r\n")
            self.assertIn(b"Location: http://localhost:8770/x\r\n", c.recv(4096))

    def test_the_default_port_may_be_left_out(self):
        for canonical, hosts, origin in (("http://localhost", ("localhost", "localhost:80"), "http://localhost"), ("https://Farm.Example.com:443/", ("farm.example.com", "farm.example.com:443"), "https://farm.example.com"),
                                         ("http://[::1]:8770/", ("[::1]:8770",), "http://[::1]:8770"), ("http://localhost:8770", ("localhost:8770",), "http://localhost:8770")):
            port = self.start(canonical)
            for host in hosts:
                self.assertEqual(self.ask(port, "GET", "/", host, headers={"Authorization": "Bearer tok"})[0], 200, (canonical, host))
            st, _, r = self.ask(port, "GET", "/x", "127.0.0.1")
            self.assertEqual((st, r.getheader("Location")), (302, origin + "/x"), canonical)
        port = self.start("http://localhost:8770")
        self.assertEqual(self.ask(port, "GET", "/x", "localhost")[0], 302)  # port 80 is not 8770
        self.assertEqual(self.ask(port, "GET", "/x", "localhost:80")[0], 302)

    def test_without_a_canonical_url_every_host_is_answered(self):
        port = self.start("")
        for host in ("127.0.0.1:%d" % port, "localhost:%d" % port, "anything.example", ""):
            self.assertEqual(self.ask(port, "GET", "/", host, headers={"Authorization": "Bearer tok"})[0], 200, host)

    def test_serve_takes_the_canonical_url_from_a_flag_or_the_environment_and_says_so(self):
        for args, env in ((["--canonical-url", "http://localhost:8770"], {}), ([], {"SHEEPDOG_CANONICAL_URL": "http://localhost:8770"}),
                          (["--canonical-url", "http://localhost:8770"], {"SHEEPDOG_CANONICAL_URL": "http://localhost:1"})):  # a flag beats the environment
            tmp = tempfile.TemporaryDirectory()
            self.addCleanup(tmp.cleanup)
            e = {k: v for k, v in os.environ.items() if not k.startswith(("SHEEPDOG_", "BOARD_"))}
            e.update(SHEEPDOG_TOKEN="a-token", **env)
            p = subprocess.Popen([sys.executable, os.path.join(HERE, "sheepdog.py"), "serve", "--port", "0", "--db", os.path.join(tmp.name, "s.db")] + args, env=e, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, text=True)
            for undo in (p.stdout.close, p.wait, p.terminate):
                self.addCleanup(undo)
            first = p.stdout.readline()
            port = int(first.split("http://127.0.0.1:")[1].split()[0])
            self.assertEqual(p.stdout.readline().strip(), "sheepdog: answering only at http://localhost:8770 (a request on another host name is sent there)")
            st, _, r = self.ask(port, "GET", "/?token=a-token")  # opened by its 127.0.0.1 address: sent to the canonical one, no cookie
            self.assertEqual((st, r.getheader("Location"), r.getheader("Set-Cookie")), (302, "http://localhost:8770/?token=a-token", None), (args, env))


class RoutesTest(unittest.TestCase):
    """SHEEPDOG_ROUTES: the hook command posts to the board whose folder holds the session's, with that board's token."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = os.path.realpath(self.tmp.name)
        patch = unittest.mock.patch.dict(os.environ, {"HOME": self.root})  # restores the whole environment afterwards
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)  # so a relative dir or token file would resolve to something real, and must be refused for being relative

    def dir(self, rel):
        p = os.path.join(self.root, rel)
        os.makedirs(p, exist_ok=True)
        return p

    def token(self, name, content, mode):
        p = os.path.join(self.root, name)
        with open(p, "w") as f:
            f.write(content)
        os.chmod(p, mode)  # the umask must not decide the mode under test
        return p

    def routes(self, raw):
        p = os.path.join(self.root, "routes.json")
        with open(p, "w") as f:
            f.write(raw if isinstance(raw, str) else json.dumps(raw))
        os.environ["SHEEPDOG_ROUTES"] = p

    @staticmethod
    def route(d, url, token_file):
        return {"dir": d, "url": url, "token_file": token_file}

    def test_route_is_the_longest_dir_that_contains_the_folder(self):
        a, inner, b = self.dir("a"), self.dir("a/inner"), self.dir("b")
        self.dir("ab"), self.dir("elsewhere")
        ta, ti, tb = self.token("a.token", "tok-a\n", 0o600), self.token("i.token", "  tok-inner  ", 0o600), self.token("b.token", "tok-b", 0o400)
        self.routes([self.route(a, "http://127.0.0.1:8770", ta), self.route(inner, "http://127.0.0.1:8771/", ti), self.route(b, "https://farm.example.com/boards/b", tb)])
        hr = sheepdog.hook_route
        self.assertEqual(hr(os.path.join(a, "src")), ("http://127.0.0.1:8770", "tok-a"))  # inside; the token loses its newline
        self.assertEqual(hr(a), ("http://127.0.0.1:8770", "tok-a"))  # the folder itself
        self.assertEqual(hr(os.path.join(inner, "deep", "er")), ("http://127.0.0.1:8771", "tok-inner"))  # the longest dir wins; the trailing slash of the url goes
        self.assertEqual(hr(os.path.join(a, "other")), ("http://127.0.0.1:8770", "tok-a"))
        self.assertIsNone(hr(os.path.join(self.root, "ab")))  # /a is not a prefix of /ab: whole folders only
        self.assertIsNone(hr(os.path.join(self.root, "ab", "x")))
        self.assertEqual(hr(os.path.join(b, "x")), ("https://farm.example.com/boards/b", "tok-b"))  # an owner-read-only token file is fine
        self.assertIsNone(hr(os.path.join(self.root, "elsewhere")))
        for cwd in ("", "relative/dir", None, 5):
            self.assertIsNone(hr(cwd), cwd)

    def test_route_resolves_symlinks_and_home(self):
        real = self.dir("work/alpha")
        os.symlink(real, os.path.join(self.root, "link"))
        tok = self.token("secrets.token", "tok-home", 0o600)
        self.routes([self.route("~/work/alpha", "http://127.0.0.1:8770", "~/secrets.token")])  # ~ in the dir and in the token file
        want = ("http://127.0.0.1:8770", "tok-home")
        self.assertEqual(sheepdog.hook_route(os.path.join(self.root, "link", "src")), want)  # a symlink into the dir
        self.assertEqual(sheepdog.hook_route(os.path.join(real, "src")), want)
        self.routes([self.route(os.path.join(self.root, "link"), "http://127.0.0.1:8770", tok)])  # a symlink as the dir
        self.assertEqual(sheepdog.hook_route(os.path.join(real, "src")), want)
        os.environ["SHEEPDOG_ROUTES"] = "~/routes.json"  # and in the name of the routes file
        self.assertEqual(sheepdog.hook_route(os.path.join(real, "src")), want)

    def test_the_longest_route_takes_the_hook_whatever_its_token_file_is(self):
        outer, secret = self.dir("outer"), self.dir("outer/secret")
        good = self.token("good.token", "tok-outer", 0o600)
        cwd = os.path.join(secret, "x")
        for name, tf in (("group-readable", self.token("g.token", "tok-g", 0o640)), ("world-readable", self.token("w.token", "tok-w", 0o604)),
                         ("group-writable", self.token("gw.token", "tok-gw", 0o620)), ("empty", self.token("e.token", "", 0o600)), ("blank", self.token("b.token", " \n", 0o600)),
                         ("missing", os.path.join(self.root, "missing.token")), ("a folder", self.dir("tokendir")), ("relative", "good.token"), ("not a string", 7)):
            inner = self.route(secret, "http://127.0.0.1:8771", tf)
            self.routes([self.route(outer, "http://127.0.0.1:8770", good), inner])
            self.assertEqual(sheepdog.hook_route(cwd), ("", ""), name)  # the inner route is THE route of its folder: the outer one, which could read this token file, does not take over ...
            self.assertEqual(sheepdog.hook_route(os.path.join(outer, "x")), ("http://127.0.0.1:8770", "tok-outer"), name)  # ... and still serves the rest of its own folder
            self.routes([inner])
            self.assertEqual(sheepdog.hook_route(cwd), ("", ""), name + " alone")  # alone, too: a folder that has a board never falls back to the default one
            self.assertIsNone(sheepdog.hook_route(os.path.join(self.root, "elsewhere")), name)
        self.routes([self.route(outer, "http://127.0.0.1:8770", good), self.route(secret, "ftp://127.0.0.1:8771", good)])  # a url that is not http or https is no better
        self.assertEqual(sheepdog.hook_route(cwd), ("", ""))
        self.routes([self.route(secret, "http://127.0.0.1:8771", os.path.join(self.root, "missing.token")), self.route(secret, "http://127.0.0.1:9999", good)])  # the same folder twice: the first is THE route
        self.assertEqual(sheepdog.hook_route(cwd), ("", ""))
        self.routes([self.route(secret, "http://127.0.0.1:9999", good), self.route(secret, "http://127.0.0.1:8771", os.path.join(self.root, "missing.token"))])
        self.assertEqual(sheepdog.hook_route(cwd), ("http://127.0.0.1:9999", "tok-outer"))

    def test_broken_routes_files_and_entries_are_no_routes(self):
        a = self.dir("a")
        tok = self.token("a.token", "tok-a", 0o600)
        cwd = os.path.join(a, "x")
        good = self.route(a, "http://127.0.0.1:8770", tok)
        none = {"empty file": "", "not json": "not json", "an object": '{"dir":"x"}', "a string": '"x"', "null": "null", "trailing garbage": "[] x", "truncated": '[{"dir":',
                "entries that are not objects": [1, "x", None, []], "no dir": [{"url": "http://127.0.0.1:8770", "token_file": tok}],
                "fields of the wrong type": [{"dir": 1, "url": [], "token_file": True}], "relative dir": [self.route("a", "http://127.0.0.1:8770", tok)],
                "empty dir": [self.route("", "http://127.0.0.1:8770", tok)]}
        for name, raw in none.items():  # no route holds the folder: the hook goes where it always went
            self.routes(raw)
            self.assertIsNone(sheepdog.hook_route(cwd), name)
        blocked = {"no url": [{"dir": a, "token_file": tok}], "no token_file": [{"dir": a, "url": "http://127.0.0.1:8770"}], "relative token file": [self.route(a, "http://127.0.0.1:8770", "a.token")],
                   "a url that is not http": [self.route(a, "ftp://127.0.0.1:8770", tok)], "a file url": [self.route(a, "file:///etc/hosts", tok)], "a url with no host": [self.route(a, "http://", tok)],
                   "a javascript url": [self.route(a, "javascript:alert(1)", tok)], "a url with a space": [self.route(a, "http://127.0.0.1:8770/a b", tok)],
                   "a url with a bad port": [self.route(a, "http://127.0.0.1:abc", tok)], "a url with an escape": [self.route(a, "http://127.0.0.%31:8770", tok)]}
        for name, raw in blocked.items():  # an entry whose dir holds the folder is its route, however broken the rest of it is: the hook posts nothing
            self.routes(raw)
            self.assertEqual(sheepdog.hook_route(cwd), ("", ""), name)
            self.assertIsNone(sheepdog.hook_route(os.path.join(self.root, "elsewhere")), name)
        self.routes([1, "x", None, {"dir": 1}, self.route("a", "x", "y"), good])  # one good entry among broken ones still works
        self.assertEqual(sheepdog.hook_route(cwd), ("http://127.0.0.1:8770", "tok-a"))
        self.routes([good, self.route(a, "http://127.0.0.1:9999", tok)])  # the same dir twice: the first wins
        self.assertEqual(sheepdog.hook_route(cwd), ("http://127.0.0.1:8770", "tok-a"))
        for path in (os.path.join(self.root, "no-such-file.json"), self.root, ""):  # a missing file, a folder, unset
            os.environ["SHEEPDOG_ROUTES"] = path
            self.assertIsNone(sheepdog.hook_route(cwd), path)

    def test_root_dir_routes_every_folder(self):
        self.routes([self.route("/", "http://127.0.0.1:8770", self.token("all.token", "tok-all", 0o600))])
        self.assertEqual(sheepdog.hook_route(os.path.join(self.root, "anywhere")), ("http://127.0.0.1:8770", "tok-all"))

    def test_hook_command_posts_to_the_board_of_the_folder(self):
        boards = {}
        for n in ("a", "inner", "b", "home", "default"):
            db = tempfile.TemporaryDirectory()
            self.addCleanup(db.cleanup)
            srv = sheepdog.make_server(os.path.join(db.name, "b.db"), "127.0.0.1", 0, "tok-" + n)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            for undo in (srv.server_close, srv.shutdown):
                self.addCleanup(undo)
            boards[n] = srv
        url = lambda n: "http://127.0.0.1:%d" % boards[n].server_address[1]
        a, inner, b = self.dir("work/a"), self.dir("work/a/inner"), self.dir("work/b")
        self.dir("work/ab"), self.dir("elsewhere"), self.dir("proj")
        os.symlink(a, os.path.join(self.root, "link"))
        secret = self.dir("work/b/secret")
        self.routes([self.route(a, url("a"), self.token("a.token", "tok-a\n", 0o600)), self.route(inner, url("inner"), self.token("inner.token", "tok-inner", 0o600)),
                     self.route(b, url("b"), self.token("b.token", "tok-b", 0o600)), self.route(secret, url("default"), self.token("secret.token", "tok-default", 0o644)),  # readable by others: that route cannot be used, and work/b's does not take its place
                     self.route("~/proj", url("home"), self.token("home.token", "tok-home", 0o600))])
        routes_file = os.environ["SHEEPDOG_ROUTES"]
        env = {k: v for k, v in os.environ.items() if not k.startswith(("SHEEPDOG_", "BOARD_"))}
        env.update(SHEEPDOG_ROUTES=routes_file, SHEEPDOG_URL=url("default"), SHEEPDOG_TOKEN="tok-default")  # where hooks go when no route applies
        n = [0]

        def send(cwd, env=env):
            n[0] += 1
            marker = "marker-%d" % n[0]
            r = subprocess.run([sys.executable, os.path.join(HERE, "sheepdog.py"), "hook"], input=json.dumps({"hook_event_name": "Notification", "session_id": "s", "cwd": cwd, "message": marker}),
                               env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))
            return sorted(name for name, srv in boards.items() if any(marker in e["summary"] for e in srv.db.state(0)["events"]))
        for cwd, want in ((os.path.join(a, "src"), ["a"]), (a, ["a"]), (os.path.join(inner, "deep"), ["inner"]),  # the longest dir wins
                          (os.path.join(self.root, "work", "ab"), ["default"]),  # /work/a is not a prefix of /work/ab
                          (os.path.join(b, "x"), ["b"]), (os.path.join(secret, "x"), []),  # an open token file: the folder belongs to that route, so nothing is posted, to no board (not b, not default)
                          (os.path.join(self.root, "link", "src"), ["a"]),  # through a symlink
                          (os.path.join(self.root, "proj", "x"), ["home"]),  # ~ in the routes file
                          (os.path.join(self.root, "elsewhere"), ["default"]), ("/", ["default"])):
            self.assertEqual(send(cwd), want, cwd)
        for name, raw in (("a broken routes file", "{not json"), ("an empty one", ""), ("no routes", "[]")):  # the hook still reaches the default board, quietly
            with open(routes_file, "w") as f:
                f.write(raw)
            self.assertEqual(send(os.path.join(a, "src")), ["default"], name)
        os.remove(routes_file)  # a missing file
        self.assertEqual(send(os.path.join(a, "src")), ["default"], "a missing routes file")
        self.assertEqual(send(os.path.join(a, "src"), env=dict(env, SHEEPDOG_ROUTES="")), ["default"], "SHEEPDOG_ROUTES unset")

    def fifo(self, name):
        """a named pipe nobody writes to: opening it for reading waits for ever"""
        p = os.path.join(self.root, name)
        os.mkfifo(p, 0o600)
        self.addCleanup(lambda: os.close(os.open(p, os.O_RDWR)))  # frees whatever is stuck opening it, so a failing test leaves no thread behind
        return p

    def test_a_fifo_never_holds_the_hook_up(self):
        a = self.dir("a")
        cwd = os.path.join(a, "x")
        boards = {}
        for n in ("default", "routed"):
            db = tempfile.TemporaryDirectory()
            self.addCleanup(db.cleanup)
            srv = sheepdog.make_server(os.path.join(db.name, "b.db"), "127.0.0.1", 0, "tok-" + n)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            for undo in (srv.server_close, srv.shutdown):
                self.addCleanup(undo)
            boards[n] = srv
        url = lambda n: "http://127.0.0.1:%d" % boards[n].server_address[1]
        env = {k: v for k, v in os.environ.items() if not k.startswith(("SHEEPDOG_", "BOARD_"))}
        env.update(SHEEPDOG_URL=url("default"), SHEEPDOG_TOKEN="tok-default")
        n = [0]

        def send(routes):
            n[0] += 1
            marker = "marker-%d" % n[0]
            if isinstance(routes, str):  # the path of the routes file itself
                os.environ["SHEEPDOG_ROUTES"] = routes
            else:
                self.routes(routes)
            t0 = time.time()
            r = subprocess.run([sys.executable, os.path.join(HERE, "sheepdog.py"), "hook"], input=json.dumps({"hook_event_name": "Notification", "session_id": "s", "cwd": cwd, "message": marker}),
                               env=dict(env, SHEEPDOG_ROUTES=os.environ["SHEEPDOG_ROUTES"]), capture_output=True, text=True, timeout=10)
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))
            self.assertLess(time.time() - t0, 3, "the hook waited for a FIFO")
            return sorted(name for name, srv in boards.items() if any(marker in e["summary"] for e in srv.db.state(0)["events"]))
        self.assertEqual(send(self.fifo("routes.fifo")), ["default"])  # a routes file that is a FIFO is no routes: the hook goes where it always went
        self.assertEqual(send([self.route(a, url("routed"), self.fifo("token.fifo"))]), [])  # a token file that is a FIFO is a route that cannot be used: nothing is posted
        os.symlink(os.path.join(self.root, "token.fifo"), os.path.join(self.root, "link.token"))  # a link to a FIFO is a FIFO
        self.assertEqual(send([self.route(a, url("routed"), os.path.join(self.root, "link.token"))]), [])
        self.assertEqual(send([self.route(a, url("routed"), self.token("a.token", "tok-routed", 0o600))]), ["routed"])  # and a good one still works
        os.environ["SHEEPDOG_ROUTES"] = os.path.join(self.root, "routes.fifo")  # the function itself, not only the command around it
        t = threading.Thread(target=lambda: sheepdog.hook_route(cwd), daemon=True)
        t.start()
        t.join(3)
        self.assertFalse(t.is_alive(), "hook_route waited for a FIFO")
        with self.assertRaises(OSError):  # the helper refuses anything that is not a plain file, at once
            sheepdog.read_plain(os.path.join(self.root, "token.fifo"), 10)
        with self.assertRaises(OSError):
            sheepdog.read_plain(self.root, 10)


def span(s):  # Python twin of the page's span(): compact units
    s = max(0, int(s))
    return "%ds" % s if s < 60 else "%dm" % (s // 60) if s < 3600 else "%dh %dm" % (s // 3600, s % 3600 // 60) if s < 86400 else "%dd %dh" % (s // 86400, s % 86400 // 3600)


class TotalTimeTest(unittest.TestCase):
    def test_span_and_total(self):
        self.assertEqual([span(x) for x in (-5, 45, 60, 720, 4980, 100800)], ["0s", "45s", "1m", "12m", "1h 23m", "1d 4h"])
        with tempfile.TemporaryDirectory() as tmp:
            db = sheepdog.DB(os.path.join(tmp, "t.db"))
            self.addCleanup(db.close)
            db.task_upsert({"key": "D1", "title": "x", "status": "done"})
            db.task_upsert({"key": "R1", "title": "x", "status": "building"})
            db.c.execute("UPDATE tasks SET created_at=1000, updated_at=1000+4980, done_at=NULL WHERE key='D1'")  # old done task, no done_at
            d, r = db.get_task("D1"), db.get_task("R1")
            self.assertEqual(span(d["end_at"] - d["created_at"]), "1h 23m")  # fell back to updated_at
            self.assertIsNone(r["end_at"])  # running: the page computes now - created_at


class SessionsStoreTest(unittest.TestCase):
    """a browser session is stored as a hash and lives until it has been idle for longer than the idle time (the Go store has the same test)"""

    def test_sessions_live_until_idle_and_are_refreshed_at_most_once_a_minute(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = sheepdog.DB(os.path.join(tmp, "t.db"))
            self.addCleanup(db.close)
            last = lambda h: (db.q1("SELECT last_used FROM sessions WHERE hash=?", (h,)) or {"last_used": -1})["last_used"]
            day = 24 * 3600
            self.assertFalse(db.session_use("h1", day))  # never stored
            db.session_new("h1", day)
            self.assertTrue(db.session_use("h1", day))
            n = int(time.time())
            db.c.execute("UPDATE sessions SET last_used=? WHERE hash='h1'", (n - 30,))
            db.session_use("h1", day)
            self.assertEqual(last("h1"), n - 30)  # 30 s after the last use: left alone
            db.c.execute("UPDATE sessions SET last_used=? WHERE hash='h1'", (n - 61,))
            db.session_use("h1", day)
            self.assertGreaterEqual(last("h1"), n)  # 61 s after: refreshed
            db.c.execute("UPDATE sessions SET last_used=? WHERE hash='h1'", (n - day - 5,))
            self.assertFalse(db.session_use("h1", day))  # idle for longer than the idle time ...
            self.assertEqual(last("h1"), -1)  # ... and deleted when met
            db.session_new("h2", 4)
            db.c.execute("UPDATE sessions SET last_used=? WHERE hash='h2'", (n - 3,))
            self.assertTrue(db.session_use("h2", 4))
            self.assertGreaterEqual(last("h2"), n)  # a short idle time is refreshed under use, or the session would run out while it is used
            db.c.execute("INSERT INTO sessions(hash,created_at,last_used) VALUES('old',1,1)")
            db.session_new("h3", day)
            self.assertEqual(last("old"), -1)  # a new session clears the expired ones away
            db.session_end("h3")
            self.assertEqual((last("h3"), last("h2") != -1), (-1, True))  # session_end deletes that one only
            db.session_new("h4", day)
            self.assertEqual(db.sessions_revoke(), 2)  # h2 and h4
            self.assertEqual((db.sessions_revoke(), db.session_use("h2", day)), (0, False))


class SessionsTest(unittest.TestCase):
    """tickets, browser sessions, logout and revoke: the credentials a browser uses instead of a cookie (the Go server has the same tests)"""

    HEX64 = r"^[0-9a-f]{64}$"

    def start(self, token="tok-1", **board):
        tmp = tempfile.TemporaryDirectory()
        srv = sheepdog.make_server(os.path.join(tmp.name, "b.db"), "127.0.0.1", 0, token, **board)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        for undo in (tmp.cleanup, srv.server_close, srv.shutdown):  # last in, first out: stop, close the database, remove its folder
            self.addCleanup(undo)
        return srv

    def call(self, srv, method, path, bearer="", body="", headers=None):
        c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1])
        h = dict(headers or {})
        if bearer:
            h["Authorization"] = "Bearer " + bearer
        c.request(method, path, body.encode() if isinstance(body, str) else body, h)
        r = c.getresponse()
        data = r.read()
        try:
            out = json.loads(data)
        except ValueError:
            out = None
        return r.status, out if isinstance(out, dict) else None, r

    def ticket(self, srv):
        st, out, _ = self.call(srv, "POST", "/api/tickets", srv.token, "")
        self.assertEqual(st, 200, out)
        return out["ticket"]

    def session(self, srv):
        st, out, _ = self.call(srv, "POST", "/api/session", "", json.dumps({"ticket": self.ticket(srv)}))
        self.assertEqual(st, 200, out)
        return out["session"]

    def test_tickets_come_from_the_main_token_and_are_used_once(self):
        srv = self.start()
        for body in ("", "{}"):  # an empty body or {}
            st, out, _ = self.call(srv, "POST", "/api/tickets", "tok-1", body)
            self.assertEqual(st, 200)
            self.assertRegex(out["ticket"], self.HEX64)
            self.assertEqual(out["expires_in"], 60)
        sess = self.session(srv)
        for who, bearer in (("no credential", ""), ("a wrong token", "nope"), ("a browser session", sess)):
            self.assertEqual(self.call(srv, "POST", "/api/tickets", bearer)[0], 401, who)  # the main token only
        body = json.dumps({"ticket": self.ticket(srv)})
        st, out, _ = self.call(srv, "POST", "/api/session", "", body)
        self.assertEqual(st, 200)
        self.assertRegex(out["session"], self.HEX64)
        st, out, _ = self.call(srv, "POST", "/api/session", "", body)
        self.assertEqual((st, "error" in out), (401, True))  # a ticket is good once
        other = self.start("tok-2")
        self.assertEqual(self.call(srv, "POST", "/api/session", "", json.dumps({"ticket": self.ticket(other)}))[0], 401)  # another board's ticket is unknown
        srv.ticket_ttl = 0.1
        old = self.ticket(srv)
        time.sleep(0.25)
        self.assertEqual(self.call(srv, "POST", "/api/session", "", json.dumps({"ticket": old}))[0], 401)  # an expired ticket
        srv.ticket_ttl = 60
        first = self.ticket(srv)
        for _ in range(1000):  # one more than the board keeps: the first goes, the next 999 stay
            self.ticket(srv)
        self.assertEqual(self.call(srv, "POST", "/api/session", "", json.dumps({"ticket": first}))[0], 401)

    def test_session_route_takes_a_ticket_or_the_token_and_nothing_else(self):
        srv = self.start()
        for body in ('{"token":"tok-1"}', json.dumps({"ticket": self.ticket(srv)})):
            st, out, _ = self.call(srv, "POST", "/api/session", "", body)
            self.assertEqual((st, out["expires_in"]), (200, 720 * 3600))
            self.assertRegex(out["session"], self.HEX64)
        for body in ("", "{}", '{"ticket":"a","token":"b"}', '{"ticket":5}', '{"password":"x"}', '["x"]', '"x"', '{"token":', '{"token":null}'):  # not one of the two shapes: 400, never counted
            st, out, _ = self.call(srv, "POST", "/api/session", "", body)
            self.assertEqual((st, bool(out and out.get("error"))), (400, True), body)
        self.assertEqual(self.call(srv, "POST", "/api/session", "", '{"token":"' + "x" * 5000 + '"}')[0], 413)
        for i in range(5):  # wrong ones: 401, five a minute
            body = '{"token":"wrong"}' if i % 2 == 0 else '{"ticket":"%s"}' % ("0" * 64)
            st, out, _ = self.call(srv, "POST", "/api/session", "", body)
            self.assertEqual((st, bool(out.get("error"))), (401, True))
        for body in ('{"token":"wrong"}', '{"token":"tok-1"}', json.dumps({"ticket": self.ticket(srv)})):  # then 429 with Retry-After, the right token too
            st, _, r = self.call(srv, "POST", "/api/session", "", body)
            self.assertEqual((st, r.getheader("Retry-After")), (429, "60"))
        srv = self.start("tok-main", hook_token="tok-hook-only")  # the main token is the only token: the hook-only one is not a way in
        self.assertEqual(self.call(srv, "POST", "/api/session", "", '{"token":"tok-hook-only"}')[0], 401)

    def test_a_session_does_what_the_main_token_does_except_three_routes(self):
        srv = self.start()
        sess = self.session(srv)
        for method, path, body in (("GET", "/api/state", ""), ("GET", "/api/standup?off=0", ""), ("GET", "/api/task/T1/events", ""), ("POST", "/api/task", '{"key":"T1","title":"x"}'),
                                   ("POST", "/api/task/T1/brief", '{"brief":"ok?","cwd":"/work/t1","options":[{"id":"go","label":"Go"}]}'),
                                   ("POST", "/api/task/T1/decision", '{"action":"option","option":"go"}'), ("POST", "/api/agent", '{"id":"a1"}'),
                                   ("POST", "/api/hook", '{"hook_event_name":"Stop"}'), ("POST", "/api/archive", '{"key":"T1"}')):
            for who, bearer in (("the main token", "tok-1"), ("a session", sess)):
                self.assertEqual(self.call(srv, method, path, bearer, body)[0], 200, (who, method, path))
        for method, path in (("GET", "/api/decisions/wait?cwd=/work&timeout=0"), ("POST", "/api/tickets"), ("POST", "/api/sessions/revoke")):  # they make or claim credentials: the main token only
            self.assertEqual(self.call(srv, method, path, sess)[0], 401, (method, path))
            self.assertEqual(self.call(srv, method, path, "tok-1")[0], 200, (method, path))
        sess = self.session(srv)  # the revoke above ended every session
        for bearer in ("", "nope", "0" * 64):
            self.assertEqual(self.call(srv, "GET", "/api/state", bearer)[0], 401, bearer)
        c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1])
        c.request("GET", "/api/state", headers={"Authorization": "bearer " + sess})  # the word Bearer in any case
        self.assertEqual(c.getresponse().status, 200)

    def test_logout_ends_one_session_and_revoke_ends_them_all(self):
        srv = self.start()
        a, c = self.session(srv), self.session(srv)
        state = lambda sess: self.call(srv, "GET", "/api/state", sess)[0]
        st, out, _ = self.call(srv, "POST", "/api/logout", a)
        self.assertEqual((st, out), (200, {}))
        self.assertEqual((state(a), state(c)), (401, 200))  # that session only
        self.assertEqual(self.call(srv, "POST", "/api/logout", a)[0], 401)  # no longer a credential
        self.assertEqual(self.call(srv, "POST", "/api/logout")[0], 401)
        self.assertEqual((self.call(srv, "POST", "/api/logout", "tok-1")[0], state(c)), (200, 200))  # the main token has no session to end
        st, out, _ = self.call(srv, "POST", "/api/sessions/revoke", "tok-1", "{}")
        self.assertEqual((st, out), (200, {"revoked": 1}))
        self.assertEqual((state(c), state("tok-1")), (401, 200))  # every session, and not the main token
        self.assertEqual(self.call(srv, "POST", "/api/sessions/revoke", "tok-1")[1], {"revoked": 0})
        self.assertEqual(srv.db.q("SELECT * FROM sessions"), [])

    def test_sessions_are_stored_as_hashes_and_end_when_idle(self):
        import hashlib
        srv = self.start()
        sess = self.session(srv)
        self.assertEqual([r["hash"] for r in srv.db.q("SELECT hash FROM sessions")], [hashlib.sha256(sess.encode()).hexdigest()])  # the hash, never the session
        idle = 720 * 3600  # the default
        srv.db.c.execute("UPDATE sessions SET last_used=?", (int(time.time()) - idle + 30,))
        self.assertEqual(self.call(srv, "GET", "/api/state", sess)[0], 200)  # just under the idle time
        srv.db.c.execute("UPDATE sessions SET last_used=?", (int(time.time()) - idle - 30,))
        self.assertEqual(self.call(srv, "GET", "/api/state", sess)[0], 401)  # just over: refused, and deleted when met
        self.assertEqual(srv.db.q("SELECT * FROM sessions"), [])
        short = self.start(session_idle="90m")  # the idle time is a setting
        self.assertEqual(self.call(short, "POST", "/api/session", "", '{"token":"tok-1"}')[1]["expires_in"], 5400)
        s2 = self.session(short)
        short.db.c.execute("UPDATE sessions SET last_used=?", (int(time.time()) - 3000,))
        self.call(short, "GET", "/api/state", s2)
        self.assertGreaterEqual(short.db.q1("SELECT last_used FROM sessions WHERE hash=?", (hashlib.sha256(s2.encode()).hexdigest(),))["last_used"], int(time.time()) - 5)  # a use refreshes it

    def test_a_board_with_no_auth_needs_no_session_but_answers_the_session_routes(self):
        srv = self.start(token=None)
        self.assertEqual(self.call(srv, "GET", "/api/state")[0], 200)
        self.assertEqual(self.call(srv, "GET", "/api/state", "any-bearer")[0], 200)  # a stale session on a board that asks for nothing
        st, out, _ = self.call(srv, "POST", "/api/session", "", '{"token":"x"}')
        self.assertEqual((st, bool(out.get("error"))), (401, True))  # there is no token to match


CHROME = next(filter(os.path.exists, ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"]), None) \
    or next(filter(None, map(shutil.which, ["google-chrome", "google-chrome-stable", "chromium", "chromium-browser"])), None)


@unittest.skipUnless(CHROME, "no Chrome binary")
class PageSmokeTest(unittest.TestCase):
    """runs the real page JS headless: catches errors no Python test sees (e.g. const reassignment)"""

    def dom(self, mangle=None, hash="", seed=None, board=None, empty=False, token=None):
        """the page as the headless browser sees it. With a token the server asks for one, and the browser is let in by /?token= (only for a board that is not populated: the helpers do not send it)."""
        with tempfile.TemporaryDirectory() as tmp:
            srv = sheepdog.make_server(os.path.join(tmp, "t.db"), "127.0.0.1", 0, token, **(board or {}))
            if mangle:
                srv.page = mangle(srv.page)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            url = "http://127.0.0.1:%d" % srv.server_address[1]
            env = dict(os.environ, SHEEPDOG_URL=url)
            cli = lambda *a: subprocess.run([sys.executable, os.path.join(HERE, "sheepdog.py")] + list(a), env=env, check=True, capture_output=True)
            if not empty:  # a board a farm has not given anything yet shows its empty state
                self.populate(tmp, url, cli)
            if seed:
                seed(url, cli)
            try:
                return subprocess.run([CHROME, "--headless=new", "--disable-gpu", "--virtual-time-budget=4000", "--user-data-dir=" + tmp + "/c",
                                       "--dump-dom", url + ("/?token=" + token if token else "") + ("#" + hash if hash else "")], capture_output=True, text=True, timeout=60).stdout
            finally:
                srv.shutdown()
                srv.server_close()

    def populate(self, tmp, url, cli):
        cli("task", "S1", "--title", "needs", "--status", "review", "--waiting", "me")
        cli("task", "S2", "--title", "building", "--status", "building")
        cli("task", "S3", "--title", "finished", "--status", "done")
        cli("agent", "a1", "--name", "Runner", "--task", "S2", "--status", "running")
        cli("agent", "a3", "--name", "Finisher", "--task", "S3", "--status", "done")
        for aid in ("a1", "a3"):  # one failed shell command on an active task and one on a done task
            urllib.request.urlopen(urllib.request.Request(url + "/api/hook", json.dumps({
                "hook_event_name": "PostToolUseFailure", "session_id": "s", "cwd": "/x", "agent_id": aid, "tool_name": "Bash",
                "tool_input": {"command": "rg nothing"}, "error": "Exit code 1"}).encode(), {"Content-Type": "application/json"})).read()
        cli("task", "S4", "--title", "big task")  # a parent with one done and one open sub-task
        cli("task", "S5", "--title", "open piece", "--status", "building", "--waiting", "me", "--parent", "S4")
        cli("task", "S6", "--title", "done piece", "--status", "done", "--parent", "S4")
        md = os.path.join(tmp, "brief.md")
        with open(md, "w") as fh:  # hostile markdown: the page must escape it and link only http(s); images are served by this very server, nothing leaves the machine
            fh.write("## Check\nA <script>alert(1)</script> [bad](javascript:alert(1)) [ok](https://example.com/x)\n\n"
                     "![shot](%(u)s/brand/icon-64.png) ![](%(u)s/brand/favicon-32.png) ![x\" onerror=\"alert(1)](%(u)s/brand/icon-126.png)\n"
                     "![bad](javascript:alert(1)) ![d](data:image/png;base64,AAAA) ![rel](/brand/icon-64.png)\n\n"
                     "![far](https://example.com/far.png) ![](https://example.net/blank.png) ![near](http://localhost:9/near.png)\n"
                     "![a](https://x.example/y**.png) and **b**, [c](https://x.example/y**z) and **d**, **[e](https://x.example/e)**\n\n"
                     "- [ ] item **bold**\n\n| a | b |\n|---|---|\n| 1 | 2 |\n" % {"u": url})
        cli("brief", "S1", "--file", md, "--option", "merge|Approve and merge|ships it", "--option", "hold|Hold", "--primary", "merge", "--cwd", "/x")
        cli("task", "S7", "--title", "card that starts with a picture", "--status", "review", "--waiting", "me")
        with open(md, "w") as fh:
            fh.write("![Settings page](%s/brand/icon-64.png)\nThe rest of the card.\n" % url)
        cli("brief", "S7", "--file", md, "--option", "ok|Looks good", "--cwd", "/x7")
        base = {"session_id": "s", "cwd": "/x", "tool_name": "Agent", "tool_use_id": "t1", "tool_input": {"description": "Doomed"}}
        for ev in ("PreToolUse", "PostToolUseFailure"):
            urllib.request.urlopen(urllib.request.Request(url + "/api/hook", json.dumps(dict(base, hook_event_name=ev, error="boom")).encode(),
                                                          {"Content-Type": "application/json"})).read()

    def probe(self, js, hash="", seed=None, w=400, h=844, board=None, empty=False, token=None):
        """run js (a function body that returns JSON) inside a w x h frame of the page once it has rendered, and return its answer.
        A frame, because headless Chrome will not make a window narrower than 500 px. The body sees w (the frame's window) and d (its document)."""
        import html
        import re
        hook = ("const f=document.createElement('iframe');f.style.cssText='position:fixed;left:0;top:0;border:0;width:%dpx;height:%dpx';f.src=location.href;"
                "f.onload=()=>setTimeout(()=>{let r;try{const w=f.contentWindow,d=f.contentDocument;r=(()=>{%s})()}catch(e){r='ERR '+e}document.body.dataset.probe=JSON.stringify(r)},1500);"
                "document.body.append(f);loop();\n</script></body></html>") % (w, h, js)
        dom = self.dom(mangle=lambda page: page.replace("loop();\n</script></body></html>", hook), hash=hash, seed=seed, board=board, empty=empty, token=token)
        found = re.search(r'data-probe="([^"]*)"', dom)
        self.assertTrue(found, "the probe never answered")
        return json.loads(html.unescape(found.group(1)))

    def run_js(self, js, delay=1500, mangle=None, **kw):
        """run js (an async function body that returns JSON) in the page itself, `delay` ms after it started, and return its answer; `mangle` changes the page first"""
        import html
        hook = "setTimeout(async()=>{let r;try{r=await(async()=>{%s})()}catch(e){r='ERR '+e}document.body.dataset.probe=JSON.stringify(r)},%d);\nloop();\n</script></body></html>" % (js, delay)
        dom = self.dom(mangle=lambda page: (mangle(page) if mangle else page).replace("loop();\n</script></body></html>", hook), **kw)
        found = re.search(r'data-probe="([^"]*)"', dom)
        self.assertTrue(found, "the page never answered")
        return json.loads(html.unescape(found.group(1)))

    def check(self, dom):
        self.assertRegex(dom, r'id="upd">Live')
        self.assertNotIn("data-err", dom)
        self.assertIn("finished", dom)
        for marker in ('id="n-S1"',  # needs-you dock row
                       'id="t-S2"', 'id="at-needs"',  # board card, attention chip
                       'id="rl-planned"', 'id="tab-ov"', 'id="tab-ac"', 'id="sbt"', 'id="thm"',  # empty-column rail, sidebar tabs, collapse toggle, theme switch
                       'id="t-S4"', '1 / 2 done', 'class="pbar"', 'data-pf="S4"',  # the parent card: progress count + bar + "Show only these"
                       'class="bg pc"'):  # a sub-task wears its parent as a chip
            if marker == 'class="bg pc"':
                self.assertRegex(dom, r'class="bg pc"[^>]*data-k="S4"')
                continue
            self.assertIn(marker, dom)

    def test_page_renders(self):
        dom = self.dom()
        self.check(dom)
        self.assertRegex(dom, r'id="rv-S1"[^>]*>Open review<')  # the dock row has ONE button
        import re
        card = lambda k: re.search(r'id="t-%s".*?(?=id="t-|\Z)' % k, dom, re.S).group(0)
        self.assertIn('data-p="waiting "', card("S1"))  # a card waiting on the farmer counts how long it has waited ...
        self.assertIn('data-p="running "', card("S2"))  # ... one that is only working says running
        self.assertIn("1 failed</span>", card("S2"))  # an active task keeps its failed-commands chip
        self.assertNotIn("failed</span>", card("S3"))  # a done task shows none (the header counter is unchanged)
        self.assertNotIn('data-opt="merge"', dom)  # no option buttons in the dock
        self.assertNotIn('id="ap-S1"', dom)  # no Approve & merge
        self.assertRegex(dom, r'<div id="panel"[^>]*hidden')  # closed until opened

    def test_review_section_renders_and_escapes(self):
        dom = self.dom(hash="S1")  # deep link opens the central review dialog
        self.assertNotIn("data-err", dom)
        panel = dom[dom.index('<div id="panel"'):].split(">", 1)[0]
        self.assertIn('role="dialog"', panel)
        self.assertIn('aria-modal="true"', panel)
        self.assertNotIn("hidden", panel)  # open
        self.assertRegex(dom, r'id="ptab-rv"[^>]*aria-selected="true"')  # Review tab is the default with a brief
        for marker in ('id="rv-md"', 'id="rv-opts"', 'data-opt="merge"', 'data-opt="hold"', '<input type="checkbox"', "<table>",
                       'href="https://example.com/x"', "&lt;script&gt;alert(1)&lt;/script&gt;"):
            self.assertIn(marker, dom)
        self.assertNotIn("<script>alert(1)", dom)  # escaped, never raw
        self.assertNotIn('href="javascript', dom)  # only http(s) becomes a link
        import re
        img = r'<a href="http://127\.0\.0\.1:\d+/brand/%s" target="_blank" rel="noopener"%s><img src="http://127\.0\.0\.1:\d+/brand/%s" alt="%s" loading="lazy" referrerpolicy="no-referrer"></a>'
        for name, alt in (("icon-64.png", "shot"), ("favicon-32.png", ""), ("icon-126.png", "x&quot; onerror=&quot;alert\\(1\\)")):
            named = "" if alt else ' aria-label="Open image"'  # a link that holds only a picture with no alt text still needs a name
            self.assertRegex(dom, img % (re.escape(name), named, re.escape(name), alt))  # an http(s) image: lazy, alt escaped, wrapped in a link to the same url
        self.assertEqual(len(re.findall(r'<img src="http://127\.0\.0\.1:\d+/brand/', dom)), 3)  # and no other image: javascript:, data: and relative ones stay text
        import html.parser
        imgs = []

        class Imgs(html.parser.HTMLParser):
            def handle_starttag(self, tag, attrs):
                if tag == "img" and "/brand/" in dict(attrs).get("src", "") and "alt" in dict(attrs):
                    imgs.append(dict(attrs))
        Imgs().feed(dom)
        self.assertEqual([sorted(a) for a in imgs[-3:]], [["alt", "loading", "referrerpolicy", "src"]] * 3)  # the alt text can not open an attribute (no onerror)
        self.assertEqual(imgs[-1]["alt"], 'x" onerror="alert(1)')  # it is only text
        self.assertNotIn('src="javascript', dom)
        self.assertNotIn('src="data:', dom)
        self.assertIn("![bad](javascript:alert(1))", dom)  # still there, as text
        self.assertRegex(dom, r'id="n-S7".*?<span class="sm">Settings page</span>')  # the summary line of a card that starts with a picture is its alt text
        # a picture loads only from this board or a loopback host: any other host stays a plain link and nothing is requested
        self.assertIn('<a href="https://example.com/far.png" target="_blank" rel="noopener">far</a>', dom)
        self.assertIn('<a href="https://example.net/blank.png" target="_blank" rel="noopener">https://example.net/blank.png</a>', dom)  # no alt text: the address is the label
        self.assertNotIn('<img src="https://', dom)
        self.assertIn('<img src="http://localhost:9/near.png" alt="near"', dom)
        # ** never reaches into an address (or an alt text), and bold still works around the links
        self.assertIn('<a href="https://x.example/y**.png" target="_blank" rel="noopener">a</a> and <b>b</b>, <a href="https://x.example/y**z" target="_blank" rel="noopener">c</a> and <b>d</b>, '
                      '<b><a href="https://x.example/e" target="_blank" rel="noopener">e</a></b>', dom)

    def test_card_picture_cannot_claim_a_decision_with_the_farmers_cookie(self):
        # a card whose picture is this board's own long-poll URL: opening the card makes the browser request it, cookie included
        with tempfile.TemporaryDirectory() as tmp:
            srv = sheepdog.make_server(os.path.join(tmp, "t.db"), "127.0.0.1", 0, TOKEN)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            url = "http://127.0.0.1:%d" % srv.server_address[1]
            db = srv.db
            go = [{"id": "go", "label": "Go"}]
            db.task_upsert({"key": "J1", "title": "gate one", "status": "review"})
            db.set_brief("J1", {"brief": "## Harvest?", "cwd": "/work/cards/j1", "options": go})
            db.decide("J1", {"action": "option", "option": "go"})  # answered while no waiter is parked: pending
            db.task_upsert({"key": "J2", "title": "gate two", "status": "review"})
            db.set_brief("J2", {"brief": "## Letter\n\n![evidence](%s/api/decisions/wait?cwd=%%2Fwork%%2Fcards&timeout=0)" % url, "cwd": "/work/cards/j2", "options": go})
            try:
                dom = subprocess.run([CHROME, "--headless=new", "--disable-gpu", "--virtual-time-budget=4000", "--user-data-dir=" + tmp + "/c",
                                      "--dump-dom", url + "/?token=" + TOKEN + "#J2"], capture_output=True, text=True, timeout=60).stdout  # signs in, then opens card J2
                self.assertRegex(dom, r'id="upd">Live')  # the board works on the cookie
                self.assertIn('<img src="%s/api/decisions/wait?cwd=%%2Fwork%%2Fcards&amp;timeout=0"' % url, dom)  # same origin: the picture is requested
                self.assertEqual(db.q1("SELECT status FROM decisions WHERE task_key='J1'")["status"], "pending")  # and claims nothing
            finally:
                srv.shutdown()
                srv.server_close()

    def test_answer_toast_says_the_answer_is_saved(self):
        # a card with a folder: the decision is stored for the session to pick up, so the board says so (the clipboard copy is only a backup and may fail)
        import re
        answer = ("setTimeout(()=>decide('S1',{action:'option',option:'merge'},'Approve and merge'),1500);setTimeout(()=>document.body.dataset.focus=document.activeElement.id,2300);"
                  "loop();\n</script></body></html>")
        dom = self.dom(hash="S1", mangle=lambda h: h.replace("loop();\n</script></body></html>", answer))
        self.assertNotIn("data-err", dom)
        box = dom[dom.index('<div id="ts"'):].split("<script>", 1)[0]  # the toast box in the page, not the script that draws it
        toasts = re.findall(r'<div class="to[^"]*" role="status">.*?<span>(.*?)</span>', box, re.S)
        self.assertEqual(len(toasts), 1, toasts)
        self.assertRegex(toasts[0], r"^Saved - the agent gets it when it next checks in(\. Copied as a backup)?$")  # no "Copy failed" error for a saved answer
        self.assertRegex(dom, r'id="rv-st" role="status"><span title="Approve and merge">Decided: Approve and merge</span> · \d\d:\d\d · sent, waiting for the agent</div>')
        self.assertIn('<div id="rv-opts"></div>', dom)  # once answered the buttons are gone, not greyed out, so the answer bar shrinks to its status line
        self.assertIn('data-focus="pc"', dom)  # and the focus they had moves to Close, still inside the dialog

    def test_css_colors_live_only_in_root_tokens(self):
        import re
        for name, src in (("page", sheepdog.PAGE), ("login", sheepdog.login_page()), ("architecture", None)):
            if src is None:
                tmp = tempfile.TemporaryDirectory()
                self.addCleanup(tmp.cleanup)
                db = sheepdog.DB(os.path.join(tmp.name, "arch.db"))
                self.addCleanup(db.close)  # cleanups run last-in first-out: the DB closes before its directory goes
                src = sheepdog.arch_page(db)
            full = "".join(re.findall(r"<style>(.*?)</style>", src, re.S))
            media = re.findall(r"@media\(prefers-color-scheme:dark\)\{:root:not\(\[data-theme=light\]\)\{([^{}]*)\}\}", full)
            dark = re.findall(r"\[data-theme=dark\]\{([^{}]*)\}", full)
            light = re.findall(r":root\{([^{}]*)\}", full)
            self.assertTrue(dark and light, name + ": light and dark blocks")
            toks = lambda b: set(re.findall(r"--([\w-]+):", b))
            self.assertEqual(toks(light[0]) - toks(dark[0]), set(), name + ": a light token missing from dark")
            self.assertEqual(toks(dark[0]), toks(light[0]), name + ": dark has extra tokens")
            if name == "login":  # the sign-in page has a palette of its own, with a System block that must equal the dark one
                self.assertEqual("".join(media[0].split()), "".join(dark[0].split()), name + ": the System block must equal the dark block")
            else:  # the board and the architecture page share base.css: the System choice is resolved by theme.js, so the dark palette is written once
                self.assertEqual((media, "prefers-color-scheme" in full), ([], False), name)
            css = re.sub(r"@media\(prefers-color-scheme:dark\)\{:root:not\(\[data-theme=light\]\)\{[^{}]*\}\}", "", full)
            css = re.sub(r"\[data-theme=dark\]\{[^{}]*\}", "", css)
            css = re.sub(r":root\{[^{}]*\}", "", css)  # the three theme blocks are the only place colors may live
            bodies = "".join(re.findall(r"\{([^{}]*)\}", css))  # declarations only, so #id selectors are not mistaken for colors
            self.assertEqual(re.findall(r"#[0-9A-Fa-f]{3,8}\b|rgba?\(", bodies), [], name)
            self.assertLess(src.index("localStorage.getItem('theme')"), src.index("<style>"), name + ": theme applied before first paint")
            root = light[0]
            used = set(re.findall(r"var\(--([\w-]+)\)", css))
            js_set = {"gc", "w"}  # set from the page's script (grid columns, dialog width)
            self.assertEqual({u for u in used - js_set if "--%s:" % u not in root and "--%s:" % u not in css}, set(), name + ": a var() with no token")
        self.assertIn("matchMedia('(prefers-color-scheme:dark)')", sheepdog.THEME_JS)  # System follows the browser, also when it changes while the page is open
        self.assertIn("m.onchange=f", sheepdog.THEME_JS)

    def test_the_theme_follows_the_browser_until_one_is_chosen(self):
        # headless Chrome is light; a stand-in for matchMedia says the browser is dark
        dark_browser = lambda page: page.replace("<script>(function(){var d=document.documentElement,m=matchMedia", "<script>window.matchMedia=q=>({matches:true});(function(){var d=document.documentElement,m=matchMedia")
        read = "const t=()=>document.documentElement.dataset.theme,b=document.getElementById('thm'),o={start:t(),cycle:[]};for(let i=0;i<3;i++){b.click();o.cycle.push([t(),localStorage.getItem('theme')])}return o"
        for browser, mangle, want in (("light", None, ["light", [["light", "light"], ["dark", "dark"], ["light", "system"]]]), ("dark", dark_browser, ["dark", [["light", "light"], ["dark", "dark"], ["dark", "system"]]])):
            r = self.run_js(read, delay=500, mangle=mangle)
            self.assertEqual([r["start"], r["cycle"]], want, browser)  # System is what the browser says, Light and Dark are what was chosen, and the choice is stored

    def test_body_classes_do_not_collide_with_utility_classes(self):
        # a class toggled on <body> that is also a standalone utility selector (e.g. `.mo{font:12px mono}`) restyles the whole page
        import re
        names = set(re.findall(r"document\.body\.classList\.(?:add|toggle|remove)\('([\w-]+)'", sheepdog.PAGE))
        self.assertIn("dlg-open", names)
        for n in names:
            self.assertIsNone(re.search(r"(?:^|[}{,;\s])\.%s\s*[{,]" % re.escape(n), sheepdog.PAGE, re.M), n)
        self.assertNotIn("classList.add('mo')", sheepdog.PAGE)

    def test_attention_chips_fit_a_phone_and_needs_you_shows_a_dot(self):
        def many_failures(url, cli):  # three-digit counts make the chip row as wide as it gets
            for i in range(120):
                urllib.request.urlopen(urllib.request.Request(url + "/api/hook", json.dumps({
                    "hook_event_name": "PostToolUseFailure", "session_id": "s", "cwd": "/x", "tool_name": "Bash",
                    "tool_input": {"command": "rg nothing %d" % i}, "error": "Exit code 1"}).encode(), {"Content-Type": "application/json"})).read()
        r = self.probe("""const a=d.getElementById('attn'),c=d.getElementById('at-needs'),g=c.querySelector('.g'),cs=w.getComputedStyle,clear='rgba(0, 0, 0, 0)';
            let b=g.parentElement;while(cs(b).backgroundColor===clear&&b.parentElement)b=b.parentElement;
            return{w:w.innerWidth,fit:a.scrollWidth<=a.clientWidth,chip:cs(c).backgroundColor,dot:cs(g).backgroundColor,behind:cs(b).backgroundColor,clear}""", seed=many_failures)
        self.assertEqual(r["w"], 400)  # a true phone width
        self.assertTrue(r["fit"])  # the chips wrap; none is cut off with no cue
        self.assertNotEqual(r["chip"], r["clear"])  # "N need you" is a filled chip, the loudest on the row
        self.assertNotEqual(r["dot"], r["behind"])  # and its dot can be seen on it (it was white on white)

    def test_header_of_a_named_board_fits_a_phone_like_the_plain_one(self):
        import re
        read = """const q=s=>d.querySelector(s),box=s=>q(s).getBoundingClientRect(),n=q('.brand span'),a=q('.brand a'),row=box('#attn').top;
            return{h:box('header').height,title:d.title,name:n.textContent,link:a&&a.getAttribute('href'),cut:n.scrollWidth>n.clientWidth,ell:[w.getComputedStyle(n).overflowX,w.getComputedStyle(n).textOverflow],wide:d.documentElement.scrollWidth>w.innerWidth,
                   first:[box('.brand').top<row,box('.lv').top<row,box('.hb').top<row],w:w.innerWidth}"""
        links = """const q=s=>d.querySelector(s),box=e=>e.getBoundingClientRect(),[all,out]=d.querySelectorAll('.hl a'),n=box(q('.brand span')),row=box(q('#attn')).top,a=box(all),o=box(out),at=(x,y)=>{const e=d.elementFromPoint(x,y);return e&&e.closest('a')};
            return{a:[a.height,a.top,a.bottom<=row,at(a.left+8,a.top+2)===all,at(a.left+8,a.bottom-2)===all],o:[o.height>=24,o.bottom<=row,at(o.left+8,o.bottom-2)===out],tap:[o.left>=a.right-0.5,!at(n.right-3,n.top+n.height/2)],text:[all.textContent,out.textContent],h:box(q('header')).height,wide:d.documentElement.scrollWidth>w.innerWidth}"""
        plain = self.probe(read)
        self.assertEqual((plain["w"], plain["name"], plain["link"], plain["cut"], plain["wide"], plain["first"]), (400, "sheepdog", None, False, False, [True] * 3))
        self.assertRegex(plain["title"], r"^(\(\d+\) )?sheepdog$")
        named = self.probe(read, board=dict(name="alpha", home_url="http://127.0.0.1:1/"))  # the frame is 400 px wide with a scrollbar: 385 px of page
        self.assertEqual((named["name"], named["link"], named["cut"], named["wide"], named["first"]), ("alpha", "http://127.0.0.1:1/", False, False, [True] * 3))
        self.assertRegex(named["title"], r"^(\(\d+\) )?alpha - sheepdog$")  # the script only adds the count in front of the title the server wrote
        self.assertEqual(named["h"], plain["h"])  # the name and the link under it fit the row: the header is no taller than the plain one
        long = self.probe(read, board=dict(name="x" * 64, home_url="http://127.0.0.1:1/"))
        self.assertEqual((long["cut"], long["ell"], long["wide"], long["first"], long["h"]), (True, ["hidden", "ellipsis"], False, [True] * 3, plain["h"]))  # a long name is cut with an ellipsis, it never pushes the buttons down
        # the links under the name: All boards is a 44 px tall tap target that grows into the room above it (the name) and not into the chips below, and the header stays as tall as it was
        # (named["h"] == plain["h"] above); Sign out sits beside it with a target of its own that does not reach the name, so a tap on the name cannot sign anyone out
        both = self.probe(links, board=dict(name="so-tay-vuon", home_url="http://127.0.0.1:1/"), empty=True, token="tok")  # a board that asks for a token has both links
        self.assertEqual(both["text"], ["All boards", "Sign out"])
        a, o = both["a"], both["o"]
        self.assertEqual((a[0], a[2], a[3], a[4]), (44, True, True, True))  # 44 px tall, ends where the chips begin, and both its top and its bottom edge are the link
        self.assertGreaterEqual(a[1], 0)  # and it does not leave the page
        self.assertEqual(o, [True, True, True])  # Sign out is at least 24 px tall, stops above the chips and is hit at its bottom edge
        self.assertEqual(both["tap"], [True, True])  # the two targets do not overlap, and a tap on the middle of the name is no link at all
        self.assertEqual((both["h"], both["wide"]), (plain["h"], False))  # with both links the header is still as tall as the plain one

    def phone_card(self):
        """seed for a card the way the farm posts them: a tall phone screenshot (400 x 800, served from loopback like the farm's), a checks table, the decision text last"""
        import http.server
        import struct
        import zlib
        chunk = lambda t, d: struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))
        png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 400, 800, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress((b"\0" + b"\x80\x80\x80" * 400) * 800)) + chunk(b"IEND", b"")

        class Pic(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.end_headers()
                self.wfile.write(png)
            log_message = lambda *a: None
        pics = http.server.HTTPServer(("127.0.0.1", 0), Pic)
        threading.Thread(target=pics.serve_forever, daemon=True).start()
        self.addCleanup(pics.server_close)
        self.addCleanup(pics.shutdown)

        def seed(url, cli):
            md = ("## Phone\n\n![Phone, 400 x 800](http://127.0.0.1:%d/phone.png)\n\n| Check | Result | Command | Notes |\n|---|---|---|---|\n"
                  "| Unit tests | pass | `npm test -- --run` | 212 tests |\n| Desktop layout | warn | `shot --width 1280 /recipes?q=basil` | 2 px overflow on the filter bar |\n\n"
                  "| Dependency | Installed | Required | Registry | Licence | Maintainer | Advisory | Published |\n|---|---|---|---|---|---|---|---|\n"
                  "| internationalisation | 19.2.1-beta.4 | 19.2.0-rc.1 | registry.npmjs.example | Apache-2.0 | maintainers@example.org | GHSA-0000-0000-0000 | 2026-10-17 |\n\n"
                  "Decision text, last.\n") % pics.server_address[1]
            cli("task", "P1", "--title", "Sheepdog board polish: attention chips and the review dialog", "--status", "review", "--waiting", "me", "--branch", "board-polish", "--worktree", "/p1")
            urllib.request.urlopen(urllib.request.Request(url + "/api/task/P1/brief", json.dumps({
                "brief": md, "cwd": "/p1", "options": [{"id": "a", "label": "Approve and merge", "hint": "Ships it", "primary": True}, {"id": "b", "label": "Ask for changes", "hint": "Fix it first"},
                                                       {"id": "c", "label": "Hold", "hint": "Wait for the design review"}]}).encode(), {"Content-Type": "application/json"})).read()
        return seed

    def test_review_dialog_fits_a_phone(self):
        r = self.probe("""const q=s=>d.querySelector(s),box=s=>q(s).getBoundingClientRect(),img=q('.md img'),[t1,t2]=d.querySelectorAll('.tw'),bad=[...d.querySelectorAll('.md img')].filter(i=>!i.complete||!i.naturalHeight).length;
            return{vh:w.innerHeight,img:[img.naturalHeight,img.clientHeight],imgLink:img.closest('a').href.slice(-9),bad,tw:[t1.clientWidth,t1.scrollWidth],wide:[t2.clientWidth,t2.scrollWidth],cue:w.getComputedStyle(t2).backgroundImage,
                   head:box('.ph').height,actions:box('#pdb').height,kh:w.getComputedStyle(q('.kh')).display}""", hash="P1", seed=self.phone_card())
        self.assertEqual((r["bad"], r["img"][0]), (0, 800))  # the picture loaded at its real size
        self.assertLessEqual(r["img"][1], 320)  # but takes at most a screen third, so the decision text is not buried
        self.assertEqual(r["imgLink"], "phone.png")  # and still opens at full size
        self.assertLessEqual(r["tw"][1], r["tw"][0])  # a four-column checks table fits the box (it used to be forced to 480 px)
        self.assertGreater(r["wide"][1], r["wide"][0])  # one that cannot fit scrolls sideways ...
        self.assertEqual(r["cue"].count("linear-gradient"), 2)  # ... with a scroll shadow that says so
        self.assertLess(r["head"], 0.13 * r["vh"])  # the header (a two-line title, branch and worktree) was 17% of the phone
        self.assertLess(r["actions"], 0.2 * r["vh"])  # the stack of three answers and Reply was 30%
        self.assertEqual(r["kh"], "none")  # no keyboard hints on a phone

    def test_phone_titles_and_hints_wrap_whole(self):
        two = "Sheepdog board polish: attention chips and the review dialog"  # 60 characters: two lines at 400 px
        three = two + " and the sign-in page and everything else the farmer reported"  # more lines, and every one of them is shown
        hint2, hint3 = "Merge into main and restart the service", "Send it back with comments for the agent to fix first, then ask the tester to look at the phone layout again"

        def seed(url, cli):
            cli("task", "L1", "--title", two, "--status", "review", "--waiting", "me")
            cli("task", "L5", "--title", "A short title", "--status", "review", "--waiting", "me", "--next", "Check the phone layout, then the desktop one, and come back with a list of every nit you can find in the review dialog")
            cli("task", "L2", "--title", three, "--status", "review", "--waiting", "me")
            cli("task", "L3", "--title", two, "--status", "done")
            cli("task", "L4", "--title", three, "--status", "done", "--mr", "https://git.example.com/a/b/-/merge_requests/41")
            md = os.path.join(os.path.dirname(os.path.abspath(__file__)), "README.md")  # any markdown will do
            cli("brief", "L1", "--file", md, "--option", "a|Approve and merge|" + hint2, "--option", "b|Ask for changes|" + hint3, "--cwd", "/l1")
        r = self.probe("""const q=s=>d.querySelector(s),cs=e=>w.getComputedStyle(e),lines=e=>Math.round(e.getBoundingClientRect().height/parseFloat(cs(e).lineHeight)),cut=e=>e.scrollHeight>e.clientHeight+1,
            read=e=>[lines(e),cut(e),cs(e).display,cs(e).whiteSpace],o={w:w.innerWidth};
            o.need=['L1','L2'].map(k=>read(q('#n-'+k+' .tt')));o.line=read(q('#n-L5 .sm'));
            w.setTab('board');o.card=['L1','L2'].map(k=>read(q('#t-'+k+' .ttl')));
            w.setTab('today');o.done=['L3','L4'].map(k=>read(q('#d-'+k+' .t1')));o.agent=cs(q('.ag .t1')||d.body).whiteSpace;  // an agent's name stays on one line
            w.openPanel('L1');o.hint=[...d.querySelectorAll('#rv-opts .ob small')].map(read);return o""", seed=seed)
        self.assertEqual(r["w"], 400)
        block, whole = lambda n: [n, False, "block", "normal"], lambda lines: lines[0] >= 3 and lines[1:] == [False, "block", "normal"]
        self.assertEqual(r["need"][0], block(2))  # Needs you: a title that needs two lines shows both
        self.assertTrue(whole(r["need"][1]), r["need"])  # and a longer one shows all of its lines
        self.assertTrue(whole(r["line"]), r["line"])  # the line under the title (a long next step) wraps too, it was cut after one
        self.assertEqual(r["card"][0][1:], [False, "block", "normal"])  # a card on the board
        self.assertTrue(whole(r["card"][1]), r["card"])
        self.assertEqual(r["done"][0], block(2))  # Finished
        self.assertTrue(whole(r["done"][1]), r["done"])
        self.assertEqual(r["hint"][0], block(2))  # an option's hint wraps whole ...
        self.assertTrue(whole(r["hint"][1]), r["hint"])  # ... also a long one (it was cut after two lines)
        self.assertEqual(r["agent"], "nowrap")

    def test_the_header_keeps_the_search_and_the_buttons_together_below_1250_px(self):
        # below 1250 px the chips take a row of their own (the toolbar used to lose its last button to the second row, alone)
        read = """const b=s=>{const r=d.querySelector(s).getBoundingClientRect();return{top:r.top,mid:r.top+r.height/2,bottom:r.bottom}},o={w:w.innerWidth,brand:b('.brand'),attn:b('#attn'),srch:b('.srch'),lv:b('.lv'),hb:b('.hb')};
            o.together=[o.lv.mid,o.hb.mid].map(m=>Math.abs(m-o.srch.mid)<3);o.chipsBelow=o.attn.top>=o.srch.bottom;o.chipsBeside=Math.abs(o.attn.mid-o.brand.mid)<12;o.wide=d.documentElement.scrollWidth>w.innerWidth;return o"""
        for width in (1240, 1180, 1100):
            r = self.probe(read, w=width, h=700)
            self.assertEqual((r["together"], r["chipsBelow"], r["wide"]), ([True, True], True, False), width)  # search, status and buttons on one row, the chips under them
        r = self.probe(read, w=1300, h=700)
        self.assertEqual((r["together"], r["chipsBeside"], r["wide"]), ([True, True], True, False))  # wide enough: everything on one row, as before

    def test_the_shortcut_keys_end_where_their_words_begin(self):
        r = self.probe("""w.help();const g=d.querySelector('.kg'),cells=[...g.children],o={ends:[],gaps:[]};
            for(let i=0;i<cells.length;i+=2){const ks=cells[i].querySelectorAll('kbd'),last=ks[ks.length-1].getBoundingClientRect(),word=cells[i+1].getBoundingClientRect();o.ends.push(Math.round(last.right*10)/10);o.gaps.push(Math.round((word.left-last.right)*10)/10)}
            o.rows=cells.length/2;return o""", w=1280, h=900)
        self.assertGreater(r["rows"], 10)
        self.assertEqual(len(set(r["ends"])), 1, r["ends"])  # the key chips line up on their right edge ...
        self.assertEqual(len(set(r["gaps"])), 1, r["gaps"])  # ... and every one of them is the same distance from its words

    def test_a_card_waiting_for_a_reply_has_one_reply_control(self):
        r = self.probe("""w.openPanel('S1');const o={},btns=()=>[...d.querySelectorAll('#pdb button')].filter(b=>/reply/i.test(b.textContent)).map(b=>b.id);
            o.closed=btns();d.getElementById('rv-rb').click();o.open=[btns(),!!d.getElementById('rv-rb'),d.activeElement.id];
            d.getElementById('rv-rx').click();o.cancelled=[btns(),d.activeElement.id];return o""")
        self.assertEqual(r["closed"], ["rv-rb"])  # a card with options offers Reply ...
        self.assertEqual(r["open"], [["rv-rs"], False, "rv-rt"])  # ... and once the reply box is open it has Send reply, not a second Reply, with the cursor in the box
        self.assertEqual(r["cancelled"], [["rv-rb"], "rv-rb"])  # Cancel brings Reply back and the focus with it

    def test_an_empty_board_says_something_a_farmer_understands(self):
        read = """const e=d.getElementById('fr0');w.setTab('board');return{hidden:e.hidden,shown:e.getBoundingClientRect().height>0,text:e.innerText.trim(),developer:e.querySelectorAll('code,h3').length}"""
        self.assertEqual(self.probe(read, empty=True), {"hidden": False, "shown": True, "text": "Nothing yet. Cards from the farm appear here.", "developer": 0})
        self.assertTrue(self.probe(read)["hidden"])  # with cards on the board it is not there

    def test_decision_line_says_sent_until_the_agent_acknowledges(self):
        long_reply = "".join(chr(97 + i % 26) for i in range(100))

        def decisions(url, cli):
            call = lambda method, path, body=None: json.loads(urllib.request.urlopen(urllib.request.Request(
                url + path, json.dumps(body).encode() if body else None, {"Content-Type": "application/json"}, method=method)).read())
            for k, answer in (("D1", {"action": "reply", "text": long_reply}), ("D2", {"action": "option", "option": "go"}), ("D3", {"action": "option", "option": "go"})):
                cli("task", k, "--title", "card " + k, "--status", "review", "--waiting", "me")
                call("POST", "/api/task/%s/brief" % k, {"brief": "## Go?", "cwd": "/" + k, "options": [{"id": "go", "label": "Go"}]})
                got = call("POST", "/api/task/%s/decision" % k, answer)["decision"]
            call("GET", "/api/decisions/wait?cwd=/D2&timeout=0")  # D2 was handed to an agent ...
            call("GET", "/api/decisions/wait?cwd=/D3&timeout=0")
            call("POST", "/api/decision/%d/done" % got["id"], {})  # ... and D3's agent said so (the last decision made is D3's)
        r = self.probe("""const o={};for(const k of['D1','D2','D3']){w.openPanel(k);const e=d.getElementById('rv-st');o[k]=[e.textContent,e.firstChild.title]}return o""", seed=decisions)
        tail = lambda k: r[k][0].split(" · ", 2)[2]
        self.assertEqual((tail("D1"), tail("D2"), tail("D3")), ("sent, waiting for the agent", "sent, the agent has it", "Done"))  # "Done" only once acknowledged
        self.assertEqual(r["D1"][0].split(" · ")[0], "Decided: Reply - " + long_reply[:80 - len("Reply - ")] + "…")  # a long reply is cut with an ellipsis ...
        self.assertEqual(r["D1"][1], "Reply - " + long_reply)  # ... and whole in the tooltip

    def test_desktop_layout_nits(self):
        def seed(url, cli):
            cli("task", "planning-107", "--title", "Backlog grooming for the next sprint", "--status", "review", "--waiting", "me")  # a long key, and it needs the farmer
            cli("agent", "daemon-1", "--name", "Nightly dependency audit", "--status", "running")  # an agent with no task has no key chip
        r = self.probe("""const q=s=>d.querySelector(s),box=e=>(typeof e=='string'?q(e):e).getBoundingClientRect(),cs=e=>w.getComputedStyle(typeof e=='string'?q(e):e),row=q('#a-daemon-1'),cl=q('.cl'),card=q('.cd'),inp=q('#q');
            card.focus();const ring=card.matches(':focus-visible')?parseFloat(cs(card).outlineWidth)+parseFloat(cs(card).outlineOffset):-1;
            inp.focus();inp.value='pla';inp.dispatchEvent(new w.Event('input'));
            const cut=[...d.querySelectorAll('#res .k')].filter(k=>k.scrollWidth>k.clientWidth).length,keys=d.querySelectorAll('#res .k').length;
            const clipped=[...d.querySelectorAll('.cd .top .bg')].filter(c=>box(c).right>box(c.closest('.cd')).right+0.5).length;
            const o={kids:row.children.length,titleAt:Math.round(box(row.querySelector('.col2')).left-box(row).left),titleW:Math.round(box(row.querySelector('.col2')).width),gap:box('#sbt').left-box('#s-needs').right,ring,pad:parseFloat(cs(cl).paddingLeft),cut,keys,clipped,
                     busy:[cs('#s-needs').borderTopColor===cs('#s-run').borderTopColor,cs('#s-needs .g').display]};
            w.eval("for(const k in tasks)tasks[k].needs_you=false;render()");  // nothing waits on the farmer any more (this redraws the panels)
            o.calm=[cs('#s-needs').borderTopColor===cs('#s-run').borderTopColor,cs('#s-needs .g').display];return o""", seed=seed, w=1280, h=900)
        self.assertEqual(r["kids"], 3)  # no empty placeholder cell ...
        self.assertLessEqual(r["titleAt"], 48)  # ... so the title starts next to the dot (it started 88 px in)
        self.assertGreater(r["titleW"], 120)  # and gets the width the key chip would have had
        self.assertGreaterEqual(r["gap"], 0)  # the sidebar toggle does not sit on the Needs you panel
        self.assertGreaterEqual(r["pad"], r["ring"])  # the card's focus ring fits inside the scrolling column that clips it
        self.assertGreater(r["ring"], 0)
        self.assertEqual((r["cut"], r["keys"] > 0), (0, True))  # search results show whole task keys
        self.assertEqual(r["clipped"], 0)  # a card's "Needs you" badge wraps under a long key instead of being cut
        self.assertEqual(r["busy"], [False, "block"])  # with tasks waiting, Needs you keeps its accent border and its dot ...
        self.assertEqual(r["calm"], [True, "none"])  # ... and with none it looks like any other panel

    def test_failed_today_counts_what_the_panel_lists(self):
        read = """const t=s=>d.querySelector(s);return{chip:t('#at-failing').textContent,off:t('#at-failing').disabled,badge:t('#fc').textContent,rows:d.querySelectorAll('#b-fail .rw').length,
            panel:t('#b-fail').textContent.slice(0,19),cards:[...d.querySelectorAll('.cd .bg.bad')].map(x=>x.textContent).join()}"""

        def scrolled_out(url, cli):  # more events than the page keeps (100) arrive after the failures
            for i in range(110):
                urllib.request.urlopen(urllib.request.Request(url + "/api/hook", json.dumps({
                    "hook_event_name": "PostToolUse", "session_id": "s", "cwd": "/x", "tool_name": "Bash", "tool_input": {"command": "ls %d" % i}}).encode(), {"Content-Type": "application/json"})).read()
        r = self.probe(read, seed=scrolled_out)
        self.assertEqual(r, {"chip": "0 failed today", "off": True, "badge": "0", "rows": 0, "panel": "No failures today.", "cards": ""})  # the page does not claim failures it cannot list
        r = self.probe(read)  # the two failed commands of the seed (one on an active task, one on a done task) are in the list
        self.assertEqual((r["chip"], r["badge"], r["rows"], r["cards"]), ("2 failed today", "2", 2, "1 failed"))

    def test_board_page_names_no_vendor(self):
        self.assertNotIn("Claude", sheepdog.PAGE)  # "Sent to Claude", "Reply to Claude": the board serves any agent

    def test_catches_const_reassign(self):  # proves the smoke test has teeth
        with self.assertRaises(AssertionError):
            self.check(self.dom(lambda h: h.replace("let F={}", "const F={}")))


if __name__ == "__main__":
    unittest.main()
