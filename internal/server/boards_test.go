package server_test

import (
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/cookiejar"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/DalatHappyFarm/sheepdog/internal/server"
	"github.com/DalatHappyFarm/sheepdog/internal/store"
)

// board is one running server with a token of its own, for tests that need several boards at once.
type board struct {
	ts  *httptest.Server
	db  *store.DB
	tok string
	srv *server.Server
}

// startBoard runs a board the way `sheepdog serve` does: a cookie name of its own (from the port it got) unless the Board names one.
func startBoard(t *testing.T, tok string, b server.Board) *board {
	t.Helper()
	db, err := store.Open(filepath.Join(t.TempDir(), "b.db"))
	if err != nil {
		t.Fatal(err)
	}
	ts := httptest.NewUnstartedServer(nil)
	if b.Cookie == "" {
		b.Cookie = server.CookieName(ts.Listener.Addr().(*net.TCPAddr).Port)
	}
	srv := server.New(db, &tok, b)
	ts.Config.Handler = srv
	ts.Start()
	t.Cleanup(func() { ts.Close(); db.Close() })
	return &board{ts, db, tok, srv}
}

// startServer runs a Server the test built itself (no token, a hook-only token) as a board.
func startServer(t *testing.T, srv *server.Server) *board {
	t.Helper()
	ts := httptest.NewServer(srv)
	t.Cleanup(ts.Close)
	tok := ""
	if srv.Token != nil {
		tok = *srv.Token
	}
	return &board{ts, srv.DB, tok, srv}
}

// get is a GET that does not follow redirects, so the 302 of /?token= can be seen.
func (b *board) get(path string, hdr map[string]string) (int, string, http.Header) {
	req, _ := http.NewRequest("GET", b.ts.URL+path, nil)
	for k, v := range hdr {
		req.Header.Set(k, v)
	}
	resp, err := (&http.Client{CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}).Do(req)
	if err != nil {
		panic(err)
	}
	defer resp.Body.Close()
	body, _ := io.ReadAll(resp.Body)
	return resp.StatusCode, string(body), resp.Header
}

func (b *board) bearer() map[string]string {
	return map[string]string{"Authorization": "Bearer " + b.tok}
}

// has says whether an event with this text reached the board.
func (b *board) has(marker string) bool {
	for _, r := range b.db.Q("SELECT summary FROM events") {
		if strings.Contains(r["summary"].(string), marker) {
			return true
		}
	}
	return false
}

// boardCases are the inputs of contract/board-cases.json: [input, what CheckBoard keeps] that are fine, and inputs that are refused. The Python tests read the same file.
type boardCases struct {
	Ok  [][2]string
	Bad []string
}

func TestCheckBoardMatchesPython(t *testing.T) {
	raw, err := os.ReadFile("../../contract/board-cases.json")
	if err != nil {
		t.Fatal(err)
	}
	var cases map[string]*boardCases
	if err := json.Unmarshal(raw, &cases); err != nil {
		t.Fatal(err)
	}
	set := map[string]func(string) server.Board{
		"name":         func(v string) server.Board { return server.Board{Name: v} },
		"home_url":     func(v string) server.Board { return server.Board{HomeURL: v} },
		"cookie":       func(v string) server.Board { return server.Board{Cookie: v} },
		"canonical":    func(v string) server.Board { return server.Board{Canonical: v} },
		"session_idle": func(v string) server.Board { return server.Board{SessionIdle: v} },
		"session_max":  func(v string) server.Board { return server.Board{SessionMax: v} },
	}
	get := map[string]func(server.Board) string{
		"name":         func(b server.Board) string { return b.Name },
		"home_url":     func(b server.Board) string { return b.HomeURL },
		"cookie":       func(b server.Board) string { return b.Cookie },
		"canonical":    func(b server.Board) string { return b.Canonical },
		"session_idle": func(b server.Board) string { return b.SessionIdle },
		"session_max":  func(b server.Board) string { return b.SessionMax },
	}
	long, url := strings.Repeat("a", 64), "http://example.com/"
	cases["name"].limit(long, long+"a") // 64 characters, not 65
	cases["cookie"].limit(long, long+"a")
	cases["session_idle"].limit(strings.Repeat("1h", 32), strings.Repeat("1h", 33)) // 64 characters, not 66
	cases["session_max"].limit(strings.Repeat("1h", 32), strings.Repeat("1h", 33))
	cases["home_url"].limit(url+strings.Repeat("x", 2048-len(url)), url+strings.Repeat("x", 2049-len(url))) // 2048 characters, not 2049
	for field, c := range cases {
		for _, ok := range c.Ok {
			if got, err := server.CheckBoard(set[field](ok[0])); err != nil || get[field](got) != ok[1] {
				t.Errorf("%s %q: got %q, %v; want %q", field, ok[0], get[field](got), err, ok[1])
			}
		}
		for _, bad := range c.Bad {
			if _, err := server.CheckBoard(set[field](bad)); err == nil {
				t.Errorf("%s %q must be refused", field, bad)
			}
		}
	}
}

func (c *boardCases) limit(ok, bad string) {
	c.Ok = append(c.Ok, [2]string{ok, ok})
	c.Bad = append(c.Bad, bad)
}

func TestBoardNameAndHomeLinkAreInThePageEscaped(t *testing.T) {
	name, home := `<b>"x" & 'y'</b>`, `http://127.0.0.1:8792/?a=1&b="2"`
	escName, escHome := "&lt;b&gt;&quot;x&quot; &amp; &#x27;y&#x27;&lt;/b&gt;", "http://127.0.0.1:8792/?a=1&amp;b=&quot;2&quot;"
	b := startBoard(t, "tok-1", server.Board{Name: name, HomeURL: home})
	_, page, _ := b.get("/", nil) // the same page for everyone: no token needed
	for _, want := range []string{"<title>" + escName + " - sheepdog</title>", `<div class="col2"><span>` + escName + `</span><div class=hl><a href="` + escHome + `">All boards</a><a href=/signout id=so>Sign out</a></div></div>`,
		"<h1>" + escName + "</h1>", `<a class="bt p" href="` + escHome + `">Open the farm map</a>`} { // the sign-in view names the board and sends the farmer to the farm map, the address escaped
		if !strings.Contains(page, want) {
			t.Errorf("the board page lacks %s", want)
		}
	}
	if strings.Contains(page, `<b>"x"`) || strings.Contains(page, `href="`+home) {
		t.Error("the name or the address reached the page unescaped")
	}
	for _, ph := range []string{"{{TITLE}}", "{{BOARD}}", "{{HOME}}", "{{THEME_JS}}", "{{BASE_CSS}}", "{{SIGNIN}}", "{{HOME_URL}}"} {
		if strings.Contains(page, ph) {
			t.Errorf("%s was left in the board page", ph)
		}
	}
	// nothing set: the plain page (a board that asks for a token has Sign out under its name, a board that asks for none has nothing there)
	p := startBoard(t, "tok-2", server.Board{})
	_, plain, _ := p.get("/", nil)
	if !strings.Contains(plain, "<title>sheepdog</title>") || !strings.Contains(plain, `<div class="col2"><span>sheepdog</span><div class=hl><a href=/signout id=so>Sign out</a></div></div>`) || strings.Contains(plain, "All boards") {
		t.Error("an unnamed board must keep the plain look")
	}
	db, err := store.Open(filepath.Join(t.TempDir(), "n.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(db.Close)
	open := startServer(t, server.New(db, nil, server.Board{}))
	if _, noAuth, _ := open.get("/", nil); !strings.Contains(noAuth, `<div class="col2"><span>sheepdog</span></div>`) || strings.Contains(noAuth, "signout") {
		t.Error("a board with no token has no Sign out")
	}
	// the budget holds for a plain board and for a typical named one with a link, not only for one of them
	typ := startBoard(t, "tok-3", server.Board{Name: "so-tay-vuon", HomeURL: "http://127.0.0.1:8792/"})
	for what, bd := range map[string]*board{"plain": p, "typical named": typ} {
		if _, page, _ := bd.get("/", nil); len(page) >= 90*1000 {
			t.Errorf("a %s board's page is %d bytes", what, len(page))
		}
	}
}

// signInView is the markup of the sign-in view in a board page.
func signInView(t *testing.T, page string) string {
	t.Helper()
	i, j := strings.Index(page, "<div id=si"), strings.Index(page, "</div>\n<script>")
	if i < 0 || j < i {
		t.Fatal("no sign-in view in the page")
	}
	return page[i:j]
}

func TestSignInViewOfAFarmBoardIsInPlainWords(t *testing.T) {
	farm := startBoard(t, "tok-1", server.Board{Name: "alpha", HomeURL: "http://localhost:8792/boards"})
	_, page, _ := farm.get("/", nil)
	view := signInView(t, page)
	for _, want := range []string{"To see this board, open it from the farm map.", `<a class="bt p" href="http://localhost:8792/boards">Open the farm map</a>`} {
		if !strings.Contains(view, want) {
			t.Errorf("the farm board's sign-in view lacks %q", want)
		}
	}
	for _, jargon := range []string{"SHEEPDOG_TOKEN", "token", "Token", ".token", "<input", "<form", "<button", "binary"} { // no jargon, and no form to fill in
		if strings.Contains(view, jargon) {
			t.Errorf("the farm board's sign-in view says %q", jargon)
		}
	}
	// a board with no home URL is standalone: a form that the page posts to /api/session, with what it says about the token
	alone := startBoard(t, "tok-2", server.Board{Name: "alpha"})
	_, form, _ := alone.get("/", nil)
	view = signInView(t, form)
	for _, want := range []string{"<label class=fl>Access token<input id=tk type=password", "SHEEPDOG_TOKEN", `<button class="bt p">Sign in</button>`, "<h1>alpha</h1>"} {
		if !strings.Contains(view, want) {
			t.Errorf("the standalone sign-in view lacks %q", want)
		}
	}
	if strings.Contains(view, "farm map") || strings.Contains(view, "action=") || strings.Contains(view, "method=") { // the token is posted by script, never in a URL or a plain form post
		t.Error("the standalone sign-in view must not talk about a farm or post by itself")
	}
	// both pages carry the code that signs in: the session lives in the page's own storage, the fragment is cleared first, and every call sends the session
	for _, code := range []string{"sheepdog_session", "/api/session", "/api/logout", "history.replaceState", "Authorization", "credentials:'omit'"} {
		if !strings.Contains(page, code) || !strings.Contains(form, code) {
			t.Errorf("the page lacks %s", code)
		}
	}
	if strings.Contains(page, "document.cookie") || strings.Count(page, "fetch(") != strings.Count(page, "credentials:'omit'") {
		t.Error("the page touches cookies: every fetch must omit credentials")
	}
}

func TestSignOutLinkAndTheOldSignOutRoute(t *testing.T) {
	farm := startBoard(t, "tok-1", server.Board{Name: "alpha", HomeURL: "http://localhost:8792/"})
	st, body, h := farm.get("/signout", nil) // an old link: the front page, no token needed, no cookie
	if st != 302 || h.Get("Location") != "/" || body != "" || len(h.Values("Set-Cookie")) != 0 {
		t.Errorf("GET /signout: %d %q %q %q", st, h.Get("Location"), h.Values("Set-Cookie"), body)
	}
	if st, _, h := farm.ask("POST", "/signout", farm.ts.Listener.Addr().String(), "", farm.bearer()); st != 404 || len(h.Values("Set-Cookie")) != 0 { // a POST is not a sign-out
		t.Errorf("POST /signout: %d %q", st, h.Values("Set-Cookie"))
	}
	// the link: next to All boards on a board a farm runs, alone on a standalone one that asks for a token, and nowhere when there is no token to forget
	_, page, _ := farm.get("/", nil)
	if !strings.Contains(page, `<div class=hl><a href="http://localhost:8792/">All boards</a><a href=/signout id=so>Sign out</a></div>`) {
		t.Error("the farm board has no sign-out link under its name")
	}
	alone := startBoard(t, "tok-2", server.Board{Name: "alpha"})
	if _, page, _ := alone.get("/", nil); !strings.Contains(page, `<div class="col2"><span>alpha</span><div class=hl><a href=/signout id=so>Sign out</a></div></div>`) {
		t.Error("a standalone board that asks for a token has Sign out under its name")
	}
	db, err := store.Open(filepath.Join(t.TempDir(), "n.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(db.Close)
	noAuth := startServer(t, server.New(db, nil, server.Board{HomeURL: "http://localhost:8792/"})) // no token: nothing to sign out of
	if _, page, _ := noAuth.get("/", nil); !strings.Contains(page, `<div class=hl><a href="http://localhost:8792/">All boards</a></div>`) || strings.Contains(page, "signout") {
		t.Error("a board with no token has no sign-out link")
	}
}

// A browser sends the cookies of a host name to every port of it, so a board must never set one, and boards on one host must not share a session: each page keeps its own.
func TestBoardsOnOneHostSetNoCookieAndShareNoSession(t *testing.T) {
	a, b := startBoard(t, "tok-a", server.Board{}), startBoard(t, "tok-b", server.Board{})
	jar, _ := cookiejar.New(nil) // a browser's jar: it keys cookies by host and ignores the port
	browser := &http.Client{Jar: jar}
	for _, bd := range []*board{a, b} {
		for _, path := range []string{"/?token=" + bd.tok, "/", "/api/state", "/architecture", "/brand/icon-64.png", "/signout"} {
			resp, err := browser.Get(bd.ts.URL + path)
			if err != nil {
				t.Fatal(err)
			}
			resp.Body.Close()
			if len(resp.Header.Values("Set-Cookie")) != 0 {
				t.Errorf("GET %s set a cookie: %q", path, resp.Header.Values("Set-Cookie"))
			}
		}
		if _, out, _ := bd.call(t, "POST", "/api/session", "", `{"token":"`+bd.tok+`"}`); out["session"] == nil {
			t.Fatal("no session")
		}
	}
	if u, _ := url.Parse(a.ts.URL); len(jar.Cookies(u)) != 0 {
		t.Errorf("the browser holds cookies: %v", jar.Cookies(u))
	}
	sa, sb := a.session(t), b.session(t)
	for who, c := range map[string]struct {
		bd   *board
		sess string
		want int
	}{"a's session on a": {a, sa, 200}, "b's session on b": {b, sb, 200}, "a's session on b": {b, sa, 401}, "b's session on a": {a, sb, 401}, "a's token on b": {b, a.tok, 401}} {
		if st, _, _ := c.bd.call(t, "GET", "/api/state", c.sess, ""); st != c.want {
			t.Errorf("%s: %d, want %d", who, st, c.want)
		}
	}
	if st, _, _ := b.call(t, "POST", "/api/logout", sa, ""); st != 401 || func() int { s, _, _ := a.call(t, "GET", "/api/state", sa, ""); return s }() != 200 { // b cannot end a's session
		t.Errorf("a board ended another board's session: %d", st)
	}
}

// What the boards before this change set is deleted when a browser still brings it: this board's cookie name and the old board_token, on whatever answer, and nothing else.
func TestOldCookiesAreDeletedAndSignNobodyIn(t *testing.T) {
	b := startBoard(t, "tok-a", server.Board{Cookie: "farm.one-1"})
	del := func(names ...string) string {
		var out []string
		for _, n := range names {
			out = append(out, n+"=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict")
		}
		return strings.Join(out, "|")
	}
	for name, c := range map[string]struct{ cookie, want string }{
		"its own name": {"farm.one-1=tok-a", del("farm.one-1")}, "the name from before boards had their own": {"board_token=tok-a", del("board_token")}, "both": {"farm.one-1=x; board_token=y", del("farm.one-1", "board_token")},
		"among others": {"x=1; farm.one-1=tok-a; y=2", del("farm.one-1")}, "no value": {"farm.one-1=", del("farm.one-1")}, "another board's name": {"board_token_1=tok-a", ""}, "another name": {"other=tok-a", ""}, "none": {"", ""},
	} {
		hdr := map[string]string{}
		if c.cookie != "" {
			hdr["Cookie"] = c.cookie
		}
		for path, want := range map[string]int{"/api/state": 401, "/": 200, "/architecture": 200, "/brand/icon-64.png": 200, "/nope": 401, "/signout": 302} {
			st, _, h := b.get(path, hdr)
			if got := strings.Join(h.Values("Set-Cookie"), "|"); got != c.want || st != want { // a cookie signs nobody in, and the deletion comes with every answer
				t.Errorf("%s, GET %s: %d %q, want %d %q", name, path, st, got, want, c.want)
			}
		}
		hdr["Authorization"] = "Bearer tok-a"
		if st, _, h := b.get("/api/state", hdr); st != 200 || strings.Join(h.Values("Set-Cookie"), "|") != c.want {
			t.Errorf("%s with the token: %d %q", name, st, h.Values("Set-Cookie"))
		}
		if st, _, h := b.ask("POST", "/api/task", b.ts.Listener.Addr().String(), `{"key":"T1"}`, hdr); st != 200 || strings.Join(h.Values("Set-Cookie"), "|") != c.want {
			t.Errorf("%s, POST with the token: %d %q", name, st, h.Values("Set-Cookie"))
		}
	}
	if st, _, h := b.get("/?token=tok-a", map[string]string{"Cookie": "board_token=old"}); st != 302 || !strings.HasPrefix(h.Get("Location"), "/#ticket=") || strings.Join(h.Values("Set-Cookie"), "|") != del("board_token") {
		t.Errorf("an old link that brings an old cookie: %d %q %q", st, h.Get("Location"), h.Values("Set-Cookie"))
	}
	// the board that still names its cookie board_token clears it once; the default name is the one from the port
	old := startBoard(t, "tok-2", server.Board{Cookie: "board_token"})
	if _, _, h := old.get("/", map[string]string{"Cookie": "board_token=x"}); len(h.Values("Set-Cookie")) != 1 {
		t.Errorf("a board with the old cookie name: %q", h.Values("Set-Cookie"))
	}
	port := startBoard(t, "tok-3", server.Board{})
	name := server.CookieName(port.ts.Listener.Addr().(*net.TCPAddr).Port)
	if _, _, h := port.get("/", map[string]string{"Cookie": name + "=x; board_token=y"}); strings.Join(h.Values("Set-Cookie"), "|") != del(name, "board_token") {
		t.Errorf("a board with the default cookie name %s: %q", name, h.Values("Set-Cookie"))
	}
	// the wait route claims decisions: a cookie, whatever its name, is never enough
	for _, c := range []string{"farm.one-1=tok-a", "board_token=tok-a"} {
		if st, _, _ := b.get("/api/decisions/wait?cwd=/work&timeout=0", map[string]string{"Cookie": c}); st != 401 {
			t.Errorf("wait with cookie %s: %d, want 401", c, st)
		}
	}
	// the hook-only token never rides a cookie, under either name
	db, err := store.Open(filepath.Join(t.TempDir(), "h.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(db.Close)
	tok, hook := "tok-main", "tok-hook-only"
	srv := server.New(db, &tok, server.Board{Cookie: "farm.one-1"})
	srv.HookToken = &hook
	h := startServer(t, srv)
	for _, c := range []string{"farm.one-1=" + hook, "board_token=" + hook} {
		if st, _, _ := h.ask("POST", "/api/hook", h.ts.Listener.Addr().String(), "{}", map[string]string{"Cookie": c}); st != 401 {
			t.Errorf("hook with cookie %s: %d, want 401", c, st)
		}
	}
}

func TestHookRoutesPostToTheBoardOfTheFolder(t *testing.T) {
	root, _ := filepath.EvalSymlinks(t.TempDir())
	t.Setenv("HOME", root)
	boards := map[string]*board{}
	for _, n := range []string{"a", "inner", "b", "home", "default"} {
		boards[n] = startBoard(t, "tok-"+n, server.Board{})
	}
	mk := func(rel string) string {
		p := filepath.Join(root, rel)
		if err := os.MkdirAll(p, 0o755); err != nil {
			t.Fatal(err)
		}
		return p
	}
	tokenFile := func(name, content string, mode os.FileMode) string {
		p := filepath.Join(root, name)
		os.WriteFile(p, []byte(content), mode)
		os.Chmod(p, mode)
		return p
	}
	a, inner, b := mk("work/a"), mk("work/a/inner"), mk("work/b")
	mk("work/ab")
	mk("elsewhere")
	mk("proj")
	os.Symlink(a, filepath.Join(root, "link"))
	secret := mk("work/b/secret")
	route := func(dir string, to *board, tokFile string) map[string]any {
		return map[string]any{"dir": dir, "url": to.ts.URL, "token_file": tokFile}
	}
	routes := []any{
		route(a, boards["a"], tokenFile("a.token", boards["a"].tok+"\n", 0o600)),
		route(inner, boards["inner"], tokenFile("inner.token", boards["inner"].tok, 0o600)),
		route(b, boards["b"], tokenFile("b.token", boards["b"].tok, 0o600)),
		route(secret, boards["default"], tokenFile("secret.token", boards["default"].tok, 0o644)), // readable by others: that route cannot be used, and work/b's does not take its place
		route("~/proj", boards["home"], tokenFile("home.token", boards["home"].tok, 0o600)),
	}
	rawRoutes, _ := json.Marshal(routes)
	routesFile := filepath.Join(root, "routes.json")
	os.WriteFile(routesFile, rawRoutes, 0o644)
	def := boards["default"]
	t.Setenv("SHEEPDOG_ROUTES", routesFile)
	t.Setenv("SHEEPDOG_URL", def.ts.URL) // where hooks go when no route applies
	t.Setenv("SHEEPDOG_TOKEN", def.tok)
	t.Setenv("SHEEPDOG_HOOK_TOKEN", "")
	t.Setenv("BOARD_URL", "")
	t.Setenv("BOARD_TOKEN", "")
	n := 0
	send := func(cwd string) string {
		n++
		marker := fmt.Sprintf("marker-%d", n)
		out := hookViaCLI(t, fmt.Sprintf(`{"hook_event_name":"Notification","session_id":"s","cwd":%q,"message":%q}`, cwd, marker))
		if out != "" {
			t.Errorf("the hook printed %q", out)
		}
		return marker
	}
	where := func(marker string) string {
		var got []string
		for name, bd := range boards {
			if bd.has(marker) {
				got = append(got, name)
			}
		}
		return strings.Join(got, ",")
	}
	for _, c := range []struct{ cwd, board string }{
		{filepath.Join(a, "src"), "a"}, {a, "a"}, {filepath.Join(inner, "deep"), "inner"}, // the longest dir wins
		{filepath.Join(root, "work", "ab"), "default"},                 // /work/a is not a prefix of /work/ab
		{filepath.Join(b, "x"), "b"}, {filepath.Join(secret, "x"), ""}, // an open token file: the folder belongs to that route, so nothing is posted, to no board (not b, not default)
		{filepath.Join(root, "link", "src"), "a"},  // through a symlink
		{filepath.Join(root, "proj", "x"), "home"}, // ~ in the routes file
		{filepath.Join(root, "elsewhere"), "default"}, {"/", "default"},
	} {
		if got := where(send(c.cwd)); got != c.board {
			t.Errorf("a hook from %s went to %q, want %q", strings.TrimPrefix(c.cwd, root), got, c.board)
		}
	}
	for name, raw := range map[string]string{"a broken routes file": "{not json", "an empty one": "", "no routes": "[]"} { // the hook still reaches the default board, quietly
		os.WriteFile(routesFile, []byte(raw), 0o644)
		if got := where(send(filepath.Join(a, "src"))); got != "default" {
			t.Errorf("%s: a hook went to %q, want default", name, got)
		}
	}
	os.Remove(routesFile) // a missing file
	if got := where(send(filepath.Join(a, "src"))); got != "default" {
		t.Errorf("a missing routes file: a hook went to %q, want default", got)
	}
	os.WriteFile(routesFile, rawRoutes, 0o644)
	t.Setenv("SHEEPDOG_ROUTES", "") // and with the variable unset it is the old behaviour
	if got := where(send(filepath.Join(a, "src"))); got != "default" {
		t.Errorf("SHEEPDOG_ROUTES unset: a hook went to %q, want default", got)
	}
}
