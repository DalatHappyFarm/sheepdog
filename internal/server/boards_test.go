package server_test

import (
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/cookiejar"
	"net/http/httptest"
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
	}
	get := map[string]func(server.Board) string{
		"name":         func(b server.Board) string { return b.Name },
		"home_url":     func(b server.Board) string { return b.HomeURL },
		"cookie":       func(b server.Board) string { return b.Cookie },
		"canonical":    func(b server.Board) string { return b.Canonical },
		"session_idle": func(b server.Board) string { return b.SessionIdle },
	}
	long, url := strings.Repeat("a", 64), "http://example.com/"
	cases["name"].limit(long, long+"a") // 64 characters, not 65
	cases["cookie"].limit(long, long+"a")
	cases["session_idle"].limit(strings.Repeat("1h", 32), strings.Repeat("1h", 33))                         // 64 characters, not 66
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

func TestBoardNameAndHomeLinkAreInThePagesEscaped(t *testing.T) {
	name, home := `<b>"x" & 'y'</b>`, `http://127.0.0.1:8792/?a=1&b="2"`
	escName, escHome := "&lt;b&gt;&quot;x&quot; &amp; &#x27;y&#x27;&lt;/b&gt;", "http://127.0.0.1:8792/?a=1&amp;b=&quot;2&quot;"
	b := startBoard(t, "tok-1", server.Board{Name: name, HomeURL: home})
	_, page, _ := b.get("/", b.bearer())
	for _, want := range []string{"<title>" + escName + " - sheepdog</title>", `<div class="col2"><span>` + escName + `</span><div class=hl><a href="` + escHome + `">All boards</a><a href=/signout>Sign out</a></div></div>`} {
		if !strings.Contains(page, want) {
			t.Errorf("the board page lacks %s", want)
		}
	}
	if strings.Contains(page, `<b>"x"`) || strings.Contains(page, `href="`+home) {
		t.Error("the name or the address reached the page unescaped")
	}
	for _, ph := range []string{"{{TITLE}}", "{{BOARD}}", "{{HOME}}", "{{THEME_JS}}", "{{BASE_CSS}}"} {
		if strings.Contains(page, ph) {
			t.Errorf("%s was left in the board page", ph)
		}
	}
	html := map[string]string{"Accept": "text/html"}
	_, login, _ := b.get("/", html)
	if !strings.Contains(login, "<title>"+escName+" - sheepdog - sign in</title>") || !strings.Contains(login, "<span>"+escName+"</span>") || !strings.Contains(login, `<a class=btn href="`+escHome+`">`) || strings.Contains(login, `href="`+home) {
		t.Errorf("the sign-in page names the board and sends the farmer to the farm map, the address escaped: %s", login[:300])
	}
	for _, ph := range []string{"{{TITLE}}", "{{BOARD}}", "{{SIGNIN}}", "{{HOME_URL}}", "{{THEME_JS}}", "{{ERR}}"} {
		if strings.Contains(login, ph) {
			t.Errorf("%s was left in the sign-in page", ph)
		}
	}
	req, _ := http.NewRequest("POST", b.ts.URL+"/login", strings.NewReader("token=wrong"))
	req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	wrong, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != 401 || !strings.Contains(string(wrong), "open it from the farm map") || !strings.Contains(string(wrong), "<title>"+escName+" - sheepdog - sign in</title>") {
		t.Errorf("the wrong-token page of a farm board (no form, so no wrong-token line): %d", resp.StatusCode)
	}
	// nothing set: the plain pages, as before
	p := startBoard(t, "tok-2", server.Board{})
	_, plain, _ := p.get("/", p.bearer())
	_, plainLogin, _ := p.get("/", html)
	if !strings.Contains(plain, "<title>sheepdog</title>") || !strings.Contains(plain, `<div class="col2"><span>sheepdog</span></div>`) || strings.Contains(plain, "All boards") {
		t.Error("an unnamed board must keep the plain look")
	}
	if !strings.Contains(plainLogin, "<title>sheepdog - sign in</title>") || !strings.Contains(plainLogin, "<span>sheepdog</span>") {
		t.Error("an unnamed sign-in page must keep the plain look")
	}
	// the budget holds for a typical named board with a link, not only for the plain page
	typ := startBoard(t, "tok-3", server.Board{Name: "so-tay-vuon", HomeURL: "http://127.0.0.1:8792/"})
	_, typical, _ := typ.get("/", typ.bearer())
	if len(typical) >= 90*1000 {
		t.Errorf("a named board's page is %d bytes", len(typical))
	}
}

func TestFarmSignInPageIsInPlainWords(t *testing.T) {
	html := map[string]string{"Accept": "text/html"}
	farm := startBoard(t, "tok-1", server.Board{Name: "alpha", HomeURL: "http://localhost:8792/boards"})
	_, page, _ := farm.get("/", html)
	for _, want := range []string{"To see this board, open it from the farm map.", `<a class=btn href="http://localhost:8792/boards">Open the farm map</a>`} {
		if !strings.Contains(page, want) {
			t.Errorf("the farm board's sign-in page lacks %q", want)
		}
	}
	for _, jargon := range []string{"SHEEPDOG_TOKEN", "token", "Token", ".token", "<input", "<button", "binary"} { // no jargon, and no form to fill in
		if strings.Contains(page, jargon) {
			t.Errorf("the farm board's sign-in page says %q", jargon)
		}
	}
	// a board with no home URL is standalone: the token form stays, and so does what it says about the token
	alone := startBoard(t, "tok-2", server.Board{Name: "alpha"})
	_, form, _ := alone.get("/", html)
	for _, want := range []string{"<label for=t>Access token</label>", "<input id=t name=token", "SHEEPDOG_TOKEN", "<button>Sign in</button>"} {
		if !strings.Contains(form, want) {
			t.Errorf("the standalone sign-in page lacks %q", want)
		}
	}
	if strings.Contains(form, "farm map") || strings.Contains(form, "btn") {
		t.Error("the standalone sign-in page must not talk about a farm")
	}
	// a farm board has no token form, yet the API still takes a form post: the wrong token is 401, the right one signs in
	form2 := func(tok string) (int, string) {
		req, _ := http.NewRequest("POST", farm.ts.URL+"/login", strings.NewReader("token="+tok))
		req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
		resp, err := (&http.Client{CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}).Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		return resp.StatusCode, resp.Header.Get("Set-Cookie")
	}
	if st, c := form2("wrong"); st != 401 || c != "" {
		t.Errorf("a wrong token: %d %q", st, c)
	}
	if st, c := form2("tok-1"); st != 303 || !strings.HasPrefix(c, "board_token_") {
		t.Errorf("the right token: %d %q", st, c)
	}
}

func TestSignOutClearsTheCookie(t *testing.T) {
	farm := startBoard(t, "tok-1", server.Board{Name: "alpha", HomeURL: "http://localhost:8792/"})
	cookie := server.CookieName(farm.ts.Listener.Addr().(*net.TCPAddr).Port)
	browser := func() *http.Client {
		jar, _ := cookiejar.New(nil)
		return &http.Client{Jar: jar}
	}
	status := func(c *http.Client) int {
		resp, err := c.Get(farm.ts.URL + "/api/state")
		if err != nil {
			t.Fatal(err)
		}
		resp.Body.Close()
		return resp.StatusCode
	}
	c := browser()
	resp, err := c.Get(farm.ts.URL + "/?token=tok-1") // sign in; the 302 sets the cookie
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if status(c) != 200 {
		t.Fatal("not signed in")
	}
	resp, err = c.Get(farm.ts.URL + "/signout") // the link in the header
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if status(c) != 401 {
		t.Error("signing out left the browser signed in")
	}
	// what the answer says: a redirect to the front page, and both names cleared (the old name still signs in, so it must go too)
	st, body, h := farm.get("/signout", nil) // no token needed
	want := []string{cookie + "=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0", "board_token=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"}
	if st != 302 || h.Get("Location") != "/" || body != "" || strings.Join(h.Values("Set-Cookie"), "|") != strings.Join(want, "|") {
		t.Errorf("GET /signout: %d %q %q %q", st, h.Get("Location"), h.Values("Set-Cookie"), body)
	}
	// the board that still names its cookie board_token clears it once
	old := startBoard(t, "tok-2", server.Board{Cookie: "board_token"})
	if _, _, h := old.get("/signout", nil); len(h.Values("Set-Cookie")) != 1 || !strings.HasPrefix(h.Get("Set-Cookie"), "board_token=;") {
		t.Errorf("a board with the old cookie name: %q", h.Values("Set-Cookie"))
	}
	// a POST is not a sign-out
	if st, _, h := farm.ask("POST", "/signout", farm.ts.Listener.Addr().String(), "", farm.bearer()); st != 404 || len(h.Values("Set-Cookie")) != 0 {
		t.Errorf("POST /signout: %d %q", st, h.Values("Set-Cookie"))
	}
	// the link: on a board a farm runs, next to All boards, when there is a token to forget
	_, page, _ := farm.get("/", farm.bearer())
	if !strings.Contains(page, `<div class=hl><a href="http://localhost:8792/">All boards</a><a href=/signout>Sign out</a></div>`) {
		t.Error("the farm board has no sign-out link under its name")
	}
	db, err := store.Open(filepath.Join(t.TempDir(), "n.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { db.Close() })
	ts := httptest.NewServer(server.New(db, nil, server.Board{HomeURL: "http://localhost:8792/"})) // no token: nothing to sign out of
	t.Cleanup(ts.Close)
	resp, err = http.Get(ts.URL + "/")
	if err != nil {
		t.Fatal(err)
	}
	noAuth, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if !strings.Contains(string(noAuth), `<div class=hl><a href="http://localhost:8792/">All boards</a></div>`) || strings.Contains(string(noAuth), "signout") {
		t.Error("a board with no token has no sign-out link")
	}
	plain := startBoard(t, "tok-3", server.Board{Name: "alpha"}) // no home URL: the header is what it was, and a standalone board has no link either
	if _, page, _ := plain.get("/", plain.bearer()); strings.Contains(page, "signout") || strings.Contains(page, "class=hl") {
		t.Error("a board with no home URL must keep its plain header")
	}
}

func TestBoardsOnOneHostKeepEachOthersSignIn(t *testing.T) {
	signIn := func(c *http.Client, b *board) {
		t.Helper()
		resp, err := c.Get(b.ts.URL + "/?token=" + b.tok) // the 302 sets the cookie
		if err != nil {
			t.Fatal(err)
		}
		resp.Body.Close()
	}
	status := func(c *http.Client, b *board) int {
		t.Helper()
		resp, err := c.Get(b.ts.URL + "/api/state")
		if err != nil {
			t.Fatal(err)
		}
		resp.Body.Close()
		return resp.StatusCode
	}
	browser := func() *http.Client { // a cookie jar keys cookies by host and ignores the port, like a browser
		jar, _ := cookiejar.New(nil)
		return &http.Client{Jar: jar}
	}
	a, b := startBoard(t, "tok-a", server.Board{}), startBoard(t, "tok-b", server.Board{})
	c := browser()
	signIn(c, a)
	signIn(c, b)
	if sa, sb := status(c, a), status(c, b); sa != 200 || sb != 200 {
		t.Errorf("after signing into both: board a %d, board b %d; want both 200", sa, sb)
	}
	_, _, h := a.get("/?token=tok-a", nil)
	if want := server.CookieName(a.ts.Listener.Addr().(*net.TCPAddr).Port) + "="; !strings.HasPrefix(h.Get("Set-Cookie"), want) || !strings.HasPrefix(want, "board_token_") {
		t.Errorf("Set-Cookie %q must start with %s", h.Get("Set-Cookie"), want)
	}
	// without names of their own the later sign-in replaces the earlier one: the bug this prevents
	old1, old2 := startBoard(t, "tok-a", server.Board{Cookie: "board_token"}), startBoard(t, "tok-b", server.Board{Cookie: "board_token"})
	c = browser()
	signIn(c, old1)
	signIn(c, old2)
	if status(c, old1) != 401 || status(c, old2) != 200 {
		t.Error("two boards that share a cookie name are expected to sign each other out")
	}
	// the form sets the same named cookie
	form, _ := http.NewRequest("POST", a.ts.URL+"/login", strings.NewReader("token=tok-a"))
	form.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	resp, err := (&http.Client{CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}).Do(form)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != 303 || !strings.HasPrefix(resp.Header.Get("Set-Cookie"), "board_token_") || strings.HasPrefix(resp.Header.Get("Set-Cookie"), "board_token=") {
		t.Errorf("POST /login: %d %q", resp.StatusCode, resp.Header.Get("Set-Cookie"))
	}
}

func TestCookieNameIsChosenAndOldNameSignsIn(t *testing.T) {
	b := startBoard(t, "tok-a", server.Board{Cookie: "farm.one-1"})
	_, _, h := b.get("/?token=tok-a", nil)
	if c := h.Get("Set-Cookie"); !strings.HasPrefix(c, "farm.one-1=tok-a;") || !strings.Contains(c, "HttpOnly") || !strings.Contains(c, "SameSite=Strict") {
		t.Errorf("Set-Cookie: %q", c)
	}
	for name, c := range map[string]string{"its own name": "farm.one-1=tok-a", "the name from before boards had their own": "board_token=tok-a", "among others": "x=1; farm.one-1=tok-a; y=2"} {
		if st, _, _ := b.get("/api/state", map[string]string{"Cookie": c}); st != 200 {
			t.Errorf("%s: %d, want 200", name, st)
		}
	}
	for name, c := range map[string]string{"another board's name": "board_token_1=tok-a", "a wrong value": "farm.one-1=nope", "a wrong value, old name": "board_token=nope", "another name": "other=tok-a", "no value": "farm.one-1="} {
		if st, _, _ := b.get("/api/state", map[string]string{"Cookie": c}); st != 401 {
			t.Errorf("%s: %d, want 401", name, st)
		}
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
	tok, hook := "tok-main", "tok-hook-only"
	srv := server.New(db, &tok, server.Board{Cookie: "farm.one-1"})
	srv.HookToken = &hook
	ts := httptest.NewServer(srv)
	t.Cleanup(func() { ts.Close(); db.Close() })
	for _, c := range []string{"farm.one-1=" + hook, "board_token=" + hook} {
		req, _ := http.NewRequest("POST", ts.URL+"/api/hook", strings.NewReader("{}"))
		req.Header.Set("Cookie", c)
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		resp.Body.Close()
		if resp.StatusCode != 401 {
			t.Errorf("hook with cookie %s: %d, want 401", c, resp.StatusCode)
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
