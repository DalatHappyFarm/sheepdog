package main

import (
	"fmt"
	"io"
	"net"
	"os"
	"path/filepath"
	"runtime/debug"
	"strings"
	"testing"
	"time"
)

func TestVersionOfPrefersTheReleaseThenTheCommit(t *testing.T) {
	commit := []debug.BuildSetting{{Key: "vcs.revision", Value: "0123456789abcdef0123"}, {Key: "vcs.modified", Value: "true"}}
	for _, c := range []struct {
		info *debug.BuildInfo
		want string
	}{
		{&debug.BuildInfo{Main: debug.Module{Version: "v0.1.0"}}, "v0.1.0"},
		{&debug.BuildInfo{Main: debug.Module{Version: "(devel)"}, Settings: commit}, "devel 0123456789ab-dirty"},
		{&debug.BuildInfo{Main: debug.Module{Version: "(devel)"}}, "devel"},
		{nil, "unknown"},
	} {
		if got := versionOf(c.info); got != c.want {
			t.Errorf("got %q want %q", got, c.want)
		}
	}
}

func TestDefaultDataDirFallsBackToTheOldFolder(t *testing.T) {
	h := t.TempDir()
	t.Setenv("HOME", h)
	n, o := filepath.Join(h, ".local/share/sheepdog/board.db"), filepath.Join(h, ".local/share/agent-board/board.db")
	if got := dataDB(); got != n { // nothing yet: the new folder is made
		t.Errorf("got %s want %s", got, n)
	}
	if st, err := os.Stat(filepath.Dir(n)); err != nil || !st.IsDir() {
		t.Error("the new folder was not made")
	}
	os.MkdirAll(filepath.Dir(o), 0o755)
	os.WriteFile(o, nil, 0o644)
	if got := dataDB(); got != o { // only the old file exists
		t.Errorf("got %s want %s", got, o)
	}
	os.WriteFile(n, nil, 0o644)
	if got := dataDB(); got != n { // the new one wins once it exists
		t.Errorf("got %s want %s", got, n)
	}
}

func TestPurgeRefusesWithoutAnAllowlistOrMode(t *testing.T) {
	t.Setenv("SHEEPDOG_ALLOW", "")
	db := filepath.Join(t.TempDir(), "x.db")
	if got := purge([]string{"--outside-allow", "--db", db}); got != 1 {
		t.Errorf("empty allowlist: exit %d, want 1", got)
	}
	if got := purge([]string{"--allow", "/x", "--db", db}); got != 2 {
		t.Errorf("no --outside-allow: exit %d, want 2", got)
	}
	if got := purge([]string{"--outside-allow", "--allow", "/x", "--db", db}); got != 1 { // the database does not exist: purge never creates one
		t.Errorf("missing database: exit %d, want 1", got)
	}
}

func TestServeRefusesEqualMainAndHookTokens(t *testing.T) {
	t.Setenv("SHEEPDOG_TOKEN", "same-token")
	for name, c := range map[string]struct {
		env  string
		args []string
	}{"env": {"same-token", nil}, "flag": {"", []string{"--hook-token", "same-token"}}} {
		t.Setenv("SHEEPDOG_HOOK_TOKEN", c.env)
		db := filepath.Join(t.TempDir(), "x.db")
		done := make(chan int, 1)
		go func() { done <- serve(append([]string{"--port", "0", "--db", db}, c.args...)) }() // without the refusal it would start and block
		select {
		case got := <-done: // a hook-only token that is the main token would let a hook-only session decide
			if got != 1 {
				t.Errorf("%s: exit %d, want 1", name, got)
			}
		case <-time.After(5 * time.Second):
			t.Fatalf("%s: serve started instead of refusing", name)
		}
		if _, err := os.Stat(db); err == nil {
			t.Errorf("%s: the refusal must come before the database is opened", name)
		}
	}
}

func TestServeRefusesBadBoardSettings(t *testing.T) {
	t.Setenv("SHEEPDOG_TOKEN", "a-token")
	t.Setenv("SHEEPDOG_HOOK_TOKEN", "")
	for name, c := range map[string]struct {
		args []string
		env  [4]string // SHEEPDOG_NAME, SHEEPDOG_HOME_URL, SHEEPDOG_COOKIE, SHEEPDOG_CANONICAL_URL
	}{
		"name flag":                      {args: []string{"--name", "x{y"}},
		"home flag":                      {args: []string{"--home-url", "javascript:alert(1)"}},
		"home flag, a bad port":          {args: []string{"--home-url", "http://example.com:abc"}},
		"cookie flag":                    {args: []string{"--cookie-name", "a b"}},
		"canonical flag":                 {args: []string{"--canonical-url", "localhost:8770"}},
		"canonical flag, port range":     {args: []string{"--canonical-url", "http://localhost:99999"}},
		"name env":                       {env: [4]string{"x}y", "", "", ""}},
		"home env":                       {env: [4]string{"", "ftp://example.com/", "", ""}},
		"cookie env":                     {env: [4]string{"", "", "a;b", ""}},
		"canonical env":                  {env: [4]string{"", "", "", "ftp://localhost/"}},
		"flag over a good env":           {args: []string{"--name", "tab\there"}, env: [4]string{"fine", "", "", ""}},
		"canonical flag over a good env": {args: []string{"--canonical-url", "http://%6Cocalhost:8770"}, env: [4]string{"", "", "", "http://localhost:8770"}},
	} {
		t.Setenv("SHEEPDOG_NAME", c.env[0])
		t.Setenv("SHEEPDOG_HOME_URL", c.env[1])
		t.Setenv("SHEEPDOG_COOKIE", c.env[2])
		t.Setenv("SHEEPDOG_CANONICAL_URL", c.env[3])
		db := filepath.Join(t.TempDir(), "x.db")
		done := make(chan int, 1)
		go func() { done <- serve(append([]string{"--port", "0", "--db", db}, c.args...)) }() // without the refusal it would start and block
		select {
		case got := <-done:
			if got != 1 {
				t.Errorf("%s: exit %d, want 1", name, got)
			}
		case <-time.After(5 * time.Second):
			t.Fatalf("%s: serve started instead of refusing", name)
		}
		if _, err := os.Stat(db); err == nil {
			t.Errorf("%s: the refusal must come before the database is opened", name)
		}
	}
}

// ipv6 skips a test on a machine with no IPv6 loopback, and returns a free port that both loopback addresses have.
func ipv6(t *testing.T) int {
	t.Helper()
	l, err := net.Listen("tcp", "[::1]:0")
	if err != nil {
		t.Skip("no IPv6 loopback:", err)
	}
	defer l.Close()
	return l.Addr().(*net.TCPAddr).Port
}

// Chrome tries [::1] first for localhost: a board addressed as localhost must hold every loopback address that name has, or a program on [::1]:<port> becomes its origin.
func TestLocalhostCanonicalListensOnEveryLoopbackAddress(t *testing.T) {
	port := ipv6(t)
	lns, err := listenAll("127.0.0.1", port, fmt.Sprintf("http://localhost:%d", port))
	if err != nil {
		t.Fatal(err)
	}
	var got []string
	for _, l := range lns {
		got = append(got, l.Addr().String())
		l.Close()
	}
	if want := fmt.Sprintf("127.0.0.1:%d [::1]:%d", port, port); strings.Join(got, " ") != want {
		t.Errorf("listening on %v, want %s", got, want)
	}
	for _, c := range []string{"http://127.0.0.1:%d", "http://[::1]:%d", "", "http://board.invalid:%d"} { // an IP literal, no URL, a name that resolves to nothing: host:port only
		if strings.Contains(c, "%d") {
			c = fmt.Sprintf(c, port)
		}
		lns, err := listenAll("127.0.0.1", port, c)
		if err != nil || len(lns) != 1 {
			t.Errorf("canonical %q: %d listeners, %v, want 1", c, len(lns), err)
		}
		for _, l := range lns {
			l.Close()
		}
	}
}

func TestLocalhostCanonicalRefusesWhenAnAddressIsTaken(t *testing.T) {
	port := ipv6(t)
	held, err := net.Listen("tcp", fmt.Sprintf("[::1]:%d", port)) // a program on [::1]:<port>
	if err != nil {
		t.Fatal(err)
	}
	defer held.Close()
	_, err = listenAll("127.0.0.1", port, fmt.Sprintf("http://localhost:%d", port))
	want := fmt.Sprintf("cannot listen on [::1]:%d (an address of localhost, the canonical host): address already in use", port)
	if err == nil || err.Error() != want {
		t.Fatalf("got %v, want %q", err, want)
	}
	l, err := net.Listen("tcp", fmt.Sprintf("127.0.0.1:%d", port)) // nothing is left bound
	if err != nil {
		t.Errorf("the first listener was not closed: %v", err)
	} else {
		l.Close()
	}
	// and serve ends with exit 1 and that one line
	t.Setenv("SHEEPDOG_TOKEN", "a-token")
	t.Setenv("SHEEPDOG_HOOK_TOKEN", "")
	t.Setenv("SHEEPDOG_CANONICAL_URL", "")
	oe := os.Stderr
	r, w, _ := os.Pipe()
	os.Stderr = w
	code := serve([]string{"--port", fmt.Sprint(port), "--db", filepath.Join(t.TempDir(), "x.db"), "--canonical-url", fmt.Sprintf("http://localhost:%d", port)})
	w.Close()
	os.Stderr = oe
	out, _ := io.ReadAll(r)
	if code != 1 || string(out) != "sheepdog: "+want+"\n" {
		t.Errorf("serve: exit %d, stderr %q", code, out)
	}
}
