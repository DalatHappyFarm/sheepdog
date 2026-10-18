//go:build unix

package cli

import (
	"os"
	"path/filepath"
	"syscall"
	"testing"
	"time"
)

// fifo makes a named pipe nobody writes to: opening it for reading waits for ever.
func (r *routing) fifo(name string) string {
	r.t.Helper()
	p := filepath.Join(r.root, name)
	if err := syscall.Mkfifo(p, 0o600); err != nil {
		r.t.Fatal(err)
	}
	r.t.Cleanup(func() { // free whatever is stuck opening it, so a failing test leaves no goroutine behind
		if f, err := os.OpenFile(p, os.O_RDWR, 0); err == nil {
			f.Close()
		}
	})
	return p
}

// within runs f and fails the test when it takes more than two seconds: the hook must never wait for a FIFO.
func within(t *testing.T, what string, f func()) {
	t.Helper()
	done := make(chan struct{})
	go func() {
		defer close(done)
		f()
	}()
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatalf("%s did not return: it waits for a FIFO", what)
	}
}

func TestAFifoNeverHoldsTheHookUp(t *testing.T) {
	r := newRouting(t)
	a := r.dir("a")
	cwd := filepath.Join(a, "x")
	good := r.token("a.token", "tok-a", 0o600)
	def, board := newTaker(t), newTaker(t)
	send := hookEnv(t, def)

	t.Setenv("SHEEPDOG_ROUTES", r.fifo("routes.fifo")) // a routes file that is a FIFO is no routes: the hook goes where it always went
	within(t, "routeFor, FIFO as the routes file", func() { r.want(cwd, "", "") })
	within(t, "Hook, FIFO as the routes file", func() { send(cwd) })
	def.check(t, "default, FIFO as the routes file", "Bearer tok-default")

	r.routes([]any{route(a, board.URL, r.fifo("token.fifo"))}) // a token file that is a FIFO is a route that cannot be used: nothing is posted
	within(t, "routeFor, FIFO as the token file", func() { r.blocked(cwd) })
	within(t, "Hook, FIFO as the token file", func() { send(cwd) })
	if err := os.Symlink(filepath.Join(r.root, "token.fifo"), filepath.Join(r.root, "link.token")); err != nil { // a link to a FIFO is a FIFO
		t.Fatal(err)
	}
	r.routes([]any{route(a, board.URL, filepath.Join(r.root, "link.token"))})
	within(t, "Hook, a link to a FIFO as the token file", func() { send(cwd) })
	board.check(t, "routed board, the token file is a FIFO")
	def.check(t, "default, the token file is a FIFO", "Bearer tok-default")

	r.routes([]any{route(a, board.URL, good)}) // and a good one still works
	within(t, "Hook, a good token file", func() { send(cwd) })
	board.check(t, "routed board", "Bearer tok-a")
}
