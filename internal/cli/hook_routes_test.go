package cli

import (
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"sync"
	"testing"
)

// taker is a board that remembers what was posted to it.
type taker struct {
	*httptest.Server
	mu    sync.Mutex
	auths []string
}

func newTaker(t *testing.T) *taker {
	tk := &taker{}
	tk.Server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		tk.mu.Lock()
		tk.auths = append(tk.auths, r.Header.Get("Authorization"))
		tk.mu.Unlock()
	}))
	t.Cleanup(tk.Close)
	return tk
}

func (tk *taker) got() []string {
	tk.mu.Lock()
	defer tk.mu.Unlock()
	return append([]string(nil), tk.auths...)
}

func (tk *taker) check(t *testing.T, what string, want ...string) {
	t.Helper()
	if got := tk.got(); strings.Join(got, ",") != strings.Join(want, ",") {
		t.Errorf("%s: posted with %q, want %q", what, got, want)
	}
}

// hookEnv points the hook at a default board and a routes file, and sends one hook from cwd.
func hookEnv(t *testing.T, def *taker) func(cwd string) {
	t.Setenv("SHEEPDOG_URL", def.URL)
	t.Setenv("SHEEPDOG_TOKEN", "tok-default")
	t.Setenv("SHEEPDOG_HOOK_TOKEN", "")
	t.Setenv("BOARD_URL", "")
	t.Setenv("BOARD_TOKEN", "")
	return func(cwd string) {
		t.Helper()
		Hook(strings.NewReader(`{"hook_event_name":"Notification","session_id":"s","cwd":"` + cwd + `","message":"m"}`))
	}
}

func TestUnusableRoutePostsNothingAnywhere(t *testing.T) {
	r := newRouting(t)
	outer, secret := r.dir("outer"), r.dir("outer/secret")
	def, outerBoard, inner := newTaker(t), newTaker(t), newTaker(t)
	send := hookEnv(t, def)
	r.routes([]any{route(outer, outerBoard.URL, r.token("outer.token", "tok-outer", 0o600)), route(secret, inner.URL, r.token("inner.token", "tok-inner", 0o600))})

	send(filepath.Join(secret, "x")) // the longest route, and it works
	inner.check(t, "inner", "Bearer tok-inner")
	outerBoard.check(t, "outer")
	def.check(t, "default")

	r.token("inner.token", "tok-inner", 0o644) // now anyone can read it: the folder still belongs to the inner board, so nothing is posted, to any board
	send(filepath.Join(secret, "x"))
	inner.check(t, "inner, token open to others", "Bearer tok-inner")
	outerBoard.check(t, "outer, the inner token is open to others")
	def.check(t, "default, the inner token is open to others")

	send(filepath.Join(outer, "y")) // the rest of the outer folder is not affected
	outerBoard.check(t, "outer, a folder of its own", "Bearer tok-outer")

	send(filepath.Join(r.root, "elsewhere")) // a folder no route holds goes where hooks always went
	def.check(t, "default, a folder no route holds", "Bearer tok-default")
}
