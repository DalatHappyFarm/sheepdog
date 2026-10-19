package server

import (
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"time"
)

// Browser sessions and the one-time tickets that start them. The board never keeps a session or a ticket itself: a ticket is held by its SHA-256 (in memory),
// a session by its HMAC-SHA256 under the main token (in the database).

func hashHex(s string) string {
	h := sha256.Sum256([]byte(s))
	return hex.EncodeToString(h[:])
}

// sessionHash is what the database holds of a session: its HMAC-SHA256 with the main token as the key, so a board that starts with another token finds no session it can use:
// rotating the token signs every browser out. A board with no token (--no-auth) makes no sessions, and keys with nothing.
func (s *Server) sessionHash(session string) string {
	var key []byte
	if s.Token != nil {
		key = []byte(*s.Token)
	}
	m := hmac.New(sha256.New, key)
	m.Write([]byte(session))
	return hex.EncodeToString(m.Sum(nil))
}

// randHex is 32 random bytes as 64 hex characters: a ticket or a session.
func randHex() string {
	b := make([]byte, 32)
	if _, err := rand.Read(b); err != nil {
		panic(err)
	}
	return hex.EncodeToString(b)
}

// mintTicket makes a ticket: good once, for TicketTTL, kept in memory (a restart forgets it); at most maxTickets are outstanding, and the oldest goes.
func (s *Server) mintTicket() string {
	t := randHex()
	now := time.Now()
	s.tickMu.Lock()
	defer s.tickMu.Unlock()
	i := 0
	for i < len(s.tickets) && !s.tickets[i].exp.After(now) { // the expired ones are a prefix: they were made first
		i++
	}
	s.tickets = s.tickets[i:]
	if len(s.tickets) >= maxTickets {
		s.tickets = s.tickets[1:]
	}
	s.tickets = append(s.tickets, ticket{hashHex(t), now.Add(s.TicketTTL)})
	return t
}

// takeTicket uses a ticket up: true when it was made here, is not used yet and has not expired.
func (s *Server) takeTicket(t string) bool {
	h := hashHex(t)
	s.tickMu.Lock()
	defer s.tickMu.Unlock()
	for i, k := range s.tickets {
		if k.hash == h {
			s.tickets = append(s.tickets[:i:i], s.tickets[i+1:]...)
			return k.exp.After(time.Now())
		}
	}
	return false
}

// sessionRoute is POST /api/session: exactly one of {"ticket": "..."} or {"token": "<main token>"} for a browser session. Anything else is a 400. A wrong token is a 401 and counts
// against the address (five a minute, then 429, the right token too); a ticket is never counted or held back by the throttle, so no page can lock a valid ticket out.
func (q *req) sessionRoute(d map[string]any) {
	s, host := q.s, q.remote()
	kind, val := "", ""
	if len(d) == 1 {
		for k, v := range d {
			if str, ok := v.(string); ok && (k == "ticket" || k == "token") {
				kind, val = k, str
			}
		}
	}
	if kind == "" {
		q.json(400, map[string]string{"error": `send exactly one of "ticket" or "token", as text`})
		return
	}
	if kind == "token" && s.throttled(host) {
		q.tooMany()
		return
	}
	switch {
	case kind == "ticket" && !s.takeTicket(val):
		q.json(401, map[string]string{"error": "the ticket is unknown, used or expired"})
	case kind == "token" && (s.Token == nil || !eq(val, *s.Token)):
		s.failed(host)
		q.json(401, map[string]string{"error": "wrong token"})
	default:
		session := randHex()
		if err := s.DB.SessionNew(s.sessionHash(session), s.idle, s.life); err != nil {
			panic(err)
		}
		q.json(200, map[string]any{"session": session, "expires_in": min(s.idle, s.life)}) // what an unused session has left
	}
}
