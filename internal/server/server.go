// Package server is the HTTP side of the board: the router, auth, the pages, the long-poll. It is a port of Handler in sheepdog.py;
// the routes, status codes, headers and JSON shapes are the same, and the contract test holds it to that.
package server

import (
	"bytes"
	"crypto/subtle"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"
	"unicode"
	"unicode/utf8"

	"github.com/DalatHappyFarm/sheepdog"
	"github.com/DalatHappyFarm/sheepdog/internal/store"
)

const (
	bodyMax = 1 << 20
	hookMax = 8 << 20
	waitMax = 55 // the longest long-poll, seconds
)

type route struct {
	method, pattern, name, doc string
	rx                         *regexp.Regexp
}

// routes is the router: the /architecture page is generated from this table.
var routes = []route{
	{"GET", `/`, "page", "the board page, one HTML document: the same for everyone, it holds no board data (the page signs in by itself)", nil},
	{"GET", `/architecture`, "arch", "this page (public: routes, tables and numbers, no board data)", nil},
	{"GET", `/api/state`, "state", "tasks, agents and events changed since ?since=rev; the page polls it every 3 s", nil},
	{"GET", `/api/standup`, "standup", "plain-text standup (Copy standup)", nil},
	{"GET", `/api/task/(?P<key>[^/]+)/events`, "events", "one task's timeline events", nil},
	{"GET", `/api/decisions/wait`, "wait", "long-poll (up to 55 s) for decisions under ?cwd=; claims each exactly once; the main token only, as a header", nil},
	{"POST", `/api/hook`, "hook", "the raw Claude Code hook payload; empty reply, or the hook JSON when decisions wait", nil},
	{"POST", `/api/task`, "task", "create or update a task", nil},
	{"POST", `/api/task/(?P<key>[^/]+)/brief`, "brief", "post a review card (markdown + option buttons)", nil},
	{"POST", `/api/task/(?P<key>[^/]+)/decision`, "decision", "the developer's answer: option, reply or approve (a reply needs no review card; the others do)", nil},
	{"POST", `/api/decision/(?P<id>\d+)/done`, "done", "Claude acknowledges a decision", nil},
	{"POST", `/api/agent`, "agent", "create or update an agent row", nil},
	{"POST", `/api/archive`, "archive", "hide a task from the board", nil},
	{"POST", `/api/tickets`, "tickets", "main token only: a one-time ticket (60 s) that signs a browser in", nil},
	{"POST", `/api/session`, "session", "a ticket or the main token, for a browser session; wrong tokens are throttled", nil},
	{"POST", `/api/logout`, "logout", "a browser session: ends it", nil},
	{"POST", `/api/sessions/revoke`, "revoke", "main token only: ends every browser session", nil},
	{"GET", `/brand/(?P<name>[^/]+)`, "brand", "the four brand PNGs (fixed list, no sign-in: the sign-in view uses them)", nil},
	{"GET", `/signout`, "signout", "an old link: goes to the front page (the page signs out by itself)", nil},
}

type hookEvent struct{ name, doc string }

var hookEvents = []hookEvent{ // the hook events Ingest handles
	{"SessionStart", "logged"}, {"SessionEnd", "logged"}, {"Stop", "turn finished, logged"}, {"Notification", "logged"},
	{"UserPromptSubmit", "logged; also hands over waiting decisions for the prompt's folder (not to the hook-only token)"},
	{"SubagentStart", "agent starts, or is resumed (status running)"}, {"SubagentStop", "agent done"},
	{"PreToolUse", "Agent spawns an agent row; SendMessage re-links a resumed agent; other tools ignored"},
	{"PostToolUse", "agent finished, or an ordinary tool counted and logged (SHEEPDOG_TOOL_EVENTS=0 skips it)"},
	{"PostToolUseFailure", "failed command: command, last 40 output lines (redacted), exit code, duration"},
}

func init() {
	for i := range routes {
		routes[i].rx = regexp.MustCompile(`^(?:` + routes[i].pattern + `)$`)
	}
}

// Board is what tells one board from another when several run on one host. All of it is optional.
type Board struct {
	Name      string // shown in the page title and the header; empty keeps the plain sheepdog look
	HomeURL   string // an "All boards" link in the header (http or https); empty: no link
	Cookie    string // the name of the old sign-in cookie the board deletes when a browser still brings it (no cookie is set any more); empty: board_token
	Canonical string // the only URL the board answers at (http or https; its scheme, host and port); a request on any other host is sent there. Empty: any host
	// SessionIdle is how long a browser session may sit unused before it ends, and SessionMax how long it may live in all, counted from its creation, however busy it is:
	// whole hours, minutes and seconds written as a Go duration ("720h", "90m", "1h30m"). Empty: 720h each
	SessionIdle, SessionMax string
}

var cookieRe = regexp.MustCompile(`^[A-Za-z0-9_.-]{1,64}$`)

// CheckBoard trims and validates a Board; the error says what is wrong.
func CheckBoard(b Board) (Board, error) {
	trim := func(s string) string { return strings.Trim(s, " \t\r\n") }
	b.Name, b.HomeURL, b.Cookie, b.Canonical, b.SessionIdle, b.SessionMax = trim(b.Name), trim(b.HomeURL), trim(b.Cookie), trim(b.Canonical), trim(b.SessionIdle), trim(b.SessionMax)
	// braces: a name must never look like a placeholder to a fill
	if n := b.Name; n != "" && (utf8.RuneCountInString(n) > 64 || !utf8.ValidString(n) || strings.ContainsAny(n, "{}") || strings.IndexFunc(n, unicode.IsControl) >= 0) {
		return b, errors.New("the board name (--name or SHEEPDOG_NAME) must be 1 to 64 characters, with no control characters or braces")
	}
	if b.HomeURL != "" && !store.IsHTTPURL(b.HomeURL) {
		return b, errors.New("the home URL (--home-url or SHEEPDOG_HOME_URL) must be an absolute http or https URL")
	}
	if b.Cookie != "" && !cookieRe.MatchString(b.Cookie) {
		return b, errors.New("the cookie name (--cookie-name or SHEEPDOG_COOKIE) must be 1 to 64 letters, digits, - . or _")
	}
	if b.Canonical != "" && canonOf(b.Canonical) == nil {
		return b, errors.New("the canonical URL (--canonical-url or SHEEPDOG_CANONICAL_URL) must be an absolute http or https URL")
	}
	for _, d := range []struct{ val, what string }{{b.SessionIdle, "the session idle time (--session-idle or SHEEPDOG_SESSION_IDLE)"}, {b.SessionMax, "the session lifetime (--session-max or SHEEPDOG_SESSION_MAX)"}} {
		if _, ok := DurationOf(d.val); d.val != "" && !ok {
			return b, errors.New(d.what + " must be whole hours, minutes and seconds, such as 720h, 90m or 1h30m (1s to 87600h)")
		}
	}
	return b, nil
}

const (
	defaultSession = "720h"       // the idle time and the lifetime of a browser session, unless set
	durationMax    = 87600 * 3600 // ten years, in seconds
	maxTickets     = 1000
)

var (
	durationRe   = regexp.MustCompile(`^(?:[0-9]+[hms])+$`)
	durationUnit = regexp.MustCompile(`([0-9]+)([hms])`)
)

// DurationOf reads a session idle time or lifetime (see Board.SessionIdle) as seconds; ok is false for anything that is not whole hours, minutes and seconds between 1 s and ten years.
func DurationOf(s string) (secs int64, ok bool) {
	if s == "" {
		s = defaultSession
	}
	if len(s) > 64 || !durationRe.MatchString(s) {
		return 0, false
	}
	for _, m := range durationUnit.FindAllStringSubmatch(s, -1) {
		n, err := strconv.ParseInt(m[1], 10, 64)
		if err != nil || n > durationMax {
			return 0, false
		}
		secs += n * map[string]int64{"h": 3600, "m": 60, "s": 1}[m[2]]
	}
	return secs, secs >= 1 && secs <= durationMax
}

// canon is where --canonical-url puts a board: the origin a request on another host is sent to, and the Host header values that mean the canonical host.
type canon struct {
	origin string
	hosts  map[string]bool
}

// canonOf reads a canonical URL: scheme, host and port count (a path, a query or a user name in it are ignored); nil when it is not an http or https URL with a port in range.
func canonOf(u string) *canon {
	p, err := url.Parse(u)
	if err != nil || !store.IsHTTPURL(u) {
		return nil
	}
	host, def := strings.ToLower(p.Hostname()), map[string]int{"http": 80, "https": 443}[p.Scheme]
	if strings.Contains(host, ":") {
		host = "[" + host + "]" // an IPv6 address
	}
	port := def
	if s := p.Port(); s != "" {
		if n, err := strconv.Atoi(s); err == nil && n >= 1 && n <= 65535 {
			port = n
		} else {
			return nil
		}
	}
	c := &canon{origin: p.Scheme + "://" + host, hosts: map[string]bool{host + ":" + strconv.Itoa(port): true}}
	if port == def {
		c.hosts[host] = true // a browser leaves the default port out of the Host header
	} else {
		c.origin += ":" + strconv.Itoa(port)
	}
	return c
}

// Origin is the one scheme://host[:port] the board answers at (--canonical-url), or "" when it answers on any host.
func (s *Server) Origin() string {
	if s.canon == nil {
		return ""
	}
	return s.canon.origin
}

// CookieName is the sign-in cookie of the board listening on port: browsers share cookies across ports, so boards on one host need names of their own.
func CookieName(port int) string { return "board_token_" + strconv.Itoa(port) }

// Server is the HTTP handler of one board.
type Server struct {
	DB        *store.DB
	Token     *string // nil: no auth
	HookToken *string // nil: off; a second token that is accepted on POST /api/hook only (for sessions that may report but not decide)

	// TicketTTL is how long a ticket stays good (60 s; a test may make it shorter).
	TicketTTL time.Duration

	cookie string // the sign-in cookie's name
	canon  *canon // nil: the board answers on any host
	idle   int64  // seconds a browser session may sit unused
	life   int64  // seconds a browser session may live, from its creation
	board  []byte // the filled page, built once
	arch   string // template, newlines dropped

	failMu sync.Mutex
	fails  map[string][]time.Time // wrong-token attempts per remote address; in memory, resets on restart

	tickMu  sync.Mutex
	tickets []ticket // the one-time tickets, oldest first; in memory, a restart forgets them
}

// ticket is a one-time sign-in for a browser: only its SHA-256 is kept.
type ticket struct {
	hash string
	exp  time.Time
}

// New builds the handler: it fills the page files once. b is as CheckBoard returned it.
func New(db *store.DB, token *string, b Board) *Server {
	s := &Server{DB: db, Token: token, TicketTTL: 60 * time.Second, cookie: b.Cookie, canon: canonOf(b.Canonical), fails: map[string][]time.Time{}}
	s.idle, _ = DurationOf(b.SessionIdle)
	s.life, _ = DurationOf(b.SessionMax)
	if s.cookie == "" {
		s.cookie = "board_token"
	}
	title, brand, links, signin := "sheepdog", "sheepdog", "", sheepdog.SigninFormHTML
	if b.Name != "" {
		brand = pyEscaper.Replace(b.Name)
		title = brand + " - sheepdog"
	}
	if b.HomeURL != "" { // a board a farm runs: the farmer opens it from the farm map, so its sign-in view sends them there instead of asking for a token
		url := pyEscaper.Replace(b.HomeURL)
		links = `<a href="` + url + `">All boards</a>`
		signin = strings.NewReplacer("{{HOME_URL}}", url).Replace(sheepdog.SigninFarmHTML)
	}
	if token != nil {
		links += `<a href=/signout id=so>Sign out</a>`
	}
	home := ""
	if links != "" {
		home = `<div class=hl>` + links + `</div>`
	}
	r := strings.NewReplacer("{{THEME_JS}}", sheepdog.ThemeJS, "{{BASE_CSS}}", sheepdog.BaseCSS, "{{TITLE}}", title, "{{BOARD}}", brand, "{{HOME}}", home, "{{SIGNIN}}", signin)
	s.board = []byte(r.Replace(sheepdog.BoardHTML))
	s.arch = strings.ReplaceAll(sheepdog.ArchHTML, "\n", "")
	return s
}

// ---------------------------------------------------------------- small Python-compatible helpers

func eq(a, b string) bool { return subtle.ConstantTimeCompare([]byte(a), []byte(b)) == 1 }

// pyUnquote is urllib.parse.unquote: bad escapes stay as written, bytes decode as UTF-8 with replacement.
func pyUnquote(s string) string {
	if !strings.ContainsRune(s, '%') {
		return s
	}
	var b []byte
	for i := 0; i < len(s); i++ {
		if s[i] == '%' && i+2 < len(s)+0 && isHex(s[i+1]) && isHex(s[i+2]) {
			v, _ := strconv.ParseUint(s[i+1:i+3], 16, 8)
			b = append(b, byte(v))
			i += 2
			continue
		}
		b = append(b, s[i])
	}
	return strings.ToValidUTF8(string(b), "�")
}

func isHex(c byte) bool {
	return c >= '0' && c <= '9' || c >= 'a' && c <= 'f' || c >= 'A' && c <= 'F'
}

// parseQS is urllib.parse.parse_qs: blank values are dropped, '+' is a space.
func parseQS(q string) map[string][]string {
	out := map[string][]string{}
	for _, part := range strings.Split(q, "&") {
		k, v, ok := strings.Cut(part, "=")
		if !ok || v == "" {
			continue
		}
		k = pyUnquote(strings.ReplaceAll(k, "+", " "))
		out[k] = append(out[k], pyUnquote(strings.ReplaceAll(v, "+", " ")))
	}
	return out
}

func first(qs map[string][]string, k, def string) string {
	if v := qs[k]; len(v) > 0 {
		return v[0]
	}
	return def
}

var pyEscaper = strings.NewReplacer("&", "&amp;", "<", "&lt;", ">", "&gt;", `"`, "&quot;", "'", "&#x27;")

// ---------------------------------------------------------------- request context

type req struct {
	s    *Server
	w    http.ResponseWriter
	r    *http.Request
	qs   map[string][]string
	sess int8 // does the request carry a live browser session: 0 not asked yet, 1 no, 2 yes
}

func (q *req) send(code int, body any, ctype string, extra ...[2]string) {
	var b []byte
	switch x := body.(type) {
	case []byte:
		b = x
	case string:
		b = []byte(x)
	default:
		var buf bytes.Buffer
		enc := json.NewEncoder(&buf)
		enc.SetEscapeHTML(false)
		if err := enc.Encode(body); err != nil {
			q.send(500, map[string]string{"error": "TypeError: " + err.Error()}, "application/json")
			return
		}
		b = bytes.TrimSuffix(buf.Bytes(), []byte("\n"))
	}
	h := q.w.Header()
	h["Content-Type"] = []string{ctype + "; charset=utf-8"}
	h["Content-Length"] = []string{strconv.Itoa(len(b))}
	h["Cache-Control"] = []string{"no-store"}
	h["X-Content-Type-Options"] = []string{"nosniff"}
	for _, e := range extra {
		h[e[0]] = append(h[e[0]], e[1]) // a header may come twice (two Set-Cookie)
	}
	q.w.WriteHeader(code)
	q.w.Write(b)
}

func (q *req) json(code int, body any) { q.send(code, body, "application/json") }

// bearerValue is what follows "Bearer " in the Authorization header (the word in any case), or "".
func (q *req) bearerValue() string {
	h := q.r.Header.Get("Authorization")
	if len(h) >= 7 && strings.EqualFold(h[:7], "bearer ") {
		return strings.TrimSpace(h[7:])
	}
	return ""
}

// bearer says whether the request carries the main token in the Authorization header. The cookie does not count: a browser sends it with
// anything a page makes it load (a picture in a card, say), so a GET that changes state must not accept it.
func (q *req) bearer() bool {
	return q.s.Token == nil || eq(q.bearerValue(), *q.s.Token)
}

// session says whether the request carries a live browser session in the Authorization header (a session is only ever sent that way).
func (q *req) session() bool {
	if q.sess == 0 {
		q.sess = 1
		if v := q.bearerValue(); v != "" && q.s.DB.SessionUse(q.s.sessionHash(v), q.s.idle, q.s.life) {
			q.sess = 2
		}
	}
	return q.sess == 2
}

// sessionRoutes are the routes the page calls (state, standup, a task's events, task, decision, archive, logout): a browser session is good on these and on no other, so a stolen
// session cannot report through the hook route (a UserPromptSubmit claims pending decisions) or touch an agent, a brief or a credential. The main token is good everywhere.
var sessionRoutes = map[string]bool{"state": true, "standup": true, "events": true, "task": true, "decision": true, "archive": true, "logout": true}

// allowed says whether the request carries the credential the route (by name, "" for none) takes: the main token, or on a route of the page a browser session, in the Authorization
// header and nowhere else. A cookie authenticates nothing: a browser sends the cookies of a host name to every port on it, so a program that listens on another port (a plot, say)
// could have the browser hand it the farmer's.
func (q *req) allowed(route string) bool { return q.bearer() || sessionRoutes[route] && q.session() }

// hookAuthed says whether the request carries the hook-only token (Authorization header only, no cookie); the caller allows it on POST /api/hook and nowhere else.
func (q *req) hookAuthed() bool {
	t := q.s.HookToken
	return t != nil && *t != "" && eq(q.bearerValue(), *t)
}

func find(method, path string) (*route, map[string]string) {
	for i := range routes {
		rt := &routes[i]
		if rt.method != method {
			continue
		}
		m := rt.rx.FindStringSubmatch(path)
		if m == nil {
			continue
		}
		g := map[string]string{}
		for j, n := range rt.rx.SubexpNames() {
			if n != "" {
				g[n] = pyUnquote(m[j])
			}
		}
		return rt, g
	}
	return nil, nil
}

// rawPath is the request path as sent (urlparse(self.path).path): not decoded, without the query or fragment.
func rawPath(r *http.Request) (path, query string) {
	u := r.RequestURI
	if i := strings.IndexByte(u, '#'); i >= 0 {
		u = u[:i]
	}
	path, query, _ = strings.Cut(u, "?")
	return
}

// frameGuard is on every answer: only a page of the board's own origin may frame it. Without it a page on another port of the same host could frame the board, signed in (same site,
// so its storage is not partitioned), and collect the farmer's clicks, Approve included, under an invisible overlay. It is added, not set: a CSP sent before it stays, and a browser
// enforces every CSP header it gets, so the two are merged.
const frameGuard = "frame-ancestors 'self'"

// ServeHTTP implements http.Handler.
func (s *Server) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	w.Header().Add("Content-Security-Policy", frameGuard)
	q := &req{s: s, w: w, r: r}
	defer func() {
		if rec := recover(); rec != nil {
			if rec == http.ErrAbortHandler {
				panic(rec)
			}
			var msg string
			switch e := rec.(type) {
			case error:
				msg = e.Error()
			default:
				msg = fmt.Sprint(e)
			}
			if !strings.Contains(msg, ": ") {
				msg = "Exception: " + msg
			}
			q.json(500, map[string]string{"error": msg})
		}
	}()
	if strings.HasPrefix(r.RequestURI, "//") { // read with one slash, as Python's http.server does: no open redirect through //host, and <board>//#ticket= still opens the page
		r.RequestURI = "/" + strings.TrimLeft(r.RequestURI, "/")
	}
	q.clearOldCookies()
	if !q.canonical() {
		return
	}
	switch r.Method {
	case "GET":
		q.get()
	case "POST":
		q.post()
	default:
		q.send(501, fmt.Sprintf("Unsupported method (%q)", r.Method), "text/plain")
	}
}

// clearOldCookies puts a deletion on the answer for each sign-in cookie of the boards before D30 that the browser still brings (this board's name, and board_token), whatever the
// answer turns out to be, a redirect to the canonical host included.
// ponytail: drop this after one release.
func (q *req) clearOldCookies() {
	brought := map[string]bool{}
	for _, part := range strings.Split(strings.Join(q.r.Header.Values("Cookie"), ";"), ";") {
		k, _, _ := strings.Cut(strings.TrimSpace(part), "=")
		brought[k] = true
	}
	for _, name := range []string{q.s.cookie, "board_token"} {
		if brought[name] {
			q.w.Header().Add("Set-Cookie", name+"=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict")
			brought[name] = false // this board's name may be board_token
		}
	}
}

// canonical comes first, before any sign-in: a request that did not arrive by the canonical host and port is sent there (302 for GET and HEAD, the same
// path and query; 421 for any other method, since a client that posts to the wrong host is misconfigured, not following a link). It says whether the request may go on.
func (q *req) canonical() bool {
	c := q.s.canon
	if c == nil || c.hosts[strings.ToLower(q.r.Host)] {
		return true
	}
	if q.r.Method == "GET" || q.r.Method == "HEAD" {
		to := q.r.RequestURI
		if !strings.HasPrefix(to, "/") { // a request-target that is not a path (an absolute URI, *) goes to the front page
			to = "/"
		}
		q.send(302, []byte{}, "text/plain", [2]string{"Location", c.origin + to})
		return false
	}
	io.CopyN(io.Discard, q.r.Body, min(max(q.r.ContentLength, 0), 2*hookMax)) // drain what the client is sending so it can read the 421 instead of a reset
	q.json(421, map[string]string{"error": "this board answers at " + c.origin})
	return false
}

func (q *req) get() {
	path, rawq := rawPath(q.r)
	q.qs = parseQS(rawq)
	s := q.s
	if path == "/" && s.Token != nil && len(q.qs["token"]) > 0 {
		q.tokenLink(q.qs["token"][0])
		return
	}
	if strings.HasPrefix(path, "/brand/") {
		q.brand(pyUnquote(path[7:]))
		return
	}
	rt, g := find("GET", path)
	if rt != nil && rt.name == "signout" { // an old link (the Sign out of the boards before D30): the page signs out by itself
		q.send(302, []byte{}, "text/plain", [2]string{"Location", "/"})
		return
	}
	name := ""
	if rt != nil {
		name = rt.name
	}
	if public := name == "page" || name == "arch"; !public && !q.allowed(name) { // the board page and the architecture page hold no board data: anyone may load them
		q.json(401, map[string]string{"error": "unauthorized"})
		return
	}
	if rt == nil {
		q.json(404, map[string]string{"error": "not found"})
		return
	}
	switch rt.name {
	case "page":
		q.send(200, s.board, "text/html")
	case "arch":
		q.send(200, s.archPage(), "text/html")
	case "state":
		since, err := strconv.ParseInt(strings.TrimSpace(first(q.qs, "since", "0")), 10, 64)
		if err != nil {
			since = 0
		}
		body, err := s.DB.State(since)
		if err != nil {
			panic(err)
		}
		q.send(200, body, "application/json")
	case "standup":
		var off *int64
		if o := first(q.qs, "off", ""); isDigits(strings.TrimLeft(o, "-")) {
			if n, err := strconv.ParseInt(o, 10, 64); err == nil {
				off = &n
			}
		}
		text, err := s.DB.Standup(0, off)
		if err != nil {
			panic(err)
		}
		q.json(200, map[string]string{"text": text})
	case "events":
		ev, err := s.DB.TaskEvents(g["key"], 200)
		if err != nil {
			panic(err)
		}
		q.json(200, ev)
	case "wait":
		q.wait()
	}
}

// tokenLink answers an old link, /?token=<main token>: a one-time ticket in the fragment (the page exchanges it, and it is never in the address); a wrong token goes to the front
// page. It never counts against the throttle and is never held back by it: any page can make a GET, so counting them would let a page lock the farmer out of the sign-in.
func (q *req) tokenLink(tok string) {
	to := "/"
	if eq(tok, *q.s.Token) {
		to = "/#ticket=" + q.s.mintTicket()
	}
	q.send(302, []byte{}, "text/plain", [2]string{"Location", to})
}

func isDigits(s string) bool {
	if s == "" {
		return false
	}
	for i := 0; i < len(s); i++ {
		if s[i] < '0' || s[i] > '9' {
			return false
		}
	}
	return true
}

func (q *req) brand(name string) {
	b, ok := sheepdog.Brand(name) // a fixed list, so no path can leave the folder
	if !ok {
		q.json(404, map[string]string{"error": "not found"})
		return
	}
	h := q.w.Header()
	h["Content-Type"] = []string{"image/png"}
	h["Content-Length"] = []string{strconv.Itoa(len(b))}
	h["Cache-Control"] = []string{"max-age=86400"}
	h["X-Content-Type-Options"] = []string{"nosniff"}
	q.w.WriteHeader(200)
	io.WriteString(q.w, b)
}

// wait is the long-poll: it claims decisions under ?cwd= and sleeps on the store's change signal instead of polling the database.
func (q *req) wait() {
	if !q.bearer() { // it claims decisions, and the board itself never calls it: only a client that holds the token and sends it as a header may
		q.json(401, map[string]string{"error": "unauthorized"})
		return
	}
	db, cwd := q.s.DB, first(q.qs, "cwd", "")
	if !strings.HasPrefix(cwd, "/") {
		q.json(400, map[string]string{"error": "cwd must be an absolute path"})
		return
	}
	cwd = db.RewriteCwd(cwd) // the form briefs and hooks are stored and compared in
	secs := int64(25)
	if n, err := strconv.ParseInt(strings.TrimSpace(first(q.qs, "timeout", "25")), 10, 64); err == nil {
		secs = n
	}
	secs = max(0, min(waitMax, secs))
	end := time.Now().Add(time.Duration(secs) * time.Second)
	ctx := q.r.Context()
	for {
		db.Seen(cwd)
		changed := db.Changed() // taken before the claim, so a decision made in between is not missed
		got := db.Claim(cwd, "waiter", false)
		if len(got) > 0 || !time.Now().Before(end) {
			db.Seen(cwd)
			q.json(200, got)
			return
		}
		wake := time.NewTimer(min(time.Until(end), 20*time.Second)) // the waiter stays "alive" for 70 s; the timer renews it
		select {
		case <-ctx.Done(): // the waiter hung up: claiming now would lose the decision
			wake.Stop()
			return
		case <-changed:
		case <-wake.C:
		}
		wake.Stop()
	}
}

// ---------------------------------------------------------------- POST

// remote is the address a request came from, for the throttle.
func (q *req) remote() string {
	host, _, err := net.SplitHostPort(q.r.RemoteAddr)
	if err != nil {
		return q.r.RemoteAddr
	}
	return host
}

// throttled says whether this address has already failed five times in the last minute: a wrong token at POST /api/session is the one thing a stranger may try, so it is counted.
func (s *Server) throttled(host string) bool {
	now := time.Now()
	s.failMu.Lock()
	defer s.failMu.Unlock()
	kept := s.fails[host][:0:0]
	for _, t := range s.fails[host] {
		if now.Sub(t) < 60*time.Second {
			kept = append(kept, t)
		}
	}
	s.fails[host] = kept
	return len(kept) >= 5
}

// failed counts a wrong token against the address (a ticket never counts: 256 random bits, used once, good for 60 s, so there is nothing to guess).
func (s *Server) failed(host string) {
	now := time.Now()
	s.failMu.Lock()
	defer s.failMu.Unlock()
	s.fails[host] = append(s.fails[host], now)
	if len(s.fails) > 1024 {
		for k, v := range s.fails {
			if len(v) == 0 || now.Sub(v[len(v)-1]) > 60*time.Second {
				delete(s.fails, k)
			}
		}
	}
}

func (q *req) tooMany() {
	q.send(429, map[string]string{"error": "too many attempts, wait a minute"}, "application/json", [2]string{"Retry-After", "60"})
}

// jsonBody says whether a request declares a JSON body: a Content-Type of application/json, in any case, with or without parameters (a charset).
func jsonBody(r *http.Request) bool {
	t, _, _ := strings.Cut(r.Header.Get("Content-Type"), ";")
	return strings.EqualFold(strings.TrimSpace(t), "application/json")
}

func (q *req) post() {
	// Every POST route takes JSON and nothing else, and says so before any credential is looked at or the throttle is touched.
	// A page of another origin can send text/plain and form posts with no preflight (and so burn the per-address throttle of /api/session, which locks the farmer out);
	// JSON makes the browser ask first, and the board refuses the preflight.
	if !jsonBody(q.r) {
		io.CopyN(io.Discard, q.r.Body, min(max(q.r.ContentLength, 0), 2*hookMax)) // drain what the client is sending so it can read the 415 instead of a reset
		q.json(415, map[string]string{"error": "send the body as JSON, with Content-Type: application/json"})
		return
	}
	path, _ := rawPath(q.r)
	rt, g := find("POST", path)
	name := ""
	if rt != nil {
		name = rt.name
	}
	switch {
	case name == "session": // the way in: nothing to show yet
	case !q.allowed(name) && !(name == "hook" && q.hookAuthed()): // the hook route also takes the hook-only token; a session is good on the routes of the page only
		q.json(401, map[string]string{"error": "unauthorized"})
		return
	}
	if rt == nil {
		q.json(404, map[string]string{"error": "not found"})
		return
	}
	n := q.r.ContentLength
	if n < 0 {
		n = 0
	}
	limit := int64(bodyMax)
	switch name {
	case "hook":
		limit = hookMax
	case "session": // anyone may post it: a ticket or a token is a few hundred bytes
		limit = 4096
	}
	if n > limit {
		io.CopyN(io.Discard, q.r.Body, min(n, 2*hookMax)) // drain what the client is sending so it can read the 413 instead of a reset
		q.json(413, map[string]string{"error": "too large"})
		return
	}
	http.NewResponseController(q.w).SetReadDeadline(time.Now().Add(30 * time.Second))
	raw, _ := io.ReadAll(io.LimitReader(q.r.Body, n))
	var d map[string]any
	if len(bytes.TrimSpace(raw)) == 0 && len(raw) == 0 {
		d = map[string]any{}
	} else {
		dec := json.NewDecoder(bytes.NewReader(raw))
		dec.UseNumber()
		var v any
		if err := dec.Decode(&v); err != nil {
			q.json(400, map[string]string{"error": err.Error()})
			return
		}
		if _, err := dec.Token(); err != io.EOF {
			q.json(400, map[string]string{"error": "Extra data"})
			return
		}
		m, ok := v.(map[string]any)
		if !ok {
			q.json(400, map[string]string{"error": "JSON object expected"})
			return
		}
		d = m
	}
	q.handle(rt.name, d, g)
}

func (q *req) handle(name string, d map[string]any, g map[string]string) {
	db := q.s.DB
	var out any
	var err error
	switch name {
	case "hook":
		var got []store.Row
		if q.bearer() {
			got, err = db.Ingest(d)
		} else { // only the hook-only token got in: it reports, it never receives (or claims) a decision
			err = db.IngestReport(d)
		}
		if err == nil {
			if len(got) > 0 {
				q.send(200, store.HookJSON(got), "application/json")
			} else {
				q.send(200, []byte{}, "application/json")
			}
			return
		}
	case "task":
		out, err = db.TaskUpsert(d)
	case "agent":
		out, err = db.AgentUpsert(d)
	case "archive":
		key := ""
		if v, ok := d["key"]; ok && v != nil && v != "" {
			key = fmt.Sprint(v)
		}
		out, err = db.Archive(key)
	case "decision":
		out, err = db.Decide(g["key"], d)
	case "brief":
		out, err = db.SetBrief(g["key"], d)
	case "tickets":
		out = map[string]any{"ticket": q.s.mintTicket(), "expires_in": int64(q.s.TicketTTL / time.Second)}
	case "session":
		q.sessionRoute(d)
		return
	case "logout":
		if v := q.bearerValue(); v != "" {
			db.SessionEnd(q.s.sessionHash(v)) // a main token hashes to nothing stored
		}
		out = map[string]any{}
	case "revoke":
		out = map[string]any{"revoked": db.SessionsRevoke()}
	case "done":
		id, perr := strconv.ParseInt(g["id"], 10, 64)
		if perr != nil {
			q.json(404, map[string]string{"error": "no such decision"})
			return
		}
		var row store.Row
		row, err = db.FinishDecision(id)
		if err == nil && row == nil {
			q.json(404, map[string]string{"error": "no such decision"})
			return
		}
		out = row
	}
	if err != nil {
		var br store.BadRequest
		var nf store.NotFound
		switch {
		case errors.As(err, &br):
			q.json(400, map[string]string{"error": br.Error()})
		case errors.As(err, &nf):
			q.json(404, map[string]string{"error": nf.Error()})
		default:
			q.json(500, map[string]string{"error": err.Error()})
		}
		return
	}
	q.json(200, out)
}

// ---------------------------------------------------------------- the architecture page

var pollRe = regexp.MustCompile(`setTimeout\(loop,(\d+)\)`)

func (s *Server) archPage() string {
	esc := pyEscaper.Replace
	show := regexp.MustCompile(`\(\?P<(\w+)>[^)]*\)`)
	var routesHTML, tablesHTML, eventsHTML, numsHTML strings.Builder
	for _, rt := range routes {
		fmt.Fprintf(&routesHTML, "<tr><td>%s</td><td><code>%s</code></td><td>%s</td></tr>", rt.method, esc(show.ReplaceAllString(rt.pattern, "<$1>")), esc(rt.doc))
	}
	names, cols, err := s.DB.TableColumns()
	if err != nil {
		panic(err)
	}
	for _, t := range names {
		fmt.Fprintf(&tablesHTML, "<tr><td><code>%s</code></td><td>%s</td></tr>", t, esc(strings.Join(cols[t], ", ")))
	}
	for _, e := range hookEvents {
		fmt.Fprintf(&eventsHTML, "<tr><td><code>%s</code></td><td>%s</td></tr>", e.name, esc(e.doc))
	}
	poll := int64(0)
	if m := pollRe.FindSubmatch(s.board); m != nil {
		poll, _ = strconv.ParseInt(string(m[1]), 10, 64)
	}
	nums := []string{
		fmt.Sprintf("board page %.1f KB of the 90 KB budget", float64(len(s.board))/1000),
		fmt.Sprintf("page polls /api/state every %s s", strconv.FormatFloat(float64(poll)/1000, 'g', -1, 64)),
		"board state: cached per revision, rebuilt after a write or after 2 s",
		"hook: curl gives up after 2 s (sheepdog hook: 1 s); the reply is empty unless decisions wait",
		fmt.Sprintf("request bodies: JSON only (415 otherwise), %d MB on /api/hook, %d MB elsewhere", hookMax>>20, bodyMax>>20),
		fmt.Sprintf("long-poll: at most %d s per call", waitMax),
		fmt.Sprintf("an agent silent for %d h shows as stale; events are pruned after 30 days", store.StaleSecs/3600),
	}
	for _, n := range nums {
		fmt.Fprintf(&numsHTML, "<li>%s</li>", esc(n))
	}
	return strings.NewReplacer("{{THEME_JS}}", sheepdog.ThemeJS, "{{BASE_CSS}}", sheepdog.BaseCSS, "{{DIAGRAM}}", sheepdog.ArchDiagramHTML,
		"{{NUMBERS}}", numsHTML.String(), "{{ROUTES}}", routesHTML.String(), "{{TABLES}}", tablesHTML.String(), "{{EVENTS}}", eventsHTML.String()).Replace(s.arch)
}

var _ = os.Getenv
