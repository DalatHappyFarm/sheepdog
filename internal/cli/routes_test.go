package cli

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

// routing is a temp tree: dirs under root, token files with chosen modes, and a routes file written from entries.
type routing struct {
	t    *testing.T
	root string // symlinks resolved, so expected urls and dirs compare plainly
}

func newRouting(t *testing.T) *routing {
	t.Helper()
	root, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	t.Setenv("HOME", root)
	t.Chdir(root) // so a relative dir or token file would resolve to something real, and must be refused for being relative
	return &routing{t, root}
}

func (r *routing) dir(rel string) string {
	r.t.Helper()
	p := filepath.Join(r.root, rel)
	if err := os.MkdirAll(p, 0o755); err != nil {
		r.t.Fatal(err)
	}
	return p
}

func (r *routing) token(name, content string, mode os.FileMode) string {
	r.t.Helper()
	p := filepath.Join(r.root, name)
	if err := os.WriteFile(p, []byte(content), mode); err != nil {
		r.t.Fatal(err)
	}
	if err := os.Chmod(p, mode); err != nil { // the umask must not decide the mode under test
		r.t.Fatal(err)
	}
	return p
}

// routes writes the routes file and points SHEEPDOG_ROUTES at it; raw is written as is when it is a string, else marshalled.
func (r *routing) routes(raw any) {
	r.t.Helper()
	b, ok := raw.(string)
	if !ok {
		j, err := json.Marshal(raw)
		if err != nil {
			r.t.Fatal(err)
		}
		b = string(j)
	}
	p := filepath.Join(r.root, "routes.json")
	if err := os.WriteFile(p, []byte(b), 0o644); err != nil {
		r.t.Fatal(err)
	}
	r.t.Setenv("SHEEPDOG_ROUTES", p)
}

func route(dir, url, tokenFile string) map[string]any {
	return map[string]any{"dir": dir, "url": url, "token_file": tokenFile}
}

func (r *routing) want(cwd, wantURL, wantToken string) {
	r.t.Helper()
	url, tok, ok := routeFor(cwd)
	if (url != wantURL || tok != wantToken) || ok != (wantURL != "") {
		r.t.Errorf("routeFor(%q) = %q, %q, %v; want %q, %q", cwd, url, tok, ok, wantURL, wantToken)
	}
}

func TestRouteIsTheLongestDirThatContainsTheFolder(t *testing.T) {
	r := newRouting(t)
	a, inner, b := r.dir("a"), r.dir("a/inner"), r.dir("b")
	r.dir("ab")
	r.dir("elsewhere")
	ta, ti, tb := r.token("a.token", "tok-a\n", 0o600), r.token("i.token", "  tok-inner  ", 0o600), r.token("b.token", "tok-b", 0o400)
	r.routes([]any{route(a, "http://127.0.0.1:8770", ta), route(inner, "http://127.0.0.1:8771/", ti), route(b, "https://farm.example.com/boards/b", tb)})
	r.want(filepath.Join(a, "src"), "http://127.0.0.1:8770", "tok-a")                // inside; the token loses its newline
	r.want(a, "http://127.0.0.1:8770", "tok-a")                                      // the folder itself
	r.want(filepath.Join(inner, "deep", "er"), "http://127.0.0.1:8771", "tok-inner") // the longest dir wins; the trailing slash of the url goes
	r.want(filepath.Join(a, "other"), "http://127.0.0.1:8770", "tok-a")
	r.want(filepath.Join(r.root, "ab"), "", "")                                 // /a is not a prefix of /ab: whole folders only
	r.want(filepath.Join(r.root, "ab", "x"), "", "")                            //
	r.want(filepath.Join(b, "x"), "https://farm.example.com/boards/b", "tok-b") // an owner-read-only token file is fine
	r.want(filepath.Join(r.root, "elsewhere"), "", "")
	r.want("", "", "")             // no folder at all
	r.want("relative/dir", "", "") // not absolute
}

func TestRouteResolvesSymlinksAndHome(t *testing.T) {
	r := newRouting(t)
	real := r.dir("work/alpha")
	if err := os.Symlink(real, filepath.Join(r.root, "link")); err != nil {
		t.Fatal(err)
	}
	tok := r.token("secrets.token", "tok-home", 0o600)
	r.routes([]any{route("~/work/alpha", "http://127.0.0.1:8770", "~/secrets.token")}) // ~ in the dir and in the token file
	r.want(filepath.Join(r.root, "link", "src"), "http://127.0.0.1:8770", "tok-home")  // a symlink into the dir
	r.want(filepath.Join(real, "src"), "http://127.0.0.1:8770", "tok-home")
	r.routes([]any{route(filepath.Join(r.root, "link"), "http://127.0.0.1:8770", tok)}) // a symlink as the dir
	r.want(filepath.Join(real, "src"), "http://127.0.0.1:8770", "tok-home")
	t.Setenv("SHEEPDOG_ROUTES", "~/routes.json") // and in the name of the routes file
	r.want(filepath.Join(real, "src"), "http://127.0.0.1:8770", "tok-home")
}

func TestRouteWithAnUnusableTokenFileCountsAsNoRoute(t *testing.T) {
	r := newRouting(t)
	outer, secret := r.dir("outer"), r.dir("outer/secret")
	good := r.token("good.token", "tok-outer", 0o600)
	cwd := filepath.Join(secret, "x")
	for name, tf := range map[string]string{
		"group-readable": r.token("g.token", "tok-g", 0o640), "world-readable": r.token("w.token", "tok-w", 0o604), "group-writable": r.token("gw.token", "tok-gw", 0o620),
		"empty": r.token("e.token", "", 0o600), "blank": r.token("b.token", " \n", 0o600), "missing": filepath.Join(r.root, "missing.token"), "a folder": r.dir("tokendir"),
		"relative": "good.token",
	} {
		r.routes([]any{route(outer, "http://127.0.0.1:8770", good), route(secret, "http://127.0.0.1:8771", tf)})
		url, tok, ok := routeFor(cwd)
		if url != "http://127.0.0.1:8770" || tok != "tok-outer" || !ok { // the more specific route is dropped; the shorter one still applies
			t.Errorf("%s: routeFor = %q, %q, %v; want the outer route", name, url, tok, ok)
		}
		r.routes([]any{route(secret, "http://127.0.0.1:8771", tf)})
		if url, tok, ok := routeFor(cwd); ok || url != "" || tok != "" {
			t.Errorf("%s alone: routeFor = %q, %q, %v; want no route", name, url, tok, ok)
		}
	}
}

func TestBrokenRoutesFilesAndEntriesAreNoRoutes(t *testing.T) {
	r := newRouting(t)
	a := r.dir("a")
	tok := r.token("a.token", "tok-a", 0o600)
	cwd := filepath.Join(a, "x")
	good := route(a, "http://127.0.0.1:8770", tok)
	for name, raw := range map[string]any{
		"empty file": "", "not json": "not json", "an object": `{"dir":"x"}`, "a string": `"x"`, "null": "null", "trailing garbage": `[] x`, "truncated": `[{"dir":`,
		"entries that are not objects": []any{1, "x", nil, []any{}},
		"no dir":                       []any{map[string]any{"url": "http://127.0.0.1:8770", "token_file": tok}},
		"no url":                       []any{map[string]any{"dir": a, "token_file": tok}},
		"no token_file":                []any{map[string]any{"dir": a, "url": "http://127.0.0.1:8770"}},
		"fields of the wrong type":     []any{map[string]any{"dir": 1, "url": []any{}, "token_file": true}},
		"relative dir":                 []any{route("a", "http://127.0.0.1:8770", tok)},
		"empty dir":                    []any{route("", "http://127.0.0.1:8770", tok)},
		"relative token file":          []any{route(a, "http://127.0.0.1:8770", "a.token")},
		"a url that is not http":       []any{route(a, "ftp://127.0.0.1:8770", tok)},
		"a url with no host":           []any{route(a, "http://", tok)},
		"a javascript url":             []any{route(a, "javascript:alert(1)", tok)},
		"a url with a space":           []any{route(a, "http://127.0.0.1:8770/a b", tok)},
	} {
		r.routes(raw)
		if url, tk, ok := routeFor(cwd); ok || url != "" || tk != "" {
			t.Errorf("%s: routeFor = %q, %q, %v; want no route", name, url, tk, ok)
		}
	}
	r.routes([]any{1, "x", nil, map[string]any{"dir": 1}, route("a", "x", "y"), good}) // one good entry among broken ones still works
	r.want(cwd, "http://127.0.0.1:8770", "tok-a")
	r.routes([]any{good, route(a, "http://127.0.0.1:9999", tok)}) // the same dir twice: the first wins
	r.want(cwd, "http://127.0.0.1:8770", "tok-a")
	t.Setenv("SHEEPDOG_ROUTES", filepath.Join(r.root, "no-such-file.json"))
	r.want(cwd, "", "")
	t.Setenv("SHEEPDOG_ROUTES", r.root) // a folder
	r.want(cwd, "", "")
	t.Setenv("SHEEPDOG_ROUTES", "")
	r.want(cwd, "", "")
}

func TestRootDirRoutesEveryFolder(t *testing.T) {
	r := newRouting(t)
	tok := r.token("all.token", "tok-all", 0o600)
	r.routes([]any{route("/", "http://127.0.0.1:8770", tok)})
	r.want(filepath.Join(r.root, "anywhere"), "http://127.0.0.1:8770", "tok-all")
}
