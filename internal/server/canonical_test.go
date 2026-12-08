package server_test

import (
	"io"
	"net"
	"net/http"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/DalatHappyFarm/sheepdog/internal/server"
	"github.com/DalatHappyFarm/sheepdog/internal/store"
)

// ask sends one request to the board with the Host header of the test's choice (a real browser's comes from the address it was given) and does not follow redirects.
func (b *board) ask(method, path, host, body string, hdr map[string]string) (int, string, http.Header) {
	req, _ := http.NewRequest(method, b.ts.URL+path, strings.NewReader(body))
	req.Host = host
	if method == "POST" { // every POST route takes JSON; a test that sends something else says so (an empty Content-Type sends none)
		req.Header.Set("Content-Type", "application/json")
	}
	for k, v := range hdr {
		if v == "" {
			req.Header.Del(k)
		} else {
			req.Header.Set(k, v)
		}
	}
	resp, err := (&http.Client{CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}).Do(req)
	if err != nil {
		panic(err)
	}
	defer resp.Body.Close()
	data, _ := io.ReadAll(resp.Body)
	return resp.StatusCode, string(data), resp.Header
}

// raw writes a request as is and returns what comes back until the server closes: the way to send what an http.Client will not (no Host, an absolute request-target).
func (b *board) raw(t *testing.T, request string) string {
	t.Helper()
	c, err := net.Dial("tcp", b.ts.Listener.Addr().String())
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	c.SetDeadline(time.Now().Add(5 * time.Second))
	c.Write([]byte(request))
	out, _ := io.ReadAll(c)
	return string(out)
}

func TestAnotherHostIsSentToTheCanonicalOne(t *testing.T) {
	b := startBoard(t, "tok", server.Board{Canonical: "http://localhost:8770/ignored/path?x=1"}) // only its scheme, host and port count
	auth := b.bearer()
	for _, host := range []string{"localhost:8770", "LOCALHOST:8770"} { // the canonical host answers as always, however it is written
		if st, _, _ := b.ask("GET", "/", host, "", auth); st != 200 {
			t.Errorf("Host %s: %d, want 200", host, st)
		}
	}
	st, _, h := b.ask("GET", "/?token=tok", "localhost:8770", "", nil)
	if st != 302 || h.Get("Location") != "/" || len(h.Values("Set-Cookie")) != 0 { // the old link lands on the front page there too: no ticket, no cookie
		t.Errorf("the old link on the canonical host: %d %q %q", st, h.Get("Location"), h.Values("Set-Cookie"))
	}
	for _, host := range []string{b.ts.Listener.Addr().String(), "127.0.0.1", "localhost", "localhost:8771", "evil.example:8770", "localhost.:8770", "[::1]:8770"} {
		for _, path := range []string{"/", "/?token=tok&x=a%20b", "/api/state?since=3", "/brand/icon-64.png", "/architecture", "/nope//x", "/signout"} {
			st, body, h := b.ask("GET", path, host, "", auth) // even with a valid token in the header: no host, no answer
			if st != 302 || h.Get("Location") != "http://localhost:8770"+path || len(h.Values("Set-Cookie")) != 0 || body != "" || h.Get("Cache-Control") != "no-store" {
				t.Errorf("GET %s on %s: %d %q cookie %q body %q", path, host, st, h.Get("Location"), h.Values("Set-Cookie"), body)
			}
		}
		st, body, h := b.ask("HEAD", "/?token=tok", host, "", nil)
		if st != 302 || h.Get("Location") != "http://localhost:8770/?token=tok" || len(h.Values("Set-Cookie")) != 0 || body != "" {
			t.Errorf("HEAD on %s: %d %q %q", host, st, h.Get("Location"), h.Values("Set-Cookie"))
		}
		for _, c := range []struct{ method, path, body string }{{"POST", "/login", "token=tok"}, {"POST", "/api/task", `{"key":"T1"}`}, {"POST", "/api/hook", "{}"}, {"PUT", "/api/task", "{}"}, {"DELETE", "/", ""}} {
			st, body, h := b.ask(c.method, c.path, host, c.body, auth)
			if st != 421 || len(h.Values("Set-Cookie")) != 0 || h.Get("Location") != "" || body != `{"error":"this board answers at http://localhost:8770"}` {
				t.Errorf("%s %s on %s: %d %q %q", c.method, c.path, host, st, h.Values("Set-Cookie"), body)
			}
		}
	}
	// an old sign-in cookie that a browser still holds for the wrong host (the board before this change ran on 127.0.0.1) is deleted there too: the redirect carries the deletion
	_, _, h = b.ask("GET", "/?x=1", "127.0.0.1", "", map[string]string{"Cookie": "board_token=old; other=1"})
	if got := h.Values("Set-Cookie"); len(got) != 1 || got[0] != "board_token=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict" || h.Get("Location") != "http://localhost:8770/?x=1" {
		t.Errorf("a redirect for a request that brings an old cookie: %q %q", h.Get("Location"), got)
	}
	// a body still on its way is read and dropped: a client that writes all of it (this one does not stop at the answer, like an http.Client) reads the 421, not a reset
	c, err := net.Dial("tcp", b.ts.Listener.Addr().String())
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	c.SetDeadline(time.Now().Add(10 * time.Second))
	if _, err := io.WriteString(c, "POST /api/hook HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer tok\r\nContent-Length: 6000000\r\nConnection: close\r\n\r\n"+strings.Repeat("x", 6000000)); err != nil {
		t.Errorf("writing a big body to the wrong host: %v", err)
	}
	if got, _ := io.ReadAll(c); !strings.HasPrefix(string(got), "HTTP/1.1 421") {
		t.Errorf("a big body to the wrong host: %.40q", got)
	}
	if _, state, _ := b.ask("GET", "/api/state", "localhost:8770", "", auth); !strings.Contains(state, `"tasks":[]`) {
		t.Errorf("the refused requests must change nothing: %s", state)
	}
	// a request-target that is not a path goes to the front page; no Host header at all (HTTP/1.0) is not the canonical host
	for _, target := range []string{"http://evil.example/x?y", "*"} {
		if got := b.raw(t, "GET "+target+" HTTP/1.1\r\nHost: 127.0.0.1:"+strings.Split(b.ts.Listener.Addr().String(), ":")[1]+"\r\nConnection: close\r\n\r\n"); !strings.HasPrefix(got, "HTTP/1.1 302") || !strings.Contains(got, "\r\nLocation: http://localhost:8770/\r\n") {
			t.Errorf("target %s: %q", target, got)
		}
	}
	if got := b.raw(t, "GET /x HTTP/1.0\r\n\r\n"); !strings.Contains(got, "\r\nLocation: http://localhost:8770/x\r\n") {
		t.Errorf("no Host header: %q", got)
	}
}

func TestTheDefaultPortMayBeLeftOut(t *testing.T) {
	db, err := store.Open(filepath.Join(t.TempDir(), "o.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { db.Close() })
	tok := "tok"
	for canonical, want := range map[string]string{
		"http://localhost":                "http://localhost",
		"HTTP://LocalHost:80/x":           "http://localhost",
		"https://Boards.Example.com:443/": "https://boards.example.com",
		"http://[::1]:8770/":              "http://[::1]:8770",
		"http://u:p@localhost:8770?q":     "http://localhost:8770",
		"http://localhost:0":              "", // not a port; CheckBoard refuses it
		"http://localhost:99999":          "",
		"ftp://localhost":                 "",
		"":                                "",
	} {
		if got := server.New(db, &tok, server.Board{Canonical: canonical}).Origin(); got != want {
			t.Errorf("origin of %q = %q, want %q", canonical, got, want)
		}
	}
	for canonical, hosts := range map[string][]string{"http://localhost": {"localhost", "localhost:80"}, "https://Boards.Example.com:443/": {"boards.example.com", "boards.example.com:443"},
		"http://[::1]:8770/": {"[::1]:8770"}, "http://localhost:8770": {"localhost:8770"}} {
		b := startBoard(t, "tok", server.Board{Canonical: canonical})
		for _, host := range hosts {
			if st, _, _ := b.ask("GET", "/", host, "", b.bearer()); st != 200 {
				t.Errorf("%s answered on Host %s with %d", canonical, host, st)
			}
		}
		if st, _, h := b.ask("GET", "/x", "127.0.0.1", "", nil); st != 302 || !strings.HasPrefix(h.Get("Location"), server.New(db, &tok, server.Board{Canonical: canonical}).Origin()+"/x") {
			t.Errorf("%s: %d %q", canonical, st, h.Get("Location"))
		}
	}
	b := startBoard(t, "tok", server.Board{Canonical: "http://localhost:8770"})
	for _, host := range []string{"localhost", "localhost:80"} { // port 80 is not 8770
		if st, _, _ := b.ask("GET", "/x", host, "", nil); st != 302 {
			t.Errorf("Host %s: %d, want 302", host, st)
		}
	}
}

func TestWithoutACanonicalURLEveryHostIsAnswered(t *testing.T) {
	b := startBoard(t, "tok", server.Board{})
	for _, host := range []string{b.ts.Listener.Addr().String(), "localhost:1", "anything.example"} {
		if st, _, _ := b.ask("GET", "/", host, "", b.bearer()); st != 200 {
			t.Errorf("Host %s: %d, want 200", host, st)
		}
	}
}

func TestALeadingDoubleSlashIsOneSlash(t *testing.T) {
	b := startBoard(t, "tok", server.Board{})
	host, auth := b.ts.Listener.Addr().String(), b.bearer()
	_, page, _ := b.ask("GET", "/", host, "", nil)
	for path, want := range map[string]int{"//": 200, "//?x=1": 200, "///": 200, "//architecture": 200, "///nope": 401, "//nope/x": 401} { // the page and the public routes answer as with one slash; an unknown one as ever
		st, body, _ := b.ask("GET", path, host, "", nil)
		if st != want || (want == 200 && path != "//architecture" && body != page) {
			t.Errorf("GET %s: %d (%d bytes), want %d", path, st, len(body), want)
		}
	}
	if st, body, _ := b.ask("GET", "//api/standup?off=0", host, "", auth); st != 200 || !strings.Contains(body, "Yesterday") {
		t.Errorf("GET //api/standup with the token: %d %.60s", st, body)
	}
	if st, _, h := b.ask("GET", "//?token=wrong", host, "", nil); st != 302 || h.Get("Location") != "/" {
		t.Errorf("GET //?token=wrong: %d %q", st, h.Get("Location"))
	}
	c := startBoard(t, "tok", server.Board{Canonical: "http://localhost:8770"})
	for path, want := range map[string]string{"//x?y=1": "http://localhost:8770/x?y=1", "///": "http://localhost:8770/", "//": "http://localhost:8770/"} { // the redirect never starts with //
		if st, _, h := c.ask("GET", path, "127.0.0.1:1", "", nil); st != 302 || h.Get("Location") != want {
			t.Errorf("GET %s on another host: %d %q, want %q", path, st, h.Get("Location"), want)
		}
	}
}
