"""SQLite access for talk_* tables. Preserves host DB journal_mode & non-revision columns."""
from __future__ import annotations

import contextlib
import hashlib
import json
import re
import sqlite3
import time
import uuid
from pathlib import Path

import rocko_media

REF = re.compile(r"^(|sha256:[0-9a-f]{64})$")
DDL = (
    "CREATE TABLE IF NOT EXISTS talk_sessions(id TEXT PRIMARY KEY,name TEXT NOT NULL,status TEXT NOT NULL,"
    "avatar_ref TEXT NOT NULL,audio_ref TEXT NOT NULL,script TEXT NOT NULL,bbox_shift INTEGER NOT NULL,"
    "fps INTEGER NOT NULL,revision INTEGER NOT NULL,created_ns INTEGER NOT NULL,updated_ns INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS talk_renders(id TEXT PRIMARY KEY,session_id TEXT NOT NULL,status TEXT NOT NULL,"
    "relative_path TEXT NOT NULL DEFAULT '',sha256 TEXT NOT NULL DEFAULT '',bytes INTEGER NOT NULL DEFAULT 0,"
    "created_at INTEGER NOT NULL,pid INTEGER NOT NULL DEFAULT 0,"
    "engine TEXT NOT NULL DEFAULT '',output_use TEXT NOT NULL DEFAULT 'commercial',"
    "license_sources_json TEXT NOT NULL DEFAULT '[]')",
    "CREATE TABLE IF NOT EXISTS talk_asset_licenses(sha256 TEXT PRIMARY KEY,"
    "output_use TEXT NOT NULL DEFAULT 'commercial',"
    "parent_bus_refs_json TEXT NOT NULL DEFAULT '[]',"
    "license_sources_json TEXT NOT NULL DEFAULT '[]',"
    "updated_ns INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS talk_batch_plans(id TEXT PRIMARY KEY,session_id TEXT NOT NULL DEFAULT '',"
    "name TEXT NOT NULL,wpm INTEGER NOT NULL,fps INTEGER NOT NULL,default_framing TEXT NOT NULL,"
    "shot_count INTEGER NOT NULL,total_words INTEGER NOT NULL,total_duration_s REAL NOT NULL,"
    "plan_json TEXT NOT NULL,created_ns INTEGER NOT NULL,updated_ns INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS talk_speakers(id TEXT PRIMARY KEY,name TEXT NOT NULL,"
    "portrait_ref TEXT NOT NULL DEFAULT '',portrait_bus_ref TEXT NOT NULL DEFAULT '',"
    "voice_profile_json TEXT NOT NULL DEFAULT '{}',consent_recorded INTEGER NOT NULL DEFAULT 0,"
    "consent_note TEXT NOT NULL DEFAULT '',consent_recorded_at INTEGER NOT NULL DEFAULT 0,"
    "bbox_shift INTEGER NOT NULL DEFAULT 0,notes TEXT NOT NULL DEFAULT '',"
    "revision INTEGER NOT NULL DEFAULT 1,created_ns INTEGER NOT NULL,updated_ns INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS talk_scenes(id TEXT PRIMARY KEY,name TEXT NOT NULL,"
    "layout TEXT NOT NULL DEFAULT 'single',width INTEGER NOT NULL DEFAULT 1280,"
    "height INTEGER NOT NULL DEFAULT 720,fps_num INTEGER NOT NULL DEFAULT 25,"
    "fps_den INTEGER NOT NULL DEFAULT 1,engine TEXT NOT NULL DEFAULT 'auto',"
    "scene_json TEXT NOT NULL,revision INTEGER NOT NULL DEFAULT 1,"
    "created_ns INTEGER NOT NULL,updated_ns INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS talk_turn_cache(cache_key TEXT PRIMARY KEY,"
    "scene_id TEXT NOT NULL DEFAULT '',turn_id TEXT NOT NULL DEFAULT '',"
    "speaker_id TEXT NOT NULL DEFAULT '',engine TEXT NOT NULL,"
    "relative_path TEXT NOT NULL,sha256 TEXT NOT NULL,bytes INTEGER NOT NULL,"
    "duration_s REAL NOT NULL,width INTEGER NOT NULL,height INTEGER NOT NULL,"
    "fps_num INTEGER NOT NULL,fps_den INTEGER NOT NULL,output_use TEXT NOT NULL DEFAULT 'commercial',"
    "quality_json TEXT NOT NULL DEFAULT '{}',created_ns INTEGER NOT NULL,last_used_ns INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS talk_quality_reports(id TEXT PRIMARY KEY,"
    "target TEXT NOT NULL,scene_id TEXT NOT NULL DEFAULT '',turn_id TEXT NOT NULL DEFAULT '',"
    "verdict TEXT NOT NULL,score REAL NOT NULL,coverage REAL NOT NULL,"
    "report_json TEXT NOT NULL,created_ns INTEGER NOT NULL)",
)
FIELDS = ("name", "avatar_ref", "audio_ref", "script", "bbox_shift", "fps")
COLS = "id,name,status,revision,avatar_ref,audio_ref,script,bbox_shift,fps"


class Fail(Exception):
    def __init__(self, code, message, **extra):
        super().__init__(message)
        self.code, self.message, self.extra = code, message, extra


def connect(db_path, read_only=False):
    """Connect to the host SQLite database WITHOUT ever issuing PRAGMA journal_mode=..."""
    if read_only:
        c = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
    else:
        c = sqlite3.connect(str(db_path), timeout=30, isolation_level=None)
    c.execute("PRAGMA busy_timeout=30000")
    c.row_factory = sqlite3.Row
    return c


def has_table(c, name: str) -> bool:
    return c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def has_tables(c):
    return has_table(c, "talk_sessions")


def ensure_tables(c) -> None:
    for stmt in DDL:
        c.execute(stmt)


@contextlib.contextmanager
def tx(c):
    c.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        try:
            c.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    c.execute("COMMIT")


def bump(c, what=None):
    """Increment ONLY app_state.state_revision without altering other host columns or journal_mode."""
    _ = what
    now = time.time_ns()
    try:
        has_app_state = c.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='app_state'"
        ).fetchone()
        if has_app_state is None:
            c.execute(
                "CREATE TABLE IF NOT EXISTS app_state("
                "id INTEGER PRIMARY KEY CHECK (id = 1),"
                "state_json TEXT NOT NULL DEFAULT '{}',"
                "state_revision INTEGER NOT NULL DEFAULT 1,"
                "updated_at_ns INTEGER NOT NULL DEFAULT 0,"
                "last_actor_kind TEXT NOT NULL DEFAULT 'system',"
                "last_actor_id TEXT NOT NULL DEFAULT 'host',"
                "last_actor_label TEXT NOT NULL DEFAULT 'Host',"
                "last_tool TEXT NOT NULL DEFAULT '')"
            )
            c.execute(
                "INSERT INTO app_state(id,state_json,state_revision,updated_at_ns) VALUES(1,'{}',1,?)",
                (now,),
            )
            return
        row = c.execute("SELECT state_revision FROM app_state WHERE id=1").fetchone()
        if row is not None:
            # Wave 1 invariant: touch ONLY state_revision; leave state_json, updated_at_ns,
            # last_actor_kind, last_actor_id, last_actor_label, and last_tool untouched.
            c.execute("UPDATE app_state SET state_revision = state_revision + 1 WHERE id = 1")
            return
        cols_info = c.execute("PRAGMA table_info(app_state)").fetchall()
        insert_cols = ["id", "state_revision"]
        insert_vals: list[object] = [1, 1]
        for col in cols_info:
            col_name = col[1]
            col_type = col[2] or ""
            notnull = col[3]
            dflt_val = col[4]
            if col_name in ("id", "state_revision"):
                continue
            if notnull and dflt_val is None:
                insert_cols.append(col_name)
                upper_t = col_type.upper()
                if col_name == "state_json":
                    insert_vals.append("{}")
                elif col_name == "updated_at_ns":
                    insert_vals.append(now)
                elif "INT" in upper_t or "NUM" in upper_t or "REAL" in upper_t:
                    insert_vals.append(0)
                else:
                    insert_vals.append("")
        placeholders = ",".join("?" for _ in insert_cols)
        col_list = ",".join(insert_cols)
        c.execute(f"INSERT INTO app_state({col_list}) VALUES({placeholders})", insert_vals)
    except (sqlite3.Error, OSError):
        pass


def bump_existing_host_db(db_path):
    """Best-effort state_revision bump on an existing host SQLite database without creating it."""
    try:
        p = Path(db_path)
        if not p.is_file() or p.is_symlink():
            return
        rocko_media.bump_host_state_revision(p)
    except (rocko_media.MediaBusError, sqlite3.Error, OSError, ValueError):
        pass


def evict_page_cache(fd_or_path, min_bytes=4 << 20):
    """Advise the OS kernel to drop cached pages for large files on Linux/WSL2."""
    return rocko_media.evict_page_cache(fd_or_path, min_bytes=min_bytes)


def fsync_and_evict(fd_or_path, min_bytes=4 << 20):
    """Fsync a written file and advise POSIX_FADV_DONTNEED when >= min_bytes."""
    return rocko_media.fsync_and_evict(fd_or_path, min_bytes=min_bytes)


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
            try:
                rocko_media.check_no_links_or_hardlinks(p, allow_missing=False, check_hardlink=True, label="inbox_file")
            except rocko_media.MediaBusError as exc:
                return None, str(exc)
            if sha256_file(p) == h:
                return p, None
            return None, "hash mismatch for " + p.name
    return None, "file missing in data/inbox"


# ---------------------------------------------------------------------------
# Legacy Sessions, Renders, and Batch Plans (100% Backwards-Compatible)
# ---------------------------------------------------------------------------


def list_sessions(c, offset=0):
    if not has_tables(c):
        return []
    rows = c.execute(
        "SELECT id,name,status,revision FROM talk_sessions ORDER BY updated_ns DESC, id LIMIT ? OFFSET ?",
        (max(0, 200 - offset), offset),
    )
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
        ensure_tables(c)
        if sid:
            r = c.execute("SELECT revision FROM talk_sessions WHERE id=?", (sid,)).fetchone()
            if r is None:
                raise Fail("talk.not_found", "session not found")
            exp = a.get("expected_revision")
            if exp is not None and exp != r["revision"]:
                raise Fail(
                    "talk.revision_conflict",
                    "session changed since it was loaded",
                    current_revision=r["revision"],
                )
            rev = r["revision"] + 1
            c.execute(
                "UPDATE talk_sessions SET name=?,avatar_ref=?,audio_ref=?,script=?,bbox_shift=?,fps=?,"
                "revision=?,updated_ns=? WHERE id=?",
                vals + [rev, now, sid],
            )
        else:
            sid, rev = uuid.uuid4().hex[:16], 1
            c.execute(
                "INSERT INTO talk_sessions(id,name,avatar_ref,audio_ref,script,bbox_shift,fps,status,"
                "revision,created_ns,updated_ns) VALUES(?,?,?,?,?,?,?,'draft',?,?,?)",
                [sid] + vals + [rev, now, now],
            )
        bump(c, "session_save")
    return sid, rev


def _ensure_render_columns(c):
    if not has_table(c, "talk_renders"):
        return False
    cols = {r[1] for r in c.execute("PRAGMA table_info(talk_renders)").fetchall()}
    if "pid" not in cols:
        c.execute("ALTER TABLE talk_renders ADD COLUMN pid INTEGER NOT NULL DEFAULT 0")
    if "engine" not in cols:
        c.execute("ALTER TABLE talk_renders ADD COLUMN engine TEXT NOT NULL DEFAULT ''")
    if "output_use" not in cols:
        c.execute("ALTER TABLE talk_renders ADD COLUMN output_use TEXT NOT NULL DEFAULT 'commercial'")
    if "license_sources_json" not in cols:
        c.execute("ALTER TABLE talk_renders ADD COLUMN license_sources_json TEXT NOT NULL DEFAULT '[]'")
    return True


def new_render(c, sid, pid=0, *, engine="", output_use="commercial", license_sources=None):
    rid = uuid.uuid4().hex[:16]
    eff_use = rocko_media.normalize_output_use(output_use) if output_use else "commercial"
    src_json = json.dumps(list(license_sources or []), separators=(",", ":"))
    with tx(c):
        ensure_tables(c)
        _ensure_render_columns(c)
        c.execute(
            "INSERT INTO talk_renders(id,session_id,status,created_at,pid,engine,output_use,license_sources_json) "
            "VALUES(?,?,'running',?,?,?,?,?)",
            (rid, sid, int(time.time()), int(pid or 0), str(engine or ""), eff_use, src_json),
        )
        c.execute("UPDATE talk_sessions SET status='rendering' WHERE id=?", (sid,))
        bump(c, "render_start")
    return rid


def reconcile_stale_renders(c, is_pid_alive_fn, *, stale_after_s=86400):
    if not has_table(c, "talk_renders"):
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
                if not still and has_table(c, "talk_sessions"):
                    c.execute("UPDATE talk_sessions SET status='failed' WHERE id=? AND status='rendering'", (sid,))
            bump(c, "render_reconciled")
    return [rid for rid, _ in stale]


def finish(c, rid, sid, ok, rel="", sha="", size=0):
    with tx(c):
        c.execute(
            "UPDATE talk_renders SET status=?,relative_path=?,sha256=?,bytes=? WHERE id=?",
            ("done" if ok else "failed", rel, sha, size, rid),
        )
        if has_table(c, "talk_sessions"):
            active = c.execute("SELECT 1 FROM talk_renders WHERE session_id=? AND status='running'", (sid,)).fetchone()
            status = "rendering" if active else ("rendered" if ok else "failed")
            c.execute("UPDATE talk_sessions SET status=? WHERE id=?", (status, sid))
        bump(c, "render_done" if ok else "render_failed")


def list_renders(c, offset=0):
    if not has_table(c, "talk_renders"):
        return []
    rows = c.execute(
        "SELECT id,session_id,status,relative_path,sha256,created_at FROM talk_renders "
        "ORDER BY created_at DESC,rowid DESC LIMIT ? OFFSET ?",
        (max(0, 200 - offset), offset),
    )
    return [dict(r) for r in rows]


def get_render(c, render_id: str) -> dict:
    if not has_table(c, "talk_renders"):
        raise Fail("talk.not_found", "render not found")
    cols = {r[1] for r in c.execute("PRAGMA table_info(talk_renders)").fetchall()}
    extra = (
        ",engine,output_use,license_sources_json"
        if {"engine", "output_use", "license_sources_json"}.issubset(cols)
        else ""
    )
    row = c.execute(
        f"SELECT id,session_id,status,relative_path,sha256,bytes,created_at{extra} FROM talk_renders WHERE id=?",
        (render_id,),
    ).fetchone()
    if row is None:
        raise Fail("talk.not_found", "render not found")
    out = dict(row)
    out.setdefault("engine", "")
    out.setdefault("output_use", "commercial")
    try:
        out["license_sources"] = json.loads(out.pop("license_sources_json", "[]") or "[]")
    except ValueError:
        out["license_sources"] = []
    return out


def record_asset_license(
    c,
    sha256: str,
    *,
    output_use: str,
    parent_bus_refs: list[str] | None = None,
    license_sources: list[str] | None = None,
) -> None:
    """Persist asset license & parent bus refs keyed by SHA-256 (monotonically strictest)."""
    if not sha256 or len(sha256) != 64:
        return
    now = time.time_ns()
    new_use = rocko_media.normalize_output_use(output_use)
    new_parents = [p for p in (parent_bus_refs or []) if isinstance(p, str) and p.startswith("rmm:")]
    new_sources = [str(s) for s in (license_sources or []) if str(s).strip()]
    with tx(c):
        ensure_tables(c)
        row = c.execute("SELECT * FROM talk_asset_licenses WHERE sha256=?", (sha256,)).fetchone()
        if row is not None:
            eff_use = rocko_media.strictest_output_use([row["output_use"], new_use])
            try:
                old_p = json.loads(row["parent_bus_refs_json"] or "[]")
            except ValueError:
                old_p = []
            try:
                old_s = json.loads(row["license_sources_json"] or "[]")
            except ValueError:
                old_s = []
            merged_p = list(dict.fromkeys([*old_p, *new_parents]))
            merged_s = list(dict.fromkeys([*old_s, *new_sources]))
        else:
            eff_use = new_use
            merged_p = list(dict.fromkeys(new_parents))
            merged_s = list(dict.fromkeys(new_sources))
        c.execute(
            "INSERT OR REPLACE INTO talk_asset_licenses"
            "(sha256,output_use,parent_bus_refs_json,license_sources_json,updated_ns) VALUES(?,?,?,?,?)",
            (
                sha256,
                eff_use,
                json.dumps(merged_p, separators=(",", ":")),
                json.dumps(merged_s, separators=(",", ":")),
                now,
            ),
        )


def get_asset_license(c, sha256: str) -> dict | None:
    if c is None or not sha256 or not has_table(c, "talk_asset_licenses"):
        return None
    row = c.execute("SELECT * FROM talk_asset_licenses WHERE sha256=?", (sha256,)).fetchone()
    if row is None:
        return None
    try:
        parents = json.loads(row["parent_bus_refs_json"] or "[]")
    except ValueError:
        parents = []
    try:
        sources = json.loads(row["license_sources_json"] or "[]")
    except ValueError:
        sources = []
    return {
        "sha256": row["sha256"],
        "output_use": rocko_media.normalize_output_use(row["output_use"]),
        "parent_bus_refs": parents if isinstance(parents, list) else [],
        "license_sources": sources if isinstance(sources, list) else [],
    }


def active_render_ids(c):
    if not has_table(c, "talk_renders"):
        return set()
    rows = c.execute("SELECT id FROM talk_renders WHERE status='running'").fetchall()
    return {str(r[0]) for r in rows}


def has_active_renders(c):
    if not has_table(c, "talk_renders"):
        return False
    return c.execute("SELECT 1 FROM talk_renders WHERE status='running' LIMIT 1").fetchone() is not None


def _has_batch_table(c):
    return has_table(c, "talk_batch_plans")


def save_batch_plan(c, plan_data, *, name, session_id="", expected_revision=None, sync_script=None):
    now = time.time_ns()
    pid = uuid.uuid4().hex[:16]
    session_rev = None
    with tx(c):
        ensure_tables(c)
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


# ---------------------------------------------------------------------------
# v1.0 Speakers CRUD (with mandatory recorded voice-cloning consent)
# ---------------------------------------------------------------------------


def _row_to_speaker(row) -> dict:
    try:
        vp = json.loads(row["voice_profile_json"] or "{}")
        if not isinstance(vp, dict):
            vp = {}
    except ValueError:
        vp = {}
    return {
        "speaker_id": row["id"],
        "name": row["name"],
        "portrait_ref": row["portrait_ref"],
        "portrait_bus_ref": row["portrait_bus_ref"],
        "voice_profile": vp,
        "consent_recorded": bool(row["consent_recorded"]),
        "consent_note": row["consent_note"],
        "consent_recorded_at": int(row["consent_recorded_at"] or 0),
        "bbox_shift": int(row["bbox_shift"] or 0),
        "notes": row["notes"],
        "revision": int(row["revision"] or 1),
    }


def list_speakers(c, offset: int = 0) -> list[dict]:
    if not has_table(c, "talk_speakers"):
        return []
    rows = c.execute(
        "SELECT * FROM talk_speakers ORDER BY updated_ns DESC, id LIMIT ? OFFSET ?",
        (max(0, 200 - offset), offset),
    )
    return [_row_to_speaker(r) for r in rows]


def get_speakers_by_ids(c, speaker_ids: list[str] | set[str]) -> dict[str, dict]:
    """Fetch exact speaker records by ID without 200-row pagination truncation."""
    if not has_table(c, "talk_speakers"):
        return {}
    clean_ids = [s for s in dict.fromkeys(speaker_ids) if isinstance(s, str) and s]
    if not clean_ids:
        return {}
    placeholders = ",".join("?" for _ in clean_ids)
    rows = c.execute(f"SELECT * FROM talk_speakers WHERE id IN ({placeholders})", clean_ids).fetchall()
    return {r["id"]: _row_to_speaker(r) for r in rows}


def get_speaker(c, speaker_id: str) -> dict:
    if not has_table(c, "talk_speakers"):
        raise Fail("talk.not_found", "speaker not found")
    row = c.execute("SELECT * FROM talk_speakers WHERE id=?", (speaker_id,)).fetchone()
    if row is None:
        raise Fail("talk.not_found", f"speaker not found: {speaker_id}")
    return _row_to_speaker(row)


def find_speaker_by_name(c, name: str) -> dict | None:
    if not has_table(c, "talk_speakers"):
        return None
    row = c.execute("SELECT * FROM talk_speakers WHERE lower(name)=lower(?) LIMIT 1", (name.strip(),)).fetchone()
    return _row_to_speaker(row) if row is not None else None


def save_speaker(c, data: dict, *, expected_revision: int | None = None) -> dict:
    now = time.time_ns()
    now_s = int(now // 1_000_000_000)
    sid = data.get("speaker_id") or ""
    with tx(c):
        ensure_tables(c)
        if sid:
            existing = c.execute("SELECT * FROM talk_speakers WHERE id=?", (sid,)).fetchone()
            if existing is None:
                raise Fail("talk.not_found", f"speaker not found: {sid}")
            cur_rev = int(existing["revision"])
            if expected_revision is not None and expected_revision != cur_rev:
                raise Fail(
                    "talk.revision_conflict",
                    "speaker changed since it was loaded",
                    current_revision=cur_rev,
                )
            rev = cur_rev + 1
            prev_consent = bool(existing["consent_recorded"])
            new_consent = bool(data.get("consent_recorded", prev_consent))
            consent_ts = (
                int(existing["consent_recorded_at"] or now_s)
                if new_consent and prev_consent
                else (now_s if new_consent else 0)
            )
            c.execute(
                "UPDATE talk_speakers SET name=?,portrait_ref=?,portrait_bus_ref=?,voice_profile_json=?,"
                "consent_recorded=?,consent_note=?,consent_recorded_at=?,bbox_shift=?,notes=?,"
                "revision=?,updated_ns=? WHERE id=?",
                (
                    data["name"],
                    data.get("portrait_ref", existing["portrait_ref"]),
                    data.get("portrait_bus_ref", existing["portrait_bus_ref"]),
                    json.dumps(data.get("voice_profile", {}), separators=(",", ":")),
                    1 if new_consent else 0,
                    data.get("consent_note", existing["consent_note"]),
                    consent_ts,
                    int(data.get("bbox_shift", existing["bbox_shift"])),
                    data.get("notes", existing["notes"]),
                    rev,
                    now,
                    sid,
                ),
            )
        else:
            sid = "spk_" + uuid.uuid4().hex[:12]
            rev = 1
            new_consent = bool(data.get("consent_recorded", False))
            consent_ts = now_s if new_consent else 0
            c.execute(
                "INSERT INTO talk_speakers(id,name,portrait_ref,portrait_bus_ref,voice_profile_json,"
                "consent_recorded,consent_note,consent_recorded_at,bbox_shift,notes,revision,created_ns,updated_ns) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    sid,
                    data["name"],
                    data.get("portrait_ref", ""),
                    data.get("portrait_bus_ref", ""),
                    json.dumps(data.get("voice_profile", {}), separators=(",", ":")),
                    1 if new_consent else 0,
                    data.get("consent_note", ""),
                    consent_ts,
                    int(data.get("bbox_shift", 0)),
                    data.get("notes", ""),
                    rev,
                    now,
                    now,
                ),
            )
        bump(c, "speaker_save")
        row = c.execute("SELECT * FROM talk_speakers WHERE id=?", (sid,)).fetchone()
    return _row_to_speaker(row)


def delete_speaker(c, speaker_id: str) -> bool:
    if not has_table(c, "talk_speakers"):
        return False
    with tx(c):
        cur = c.execute("DELETE FROM talk_speakers WHERE id=?", (speaker_id,))
        deleted = cur.rowcount > 0
        if deleted:
            bump(c, "speaker_delete")
    return deleted


# ---------------------------------------------------------------------------
# v1.0 Multi-Speaker Scenes CRUD
# ---------------------------------------------------------------------------


def _row_to_scene(row, *, summary_only: bool = False) -> dict:
    try:
        body = json.loads(row["scene_json"] or "{}")
        if not isinstance(body, dict):
            body = {}
    except ValueError:
        body = {}
    turns = body.get("turns") if isinstance(body.get("turns"), list) else []
    speaker_ids = body.get("speaker_ids") if isinstance(body.get("speaker_ids"), list) else []
    base = {
        "scene_id": row["id"],
        "name": row["name"],
        "layout": row["layout"],
        "width": int(row["width"]),
        "height": int(row["height"]),
        "fps_num": int(row["fps_num"]),
        "fps_den": int(row["fps_den"]),
        "engine": row["engine"],
        "revision": int(row["revision"]),
        "speaker_ids": speaker_ids,
        "turn_count": len(turns),
        "total_duration_s": round(sum(float(t.get("duration_s") or 0.0) for t in turns), 3),
        "last_bus_ref": str(body.get("last_bus_ref") or ""),
        "last_render_id": str((body.get("last_render") or {}).get("render_id") or ""),
        "last_quality_verdict": str((body.get("last_quality") or {}).get("verdict") or ""),
    }
    if summary_only:
        return base
    return {
        **base,
        "turns": turns,
        "source_plan_id": str(body.get("source_plan_id") or ""),
        "last_render": body.get("last_render") or {},
        "last_quality": body.get("last_quality") or {},
    }


def list_scenes(c, offset: int = 0) -> list[dict]:
    if not has_table(c, "talk_scenes"):
        return []
    rows = c.execute(
        "SELECT * FROM talk_scenes ORDER BY updated_ns DESC, id LIMIT ? OFFSET ?",
        (max(0, 200 - offset), offset),
    )
    return [_row_to_scene(r, summary_only=True) for r in rows]


def get_scene(c, scene_id: str) -> dict:
    if not has_table(c, "talk_scenes"):
        raise Fail("talk.not_found", "scene not found")
    row = c.execute("SELECT * FROM talk_scenes WHERE id=?", (scene_id,)).fetchone()
    if row is None:
        raise Fail("talk.not_found", f"scene not found: {scene_id}")
    return _row_to_scene(row, summary_only=False)


def save_scene(c, scene: dict, *, expected_revision: int | None = None, bump_host: bool = True) -> dict:
    now = time.time_ns()
    sid = scene.get("scene_id") or ""
    body = {
        "speaker_ids": list(scene.get("speaker_ids") or []),
        "turns": list(scene.get("turns") or []),
        "source_plan_id": str(scene.get("source_plan_id") or ""),
        "last_render": dict(scene.get("last_render") or {}),
        "last_bus_ref": str(scene.get("last_bus_ref") or ""),
        "last_quality": dict(scene.get("last_quality") or {}),
    }
    with tx(c):
        ensure_tables(c)
        if sid:
            existing = c.execute("SELECT revision FROM talk_scenes WHERE id=?", (sid,)).fetchone()
            if existing is None:
                raise Fail("talk.not_found", f"scene not found: {sid}")
            cur_rev = int(existing["revision"])
            if expected_revision is not None and expected_revision != cur_rev:
                raise Fail(
                    "talk.revision_conflict",
                    "scene changed since it was loaded",
                    current_revision=cur_rev,
                )
            rev = cur_rev + 1
            c.execute(
                "UPDATE talk_scenes SET name=?,layout=?,width=?,height=?,fps_num=?,fps_den=?,"
                "engine=?,scene_json=?,revision=?,updated_ns=? WHERE id=?",
                (
                    scene["name"],
                    scene["layout"],
                    int(scene["width"]),
                    int(scene["height"]),
                    int(scene["fps_num"]),
                    int(scene["fps_den"]),
                    scene["engine"],
                    json.dumps(body, separators=(",", ":")),
                    rev,
                    now,
                    sid,
                ),
            )
        else:
            sid = "scn_" + uuid.uuid4().hex[:12]
            rev = 1
            c.execute(
                "INSERT INTO talk_scenes(id,name,layout,width,height,fps_num,fps_den,engine,"
                "scene_json,revision,created_ns,updated_ns) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    sid,
                    scene["name"],
                    scene["layout"],
                    int(scene["width"]),
                    int(scene["height"]),
                    int(scene["fps_num"]),
                    int(scene["fps_den"]),
                    scene["engine"],
                    json.dumps(body, separators=(",", ":")),
                    rev,
                    now,
                    now,
                ),
            )
        if bump_host:
            bump(c, "scene_save")
        row = c.execute("SELECT * FROM talk_scenes WHERE id=?", (sid,)).fetchone()
    return _row_to_scene(row, summary_only=False)


def patch_scene_metadata(c, scene_id: str, key: str, value, *, bump_host: bool = True) -> dict:
    """Atomically patch ONE metadata field (last_render|last_bus_ref|last_quality) on latest DB row."""
    if key not in ("last_render", "last_bus_ref", "last_quality"):
        raise Fail("talk.invalid_argument", f"Unsupported scene metadata key: {key}")
    now = time.time_ns()
    with tx(c):
        ensure_tables(c)
        row = c.execute("SELECT * FROM talk_scenes WHERE id=?", (scene_id,)).fetchone()
        if row is None:
            raise Fail("talk.not_found", f"scene not found: {scene_id}")
        try:
            body = json.loads(row["scene_json"] or "{}")
            if not isinstance(body, dict):
                body = {}
        except ValueError:
            body = {}
        body[key] = value
        rev = int(row["revision"]) + 1
        c.execute(
            "UPDATE talk_scenes SET scene_json=?,revision=?,updated_ns=? WHERE id=?",
            (json.dumps(body, separators=(",", ":")), rev, now, scene_id),
        )
        if bump_host:
            bump(c, f"scene_patch:{key}")
        updated = c.execute("SELECT * FROM talk_scenes WHERE id=?", (scene_id,)).fetchone()
    return _row_to_scene(updated, summary_only=False)


def delete_scene(c, scene_id: str) -> bool:
    if not has_table(c, "talk_scenes"):
        return False
    with tx(c):
        cur = c.execute("DELETE FROM talk_scenes WHERE id=?", (scene_id,))
        deleted = cur.rowcount > 0
        if deleted:
            bump(c, "scene_delete")
    return deleted


# ---------------------------------------------------------------------------
# v1.0 Per-Turn Cache & Quality Reports
# ---------------------------------------------------------------------------


def get_turn_cache(c, cache_key: str) -> dict | None:
    if not has_table(c, "talk_turn_cache"):
        return None
    row = c.execute("SELECT * FROM talk_turn_cache WHERE cache_key=?", (cache_key,)).fetchone()
    if row is None:
        return None
    out = dict(row)
    try:
        out["quality"] = json.loads(out.pop("quality_json") or "{}")
    except ValueError:
        out["quality"] = {}
    return out


def put_turn_cache(c, entry: dict) -> None:
    now = time.time_ns()
    with tx(c):
        ensure_tables(c)
        c.execute(
            "INSERT OR REPLACE INTO talk_turn_cache("
            "cache_key,scene_id,turn_id,speaker_id,engine,relative_path,sha256,bytes,"
            "duration_s,width,height,fps_num,fps_den,output_use,quality_json,created_ns,last_used_ns) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                entry["cache_key"],
                entry.get("scene_id", ""),
                entry.get("turn_id", ""),
                entry.get("speaker_id", ""),
                entry["engine"],
                entry["relative_path"],
                entry["sha256"],
                int(entry["bytes"]),
                float(entry["duration_s"]),
                int(entry["width"]),
                int(entry["height"]),
                int(entry["fps_num"]),
                int(entry["fps_den"]),
                entry.get("output_use", "commercial"),
                json.dumps(entry.get("quality") or {}, separators=(",", ":")),
                now,
                now,
            ),
        )


def touch_turn_cache(c, cache_key: str) -> None:
    if not has_table(c, "talk_turn_cache"):
        return
    with tx(c):
        c.execute("UPDATE talk_turn_cache SET last_used_ns=? WHERE cache_key=?", (time.time_ns(), cache_key))


def save_quality_report(
    c,
    *,
    target: str,
    report: dict,
    scene_id: str = "",
    turn_id: str = "",
    bump_host: bool = True,
) -> str:
    rid = "qr_" + uuid.uuid4().hex[:14]
    now = time.time_ns()
    with tx(c):
        ensure_tables(c)
        c.execute(
            "INSERT INTO talk_quality_reports(id,target,scene_id,turn_id,verdict,score,coverage,report_json,created_ns) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (
                rid,
                target,
                scene_id,
                turn_id,
                str(report.get("verdict") or "incomplete"),
                float(report.get("score") or 0.0),
                float(report.get("coverage") or 0.0),
                json.dumps(report, separators=(",", ":")),
                now,
            ),
        )
        if bump_host:
            bump(c, "quality_score")
    return rid


def get_quality_report(c, report_id: str) -> dict:
    if not has_table(c, "talk_quality_reports"):
        raise Fail("talk.not_found", "quality report not found")
    row = c.execute("SELECT * FROM talk_quality_reports WHERE id=?", (report_id,)).fetchone()
    if row is None:
        raise Fail("talk.not_found", "quality report not found")
    data = json.loads(row["report_json"])
    return {"report_id": row["id"], "target": row["target"], "scene_id": row["scene_id"], "turn_id": row["turn_id"], **data}
