package cli

import (
	"encoding/json"
	"errors"
	"io"
	"os"
	"sort"
	"strings"
	"syscall"

	"github.com/DalatHappyFarm/sheepdog/internal/store"
)

// routeFor says where a hook from cwd goes when SHEEPDOG_ROUTES names a JSON file,
//
//	[{"dir": "/abs/path", "url": "http://127.0.0.1:8770", "token_file": "/abs/token"}, ...]
//
// The route is the entry whose dir is the longest prefix of cwd (whole folders; ~ expanded, symlinks resolved, like the allowlist; a tie goes to the first in the file),
// and it is the only one that can take the hook. matched is false when no route holds cwd (no file, a broken one, no dir above cwd): the hook then goes where it
// always went. When one does, url and token are its own, or both empty when it cannot be used (a url that is not http or https, a token file that is not an absolute
// path to a plain file only its owner can read, or that is missing or empty): the hook then posts nothing, to no board, since the folder belongs to that board and
// no other may get what its sessions say.
func routeFor(cwd string) (url, token string, matched bool) {
	path := store.ExpandHome(os.Getenv("SHEEPDOG_ROUTES"))
	if path == "" || !strings.HasPrefix(cwd, "/") {
		return
	}
	f, _, err := openPlain(path)
	if err != nil {
		return
	}
	defer f.Close()
	raw, _ := io.ReadAll(io.LimitReader(f, 1<<20))
	var routes []any
	if json.Unmarshal(raw, &routes) != nil {
		return
	}
	type hit struct {
		dir string
		m   map[string]any
	}
	var hits []hit
	real := store.RealPath(cwd)
	for _, e := range routes {
		m, _ := e.(map[string]any)
		dir, _ := m["dir"].(string)
		if dir = store.ExpandHome(dir); strings.HasPrefix(dir, "/") {
			if d := store.RealPath(dir); store.Under(real, d) {
				hits = append(hits, hit{d, m})
			}
		}
	}
	if len(hits) == 0 {
		return
	}
	sort.SliceStable(hits, func(i, j int) bool { return len(hits[i].dir) > len(hits[j].dir) }) // the longest dir first; a tie keeps file order
	u, _ := hits[0].m["url"].(string)
	tf, _ := hits[0].m["token_file"].(string)
	if tf = store.ExpandHome(tf); store.IsHTTPURL(u) && strings.HasPrefix(tf, "/") {
		if t := readToken(tf); t != "" {
			return strings.TrimRight(u, "/"), t, true
		}
	}
	return "", "", true
}

var errNotPlain = errors.New("not a plain file")

// openPlain opens a plain file for reading and never waits for anything else: a FIFO with no writer blocks open(2) for ever, and a hook must not hold Claude up.
// A folder, a device, a socket or a FIFO is refused before it is opened (stat opens nothing), and the open itself does not wait, in case the path changed since.
func openPlain(path string) (*os.File, os.FileInfo, error) {
	if st, err := os.Stat(path); err != nil || !st.Mode().IsRegular() {
		return nil, nil, errNotPlain
	}
	f, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NONBLOCK, 0)
	if err != nil {
		return nil, nil, err
	}
	if st, err := f.Stat(); err == nil && st.Mode().IsRegular() {
		return f, st, nil
	}
	f.Close()
	return nil, nil, errNotPlain
}

// readToken is the token in a file; "" for a file that is not a plain file only its owner can read (a token that others can read is not a secret).
func readToken(path string) string {
	f, st, err := openPlain(path)
	if err != nil {
		return ""
	}
	defer f.Close()
	if st.Mode().Perm()&0o077 != 0 {
		return ""
	}
	b, _ := io.ReadAll(io.LimitReader(f, 4096))
	return strings.TrimSpace(string(b))
}
