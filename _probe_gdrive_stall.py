"""Phase 0 probe: replicate scan_full's loop EXACTLY against G:\My Drive.

Test index only (:memory: sqlite) — the live index is never opened.
Instruments every syscall separately so a stall identifies itself:
  scandir-open | scandir-iterate | entry-stat | entry-isdir | dir-stat
Prints ENTER before each directory and a heartbeat every 500 entries.
A watchdog thread (the blocked syscall's own thread can never time it
out) reports the blocked call and hard-exits after STALL_SECS of no
progress — the scripted equivalent of Ctrl-C after 3 silent minutes.
"""

import ctypes
import os
import sqlite3
import sys
import threading
import time

ROOT = r"G:\My Drive"
BATCH = 4000            # same as ezexp.indexer.BATCH
HEARTBEAT = 500         # entries per heartbeat
STALL_SECS = 180        # no-progress timeout before the watchdog kills us
WARN_SECS = 10          # start warning this early so we see it coming
DEADLINE_SECS = 20 * 60 # "no stall in 20 min" = interaction-only

SKIP_DIR_NAMES = {
    "$recycle.bin", "system volume information", "$winreagent",
    "config.msi", "recovery",
}
SKIP_FILE_NAMES = {"hiberfil.sys", "pagefile.sys", "swapfile.sys",
                   "dumpstack.log", "dumpstack.log.tmp"}
REPARSE_ATTR = 0x400

# touched right before each blocking call; read by the watchdog thread
CUR = {"op": "startup", "path": "", "t": time.time()}
LAST_ADVANCE = [time.time()]
PRINT_LOCK = threading.Lock()

def out(msg):
    with PRINT_LOCK:
        print("%s | %s" % (time.strftime("%H:%M:%S"), msg), flush=True)

def enter(op, path):
    CUR["op"] = op
    CUR["path"] = path
    CUR["t"] = time.time()

def done_call():
    CUR["t"] = time.time()
    LAST_ADVANCE[0] = time.time()

def watchdog():
    start = time.time()
    warned = None
    while True:
        time.sleep(2.0)
        idle = time.time() - LAST_ADVANCE[0]
        if idle >= STALL_SECS:
            out("STALL CONFIRMED: no progress for %.0f s" % idle)
            out("BLOCKED CALL: %s" % CUR["op"])
            out("BLOCKED PATH: %s" % CUR["path"])
            out("call started at %s (%.0f s ago)"
                % (time.strftime("%H:%M:%S", time.localtime(CUR["t"])),
                   time.time() - CUR["t"]))
            out("PROBE EXIT(3)")
            os._exit(3)
        if idle >= WARN_SECS:
            if warned != CUR["path"] + CUR["op"] or idle % 30 < 2.0:
                out("STALL? %.0f s no progress | op=%s path=%s"
                    % (idle, CUR["op"], CUR["path"]))
                warned = CUR["path"] + CUR["op"]
        if time.time() - start > DEADLINE_SECS:
            out("NO STALL within 20 minutes — walk finished or still moving")
            out("PROBE EXIT(0)")
            os._exit(0)

def make_rows_table(conn):
    conn.execute("CREATE TABLE files (parent TEXT, name TEXT, is_dir INT,"
                 " ext TEXT, size INT, mtime REAL, drive TEXT,"
                 " category TEXT, kind TEXT)")

def main():
    k32 = ctypes.windll.kernel32
    gtype = k32.GetDriveTypeW(ctypes.c_wchar_p("G:\\"))
    out("probe start; root=%s drivetype=%s (3=fixed)" % (ROOT, gtype))
    enter("root-stat", ROOT)
    try:
        root_st = os.stat(ROOT + "\\")
        done_call()
        out("root stat ok: size=%d mtime=%.0f" % (root_st.st_size, root_st.st_mtime))
    except OSError as exc:
        done_call()
        out("root stat FAILED: %r" % exc)
        os._exit(2)

    conn = sqlite3.connect(":memory:")
    make_rows_table(conn)
    total = 0
    batch = []
    stack = [ROOT.rstrip("\\")]
    dirs_done = 0

    while stack:
        d = stack.pop()
        out("ENTER %s (dirs_done=%d queued=%d total=%d)"
            % (d, dirs_done, len(stack), total))
        real = d + "\\" if len(d) == 2 and d[1] == ":" else d
        enter("scandir-open", real)
        try:
            it = os.scandir(real)
        except OSError as exc:
            done_call()
            out("  scandir FAILED: %r" % exc)
            continue
        with it:
            n_here = 0
            while True:
                enter("scandir-iterate", real)
                try:
                    e = next(it)
                except StopIteration:
                    done_call()
                    break
                except OSError as exc:
                    done_call()
                    out("  iterate FAILED: %r" % exc)
                    break
                name = e.name
                enter("entry-stat", e.path)
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError as exc:
                    done_call()
                    out("  entry-stat FAILED %s: %r" % (e.path, exc))
                    continue
                enter("entry-isdir", e.path)
                try:
                    is_dir = e.is_dir(follow_symlinks=False)
                except OSError as exc:
                    done_call()
                    out("  is_dir FAILED %s: %r" % (e.path, exc))
                    continue
                if is_dir:
                    if getattr(st, "st_file_attributes", 0) & REPARSE_ATTR:
                        done_call()
                        continue  # junction / symlink dir: never recurse
                    if name.lower() in SKIP_DIR_NAMES:
                        done_call()
                        continue
                    enter("dir-stat", e.path)
                    try:
                        st = os.stat(e.path, follow_symlinks=False)
                    except OSError as exc:
                        done_call()
                        out("  dir-stat FAILED %s: %r" % (e.path, exc))
                        continue
                else:
                    if name.lower() in SKIP_FILE_NAMES:
                        done_call()
                        continue
                done_call()
                ext = name.rsplit(".", 1)[1].lower() if "." in name else ""
                batch.append((d, name, 1 if is_dir else 0, ext,
                              st.st_size if not is_dir else 0, st.st_mtime,
                              "G:", "folder" if is_dir else "other", ""))
                if is_dir:
                    stack.append(d + "\\" + name)
                n_here += 1
                if n_here % HEARTBEAT == 0:
                    out("  HEARTBEAT %d entries in %s (total=%d queued=%d)"
                        % (n_here, d, total + len(batch), len(stack)))
        dirs_done += 1
        if len(batch) >= BATCH:
            total += len(batch)
            conn.executemany("INSERT INTO files VALUES (?,?,?,?,?,?,?,?,?)",
                             batch)
            conn.commit()
            out("  BATCH COMMIT total=%d (after %s)" % (total, d))
            batch = []
    if batch:
        total += len(batch)
        conn.executemany("INSERT INTO files VALUES (?,?,?,?,?,?,?,?,?)", batch)
        conn.commit()
        batch = []
    out("WALK COMPLETE: total=%d dirs=%d — NO STALL in the probe" % (total, dirs_done))
    out("PROBE EXIT(0)")

if __name__ == "__main__":
    threading.Thread(target=watchdog, daemon=True).start()
    main()
