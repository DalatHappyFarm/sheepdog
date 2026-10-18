package store

import (
	"net/url"
	"strings"
	"unicode/utf8"
)

// IsHTTPURL says whether u is an absolute http or https URL with a host, at most 2048 characters, with no spaces or control characters.
func IsHTTPURL(u string) bool {
	if utf8.RuneCountInString(u) > 2048 || strings.IndexFunc(u, func(r rune) bool { return r <= ' ' || r == 0x7f }) >= 0 {
		return false
	}
	p, err := url.Parse(u)
	return err == nil && (p.Scheme == "http" || p.Scheme == "https") && p.Hostname() != ""
}
