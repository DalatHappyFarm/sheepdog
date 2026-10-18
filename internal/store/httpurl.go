package store

import (
	"net/url"
	"strings"
	"unicode/utf8"
)

// IsHTTPURL says whether u is an absolute http or https URL with a host, at most 2048 characters, with no spaces or control characters, and no % before
// the path (a % can hide a character from a check). sheepdog.py's is_http_url accepts exactly the same URLs; contract/board-cases.json holds the cases both read.
func IsHTTPURL(u string) bool {
	if utf8.RuneCountInString(u) > 2048 || strings.IndexFunc(u, func(r rune) bool { return r <= ' ' || r == 0x7f }) >= 0 {
		return false
	}
	p, err := url.Parse(u)
	if err != nil || (p.Scheme != "http" && p.Scheme != "https") || p.Hostname() == "" {
		return false
	}
	_, rest, _ := strings.Cut(u, "//") // the user, host and port: up to the first / ? or #
	if i := strings.IndexAny(rest, "/?#"); i >= 0 {
		rest = rest[:i]
	}
	return !strings.Contains(rest, "%")
}
