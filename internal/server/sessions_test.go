package server_test

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
	"time"

	"github.com/DalatHappyFarm/sheepdog/internal/server"
	"github.com/DalatHappyFarm/sheepdog/internal/store"
)

var hex64 = regexp.MustCompile(`^[0-9a-f]{64}$`)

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
	// wrong ones: 401, five a minute, then 429 with Retry-After, and the right token is refused too while throttled
	for i := 0; i < 5; i++ {
		body := `{"token":"wrong"}`
		if i%2 == 1 {
			body = `{"ticket":"` + strings.Repeat("0", 64) + `"}`
		}
		if st, out, _ := b.call(t, "POST", "/api/session", "", body); st != 401 || out["error"] == nil {
			t.Fatalf("wrong attempt %d: %d %v", i+1, st, out)
		}
	}
	for _, body := range []string{`{"token":"wrong"}`, `{"token":"tok-1"}`, `{"ticket":"` + b.ticket(t) + `"}`} {
		if st, _, h := b.call(t, "POST", "/api/session", "", body); st != 429 || h.Get("Retry-After") != "60" {
			t.Errorf("throttled: %d retry-after %q", st, h.Get("Retry-After"))
		}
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

func TestASessionIsAcceptedBesidesThreeRoutes(t *testing.T) {
	b := startBoard(t, "tok-1", server.Board{})
	sess := b.session(t)
	for _, c := range []struct {
		method, path, body string
	}{
		{"GET", "/api/state", ""}, {"GET", "/api/standup?off=0", ""}, {"GET", "/api/task/T1/events", ""}, {"POST", "/api/task", `{"key":"T1","title":"x"}`},
		{"POST", "/api/task/T1/brief", `{"brief":"ok?","cwd":"/work/t1","options":[{"id":"go","label":"Go"}]}`}, {"POST", "/api/task/T1/decision", `{"action":"option","option":"go"}`},
		{"POST", "/api/agent", `{"id":"a1"}`}, {"POST", "/api/hook", `{"hook_event_name":"Stop"}`}, {"POST", "/api/archive", `{"key":"T1"}`},
	} {
		for who, bearer := range map[string]string{"the main token": b.tok, "a session": sess} {
			if st, _, _ := b.call(t, c.method, c.path, bearer, c.body); st != 200 {
				t.Errorf("%s %s with %s: %d, want 200", c.method, c.path, who, st)
			}
		}
	}
	// the three that make or claim credentials: the main token only
	for _, c := range []struct{ method, path string }{{"GET", "/api/decisions/wait?cwd=/work&timeout=0"}, {"POST", "/api/tickets"}, {"POST", "/api/sessions/revoke"}} {
		if st, _, _ := b.call(t, c.method, c.path, sess, ""); st != 401 {
			t.Errorf("%s %s with a session: %d, want 401", c.method, c.path, st)
		}
		if st, _, _ := b.call(t, c.method, c.path, b.tok, ""); st != 200 {
			t.Errorf("%s %s with the main token: %d, want 200", c.method, c.path, st)
		}
	}
	sess = b.session(t) // the revoke above ended every session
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

func TestSessionsAreStoredAsHashesAndEndWhenIdle(t *testing.T) {
	b := startBoard(t, "tok-1", server.Board{})
	sess := b.session(t)
	rows := b.db.Q("SELECT hash FROM sessions")
	sum := sha256.Sum256([]byte(sess))
	if len(rows) != 1 || rows[0]["hash"] != hex.EncodeToString(sum[:]) {
		t.Fatalf("stored %v, want the SHA-256 of the session", rows)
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
	sum2 := sha256.Sum256([]byte(s2))
	n := time.Now().Unix()
	short.db.X("UPDATE sessions SET last_used=?", n-3000)
	short.call(t, "GET", "/api/state", s2, "")
	if rows := short.db.Q("SELECT last_used FROM sessions WHERE hash=?", hex.EncodeToString(sum2[:])); rows[0]["last_used"].(int64) < n {
		t.Errorf("a use did not refresh the session: %v", rows)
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
