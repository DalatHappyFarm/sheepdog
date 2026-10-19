package store

// Browser sessions. Only the SHA-256 of a session is stored, never the session itself; a session lives until it has been idle for longer than the board's idle time.

// SessionNew stores a new session (by its hash). The sessions that have been idle for longer than idle seconds go with it.
func (d *DB) SessionNew(hash string, idle int64) error {
	return d.tx(func() error {
		t := now()
		d.x("DELETE FROM sessions WHERE last_used<?", t-idle)
		d.x("INSERT INTO sessions(hash,created_at,last_used) VALUES(?,?,?)", hash, t, t)
		return nil
	})
}

// SessionUse says whether this is a good session: stored, and idle for at most idle seconds. A good one gets its last use refreshed, at most once a minute;
// an expired one is deleted when it is met.
func (d *DB) SessionUse(hash string, idle int64) bool {
	var last int64
	found := false
	err := d.readTx(func(ex exe) {
		if r := ex("SELECT last_used FROM sessions WHERE hash=?", hash); len(r) > 0 {
			last, found = ri(r[0], "last_used"), true
		}
	})
	if err != nil || !found {
		return false
	}
	age := now() - last
	if age > idle {
		_ = d.tx(func() error { d.x("DELETE FROM sessions WHERE hash=?", hash); return nil })
		return false
	}
	if age >= min(60, idle/4) { // an idle time under four minutes (a test's) refreshes more often, or a session in use would run out
		_ = d.tx(func() error { d.x("UPDATE sessions SET last_used=? WHERE hash=?", now(), hash); return nil })
	}
	return true
}

// SessionEnd deletes one session.
func (d *DB) SessionEnd(hash string) {
	_ = d.tx(func() error { d.x("DELETE FROM sessions WHERE hash=?", hash); return nil })
}

// SessionsRevoke deletes every browser session and says how many there were.
func (d *DB) SessionsRevoke() (n int64) {
	_ = d.tx(func() error { n = d.x("DELETE FROM sessions"); return nil })
	return n
}
