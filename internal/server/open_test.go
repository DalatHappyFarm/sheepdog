package server_test

import (
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"sync/atomic"
	"testing"
)

// fakeOpeners puts an `open` and an `xdg-open` on PATH that write their first argument to the returned file, so a test never starts a browser.
func fakeOpeners(t *testing.T) string {
	t.Helper()
	dir := t.TempDir()
	out := filepath.Join(dir, "argv")
	for _, n := range []string{"open", "xdg-open"} {
		if err := os.WriteFile(filepath.Join(dir, n), []byte("#!/bin/sh\nprintf '%s' \"$1\" > '"+out+"'\n"), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	t.Setenv("PATH", dir)
	return out
}

func TestOpenSignsABrowserInWithAOneTimeTicket(t *testing.T) {
	e := newEnv(t)
	argv := fakeOpeners(t)
	code, out, errs := e.cli("open")
	got, _ := os.ReadFile(argv)
	if m := regexp.MustCompile(`^` + regexp.QuoteMeta(e.ts.URL) + `/#ticket=([0-9a-f]{64})$`).FindStringSubmatch(string(got)); code != 0 || out != "" || errs != "" || m == nil {
		t.Fatalf("open: exit %d, stdout %q, stderr %q, the opener got %q", code, out, errs, got)
	} else {
		if st, _ := e.postTok("/api/session", obj{"ticket": m[1]}, ""); st != 200 { // the ticket is good, once
			t.Errorf("the ticket of open: %d", st)
		}
		if st, _ := e.postTok("/api/session", obj{"ticket": m[1]}, ""); st != 401 {
			t.Errorf("the ticket of open, twice: %d", st)
		}
	}
	// --print: the address on stdout, nothing opened
	os.Remove(argv)
	code, out, errs = e.cli("open", "--print")
	if m := regexp.MustCompile(`^` + regexp.QuoteMeta(e.ts.URL) + `/#ticket=([0-9a-f]{64})\n$`).FindStringSubmatch(out); code != 0 || errs != "" || m == nil {
		t.Fatalf("open --print: exit %d, stdout %q, stderr %q", code, out, errs)
	} else if st, _ := e.postTok("/api/session", obj{"ticket": m[1]}, ""); st != 200 {
		t.Errorf("the ticket of open --print: %d", st)
	}
	if _, err := os.Stat(argv); err == nil {
		t.Error("open --print started the opener")
	}
	if code, _, errs := e.cli("open", "--print=1"); code != 2 || !strings.Contains(errs, "ignored explicit argument") {
		t.Errorf("--print=1: exit %d, stderr %q", code, errs)
	}
	if code, _, errs := e.cli("open", "now"); code != 2 || !strings.Contains(errs, "unrecognized arguments: now") {
		t.Errorf("open now: exit %d, stderr %q", code, errs)
	}
}

func TestOpenFailsInOneLineAndNeverFollowsARedirect(t *testing.T) {
	e := newEnv(t)
	argv := fakeOpeners(t)
	t.Setenv("SHEEPDOG_TOKEN", "wrong")
	if code, _, errs := e.cli("open"); code != 1 || errs != "error 401: unauthorized\n" {
		t.Errorf("a wrong token: exit %d, stderr %q", code, errs)
	}
	var seen atomic.Int32 // a board that answers with a redirect to somewhere else: the token must not follow it
	other := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { seen.Add(1) }))
	defer other.Close()
	redirect := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, other.URL+"/api/tickets", http.StatusTemporaryRedirect)
	}))
	defer redirect.Close()
	t.Setenv("SHEEPDOG_URL", redirect.URL)
	t.Setenv("SHEEPDOG_TOKEN", token)
	if code, _, errs := e.cli("open"); code != 1 || !strings.HasPrefix(errs, "error 307:") || seen.Load() != 0 {
		t.Errorf("a redirect: exit %d, stderr %q, the other address was asked %d times", code, errs, seen.Load())
	}
	other.Close()
	t.Setenv("SHEEPDOG_URL", other.URL) // nothing listens
	if code, _, errs := e.cli("open"); code != 1 || !strings.HasPrefix(errs, "cannot reach ") || strings.Count(errs, "\n") != 1 {
		t.Errorf("no board: exit %d, stderr %q", code, errs)
	}
	t.Setenv("SHEEPDOG_URL", e.ts.URL)
	t.Setenv("PATH", t.TempDir()) // no opener at all
	if code, out, errs := e.cli("open"); code != 1 || out != "" || !strings.Contains(errs, "cannot open the browser") || !strings.Contains(errs, "--print") || strings.Count(errs, "\n") != 1 {
		t.Errorf("no opener: exit %d, stdout %q, stderr %q", code, out, errs)
	}
	if _, err := os.Stat(argv); err == nil {
		t.Error("an opener ran after a failure")
	}
}

// The page signs in with a ticket, or the form: no link signs in with the token, which a browser would keep in its history (the page only clears a #token= from the address).
func TestThePageHasNoTokenFragmentSignIn(t *testing.T) {
	e := newEnv(t)
	_, page, _ := e.do("GET", "/", nil, nil)
	if strings.Contains(string(page), "return{[m[1]]:") || !strings.Contains(string(page), "m[1]=='ticket'") {
		t.Error("the board page reads the fragment as a sign-in whatever its name, not only #ticket=")
	}
}
