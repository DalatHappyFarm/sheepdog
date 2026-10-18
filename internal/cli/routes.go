package cli

import (
	"encoding/json"
	"io"
	"os"
	"sort"
	"strings"

	"github.com/DalatHappyFarm/sheepdog/internal/store"
)

// routeFor says where a hook from cwd goes when SHEEPDOG_ROUTES names a JSON file,
//
//	[{"dir": "/abs/path", "url": "http://127.0.0.1:8770", "token_file": "/abs/token"}, ...]
//
// It is the route whose dir is the longest prefix of cwd (whole folders; ~ expanded, symlinks resolved, like the allowlist), with the token read from its
// token_file. ok is false when no route applies: no file, a broken one, no dir above cwd, or a token file that is missing, empty or readable by group or
// others (such a route counts as no route, and a shorter one may apply).
func routeFor(cwd string) (url, token string, ok bool) {
	path := store.ExpandHome(os.Getenv("SHEEPDOG_ROUTES"))
	if path == "" || !strings.HasPrefix(cwd, "/") {
		return
	}
	f, err := os.Open(path)
	if err != nil {
		return
	}
	defer f.Close()
	raw, _ := io.ReadAll(io.LimitReader(f, 1<<20))
	var routes []any
	if json.Unmarshal(raw, &routes) != nil {
		return
	}
	type hit struct{ dir, url, tokenFile string }
	var hits []hit
	real := store.RealPath(cwd)
	for _, e := range routes {
		m, _ := e.(map[string]any)
		dir, _ := m["dir"].(string)
		u, _ := m["url"].(string)
		tf, _ := m["token_file"].(string)
		if dir, tf = store.ExpandHome(dir), store.ExpandHome(tf); strings.HasPrefix(dir, "/") && strings.HasPrefix(tf, "/") && store.IsHTTPURL(u) {
			if d := store.RealPath(dir); store.Under(real, d) {
				hits = append(hits, hit{d, strings.TrimRight(u, "/"), tf})
			}
		}
	}
	sort.SliceStable(hits, func(i, j int) bool { return len(hits[i].dir) > len(hits[j].dir) }) // the longest dir first; a tie keeps file order
	for _, h := range hits {
		if t := readToken(h.tokenFile); t != "" {
			return h.url, t, true
		}
	}
	return
}

// readToken is the token in a file; "" for a file that is not a plain file only its owner can read (a token that others can read is not a secret).
func readToken(path string) string {
	f, err := os.Open(path)
	if err != nil {
		return ""
	}
	defer f.Close()
	if st, err := f.Stat(); err != nil || !st.Mode().IsRegular() || st.Mode().Perm()&0o077 != 0 {
		return ""
	}
	b, _ := io.ReadAll(io.LimitReader(f, 4096))
	return strings.TrimSpace(string(b))
}
