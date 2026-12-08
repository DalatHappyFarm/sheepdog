package store

// Browser sessions. A session is stored by its hash (the server's keyed hash of it), never by itself.
// It ends when it has been idle for longer than the board's idle time, and when it is older than the board's lifetime, however busy it was.

// SessionNew stores a new session (by its hash). The sessions that have been idle for longer than idle seconds, or have lived for longer than life seconds, go with it.
func (d *DB) SessionNew(hash string, idle, life int64) error {
	return d.tx(func() error {
		t := now()
		d.x("DELETE FROM sessions WHERE last_used<? OR created_at<?", t-idle, t-life)
		d.x("INSERT INTO sessions(hash,created_at,last_used) VALUES(?,?,?)", hash, t, t)
		return nil
	})
}

// SessionUse says whether this is a good session: stored, idle for at most idle seconds, and no more than life seconds old. A good one gets its last use refreshed,
// at most once a minute; an expired one is deleted when it is met.
func (d *DB) SessionUse(hash string, idle, life int64) bool {
	var last, born int64
	found := false
	err := d.readTx(func(ex exe) {
		if r := ex("SELECT created_at, last_used FROM sessions WHERE hash=?", hash); len(r) > 0 {
			born, last, found = ri(r[0], "created_at"), ri(r[0], "last_used"), true
		}
	})
	if err != nil || !found {
		return false
	}
	t := now()
	if t-last > idle || t-born > life {
		_ = d.tx(func() error { d.x("DELETE FROM sessions WHERE hash=?", hash); return nil })
		return false
	}
	if age := t - last; age >= min(60, idle/4) { // an idle time under four minutes (a test's) refreshes more often, or a session in use would run out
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
