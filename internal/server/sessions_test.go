package server_test

import (
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"io"
	"net"
	"net/http"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/DalatHappyFarm/sheepdog/internal/server"
	"github.com/DalatHappyFarm/sheepdog/internal/store"
)

var hex64 = regexp.MustCompile(`^[0-9a-f]{64}$`)

// keyed is what a board whose main token is tok stores of a session: the HMAC-SHA256 of it under the token.
func keyed(tok, session string) string {
	m := hmac.New(sha256.New, []byte(tok))
	m.Write([]byte(session))
	return hex.EncodeToString(m.Sum(nil))
}

// call sends one request with the credential of the test's choice (a Bearer value, or none) and returns the status, the JSON answer (nil when it is not an object) and the headers.
func (b *board) call(t *testing.T, method, path, bearer, body string) (int, map[string]any, http.Header) {
	t.Helper()
	hdr := map[string]string{}
	if bearer != "" {
		hdr["Authorization"] = "Bearer " + bearer
	}
	st, text, h := b.ask(method, path, b.ts.Listener.Addr().String(), body, hdr)
	var out map[string]any
	_ = json.Unmarshal([]byte(text), &out)
	return st, out, h
}

// ticket asks for one with the main token.
func (b *board) ticket(t *testing.T) string {
	t.Helper()
	st, out, _ := b.call(t, "POST", "/api/tickets", b.tok, "")
	if st != 200 {
		t.Fatalf("a ticket: %d %v", st, out)
	}
	return out["ticket"].(string)
}

// session signs in the way a browser does, with a ticket.
func (b *board) session(t *testing.T) string {
	t.Helper()
	st, out, _ := b.call(t, "POST", "/api/session", "", `{"ticket":"`+b.ticket(t)+`"}`)
	if st != 200 {
		t.Fatalf("a session: %d %v", st, out)
	}
	return out["session"].(string)
}

func TestTicketsComeFromTheMainTokenAndAreUsedOnce(t *testing.T) {
	b := startBoard(t, "tok-1", server.Board{})
	for _, body := range []string{"", "{}"} { // an empty body or {}
		st, out, _ := b.call(t, "POST", "/api/tickets", b.tok, body)
		if tk, _ := out["ticket"].(string); st != 200 || !hex64.MatchString(tk) || out["expires_in"] != 60.0 {
			t.Errorf("a ticket for body %q: %d %v", body, st, out)
		}
	}
	sess := b.session(t)
	for name, bearer := range map[string]string{"no credential": "", "a wrong token": "nope", "a browser session": sess} {
		if st, _, _ := b.call(t, "POST", "/api/tickets", bearer, ""); st != 401 {
			t.Errorf("tickets with %s: %d, want 401 (the main token only)", name, st)
		}
	}
	tk := b.ticket(t)
	body := `{"ticket":"` + tk + `"}`
	if st, out, _ := b.call(t, "POST", "/api/session", "", body); st != 200 || !hex64.MatchString(out["session"].(string)) {
		t.Fatalf("exchange: %d %v", st, out)
	}
	if st, out, _ := b.call(t, "POST", "/api/session", "", body); st != 401 || out["error"] == nil {
		t.Errorf("a ticket is good once: %d %v", st, out)
	}
	// a ticket of another board, or one the board never made, is unknown
	other := startBoard(t, "tok-2", server.Board{})
	if st, _, _ := b.call(t, "POST", "/api/session", "", `{"ticket":"`+other.ticket(t)+`"}`); st != 401 {
		t.Errorf("another board's ticket: %d", st)
	}
	// a ticket expires, and the oldest of a thousand goes
	b.srv.TicketTTL = 100 * time.Millisecond
	old := b.ticket(t)
	time.Sleep(250 * time.Millisecond)
	if st, _, _ := b.call(t, "POST", "/api/session", "", `{"ticket":"`+old+`"}`); st != 401 {
		t.Errorf("an expired ticket: %d", st)
	}
	b.srv.TicketTTL = time.Minute
	first := b.ticket(t)
	for i := 0; i < 1000; i++ { // one more than the board keeps: the first is dropped, the next 999 stay
		b.ticket(t)
	}
	if st, _, _ := b.call(t, "POST", "/api/session", "", `{"ticket":"`+first+`"}`); st != 401 {
		t.Errorf("the oldest of 1001 tickets is still good: %d", st)
	}
}

func TestSessionRouteTakesATicketOrTheToken(t *testing.T) {
	b := startBoard(t, "tok-1", server.Board{})
	for name, body := range map[string]string{"a token": `{"token":"tok-1"}`, "a ticket": `{"ticket":"` + b.ticket(t) + `"}`} {
		st, out, _ := b.call(t, "POST", "/api/session", "", body)
		if s, _ := out["session"].(string); st != 200 || !hex64.MatchString(s) || out["expires_in"] != 720*3600.0 {
			t.Errorf("%s: %d %v", name, st, out)
		}
	}
	// not one of the two shapes: 400, and it does not count against the throttle
	for name, body := range map[string]string{"nothing": "", "an empty object": "{}", "both": `{"ticket":"a","token":"b"}`, "a number": `{"ticket":5}`, "another key": `{"password":"x"}`,
		"an array": `["x"]`, "a string": `"x"`, "bad JSON": `{"token":`, "null": `{"token":null}`} {
		if st, out, _ := b.call(t, "POST", "/api/session", "", body); st != 400 || out["error"] == nil {
			t.Errorf("%s: %d %v, want 400", name, st, out)
		}
	}
	if st, _, _ := b.call(t, "POST", "/api/session", "", `{"token":"`+strings.Repeat("x", 5000)+`"}`); st != 413 {
		t.Errorf("a body over 4096 bytes: %d, want 413", st)
	}
	// a wrong ticket is a 401 and never counts: nothing to guess in 256 random bits used once
	for i := 0; i < 9; i++ {
		if st, out, _ := b.call(t, "POST", "/api/session", "", `{"ticket":"`+strings.Repeat("0", 64)+`"}`); st != 401 || out["error"] == nil {
			t.Fatalf("wrong ticket %d: %d %v", i+1, st, out)
		}
	}
	// a wrong token is a 401, five a minute, then 429 with Retry-After, and the right token is refused too while throttled
	for i := 0; i < 5; i++ {
		if st, out, _ := b.call(t, "POST", "/api/session", "", `{"token":"wrong"}`); st != 401 || out["error"] == nil {
			t.Fatalf("wrong token %d: %d %v", i+1, st, out)
		}
	}
	for _, body := range []string{`{"token":"wrong"}`, `{"token":"tok-1"}`} {
		if st, _, h := b.call(t, "POST", "/api/session", "", body); st != 429 || h.Get("Retry-After") != "60" {
			t.Errorf("throttled: %d retry-after %q", st, h.Get("Retry-After"))
		}
	}
	// a ticket is neither counted nor held back, throttled or not; a body that is not a guess is a 400
	if st, _, _ := b.call(t, "POST", "/api/session", "", `{"ticket":"`+b.ticket(t)+`"}`); st != 200 {
		t.Errorf("a good ticket while the token is throttled: %d, want 200", st)
	}
	if st, _, _ := b.call(t, "POST", "/api/session", "", `{"ticket":"`+strings.Repeat("0", 64)+`"}`); st != 401 {
		t.Errorf("a wrong ticket while the token is throttled: %d, want 401", st)
	}
	if st, _, _ := b.call(t, "POST", "/api/session", "", `{}`); st != 400 {
		t.Errorf("an empty object while throttled: %d, want 400", st)
	}
	// the main token is the only token: the hook-only one is not a way in
	hook := "tok-hook-only"
	db, err := store.Open(filepath.Join(t.TempDir(), "h.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(db.Close)
	tok := "tok-main"
	srv := server.New(db, &tok, server.Board{})
	srv.HookToken = &hook
	h := startServer(t, srv)
	if st, _, _ := h.call(t, "POST", "/api/session", "", `{"token":"`+hook+`"}`); st != 401 {
		t.Errorf("the hook-only token signs in: %d", st)
	}
}

func TestASessionWorksOnTheRoutesThePageUsesAndNoOthers(t *testing.T) {
	b := startBoard(t, "tok-1", server.Board{})
	sess := b.session(t)
	b.call(t, "POST", "/api/task", b.tok, `{"key":"T1","title":"x"}`)
	b.call(t, "POST", "/api/task/T1/brief", b.tok, `{"brief":"ok?","cwd":"/work/t1","options":[{"id":"go","label":"Go"}]}`) // the brief is the agent's: the main token
	for _, c := range []struct {
		method, path, body string
	}{ // what the page calls
		{"GET", "/api/state", ""}, {"GET", "/api/standup?off=0", ""}, {"GET", "/api/task/T1/events", ""}, {"POST", "/api/task", `{"key":"T1","title":"y"}`},
		{"POST", "/api/task/T1/decision", `{"action":"option","option":"go"}`}, {"POST", "/api/archive", `{"key":"T1"}`},
	} {
		for who, bearer := range map[string]string{"the main token": b.tok, "a session": sess} {
			if st, _, _ := b.call(t, c.method, c.path, bearer, c.body); st != 200 {
				t.Errorf("%s %s with %s: %d, want 200", c.method, c.path, who, st)
			}
		}
	}
	// every other route takes the main token (and the hook route the hook token): a session is refused, before the route looks at the body
	for _, c := range []struct {
		method, path, body string
	}{
		{"GET", "/api/decisions/wait?cwd=/work&timeout=0", ""}, {"POST", "/api/hook", `{"hook_event_name":"Stop"}`}, {"POST", "/api/task/T1/brief", `{"brief":"ok?"}`},
		{"POST", "/api/decision/1/done", ""}, {"POST", "/api/agent", `{"id":"a1"}`}, {"POST", "/api/tickets", ""}, {"GET", "/api/nowhere", ""}, {"POST", "/api/sessions/revoke", ""},
	} {
		if st, _, _ := b.call(t, c.method, c.path, sess, c.body); st != 401 {
			t.Errorf("%s %s with a session: %d, want 401", c.method, c.path, st)
		}
		if st, _, _ := b.call(t, c.method, c.path, b.tok, c.body); st == 401 {
			t.Errorf("%s %s with the main token: 401", c.method, c.path)
		}
	}
	if st, _, _ := b.call(t, "GET", "/api/state", sess, ""); st != 401 {
		t.Errorf("a session after the revoke above: %d, want 401", st)
	}
	sess = b.session(t)
	// a session is not the main token and not a made-up value
	for _, bearer := range []string{"", "nope", strings.Repeat("0", 64)} {
		if st, _, _ := b.call(t, "GET", "/api/state", bearer, ""); st != 401 {
			t.Errorf("state with %q: %d, want 401", bearer, st)
		}
	}
	// the word Bearer in any case, like the main token
	if st, _, _ := b.ask("GET", "/api/state", b.ts.Listener.Addr().String(), "", map[string]string{"Authorization": "bearer " + sess}); st != 200 {
		t.Errorf("lower-case bearer: %d", st)
	}
	if st, _, _ := b.call(t, "POST", "/api/logout", sess, ""); st != 200 { // a session ends itself
		t.Errorf("logout with a session: %d", st)
	}
	if st, _, _ := b.call(t, "GET", "/api/state", sess, ""); st != 401 {
		t.Errorf("a session after its logout: %d, want 401", st)
	}
}

// A UserPromptSubmit with a cwd claims the pending decisions of that folder (the reason `wait` refuses sessions): only the main token may send it.
func TestASessionCannotClaimADecisionThroughTheHookRoute(t *testing.T) {
	b := startBoard(t, "tok-1", server.Board{})
	sess := b.session(t)
	b.call(t, "POST", "/api/task", b.tok, `{"key":"T1","title":"x"}`)
	b.call(t, "POST", "/api/task/T1/brief", b.tok, `{"brief":"ok?","cwd":"/work/t1","options":[{"id":"go","label":"Go"}]}`)
	if st, _, _ := b.call(t, "POST", "/api/task/T1/decision", sess, `{"action":"option","option":"go"}`); st != 200 { // the farmer answers on the page
		t.Fatalf("decision with a session: %d", st)
	}
	prompt := `{"hook_event_name":"UserPromptSubmit","session_id":"s1","cwd":"/work/t1","prompt":"next"}`
	if st, _, _ := b.call(t, "POST", "/api/hook", sess, prompt); st != 401 {
		t.Errorf("a prompt hook with a session: %d, want 401", st)
	}
	if rows := b.db.Q("SELECT status FROM decisions"); len(rows) != 1 || rows[0]["status"] != "pending" {
		t.Errorf("a session claimed a decision: %v", rows)
	}
	if rows := b.db.Q("SELECT id FROM events WHERE kind='UserPromptSubmit'"); len(rows) != 0 {
		t.Errorf("a refused hook was stored: %v", rows)
	}
	if st, got, _ := b.ask("POST", "/api/hook", b.ts.Listener.Addr().String(), prompt, b.bearer()); st != 200 || !strings.Contains(got, "Go") { // the main token's prompt gets it
		t.Errorf("the main token's prompt: %d %q", st, got)
	}
	if rows := b.db.Q("SELECT status FROM decisions"); len(rows) != 1 || rows[0]["status"] != "delivered" {
		t.Errorf("the decision after the main token's prompt: %v", rows)
	}
}

func TestLogoutEndsOneSessionAndRevokeEndsThemAll(t *testing.T) {
	b := startBoard(t, "tok-1", server.Board{})
	a, c := b.session(t), b.session(t)
	state := func(sess string) int { st, _, _ := b.call(t, "GET", "/api/state", sess, ""); return st }
	if st, out, _ := b.call(t, "POST", "/api/logout", a, ""); st != 200 || len(out) != 0 || out == nil {
		t.Errorf("logout: %d %v, want 200 {}", st, out)
	}
	if state(a) != 401 || state(c) != 200 {
		t.Error("logging out must end that session only")
	}
	if st, _, _ := b.call(t, "POST", "/api/logout", a, ""); st != 401 {
		t.Errorf("logging out twice: %d, want 401", st)
	}
	if st, _, _ := b.call(t, "POST", "/api/logout", "", ""); st != 401 {
		t.Errorf("logout with no credential: %d, want 401", st)
	}
	if st, out, _ := b.call(t, "POST", "/api/logout", b.tok, ""); st != 200 || state(c) != 200 || out == nil { // the main token has no session to end
		t.Errorf("logout with the main token: %d %v", st, out)
	}
	if st, out, _ := b.call(t, "POST", "/api/sessions/revoke", b.tok, "{}"); st != 200 || out["revoked"] != 1.0 {
		t.Errorf("revoke: %d %v, want 1 revoked", st, out)
	}
	if state(c) != 401 || state(b.tok) != 200 {
		t.Error("revoke must end every session and leave the main token alone")
	}
	if _, out, _ := b.call(t, "POST", "/api/sessions/revoke", b.tok, ""); out["revoked"] != 0.0 {
		t.Errorf("a second revoke: %v", out)
	}
	if rows := b.db.Q("SELECT * FROM sessions"); len(rows) != 0 {
		t.Errorf("%d sessions left", len(rows))
	}
}

func TestSessionsAreStoredKeyedAndEndWhenIdle(t *testing.T) {
	b := startBoard(t, "tok-1", server.Board{})
	sess := b.session(t)
	rows := b.db.Q("SELECT hash FROM sessions")
	plain := sha256.Sum256([]byte(sess))
	if len(rows) != 1 || rows[0]["hash"] != keyed("tok-1", sess) || rows[0]["hash"] == hex.EncodeToString(plain[:]) {
		t.Fatalf("stored %v, want the HMAC-SHA256 of the session under the main token, and not its plain SHA-256", rows)
	}
	if dump := strings.Join(func() (all []string) {
		for _, r := range b.db.Q("SELECT * FROM sessions") {
			all = append(all, r["hash"].(string))
		}
		return
	}(), " "); strings.Contains(dump, sess) {
		t.Error("the session itself is in the database")
	}
	// idle for longer than the idle time (the default is 720 h): refused and deleted when met
	idle := int64(720 * 3600)
	b.db.X("UPDATE sessions SET last_used=?", time.Now().Unix()-idle+30)
	if st, _, _ := b.call(t, "GET", "/api/state", sess, ""); st != 200 {
		t.Errorf("idle for just under the idle time: %d", st)
	}
	b.db.X("UPDATE sessions SET last_used=?", time.Now().Unix()-idle-30)
	if st, _, _ := b.call(t, "GET", "/api/state", sess, ""); st != 401 {
		t.Errorf("idle for just over the idle time: %d, want 401", st)
	}
	if rows := b.db.Q("SELECT * FROM sessions"); len(rows) != 0 {
		t.Errorf("the expired session was kept: %v", rows)
	}
	// the idle time is a setting, and a session in use does not run out
	short := startBoard(t, "tok-1", server.Board{SessionIdle: "90m"})
	if _, out, _ := short.call(t, "POST", "/api/session", "", `{"token":"tok-1"}`); out["expires_in"] != 5400.0 {
		t.Errorf("expires_in of a board with --session-idle 90m: %v", out["expires_in"])
	}
	// a use refreshes the last-use time, at most once a minute
	s2 := short.session(t)
	n := time.Now().Unix()
	short.db.X("UPDATE sessions SET last_used=?", n-3000)
	short.call(t, "GET", "/api/state", s2, "")
	if rows := short.db.Q("SELECT last_used FROM sessions WHERE hash=?", keyed("tok-1", s2)); rows[0]["last_used"].(int64) < n {
		t.Errorf("a use did not refresh the session: %v", rows)
	}
}

func TestANewMainTokenSignsEveryBrowserOut(t *testing.T) {
	db, err := store.Open(filepath.Join(t.TempDir(), "r.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(db.Close)
	tokA, tokB := "tok-a", "tok-b"
	a := startServer(t, server.New(db, &tokA, server.Board{}))
	sess := a.session(t)
	state := func(b *board, bearer string) int {
		st, _, _ := b.call(t, "GET", "/api/state", bearer, "")
		return st
	}
	if got := state(a, sess); got != 200 {
		t.Fatalf("a new session: %d", got)
	}
	if got := state(startServer(t, server.New(db, &tokA, server.Board{})), sess); got != 200 { // a restart with the same token keeps the browsers signed in
		t.Errorf("the same token after a restart: %d, want 200", got)
	}
	b := startServer(t, server.New(db, &tokB, server.Board{})) // a restart with a rotated token
	if got := state(b, sess); got != 401 {
		t.Errorf("a session of the old token: %d, want 401", got)
	}
	if got := state(b, b.session(t)); got != 200 {
		t.Errorf("a session made with the new token: %d, want 200", got)
	}
	// a copy of the database holds no session that works: what it stores is not a credential, on either board
	for _, row := range db.Q("SELECT hash FROM sessions") {
		for _, bd := range []*board{a, b} {
			if got := state(bd, row["hash"].(string)); got != 401 {
				t.Errorf("a stored hash used as a session: %d, want 401", got)
			}
		}
	}
}

func TestASessionEndsAtItsLifetimeHoweverBusy(t *testing.T) {
	b := startBoard(t, "tok-1", server.Board{SessionMax: "2h"})
	sess := b.session(t)
	const life = 2 * 3600
	b.db.X("UPDATE sessions SET created_at=?", time.Now().Unix()-life+30) // last_used is now: the session is in use all the time
	if st, _, _ := b.call(t, "GET", "/api/state", sess, ""); st != 200 {
		t.Errorf("30 s short of the lifetime: %d, want 200", st)
	}
	b.db.X("UPDATE sessions SET created_at=?", time.Now().Unix()-life-30)
	if st, _, _ := b.call(t, "GET", "/api/state", sess, ""); st != 401 {
		t.Errorf("30 s past the lifetime, though used a moment ago: %d, want 401", st)
	}
	if rows := b.db.Q("SELECT * FROM sessions"); len(rows) != 0 {
		t.Errorf("the session past its lifetime was kept: %v", rows)
	}
	// a new session clears away those past their lifetime
	old := b.session(t)
	b.db.X("UPDATE sessions SET created_at=?", time.Now().Unix()-life-30)
	fresh := b.session(t)
	if rows := b.db.Q("SELECT hash FROM sessions"); len(rows) != 1 || rows[0]["hash"] != keyed("tok-1", fresh) {
		t.Errorf("after a new session: %v, want only the new one (the old one %s...)", rows, old[:4])
	}
	// the default is 720 h, and what an unused session has left is the smaller of the idle time and the lifetime
	for _, c := range []struct {
		idle, max string
		want      float64
	}{{"", "", 720 * 3600}, {"90m", "", 5400}, {"", "90m", 5400}, {"1h", "2h", 3600}, {"2h", "1h", 3600}, {"5s", "5s", 5}} {
		sb := startBoard(t, "tok-1", server.Board{SessionIdle: c.idle, SessionMax: c.max})
		if _, out, _ := sb.call(t, "POST", "/api/session", "", `{"token":"tok-1"}`); out["expires_in"] != c.want {
			t.Errorf("expires_in with idle %q and max %q: %v, want %v", c.idle, c.max, out["expires_in"], c.want)
		}
	}
}

func TestNoAuthBoardNeedsNoSession(t *testing.T) {
	db, err := store.Open(filepath.Join(t.TempDir(), "n.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(db.Close)
	b := startServer(t, server.New(db, nil, server.Board{}))
	if st, _, _ := b.call(t, "GET", "/api/state", "", ""); st != 200 {
		t.Errorf("state with no auth: %d", st)
	}
	if st, _, _ := b.call(t, "GET", "/api/state", "any-bearer", ""); st != 200 {
		t.Errorf("state with a stale session on a board that asks for nothing: %d", st)
	}
	if st, out, _ := b.call(t, "POST", "/api/session", "", `{"token":"x"}`); st != 401 || out["error"] == nil { // there is no token to match
		t.Errorf("a token on a board with none: %d %v", st, out)
	}
}

// post sends a POST with exactly these headers besides the JSON content type a test gets for free (a value of "" leaves a header out).
func (b *board) post(path, body string, hdr map[string]string) (int, map[string]any, http.Header) {
	st, text, h := b.ask("POST", path, b.ts.Listener.Addr().String(), body, hdr)
	var out map[string]any
	_ = json.Unmarshal([]byte(text), &out)
	return st, out, h
}

func TestEveryPostRouteTakesJSONAndNothingElse(t *testing.T) {
	b := startBoard(t, "tok-1", server.Board{})
	paths := []string{"/api/hook", "/api/task", "/api/task/T-1/brief", "/api/task/T-1/decision", "/api/decision/1/done", "/api/agent", "/api/archive", "/api/tickets", "/api/session", "/api/logout", "/api/sessions/revoke", "/nowhere"}
	for _, ct := range []string{"", "text/plain", "text/plain;charset=UTF-8", "application/x-www-form-urlencoded", "multipart/form-data; boundary=x", "application/jsonx", "application/json-patch+json", "json"} {
		for _, path := range paths {
			for _, bearer := range []string{"Bearer tok-1", ""} { // whoever asks: the answer comes before any credential is looked at
				st, out, h := b.post(path, "{}", map[string]string{"Content-Type": ct, "Authorization": bearer})
				if st != 415 || out["error"] == nil || !strings.HasPrefix(h.Get("Content-Type"), "application/json") {
					t.Errorf("POST %s as %q with %q: %d %v, want 415 and an error", path, bearer, ct, st, out)
				}
			}
		}
	}
	for _, ct := range []string{"application/json", "application/json; charset=utf-8", "Application/JSON", "application/json;charset=UTF-8"} { // parameters and case are fine
		if st, _, _ := b.post("/api/tickets", "", map[string]string{"Content-Type": ct, "Authorization": "Bearer tok-1"}); st != 200 {
			t.Errorf("a ticket with Content-Type %q: %d", ct, st)
		}
	}
	// a body still on its way is read and dropped: a client that writes all of it (this one does not stop at the answer, like an http.Client) reads the 415, not a reset
	c, err := net.Dial("tcp", b.ts.Listener.Addr().String())
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	c.SetDeadline(time.Now().Add(10 * time.Second))
	if _, err := io.WriteString(c, "POST /api/session HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: text/plain\r\nContent-Length: 3000000\r\nConnection: close\r\n\r\n"+strings.Repeat("x", 3000000)); err != nil {
		t.Errorf("writing a big text/plain body: %v", err)
	}
	if got, _ := io.ReadAll(c); !strings.HasPrefix(string(got), "HTTP/1.1 415") {
		t.Errorf("a big text/plain body: %.40q", got)
	}
	// a 415 never counts against the throttle: a page of another origin can send these without asking, and everything local is one address
	for i := 0; i < 30; i++ {
		if st, _, _ := b.post("/api/session", `{"token":"wrong"}`, map[string]string{"Content-Type": "text/plain"}); st != 415 {
			t.Fatalf("text/plain %d: %d", i+1, st)
		}
	}
	var got []int
	for i := 0; i < 6; i++ {
		st, _, _ := b.post("/api/session", `{"token":"wrong"}`, nil)
		got = append(got, st)
	}
	if want := []int{401, 401, 401, 401, 401, 429}; !slices.Equal(got, want) {
		t.Errorf("wrong tokens after thirty 415s: %v, want %v", got, want)
	}
}

// A JSON post from a page of another origin makes the browser send a preflight first; the board must not answer it the way a browser wants (a 2xx with Access-Control-Allow-* headers).
func TestAPreflightIsRefused(t *testing.T) {
	b := startBoard(t, "tok-1", server.Board{})
	for _, path := range []string{"/api/session", "/api/tickets", "/api/task", "/"} {
		st, _, h := b.ask("OPTIONS", path, b.ts.Listener.Addr().String(), "", map[string]string{"Origin": "http://localhost:9999", "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "content-type,authorization"})
		if st < 400 {
			t.Errorf("OPTIONS %s: %d, want an error", path, st)
		}
		for k := range h {
			if strings.HasPrefix(strings.ToLower(k), "access-control-") {
				t.Errorf("OPTIONS %s answers with %s", path, k)
			}
		}
	}
	if st, _, h := b.post("/api/session", `{"token":"x"}`, map[string]string{"Origin": "http://localhost:9999"}); st != 401 || h.Get("Access-Control-Allow-Origin") != "" {
		t.Errorf("a post that brings an Origin: %d, Access-Control-Allow-Origin %q", st, h.Get("Access-Control-Allow-Origin"))
	}
}

// A page on another port of the same host could frame a signed-in board and collect the farmer's clicks: every answer, errors and redirects and images included, says frame-ancestors 'self'.
func TestEveryAnswerSaysWhoMayFrameTheBoard(t *testing.T) {
	b := startBoard(t, "tok-1", server.Board{})
	sess := b.session(t)
	for _, c := range []struct {
		method, path, bearer, body string
		hdr                        map[string]string
		want                       int
	}{
		{"GET", "/", "", "", nil, 200}, {"GET", "/architecture", "", "", nil, 200}, {"GET", "/brand/icon-64.png", "", "", nil, 200}, {"GET", "/brand/nope.png", "", "", nil, 404},
		{"GET", "/api/state", sess, "", nil, 200}, {"GET", "/api/state", "", "", nil, 401}, {"GET", "/api/nope", "tok-1", "", nil, 404}, {"GET", "/?token=tok-1", "", "", nil, 302},
		{"GET", "/?token=wrong", "", "", nil, 302}, {"GET", "/signout", "", "", nil, 302}, {"POST", "/api/session", "", `{"token":"wrong"}`, nil, 401},
		{"POST", "/api/session", "", `{}`, nil, 400}, {"POST", "/api/session", "", strings.Repeat("x", 5000), nil, 413}, {"POST", "/api/task", "tok-1", "{}", map[string]string{"Content-Type": "text/plain"}, 415},
		{"PUT", "/api/task", "tok-1", "{}", nil, 501}, {"OPTIONS", "/api/task", "", "", nil, 501},
	} {
		hdr := map[string]string{}
		if c.bearer != "" {
			hdr["Authorization"] = "Bearer " + c.bearer
		}
		for k, v := range c.hdr {
			hdr[k] = v
		}
		st, _, h := b.ask(c.method, c.path, b.ts.Listener.Addr().String(), c.body, hdr)
		if got := h.Values("Content-Security-Policy"); st != c.want || len(got) != 1 || got[0] != "frame-ancestors 'self'" {
			t.Errorf("%s %s: %d (want %d), Content-Security-Policy %q", c.method, c.path, st, c.want, got)
		}
	}
	canon := startBoard(t, "tok-1", server.Board{Canonical: "http://localhost:8770"}) // the canonical host check comes first, and its answers carry it too
	for method, want := range map[string]int{"GET": 302, "POST": 421} {
		st, _, h := canon.ask(method, "/", "127.0.0.1", "{}", nil)
		if got := h.Values("Content-Security-Policy"); st != want || len(got) != 1 || got[0] != "frame-ancestors 'self'" {
			t.Errorf("%s on another host: %d (want %d), Content-Security-Policy %q", method, st, want, got)
		}
	}
}

// A ticket is good once, even when many redeem it at the same moment: exactly one of them gets a session, the rest a 401 (never a 429: tickets are not throttled).
func TestOneTicketRedeemedByManyAtOnceSignsInOnce(t *testing.T) {
	b := startBoard(t, "tok-1", server.Board{})
	const rounds, racers = 5, 40
	for round := 0; round < rounds; round++ {
		body := `{"ticket":"` + b.ticket(t) + `"}`
		var won, lost atomic.Int32
		var wg sync.WaitGroup
		start := make(chan struct{})
		for i := 0; i < racers; i++ {
			wg.Add(1)
			go func() {
				defer wg.Done()
				<-start
				switch st, _, _ := b.call(t, "POST", "/api/session", "", body); st {
				case 200:
					won.Add(1)
				case 401:
					lost.Add(1)
				default:
					t.Errorf("round %d: %d, want 200 or 401", round+1, st)
				}
			}()
		}
		close(start)
		wg.Wait()
		if won.Load() != 1 || lost.Load() != racers-1 {
			t.Errorf("round %d: %d sessions from one ticket and %d refusals out of %d, want 1 and %d", round+1, won.Load(), lost.Load(), racers, racers-1)
		}
	}
	if rows := b.db.Q("SELECT hash FROM sessions"); len(rows) != rounds {
		t.Errorf("%d sessions stored for %d tickets", len(rows), rounds)
	}
}
