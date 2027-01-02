"""SQLite access for talk_* tables. Each change bumps the host watermark in the same transaction."""
import contextlib
import hashlib
import json
import os
import re
import sqlite3
import time
import uuid
from pathlib import Path

REF = re.compile(r"^(|sha256:[0-9a-f]{64})$")
DDL = (
    "CREATE TABLE IF NOT EXISTS talk_sessions(id TEXT PRIMARY KEY,name TEXT NOT NULL,status TEXT NOT NULL,"
    "avatar_ref TEXT NOT NULL,audio_ref TEXT NOT NULL,script TEXT NOT NULL,bbox_shift INTEGER NOT NULL,"
    "fps INTEGER NOT NULL,revision INTEGER NOT NULL,created_ns INTEGER NOT NULL,updated_ns INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS talk_renders(id TEXT PRIMARY KEY,session_id TEXT NOT NULL,status TEXT NOT NULL,"
    "relative_path TEXT NOT NULL DEFAULT '',sha256 TEXT NOT NULL DEFAULT '',bytes INTEGER NOT NULL DEFAULT 0,"
    "created_at INTEGER NOT NULL,pid INTEGER NOT NULL DEFAULT 0)",
    "CREATE TABLE IF NOT EXISTS talk_batch_plans(id TEXT PRIMARY KEY,session_id TEXT NOT NULL DEFAULT '',"
    "name TEXT NOT NULL,wpm INTEGER NOT NULL,fps INTEGER NOT NULL,default_framing TEXT NOT NULL,"
    "shot_count INTEGER NOT NULL,total_words INTEGER NOT NULL,total_duration_s REAL NOT NULL,"
    "plan_json TEXT NOT NULL,created_ns INTEGER NOT NULL,updated_ns INTEGER NOT NULL)",
)
FIELDS = ("name", "avatar_ref", "audio_ref", "script", "bbox_shift", "fps")
COLS = "id,name,status,revision,avatar_ref,audio_ref,script,bbox_shift,fps"


class Fail(Exception):
    def __init__(self, code, message, **extra):
        super().__init__(message)
        self.code, self.message, self.extra = code, message, extra


def connect(db_path, read_only=False):
    if read_only:
        c = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
    else:
        c = sqlite3.connect(str(db_path), timeout=30, isolation_level=None)
        try:
            c.execute("PRAGMA journal_mode=WAL")
        except sqlite3.Error:
            pass
    c.execute("PRAGMA busy_timeout=30000")
    c.row_factory = sqlite3.Row
    return c


def has_tables(c):
    return c.execute("SELECT 1 FROM sqlite_master WHERE name='talk_sessions'").fetchone() is not None


@contextlib.contextmanager
def tx(c):
    c.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        c.execute("ROLLBACK")
        raise
    c.execute("COMMIT")


def bump(c, what=None):
    """Best-effort bump of host app_state watermark without clobbering host columns."""
    now = time.time_ns()
    try:
        c.execute(
            "CREATE TABLE IF NOT EXISTS app_state("
            "id INTEGER PRIMARY KEY,"
            "state_json TEXT NOT NULL DEFAULT '{}',"
            "state_revision INTEGER NOT NULL DEFAULT 0,"
            "updated_at_ns INTEGER NOT NULL DEFAULT 0)"
        )
        c.execute(
            "INSERT OR IGNORE INTO app_state(id,state_json,state_revision,updated_at_ns) VALUES(1,'{}',0,?)",
            (now,),
        )
        c.execute(
            "UPDATE app_state SET state_revision=state_revision+1,updated_at_ns=? WHERE id=1",
            (now,),
        )
    except (sqlite3.Error, OSError):
        pass


def bump_existing_host_db(db_path):
    """Best-effort state_revision bump on an existing host SQLite database without creating it."""
    try:
        p = Path(db_path)
        if not p.is_file() or p.is_symlink():
            return
        with contextlib.closing(connect(p, read_only=False)) as c:
            with tx(c):
                bump(c)
    except (sqlite3.Error, OSError):
        pass


def evict_page_cache(fd_or_path, min_bytes=4 << 20):
    """Advise the OS kernel to drop cached pages for large files on Linux/WSL2."""
    fadvise = getattr(os, "posix_fadvise", None)
    dontneed = getattr(os, "POSIX_FADV_DONTNEED", None)
    if fadvise is None or dontneed is None:
        return False
    try:
        if isinstance(fd_or_path, int):
            if os.fstat(fd_or_path).st_size >= min_bytes:
                fadvise(fd_or_path, 0, 0, dontneed)
                return True
            return False
        p = Path(fd_or_path)
        if p.is_symlink() or not p.is_file():
            return False
        if p.stat().st_size >= min_bytes:
            fd = os.open(str(p), os.O_RDONLY)
            try:
                fadvise(fd, 0, 0, dontneed)
                return True
            finally:
                os.close(fd)
    except (OSError, ValueError):
        pass
    return False


def sha256_file(p):
    d = hashlib.sha256()
    with Path(p).open("rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            d.update(b)
        evict_page_cache(f.fileno())
    return d.hexdigest()


def inbox(app, ref):
    """Return (path, None) for a hash-verified inbox file, else (None, problem)."""
    if not isinstance(ref, str) or not ref or not REF.fullmatch(ref):
        return None, "invalid inbox reference"
    folder = app / "data" / "inbox"
    if folder.is_symlink() or folder.resolve() != folder:
        return None, "inbox must be inside the app"
    h = ref[7:]
    for p in sorted(folder.glob(h + ".*")):
        if p.is_file() and not p.is_symlink():
            if sha256_file(p) == h:
                return p, None
            return None, "hash mismatch for " + p.name
    return None, "file missing in data/inbox"


def list_sessions(c, offset=0):
    if not has_tables(c):
        return []
    rows = c.execute("SELECT id,name,status,revision FROM talk_sessions ORDER BY updated_ns DESC, id LIMIT ? OFFSET ?",
                     (max(0, 200 - offset), offset))
    return [dict(r) for r in rows]


def get(c, sid):
    r = c.execute("SELECT %s FROM talk_sessions WHERE id=?" % COLS, (sid,)).fetchone() if has_tables(c) else None
    if r is None:
        raise Fail("talk.not_found", "session not found")
    return dict(r)


def save(c, a):
    now, sid = time.time_ns(), a.get("session_id")
    vals = [a[k] for k in FIELDS]
    with tx(c):
        for s in DDL:
            c.execute(s)
        if sid:
            r = c.execute("SELECT revision FROM talk_sessions WHERE id=?", (sid,)).fetchone()
            if r is None:
                raise Fail("talk.not_found", "session not found")
            exp = a.get("expected_revision")
            if exp is not None and exp != r["revision"]:
                raise Fail("talk.revision_conflict", "session changed since it was loaded",
                           current_revision=r["revision"])
            rev = r["revision"] + 1
            c.execute("UPDATE talk_sessions SET name=?,avatar_ref=?,audio_ref=?,script=?,bbox_shift=?,fps=?,"
                      "revision=?,updated_ns=? WHERE id=?", vals + [rev, now, sid])
        else:
            sid, rev = uuid.uuid4().hex[:16], 1
            c.execute("INSERT INTO talk_sessions(id,name,avatar_ref,audio_ref,script,bbox_shift,fps,status,"
                      "revision,created_ns,updated_ns) VALUES(?,?,?,?,?,?,?,'draft',?,?,?)",
                      [sid] + vals + [rev, now, now])
        bump(c, "session_save")
    return sid, rev


def _ensure_render_pid_column(c):
    if not c.execute("SELECT 1 FROM sqlite_master WHERE name='talk_renders'").fetchone():
        return False
    cols = {r[1] for r in c.execute("PRAGMA table_info(talk_renders)").fetchall()}
    if "pid" not in cols:
        c.execute("ALTER TABLE talk_renders ADD COLUMN pid INTEGER NOT NULL DEFAULT 0")
    return True


def new_render(c, sid, pid=0):
    rid = uuid.uuid4().hex[:16]
    with tx(c):
        _ensure_render_pid_column(c)
        c.execute("INSERT INTO talk_renders(id,session_id,status,created_at,pid) VALUES(?,?, 'running',?,?)",
                  (rid, sid, int(time.time()), int(pid or 0)))
        c.execute("UPDATE talk_sessions SET status='rendering' WHERE id=?", (sid,))
        bump(c, "render_start")
    return rid


def reconcile_stale_renders(c, is_pid_alive_fn, *, stale_after_s=86400):
    if not has_tables(c) or not c.execute("SELECT 1 FROM sqlite_master WHERE name='talk_renders'").fetchone():
        return []
    cols = {r[1] for r in c.execute("PRAGMA table_info(talk_renders)").fetchall()}
    has_pid = "pid" in cols
    sel = (
        "SELECT id, session_id, created_at, pid FROM talk_renders WHERE status='running'"
        if has_pid
        else "SELECT id, session_id, created_at, 0 AS pid FROM talk_renders WHERE status='running'"
    )
    rows = c.execute(sel).fetchall()
    now = int(time.time())
    stale = []
    for r in rows:
        pid = int(r["pid"] or 0)
        created = int(r["created_at"] or 0)
        if (pid > 0 and not is_pid_alive_fn(pid)) or (pid == 0 and created > 0 and (now - created) > stale_after_s):
            stale.append((str(r["id"]), str(r["session_id"])))
    if stale:
        with tx(c):
            for rid, sid in stale:
                c.execute("UPDATE talk_renders SET status='failed' WHERE id=? AND status='running'", (rid,))
                still = c.execute(
                    "SELECT 1 FROM talk_renders WHERE session_id=? AND status='running'",
                    (sid,),
                ).fetchone()
                if not still:
                    c.execute("UPDATE talk_sessions SET status='failed' WHERE id=? AND status='rendering'", (sid,))
            bump(c, "render_reconciled")
    return [rid for rid, _ in stale]


def finish(c, rid, sid, ok, rel="", sha="", size=0):
    with tx(c):
        c.execute("UPDATE talk_renders SET status=?,relative_path=?,sha256=?,bytes=? WHERE id=?",
                  ("done" if ok else "failed", rel, sha, size, rid))
        active = c.execute("SELECT 1 FROM talk_renders WHERE session_id=? AND status='running'", (sid,)).fetchone()
        status = "rendering" if active else ("rendered" if ok else "failed")
        c.execute("UPDATE talk_sessions SET status=? WHERE id=?", (status, sid))
        bump(c, "render_done" if ok else "render_failed")


def list_renders(c, offset=0):
    if not has_tables(c) or not c.execute("SELECT 1 FROM sqlite_master WHERE name='talk_renders'").fetchone():
        return []
    rows = c.execute("SELECT id,session_id,status,relative_path,sha256,created_at FROM talk_renders "
                     "ORDER BY created_at DESC,rowid DESC LIMIT ? OFFSET ?", (max(0, 200 - offset), offset))
    return [dict(r) for r in rows]


def active_render_ids(c):
    if not has_tables(c) or not c.execute("SELECT 1 FROM sqlite_master WHERE name='talk_renders'").fetchone():
        return set()
    rows = c.execute("SELECT id FROM talk_renders WHERE status='running'").fetchall()
    return {str(r[0]) for r in rows}


def has_active_renders(c):
    if not has_tables(c) or not c.execute("SELECT 1 FROM sqlite_master WHERE name='talk_renders'").fetchone():
        return False
    return c.execute("SELECT 1 FROM talk_renders WHERE status='running' LIMIT 1").fetchone() is not None


def _has_batch_table(c):
    return c.execute("SELECT 1 FROM sqlite_master WHERE name='talk_batch_plans'").fetchone() is not None


def save_batch_plan(c, plan_data, *, name, session_id="", expected_revision=None, sync_script=None):
    now = time.time_ns()
    pid = uuid.uuid4().hex[:16]
    session_rev = None
    with tx(c):
        for s in DDL:
            c.execute(s)
        if session_id:
            r = c.execute("SELECT revision FROM talk_sessions WHERE id=?", (session_id,)).fetchone()
            if r is None:
                raise Fail("talk.not_found", "session not found")
            if expected_revision is not None and expected_revision != r["revision"]:
                raise Fail(
                    "talk.revision_conflict",
                    "session changed since it was loaded",
                    current_revision=r["revision"],
                )
            session_rev = r["revision"]
            if sync_script is not None:
                if len(sync_script) > 5000:
                    raise Fail("talk.invalid_argument", "Session sync supports scripts up to 5000 characters")
                session_rev = r["revision"] + 1
                c.execute(
                    "UPDATE talk_sessions SET script=?,fps=?,revision=?,updated_ns=? WHERE id=?",
                    (sync_script, int(plan_data["fps"]), session_rev, now, session_id),
                )
        created_at = int(now // 1_000_000_000)
        stored = {
            "id": pid,
            "session_id": session_id,
            "name": name,
            "created_at": created_at,
            **plan_data,
        }
        c.execute(
            "INSERT INTO talk_batch_plans(id,session_id,name,wpm,fps,default_framing,"
            "shot_count,total_words,total_duration_s,plan_json,created_ns,updated_ns) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                pid,
                session_id,
                name,
                int(plan_data["wpm"]),
                int(plan_data["fps"]),
                str(plan_data["default_framing"]),
                int(plan_data["shot_count"]),
                int(plan_data["total_words"]),
                float(plan_data["total_duration_s"]),
                json.dumps(stored, separators=(",", ":")),
                now,
                now,
            ),
        )
        bump(c, "batch_plan")
    return stored, session_rev


def list_batch_plans(c, offset=0, session_id=""):
    if not _has_batch_table(c):
        return []
    limit = max(0, 200 - offset)
    if session_id:
        rows = c.execute(
            "SELECT id,session_id,name,wpm,fps,default_framing,shot_count,total_words,total_duration_s,created_ns "
            "FROM talk_batch_plans WHERE session_id=? ORDER BY updated_ns DESC, id LIMIT ? OFFSET ?",
            (session_id, limit, offset),
        )
    else:
        rows = c.execute(
            "SELECT id,session_id,name,wpm,fps,default_framing,shot_count,total_words,total_duration_s,created_ns "
            "FROM talk_batch_plans ORDER BY updated_ns DESC, id LIMIT ? OFFSET ?",
            (limit, offset),
        )
    out = []
    for r in rows:
        item = dict(r)
        item["created_at"] = int(item.pop("created_ns") // 1_000_000_000)
        out.append(item)
    return out


def get_batch_plan(c, plan_id):
    if not _has_batch_table(c):
        raise Fail("talk.not_found", "batch plan not found")
    r = c.execute("SELECT plan_json FROM talk_batch_plans WHERE id=?", (plan_id,)).fetchone()
    if r is None:
        raise Fail("talk.not_found", "batch plan not found")
    try:
        return json.loads(r["plan_json"])
    except ValueError:
        raise Fail("talk.internal", "stored batch plan JSON is corrupted")


def delete_batch_plan(c, plan_id):
    if not _has_batch_table(c):
        return False
    with tx(c):
        cur = c.execute("DELETE FROM talk_batch_plans WHERE id=?", (plan_id,))
        deleted = cur.rowcount > 0
        if deleted:
            bump(c, "batch_plan_delete")
    return deleted
