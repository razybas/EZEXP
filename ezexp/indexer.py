import os
import sys
import time
import sqlite3
import threading
from PySide6.QtCore import Qt, QThread, Signal

from ezexp import DB_PATH, APP_DIR
from ezexp.fsutil import (
    join_path, split_path, like_escape, real_dir, ext_of, category_for, kind_for,
    SKIP_DIR_NAMES, SKIP_FILE_NAMES, fixed_drives, REPARSE_ATTR
)
from ezexp.settings_store import get_vaults
from ezexp.db import (
    db_connect, thread_conn, insert_rows, delete_tree,
    set_meta, get_meta, update_total, fts_touch,
    ensure_indexes, fts_drop_ids, rebuild_fts
)
from ezexp.search_engine import do_search
from ezexp.usn_journal import probe as probe_drive
from ezexp.usn import (
    QueryInfo, read_checkpoint, checkpoint_valid, apply_records,
    write_checkpoint, _write_frn_rows, mft_sync_drive,
)
from ezexp.usn_client import UsnClient, UsnUnavailable

BATCH = 4000

MTIME_EPS = 1e-6

# Fix 1: a stall must identify itself — progress fires at least this often
# inside a directory, and the emitted path is the folder being scanned
PROGRESS_EVERY = 500

# Fix 2: a virtual root (probe != 'ok') that makes no progress for this long
# is deferred for the rest of the run by the monitor below
QUARANTINE_SECS = 120.0

QUARANTINE_POLL = 2.0

def _log_defer(root, secs):
    line = "%s  '%s' deferred (no progress for %ds)" % (
        time.strftime("%Y-%m-%d %H:%M:%S"), root, int(secs))
    print("EzExp scan: " + line, flush=True)
    try:
        os.makedirs(APP_DIR, exist_ok=True)
        with open(os.path.join(APP_DIR, "scan.log"), "a",
                  encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass

class RootWatchdog(threading.Thread):
    """Fix 2: virtual-root quarantine monitor.

    Lives OUTSIDE the scan thread on purpose: a walk stuck in a blocking
    syscall can never time itself out from its own thread, so a separate
    monitor tracks per-root progress and FLAGS stalled roots; the walk
    checks the flag between loop iterations and abandons that root for
    this run, letting the rest of the run (queue + USN watcher) proceed.
    Only virtual roots are constructed watched (_virtual_roots); NTFS
    roots scan exactly as before."""
    daemon = True

    def __init__(self, roots, timeout=QUARANTINE_SECS, on_defer=None,
                 poll=QUARANTINE_POLL):
        super().__init__(daemon=True)
        self._watched = set(roots)
        self._timeout = timeout
        self._poll = poll
        self._on_defer = on_defer
        self._lock = threading.Lock()
        self._last = {}
        self._deferred = set()
        self._stop = False

    def begin(self, root):
        self.touch(root)

    def touch(self, root):
        if root in self._watched:
            with self._lock:
                self._last[root] = time.monotonic()

    def finish(self, root):
        """Root walked to completion: stop monitoring it so the idle time
        after it cannot trip the quarantine."""
        with self._lock:
            self._watched.discard(root)
            self._last.pop(root, None)

    def deferred(self, root):
        with self._lock:
            return root in self._deferred

    def deferred_roots(self):
        with self._lock:
            return sorted(self._deferred)

    def stop(self):
        self._stop = True

    def run(self):
        while not self._stop:
            end = time.monotonic() + self._poll
            while not self._stop and time.monotonic() < end:
                time.sleep(0.05)
            if self._stop:
                return
            now = time.monotonic()
            stalled = []
            with self._lock:
                for root in self._watched:
                    if root in self._deferred:
                        continue
                    last = self._last.get(root)
                    if last is not None and now - last >= self._timeout:
                        self._deferred.add(root)
                        stalled.append(root)
            for root in stalled:
                _log_defer(root, self._timeout)
                if self._on_defer:
                    try:
                        self._on_defer(root)
                    except Exception:
                        pass  # reporting must never kill the monitor

def _virtual_roots(roots):
    """Roots whose drive probe is not 'ok' (G: = not_ntfs on Google Drive,
    access_denied unelevated): candidates for the Fix 2 quarantine."""
    out = []
    seen = {}
    for root in roots:
        drive = root[:2]
        if drive not in seen:
            try:
                seen[drive] = probe_drive(drive)
            except Exception:
                seen[drive] = "error:probe"
        if seen[drive] != "ok":
            out.append(root)
    return out


def _locked_retry(conn, fn, attempts=12, rollback=True):
    """Run fn(); on a transient 'database is locked' retry the WHOLE fn
    after a growing backoff. fn must be idempotent (the scanners'
    batches are: INSERT OR IGNORE + commit). A single lock collision
    must never abort a multi-minute scan — IndexerThread's retry loop
    restarts the ENTIRE rebuild from zero otherwise (live-caught in the
    G4 rebuild). rollback=True rolls the txn back before retrying (for
    re-executable batches); for a failed COMMIT pass rollback=False —
    sqlite keeps the txn open and the retry just commits it again."""
    for i in range(attempts):
        try:
            fn()
            return
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) or i == attempts - 1:
                raise
            if rollback:
                try:
                    conn.rollback()
                except Exception:
                    pass
            time.sleep(1.0 + i)

def _entry_skipped(name, is_dir):
    low = name.lower()
    return (low in SKIP_DIR_NAMES) if is_dir else (low in SKIP_FILE_NAMES)

def _make_row(parent, name, is_dir, st, drive):
    return (parent, name, 1 if is_dir else 0, ext_of(name),
            st.st_size if not is_dir else 0, st.st_mtime, drive,
            category_for(name, is_dir), kind_for(name, is_dir))


def drivefs_cache_root():
    local = os.environ.get("LOCALAPPDATA")
    if not local:
        return ""
    return os.path.normpath(os.path.join(local, "Google", "DriveFS"))


def _is_drivefs_cache_path(path, cache_root):
    if not cache_root:
        return False
    p = os.path.normpath(path).lower()
    c = cache_root.lower()
    return p == c or p.startswith(c + "\\")


def _cache_exclusion_applies(roots, cache_root):
    if not cache_root:
        return False
    c = cache_root.lower()
    for r in roots:
        r_norm = os.path.normpath(r).lower()
        if c == r_norm or c.startswith(r_norm + "\\") or c.startswith(r_norm.rstrip("\\") + "\\"):
            return True
    return False


def _purge_drivefs_cache(conn, cache_root):
    if not cache_root:
        return
    parent, name = split_path(cache_root)
    esc = like_escape(cache_root)
    ids = [r[0] for r in conn.execute(
        "SELECT id FROM files WHERE parent=? OR parent LIKE ? ESCAPE '#'"
        " OR (parent=? AND name=?)",
        (cache_root, esc + "\\%", parent, name)).fetchall()]
    if ids:
        fts_drop_ids(conn, ids)
        conn.execute(
            "DELETE FROM files WHERE parent=? OR parent LIKE ? ESCAPE '#'"
            " OR (parent=? AND name=?)",
            (cache_root, esc + "\\%", parent, name))
        conn.execute(
            "DELETE FROM note_links WHERE (parent=? AND name=?) OR parent=?"
            " OR parent LIKE ? ESCAPE '#'",
            (parent, name, cache_root, esc + "\\%"))


def scan_full(conn, roots, progress=None, should_run=None, wipe=True,
              watchdog=None):
    """Rebuild the index from the given roots. wipe=False indexes extra roots
    without erasing the rest of the catalog (used for newly-appeared drives).

    watchdog: optional RootWatchdog (Fix 2). Virtual roots flagged by the
    monitor (no progress for the quarantine timeout) are abandoned between
    loop iterations; the rest of the run continues."""
    if should_run is None:
        should_run = lambda: True
    if wipe:
        def _wipe():
            if not should_run():
                # D2: a stopped scan must not sit out the lock-retry inside
                # the wipe; an un-wiped catalog keeps its phase and the next
                # launch re-decides (empty -> full, populated -> delta)
                return
            conn.execute("DELETE FROM files")
            conn.execute("DELETE FROM note_links")
            rebuild_fts(conn)
            conn.commit()
        _locked_retry(conn, _wipe)
        # D2: record durably that a rebuild is in flight, and which roots
        # have completed, so an interrupted rebuild's launch decision sees a
        # populated catalog with a non-final phase and resumes as a DELTA
        # instead of restarting the whole scan from zero.
        _locked_retry(conn, lambda: (
            set_meta(conn, "phase", "full_partial"),
            set_meta(conn, "full_done_roots", ""),
            conn.commit()))
    cache_root = drivefs_cache_root()
    if _cache_exclusion_applies(roots, cache_root):
        _locked_retry(conn, lambda: (_purge_drivefs_cache(conn, cache_root), conn.commit()))
    total = 0
    batch = []
    for root in roots:
        if not should_run():
            break
        if watchdog is not None and watchdog.deferred(root):
            continue  # deferred earlier in this run
        if watchdog is not None:
            watchdog.begin(root)
        drive = root[:2]
        try:
            root_st = os.stat(real_dir(root))
        except OSError:
            if watchdog is not None:
                watchdog.finish(root)
            continue
        stack = []
        if len(root) == 3 and root.endswith("\\"):
            row = _make_row("", drive, True, root_st, drive)
            batch.append(row)
        stack.append(root.rstrip("\\"))
        while stack and should_run():
            if watchdog is not None and watchdog.deferred(root):
                break
            d = stack.pop()
            if cache_root and _is_drivefs_cache_path(d, cache_root):
                continue
            real = real_dir(d)
            try:
                it = os.scandir(real)
            except OSError:
                continue
            with it:
                n_here = 0
                for e in it:
                    if not should_run():
                        break
                    if watchdog is not None and watchdog.deferred(root):
                        break
                    n_here += 1
                    if n_here % PROGRESS_EVERY == 0:
                        # Fix 1: the status line names the folder being
                        # scanned even inside a long directory
                        if watchdog is not None:
                            watchdog.touch(root)
                        if progress:
                            progress(d, total + len(batch))
                    name = e.name
                    child = join_path(d, name)
                    if cache_root and _is_drivefs_cache_path(child, cache_root):
                        continue
                    try:
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    is_dir = e.is_dir(follow_symlinks=False)
                    if is_dir:
                        if getattr(st, "st_file_attributes", 0) & REPARSE_ATTR:
                            continue  # junction / symlink dir: never recurse
                        if _entry_skipped(name, True):
                            continue
                        try:
                            # Directory enumeration can report a stale (lagged)
                            # mtime; os.stat is authoritative, and dirs are
                            # rare enough that the extra syscall is free.
                            st = os.stat(e.path, follow_symlinks=False)
                        except OSError:
                            continue
                    else:
                        if _entry_skipped(name, False):
                            continue
                        if os.path.abspath(e.path).lower() == DB_PATH.lower():
                            continue
                    batch.append(_make_row(d, name, is_dir, st, drive))
                    if is_dir:
                        stack.append(join_path(d, name))
                    if len(batch) >= BATCH:
                        total += len(batch)
                        b = list(batch)
                        _locked_retry(conn, lambda: (
                            insert_rows(conn, b, sync_fts=False),
                            conn.commit()))
                        if progress:
                            progress(d, total)
                        if watchdog is not None:
                            watchdog.touch(root)
                        batch = []
        if batch:
            total += len(batch)
            b = list(batch)
            _locked_retry(conn, lambda: (
                insert_rows(conn, b, sync_fts=False),))
            batch = []
        _locked_retry(conn, conn.commit)
        if watchdog is not None:
            watchdog.finish(root)
        if should_run():
            # D2: durable per-root completion (full_done_roots is a record,
            # not a skip list — the resume delta still walks completed roots
            # so changes made after they finished are caught)
            _locked_retry(conn, lambda r=root: _record_root_done(conn, r))
        if progress:
            progress(root, total)
    if should_run():
        def _finalize():
            rebuild_fts(conn)  # index all names in one pass
            if wipe:
                # D2: only a COMPLETED full rebuild may stamp the finalize;
                # a wipe=False extra-root walk (delta's new-drive fallback)
                # must not vouch for the roots it did not walk
                set_meta(conn, "phase", "full_done")
                set_meta(conn, "full_done_roots", "")
            conn.commit()
        _locked_retry(conn, _finalize)

def _record_root_done(conn, root):
    done = get_meta(conn, "full_done_roots") or ""
    parts = [p for p in done.split(",") if p]
    if root not in parts:
        parts.append(root)
        set_meta(conn, "full_done_roots", ",".join(parts))
        conn.commit()

def launch_needs_full(rebuild, phase, files_count):
    """D2: the launch decision. A full scan is warranted ONLY for an
    explicit Rebuild or an empty catalog. A populated catalog with a
    missing/stale finalize stamp (interrupted rebuild, phase missing or
    'full_partial') must resume as a DELTA — the delta is the witness —
    and the stamp lands when that delta completes. Never stamp full_done
    without a completed scan."""
    if rebuild:
        return True
    if phase == "full_done":
        return False
    return files_count == 0

def scan_delta(conn, roots, progress=None, should_run=None, watchdog=None):
    """Incremental scan: only re-read directories whose mtime changed.
    watchdog: same RootWatchdog contract as scan_full (Fix 2)."""
    if should_run is None:
        should_run = lambda: True
    cache_root = drivefs_cache_root()
    if _cache_exclusion_applies(roots, cache_root):
        _locked_retry(conn, lambda: (_purge_drivefs_cache(conn, cache_root), conn.commit()))
    changed_items = 0
    for root in roots:
        if not should_run():
            break
        if watchdog is not None and watchdog.deferred(root):
            continue
        if watchdog is not None:
            watchdog.begin(root)
        drive = root[:2]
        existing = {}
        children_by_parent = {}
        for parent, name, mtime in conn.execute(
                "SELECT parent, name, mtime FROM files WHERE drive=? AND is_dir=1", (drive,)):
            p_dir = join_path(parent, name)
            existing[p_dir] = mtime
            children_by_parent.setdefault(parent, []).append(p_dir)
        if not existing:
            scan_full(conn, [root], progress, should_run, wipe=False,
                      watchdog=watchdog)
            continue
        stack = [root.rstrip("\\")]
        visited = set()
        uncommitted_dirs = 0
        while stack and should_run():
            if watchdog is not None and watchdog.deferred(root):
                break
            d = stack.pop()
            if cache_root and _is_drivefs_cache_path(d, cache_root):
                continue
            if d in visited:
                continue
            visited.add(d)
            real = real_dir(d)
            try:
                cur_mtime = os.stat(real).st_mtime
            except OSError:
                if os.path.exists(real):
                    continue  # permission problem, not a deletion — keep the index
                delete_tree(conn, d)
                continue
            old_mtime = existing.get(d)
            if old_mtime is not None and abs(cur_mtime - old_mtime) < MTIME_EPS:
                # unchanged — keep walking into known child dirs (in-memory lookup)
                if watchdog is not None:
                    watchdog.touch(root)
                for child_p in children_by_parent.get(d, ()):
                    if not (cache_root and _is_drivefs_cache_path(child_p, cache_root)):
                        stack.append(child_p)
                continue

            # changed or new directory: rescan its direct children
            prev = {}
            for row in conn.execute(
                    "SELECT id, name, is_dir, size, mtime FROM files WHERE parent=?", (d,)):
                prev[row[1]] = (row[0], row[2], row[3], row[4])
            conn.execute("UPDATE files SET mtime=? WHERE parent=? AND name=?",
                         (cur_mtime, *split_path(d)))
            seen = set()
            new_rows = []
            try:
                it = os.scandir(real)
            except OSError:
                if not os.path.exists(real):
                    delete_tree(conn, d)
                continue
            with it:
                n_here = 0
                for e in it:
                    if not should_run():
                        break
                    if watchdog is not None and watchdog.deferred(root):
                        break
                    n_here += 1
                    if n_here % PROGRESS_EVERY == 0:
                        # Fix 1: heartbeat inside a large changed directory
                        if watchdog is not None:
                            watchdog.touch(root)
                        if progress:
                            progress(d, changed_items)
                    name = e.name
                    child = join_path(d, name)
                    if cache_root and _is_drivefs_cache_path(child, cache_root):
                        continue
                    try:
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    is_dir = e.is_dir(follow_symlinks=False)
                    if is_dir:
                        if getattr(st, "st_file_attributes", 0) & REPARSE_ATTR:
                            continue
                        if _entry_skipped(name, True):
                            continue
                        try:
                            # match scan_full: authoritative mtime for dirs
                            st = os.stat(e.path, follow_symlinks=False)
                        except OSError:
                            continue
                    else:
                        if _entry_skipped(name, False):
                            continue
                        if os.path.abspath(e.path).lower() == DB_PATH.lower():
                            continue
                    seen.add(name)
                    old = prev.get(name)
                    if old and old[1] == (1 if is_dir else 0):
                        if is_dir or (old[2] == st.st_size and abs(old[3] - st.st_mtime) < MTIME_EPS):
                            if is_dir:
                                stack.append(join_path(d, name))  # still check deeper levels
                            continue
                    if old:
                        if old[1]:
                            # was a folder: remove its whole subtree, not
                            # just the row, or its contents stay as orphans
                            delete_tree(conn, join_path(d, name))
                        else:
                            fts_drop_ids(conn, [old[0]])
                            conn.execute("DELETE FROM files WHERE id=?", (old[0],))
                    new_rows.append(_make_row(d, name, is_dir, st, drive))
                    changed_items += 1
            for name, old in prev.items():
                if name not in seen:
                    if old[1]:
                        # deleted folder: its contents must go too
                        delete_tree(conn, join_path(d, name))
                    else:
                        fts_drop_ids(conn, [old[0]])
                        conn.execute("DELETE FROM files WHERE id=?", (old[0],))
                    changed_items += 1
            if new_rows:
                insert_rows(conn, new_rows)
                changed_items += len(new_rows)
                for r in new_rows:
                    if r[2]:
                        stack.append(join_path(d, r[1]))
            uncommitted_dirs += 1
            if uncommitted_dirs >= 50:
                _locked_retry(conn, conn.commit, rollback=False)
                uncommitted_dirs = 0
            if watchdog is not None:
                watchdog.touch(root)
            if progress:
                progress(d, changed_items)
        if uncommitted_dirs:
            _locked_retry(conn, conn.commit, rollback=False)
        if watchdog is not None:
            watchdog.finish(root)
    return changed_items

USN_RETRY_SECS = 30
NON_USN_POLL_SECS = 10

# Set while IndexerThread._run_once is scanning: the watcher defers its
# enum bootstrap and delta-once until the scan finishes. Without this a
# first bootstrap after a catalog wipe launches a FULL scan per drive in
# parallel with the user's rebuild (live-caught: the rebuild crawled).
_INDEXER_BUSY = threading.Event()
_BOOTSTRAP_LOCK = threading.Lock()

class UsnWatcher(QThread):
    """Live tail of the USN helper, one client session at a time.

    Per fixed drive the helper reports ok: subscribe from the saved
    checkpoint (replaying everything that changed while EzExp was
    closed — no rescan), bootstrap via the helper's MFT enum when the
    checkpoint is missing/invalid/stale (plus one delta scan, since the
    frn map alone does not refresh the catalog), and consume live
    record batches afterwards. Every other drive stays on today's delta
    behaviour; the periodic/startup delta scan is untouched and remains
    the safety net for ALL drives."""
    usn_status = Signal(str)
    catalog_changed = Signal()

    def __init__(self, client_factory=None, conn_factory=None, delta_fn=None):
        super().__init__()
        self._stop = False
        self._modes = {}
        self.last_status = ""
        self._make_client = client_factory or UsnClient
        self._make_conn = conn_factory or db_connect
        self._delta_once = delta_fn or scan_delta
        self._state_lock = threading.Lock()
        self._live_from_cp = set()
        self._checked_drives = set()
        self._expected_drives = set()
        self._ready_event = threading.Event()

    def stop(self):
        self._stop = True
        self._ready_event.set()

    def _mark_drive_checked(self, drive, live):
        with self._state_lock:
            if live:
                self._live_from_cp.add(drive)
            else:
                self._live_from_cp.discard(drive)
            self._checked_drives.add(drive)
            if self._expected_drives <= self._checked_drives:
                self._ready_event.set()

    def wait_initial_check(self, timeout=3.0):
        """Wait briefly for the initial per-drive USN checkpoint validation
        and return the set of drive letters (e.g. {'C:', 'D:'}) that are
        live from a valid checkpoint."""
        self._ready_event.wait(timeout)
        with self._state_lock:
            return set(self._live_from_cp)

    def _emit_status(self):
        line = "Live: " + " · ".join(
            "%s %s" % (d, m) for d, m in sorted(self._modes.items()))
        self.last_status = line
        self.usn_status.emit(line)

    def _set_mode(self, drive, mode):
        if self._modes.get(drive) != mode:
            self._modes[drive] = mode
            self._emit_status()

    def _sleep(self, secs):
        end = time.time() + secs
        while not self._stop and time.time() < end:
            time.sleep(0.25)

    def run(self):
        try:
            while not self._stop:
                client = None
                while not self._stop and client is None:
                    try:
                        client = self._make_client()
                        client.connect()
                    except UsnUnavailable:
                        client = None
                        for root in fixed_drives():
                            self._set_mode(root[:2], "delta")
                        self._ready_event.set()
                        self._sleep(USN_RETRY_SECS)  # reconnect replays
                if self._stop:
                    break
                try:
                    self._session(client)
                finally:
                    client.close()
        except Exception:
            self._ready_event.set()  # the watcher must never take the app down; delta net holds

    def _session(self, client):
        ok = {d for d, p in (client.ready or {}).items() if p == "ok"}
        for root in fixed_drives():
            d = root[:2]
            if d not in ok:
                self._set_mode(d, "delta")  # USN is set by the worker
                # only once it is actually live, never optimistically
        with self._state_lock:
            self._expected_drives = set(ok)
            if not ok:
                self._ready_event.set()
        workers = []
        for d in sorted(ok):
            t = threading.Thread(target=self._drive_worker,
                                 args=(client, d), daemon=True)
            t.start()
            workers.append(t)
        for t in workers:
            while t.is_alive() and not self._stop:
                t.join(0.2)

    def _drive_worker(self, client, drive):
        """One drive's tail. Order: replay from the checkpoint; enum
        bootstrap (with one delta scan) when missing/invalid; consume
        live batches until stop, stale (re-bootstrap), or a per-drive
        error (delta until the next reconnect). Each worker owns its
        sqlite connection — sqlite objects must not cross threads."""
        conn = None
        first = True
        try:
            conn = self._make_conn()
            while not self._stop:
                while _INDEXER_BUSY.is_set() and not self._stop:
                    time.sleep(0.5)  # a scan owns the catalog right now
                if first:
                    state = self._try_live_from_checkpoint(client, conn, drive)
                    first = False
                    if state == "dead" or self._stop:
                        self._mark_drive_checked(drive, False)
                        return
                    self._mark_drive_checked(drive, state == "live")
                else:
                    state = "invalid"  # stale: go straight to the enum
                if state != "live":
                    while _INDEXER_BUSY.is_set() and not self._stop:
                        time.sleep(0.5)  # wait for active scan before touching frn_map
                    if self._stop:
                        return
                    with _BOOTSTRAP_LOCK:
                        while _INDEXER_BUSY.is_set() and not self._stop:
                            time.sleep(0.5)
                        if self._stop:
                            return
                        # Re-check: IndexerThread may have just MFT-synced this drive
                        if self._try_live_from_checkpoint(client, conn, drive) != "live":
                            if not self._bootstrap_via_pipe(client, conn, drive):
                                self._set_mode(drive, "delta")
                                return
                self._set_mode(drive, "USN")
                outcome = self._consume(client, conn, drive)
                if outcome == "stale":
                    continue  # journal fell away: re-bootstrap via enum
                if outcome == "error":
                    self._set_mode(drive, "delta")
                return
        except UsnUnavailable:
            self._mark_drive_checked(drive, False)  # pipe dropped: the session ends and reconnects
        except sqlite3.Error:
            # a transient lock/failure must not kill the thread silently:
            # mark the drive delta; the ~30 s reconnect re-bootstraps it
            self._mark_drive_checked(drive, False)
            self._set_mode(drive, "delta")
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def _try_live_from_checkpoint(self, client, conn, drive):
        """subscribe(cp.next_usn) and validate against the helper's
        fresh journal_info. Returns 'live' | 'invalid' | 'dead'."""
        cp = read_checkpoint(conn, drive)
        if cp is None:
            return "invalid"
        if conn.execute("SELECT 1 FROM frn_map WHERE drive=? LIMIT 1",
                        (drive,)).fetchone() is None:
            return "invalid"
        client.send_subscribe(drive, cp.next_usn)
        while not self._stop:
            try:
                msg = client.next_message(drive, timeout=1.0)
            except UsnUnavailable:
                return "dead"
            if msg is None:
                continue
            if msg["type"] == "journal_info":
                info = QueryInfo(msg["journal_id"], msg["first_usn"],
                                 msg["next_usn"])
                return "live" if checkpoint_valid(cp, info) else "invalid"
            return "invalid"  # stale/error, or records before validation
        return "dead"

    def _bootstrap_via_pipe(self, client, conn, drive):
        """Helper enum -> frn_map + checkpoint, one delta scan (the map
        alone does not refresh the catalog), then subscribe from the
        enum's next_usn. Returns False on any failure."""
        try:
            def rows():
                for r in client.enum_rows(drive):
                    if self._stop:
                        raise UsnUnavailable("stopped")
                    yield r
            _write_frn_rows(conn, drive, rows())
            le = client.last_enum
            if le is None or le[0] != drive:
                return False
            write_checkpoint(conn, drive, le[1], le[2])
            nxt = le[2]
        except UsnUnavailable:
            return False
        if self._stop:
            return False
        try:
            self._delta_once(conn, [drive + "\\"], None,
                             lambda: not self._stop)
            self.catalog_changed.emit()
        except Exception:
            pass  # a failing delta must not kill the watcher
        client.send_subscribe(drive, nxt)
        return True

    def _consume(self, client, conn, drive):
        """Apply live record batches with poll()'s commit discipline:
        apply batch -> advance checkpoint -> commit. Returns
        'stale' | 'error' | 'dead' | 'stop'.

        While _INDEXER_BUSY is set (a scan owns the catalog) this worker
        STOPS READING entirely: the helper blocks on its pipe write, the
        records accumulate in the kernel journal, and the checkpoint
        replays them after the scan. Without this, the watcher's small
        commits interleave with the scan's batches and scan_full dies on
        'database is locked' — IndexerThread then restarts the whole
        rebuild from zero, over and over (live-caught)."""
        while not self._stop:
            while _INDEXER_BUSY.is_set() and not self._stop:
                time.sleep(0.5)
            try:
                msg = client.next_message(drive, timeout=0.5)
            except UsnUnavailable:
                return "dead"
            if msg is None:
                continue
            if msg["type"] == "records":
                while _INDEXER_BUSY.is_set() and not self._stop:
                    time.sleep(0.5)  # scan started between read and apply
                try:
                    applied, _skipped = apply_records(conn, drive, msg["records"])
                    set_meta(conn, "usn.%s.next_usn" % drive,
                             str(msg["next_usn"]))
                    conn.commit()
                    if applied > 0:
                        self.catalog_changed.emit()
                except sqlite3.Error:
                    # the checkpoint did not advance, so the reconnect
                    # replays this batch — no loss
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                continue
            if msg["type"] == "stale":
                return "stale"
            if msg["type"] == "error":
                return "error"
            # a fresh journal_info (re-subscribe): nothing to apply
        return "stop"

_USN_WATCHER = None
_NON_USN_WATCHER = None

def _usn_watcher():
    """The watcher is a singleton so the 10-minute indexer restarts do
    not churn the helper connection; IndexerThread.stop() ends it."""
    global _USN_WATCHER
    if _USN_WATCHER is None:
        _USN_WATCHER = UsnWatcher()
    return _USN_WATCHER


class NonUsnWatcher(QThread):
    """Quietly polls non-USN drives (e.g. Google Drive G:) every 10 seconds
    without flashing the UI spinner or refreshing unless changes are found."""
    catalog_changed = Signal()

    def __init__(self, poll_secs=NON_USN_POLL_SECS):
        super().__init__()
        self._stop = False
        self._poll_secs = poll_secs

    def stop(self):
        self._stop = True

    def _sleep(self, secs):
        end = time.monotonic() + secs
        while not self._stop and time.monotonic() < end:
            time.sleep(0.25)

    def run(self):
        conn = None
        try:
            conn = db_connect()
            while not self._stop:
                self._sleep(self._poll_secs)
                if self._stop:
                    break
                while _INDEXER_BUSY.is_set() and not self._stop:
                    time.sleep(0.5)
                if self._stop:
                    break
                roots = [
                    r for r in fixed_drives()
                    if probe_drive(r[:2]) != "ok"
                ]
                if not roots:
                    continue
                try:
                    changed = scan_delta(
                        conn,
                        roots,
                        None,
                        lambda: not self._stop and not _INDEXER_BUSY.is_set(),
                    )
                    if changed and changed > 0:
                        self.catalog_changed.emit()
                except sqlite3.Error:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                except Exception:
                    pass
        except Exception:
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass


def _non_usn_watcher():
    global _NON_USN_WATCHER
    if _NON_USN_WATCHER is None:
        _NON_USN_WATCHER = NonUsnWatcher()
    return _NON_USN_WATCHER

class SearchWorker(QThread):
    have = Signal(int, str, list, str)

    def __init__(self):
        super().__init__()
        self._lock = threading.Lock()
        self._job = None
        self._seq = 0
        self._alive = True

    def submit(self, q, place, cat):
        with self._lock:
            self._seq += 1
            self._job = (self._seq, q, place, cat)
            return self._seq

    def stop(self):
        self._alive = False

    def run(self):
        while self._alive:
            with self._lock:
                job = self._job
                self._job = None
            if job is None:
                self.msleep(20)
                continue
            seq, q, place, cat = job
            try:
                rows, note = do_search(thread_conn(), q, place, cat)
            except Exception as exc:  # keep the UI alive if a query fails
                rows, note = [], f"error: {exc}"
            self.have.emit(seq, q, rows, note)

class IndexerThread(QThread):
    progress = Signal(str, int)
    done = Signal(int, str)  # total, error-or-empty
    usn_status = Signal(str)  # per-drive live mode line, e.g. "Live: C: USN · D: delta"
    catalog_changed = Signal()  # emitted when live USN updates commit to the catalog
    root_deferred = Signal(str)  # Fix 2: "G: deferred (no progress)"
    scan_kind = Signal(str)  # D2: "full" or "delta", emitted once per run

    def __init__(self, rebuild=False, force_delta=False):
        super().__init__()
        self.rebuild = rebuild
        self.force_delta = force_delta
        self._stop = False

    def stop(self):
        self._stop = True
        # the watchers are app-lifetime: the existing indexer stop path
        # ends them too (app.py calls stop()+wait() on shutdown)
        global _USN_WATCHER, _NON_USN_WATCHER
        for w in (_USN_WATCHER, _NON_USN_WATCHER):
            if w is not None:
                w.stop()
                w.wait(2000)

    def _ensure_usn_watcher(self):
        if os.environ.get("EZEXP_NO_USN"):
            return  # hermetic test runs; the battery exercises the live path
        try:
            w = _usn_watcher()
            w.usn_status.connect(self.usn_status, Qt.UniqueConnection)
            w.catalog_changed.connect(self.catalog_changed, Qt.UniqueConnection)
            if not w.isRunning():
                w.start(QThread.LowPriority)
        except Exception:
            pass  # the watcher must never block indexing; delta net holds
        try:
            nw = _non_usn_watcher()
            nw.catalog_changed.connect(self.catalog_changed, Qt.UniqueConnection)
            if not nw.isRunning():
                nw.start(QThread.LowPriority)
        except Exception:
            pass

    def _run_once(self):
        live_drives = set()
        if (not self.rebuild and not self.force_delta
                and not os.environ.get("EZEXP_NO_USN")):
            try:
                live_drives = _usn_watcher().wait_initial_check(timeout=3.0)
            except Exception:
                live_drives = set()
        conn = None
        _INDEXER_BUSY.set()
        try:
            conn = db_connect()
            ensure_indexes(conn)
            roots = fixed_drives()
            for v in get_vaults():  # vaults may live on drives we don't auto-scan
                if os.path.isdir(v):
                    rv = v.rstrip("\\")
                    if rv not in roots:
                        roots.append(rv)
            phase = get_meta(conn, "phase")

            def prog(path, count):
                self.progress.emit(path, count)

            def defer_note(root):
                # runs on the watchdog thread; queued to the UI thread
                self.root_deferred.emit(
                    "%s deferred (no progress)" % (root[:2] or root))

            def alive():
                return not self._stop

            wd = None
            try:
                # D2: full scan ONLY for an explicit Rebuild or an empty
                # catalog; a populated catalog with a missing/stale stamp
                # resumes as a delta (the delta is the witness) and the
                # finalize stamp lands when it completes.
                files_count = conn.execute(
                    "SELECT COUNT(*) FROM files").fetchone()[0]
                full = launch_needs_full(self.rebuild, phase, files_count)
                need_mft_repair = (
                    not full
                    and not self.force_delta
                    and not os.environ.get("EZEXP_NO_USN")
                    and get_meta(conn, "mft_synced") != "1"
                )
                if full or need_mft_repair:
                    scan_roots = roots
                elif phase == "full_done" and not self.force_delta and live_drives:
                    # Drives already live on USN from a valid checkpoint
                    # replay missed changes directly without a full-tree
                    # directory walk on every app launch.
                    scan_roots = [
                        r for r in roots
                        if not (
                            r[:2] in live_drives
                            and conn.execute(
                                "SELECT 1 FROM files WHERE drive=? LIMIT 1",
                                (r[:2],),
                            ).fetchone() is not None
                        )
                    ]
                else:
                    scan_roots = roots
                if scan_roots and not os.environ.get("EZEXP_NO_USN"):
                    virtual = _virtual_roots(scan_roots)
                    if virtual:
                        wd = RootWatchdog(virtual, on_defer=defer_note)
                        wd.start()
                self.scan_kind.emit("full" if full else "delta")
                mft_drives = set()
                if not self.force_delta and scan_roots and not os.environ.get("EZEXP_NO_USN"):
                    # EzExpUsnHelper serves a single pipe instance at a time:
                    # release UsnWatcher's connection before MFT sync, then restart it.
                    global _USN_WATCHER
                    w = _USN_WATCHER
                    if w is not None and w.isRunning():
                        w.stop()
                        w.wait(3000)
                    _USN_WATCHER = None
                    mft_drives = _mft_sync_roots(conn, scan_roots, prog, alive)
                    if alive():
                        self._ensure_usn_watcher()
                fs_roots = [r for r in scan_roots if r[:2] not in mft_drives]
                if full:
                    if mft_drives:
                        if fs_roots:
                            scan_full(conn, fs_roots, prog, alive, wipe=False, watchdog=wd)
                        if alive():
                            set_meta(conn, "phase", "full_done")
                            set_meta(conn, "full_done_roots", "")
                            set_meta(conn, "mft_synced", "1")
                            conn.commit()
                    else:
                        scan_full(conn, scan_roots, prog, alive, wipe=True, watchdog=wd)
                else:
                    if fs_roots:
                        scan_delta(conn, fs_roots, prog, alive, watchdog=wd)
                    if alive():
                        if mft_drives:
                            set_meta(conn, "mft_synced", "1")
                        if get_meta(conn, "phase") != "full_done":
                            set_meta(conn, "phase", "full_done")
                        conn.commit()
            finally:
                if wd is not None:
                    wd.stop()
            if self._stop:
                return -1
            total = update_total(conn)
            set_meta(conn, "indexed_at", str(time.time()))
            conn.commit()
            return total
        finally:
            _INDEXER_BUSY.clear()
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def run(self):
        self._ensure_usn_watcher()
        for attempt in range(5):
            try:
                total = self._run_once()
                if self._stop:
                    self.done.emit(-1, "stopped")
                    return
                self.done.emit(total, "")
                return
            except sqlite3.OperationalError as exc:
                if "locked" in str(exc) and attempt < 4:
                    time.sleep(3)
                    continue
                self.done.emit(-1, str(exc))
                return
            except Exception as exc:
                self.done.emit(-1, str(exc))
                return

def _mft_sync_roots(conn, roots, progress, alive):
    """Stream MFT entries from EzExpUsnHelper for eligible NTFS whole-drive
    roots so full rebuilds and wrapped-journal recoveries finish in seconds.
    Returns the set of drive letters ('C:', ...) successfully synced."""
    if os.environ.get("EZEXP_NO_USN"):
        return set()
    synced = set()
    client = None
    try:
        client = UsnClient(connect_wait=5.0)
        client.connect()
        ok = {d for d, p in (client.ready or {}).items() if p == "ok"}
        for root in roots:
            if not alive():
                break
            drive = root[:2]
            if len(root.rstrip("\\")) > 2 or drive not in ok or drive in synced:
                continue
            def rows():
                for r in client.enum_rows(drive):
                    if not alive():
                        raise UsnUnavailable("stopped")
                    yield r
            n = mft_sync_drive(conn, drive, rows(), progress=progress, should_run=alive)
            le = client.last_enum
            if n >= 0 and le is not None and le[0] == drive:
                write_checkpoint(conn, drive, le[1], le[2])
                synced.add(drive)
    except UsnUnavailable as exc:
        _log_defer("MFT", 0)
        print("EzExp MFT sync unavailable:", exc, flush=True)
    except Exception as exc:
        print("EzExp MFT sync error:", exc, flush=True)
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
    return synced
