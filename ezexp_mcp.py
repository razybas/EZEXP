"""EzExp MCP Server — full two-way real-time filesystem & EzExp control.

Read/Query tools (always available, zero-lock read-only SQLite WAL):
    search_files, list_folder, recent_files, vault_links, folder_stats, index_status

Live App-Control tools (drive the running EzExp GUI over localhost IPC):
    launch_ezexp, get_ui_state, navigate_to, open_spotlight, launch_item,
    reveal_in_explorer, trigger_rescan, file_op, manage_quicklaunch, manage_vaults

Run via stdio:
    py D:\\exp\\ezexp\\ezexp_mcp.py
"""
import os
import sys
import json
import time
import socket
import sqlite3
import threading
import subprocess
import urllib.parse

# Ensure the ezexp package is importable regardless of cwd
_ROOT = os.path.dirname(os.path.abspath(__file__))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from mcp.server.mcpserver import MCPServer

from ezexp import APP_DIR, DB_PATH
from ezexp import db as _db_mod
from ezexp.fsutil import join_path, like_escape
from ezexp.search_engine import do_search

mcp = MCPServer("ezexp")
_tls = threading.local()


def _ro_connect():
    """Reuse a persistent read-only WAL connection per thread."""
    conn = getattr(_tls, "conn", None)
    if conn is not None:
        return conn
    if not os.path.isfile(DB_PATH):
        raise FileNotFoundError(f"EzExp index not found at {DB_PATH}")
    qpath = urllib.parse.quote(DB_PATH.replace("\\", "/"), safe="/:")
    conn = sqlite3.connect(f"file:///{qpath}?mode=ro", uri=True, timeout=10.0)
    conn.execute("PRAGMA busy_timeout=10000")
    try:
        conn.execute("SELECT 1 FROM fts LIMIT 1").fetchone()
        _db_mod.FTS_OK = True
    except sqlite3.Error:
        _db_mod.FTS_OK = False
    _tls.conn = conn
    return conn


def _format_row(r):
    full = join_path(r["parent"], r["name"]) if r["parent"] else r["name"]
    return {
        "path": full,
        "name": r["name"],
        "parent": r["parent"],
        "is_dir": bool(r["is_dir"]),
        "size": r["size"] or 0,
        "mtime": r["mtime"] or 0.0,
        "category": r["category"] or "",
        "kind": r["kind"] or "",
    }


def _send_app_command(cmd: str, args: dict = None, timeout: float = 10.0):
    """Send an authenticated command to the running EzExp GUI over localhost IPC."""
    ipc_file = os.path.join(APP_DIR, "app_ipc.json")
    if not os.path.isfile(ipc_file):
        raise RuntimeError(
            "EzExp GUI is not running. Call launch_ezexp() first."
        )
    with open(ipc_file, "r", encoding="utf-8") as fh:
        info = json.load(fh)
    sock = socket.create_connection((info["host"], int(info["port"])), timeout=timeout)
    try:
        payload = json.dumps({"token": info["token"], "cmd": cmd, "args": args or {}}) + "\n"
        sock.sendall(payload.encode("utf-8"))
        buf = b""
        while b"\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
        if not buf:
            raise RuntimeError("Empty response from EzExp GUI.")
        resp = json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
        if not resp.get("ok"):
            raise RuntimeError(resp.get("error") or "Command failed")
        return resp.get("result")
    finally:
        sock.close()


# ---- Read / Query Tools ------------------------------------------------------

@mcp.tool()
def search_files(
    query: str,
    place: str = "",
    category: str = "all",
    limit: int = 50,
) -> dict:
    """Search files and folders across all indexed drives (C:, D:, E:, G:).

    Args:
        query: Substring or filename to search (uses FTS5 trigram when len >= 3).
        place: Optional folder or drive prefix to scope search (e.g. 'D:\\Ai and dev' or 'G:').
        category: Filter by category: 'all', 'dir', 'doc', 'image', 'video', 'audio', 'archive', 'code'.
        limit: Maximum number of results to return (1..600).
    """
    cap = max(1, min(int(limit), 600))
    conn = _ro_connect()
    rows, note = do_search(conn, query, place=place or None, cat=category or "all", limit=cap)
    return {
        "count": len(rows),
        "truncated": note == "truncated",
        "results": [_format_row(r) for r in rows],
    }


@mcp.tool()
def list_folder(
    path: str,
    category: str = "all",
    limit: int = 200,
) -> dict:
    """List direct children of a folder from the EzExp index (folders first, then A-Z).

    Args:
        path: Folder or drive path (e.g. 'D:\\Ai and dev' or 'C:\\Users\\nanub\\Downloads').
        category: Optional category filter ('all', 'dir', 'doc', 'image', 'video', 'audio', 'archive', 'code').
        limit: Maximum number of items to return (1..600).
    """
    cap = max(1, min(int(limit), 600))
    conn = _ro_connect()
    rows, note = do_search(conn, "", place=path, cat=category or "all", limit=cap)
    return {
        "path": path,
        "count": len(rows),
        "truncated": note == "truncated",
        "items": [_format_row(r) for r in rows],
    }


@mcp.tool()
def recent_files(
    minutes: int = 60,
    under: str = "",
    category: str = "all",
    limit: int = 50,
) -> dict:
    """Find files created or modified within the last N minutes.

    Args:
        minutes: Lookback window in minutes (default 60).
        under: Optional folder or drive prefix (e.g. 'C:\\Users\\nanub\\Downloads' or 'G:').
        category: Optional category filter ('all', 'doc', 'image', 'video', 'audio', 'archive', 'code').
        limit: Maximum number of results (1..500).
    """
    cap = max(1, min(int(limit), 500))
    cutoff = time.time() - max(1, int(minutes)) * 60
    conds = ["is_dir = 0", "mtime >= ?"]
    args = [cutoff]
    if under:
        p = under.rstrip("\\")
        conds.append("(parent = ? COLLATE NOCASE OR parent LIKE ? ESCAPE '#')")
        args += [p, like_escape(p) + "\\%"]
    if category and category != "all":
        conds.append("category = ?")
        args.append(category)
    sql = (
        "SELECT " + _db_mod.ROW_FIELDS +
        " FROM files WHERE " + " AND ".join(conds) +
        " ORDER BY mtime DESC LIMIT ?"
    )
    conn = _ro_connect()
    rows = [_db_mod._row_dict(r) for r in conn.execute(sql, args + [cap]).fetchall()]
    return {
        "minutes": minutes,
        "count": len(rows),
        "results": [_format_row(r) for r in rows],
    }


@mcp.tool()
def vault_links(note: str, limit: int = 100) -> dict:
    """Query Obsidian wikilinks (forward links and backlinks) from EzExp's note_links table.

    Args:
        note: Note filename or stem (e.g. 'EzExp' or 'EzExp.md').
        limit: Maximum links per direction (1..500).
    """
    cap = max(1, min(int(limit), 500))
    stem = os.path.splitext(os.path.basename(note))[0]
    md_name = stem + ".md"
    conn = _ro_connect()
    fwd = conn.execute(
        "SELECT DISTINCT parent, name, target FROM note_links"
        " WHERE name = ? COLLATE NOCASE OR name = ? COLLATE NOCASE LIMIT ?",
        (note, md_name, cap),
    ).fetchall()
    back = conn.execute(
        "SELECT DISTINCT parent, name, target FROM note_links"
        " WHERE target = ? COLLATE NOCASE OR target = ? COLLATE NOCASE LIMIT ?",
        (stem, note, cap),
    ).fetchall()
    return {
        "note": note,
        "forward_links": [
            {"source": join_path(p, nm), "target": t} for p, nm, t in fwd
        ],
        "backlinks": [
            {"source": join_path(p, nm), "target": t} for p, nm, t in back
        ],
    }


@mcp.tool()
def folder_stats(path: str) -> dict:
    """Return instant item counts, total indexed bytes, and category breakdown under a path.

    Args:
        path: Folder or drive path (e.g. 'D:\\Ai and dev' or 'G:').
    """
    p = path.rstrip("\\")
    esc = like_escape(p)
    conn = _ro_connect()
    rows = conn.execute(
        "SELECT category, is_dir, COUNT(*), COALESCE(SUM(size), 0)"
        " FROM files WHERE parent = ? COLLATE NOCASE OR parent LIKE ? ESCAPE '#'"
        " GROUP BY category, is_dir",
        (p, esc + "\\%"),
    ).fetchall()
    total_items = 0
    total_dirs = 0
    total_bytes = 0
    by_cat = {}
    for cat, is_dir, cnt, sz in rows:
        total_items += cnt
        if is_dir:
            total_dirs += cnt
        total_bytes += sz
        by_cat[cat or "other"] = by_cat.get(cat or "other", 0) + cnt
    return {
        "path": p,
        "total_items": total_items,
        "folders": total_dirs,
        "files": total_items - total_dirs,
        "total_bytes": total_bytes,
        "by_category": by_cat,
    }


@mcp.tool()
def index_status() -> dict:
    """Return EzExp index health, per-drive counts, and metadata."""
    conn = _ro_connect()
    meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
    drives = dict(
        conn.execute("SELECT drive, COUNT(*) FROM files GROUP BY drive").fetchall()
    )
    return {
        "db_path": DB_PATH,
        "fts_ok": _db_mod.FTS_OK,
        "phase": meta.get("phase", ""),
        "mft_synced": meta.get("mft_synced", ""),
        "total_meta": meta.get("total", ""),
        "drives": drives,
    }


# ---- Live App-Control Tools --------------------------------------------------

@mcp.tool()
def launch_ezexp() -> dict:
    """Start EzExp if it is not already running and wait for its control IPC."""
    ipc_file = os.path.join(APP_DIR, "app_ipc.json")
    if os.path.isfile(ipc_file):
        try:
            res = _send_app_command("ping", timeout=1.5)
            return {"already_running": True, **res}
        except Exception:
            pass
    exe = os.path.join(_ROOT, "dist", "ezexp.exe")
    if os.path.isfile(exe):
        cmd = [exe]
    else:
        cmd = [sys.executable, os.path.join(_ROOT, "app.py")]
    creationflags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
        subprocess, "CREATE_NEW_PROCESS_GROUP", 0
    )
    subprocess.Popen(cmd, cwd=_ROOT, creationflags=creationflags)
    deadline = time.time() + 12.0
    while time.time() < deadline:
        if os.path.isfile(ipc_file):
            try:
                res = _send_app_command("ping", timeout=1.5)
                return {"started": True, **res}
            except Exception:
                pass
        time.sleep(0.25)
    raise RuntimeError("EzExp started, but IPC did not become ready within 12s.")


@mcp.tool()
def get_ui_state() -> dict:
    """Get the current state of the running EzExp window (place, search, selection, indexer)."""
    return _send_app_command("get_ui_state")


@mcp.tool()
def navigate_to(path: str = "", query: str = "", category: str = "") -> dict:
    """Navigate the running EzExp window to a folder/drive and optionally set search/category.

    Args:
        path: Folder or drive to open in EzExp (e.g. 'D:\\Ai and dev').
        query: Optional search query to place in EzExp's search bar.
        category: Optional category chip ('all', 'dir', 'doc', 'image', 'video', 'audio', 'archive', 'code').
    """
    args = {}
    if path:
        args["path"] = path
    if query:
        args["query"] = query
    if category:
        args["category"] = category
    return _send_app_command("navigate_to", args)


@mcp.tool()
def open_spotlight(query: str = "") -> dict:
    """Open EzExp's Spotlight quick-search overlay, optionally pre-filled with a query."""
    args = {"query": query} if query else {}
    return _send_app_command("open_spotlight", args)


@mcp.tool()
def scroll(direction: str = "down", amount: int = 5) -> dict:
    """Scroll the current EzExp list view ('down', 'up', 'top', or 'bottom')."""
    return _send_app_command("scroll", {"direction": direction, "amount": amount})


@mcp.tool()
def set_view_mode(mode: str = "graph", category: str = "all") -> dict:
    """Switch EzExp between 'graph' view and 'list' view (with optional category)."""
    return _send_app_command("set_view_mode", {"mode": mode, "category": category})


@mcp.tool()
def go_back() -> dict:
    """Navigate back to the previous folder/place in EzExp's history."""
    return _send_app_command("go_back")


@mcp.tool()
def launch_item(path: str) -> dict:
    """Launch an application, script, or open a file/folder through EzExp (updates Quick Launch counts)."""
    return _send_app_command("launch_item", {"path": path})


@mcp.tool()
def reveal_in_explorer(path: str) -> dict:
    """Open Windows Explorer with the given file or folder selected."""
    return _send_app_command("reveal_in_explorer", {"path": path})


@mcp.tool()
def trigger_rescan(rebuild: bool = False) -> dict:
    """Trigger an incremental rescan (rebuild=False) or full MFT rebuild (rebuild=True) in EzExp."""
    return _send_app_command("trigger_rescan", {"rebuild": rebuild})


@mcp.tool()
def file_op(action: str, path: str, dest: str = "") -> dict:
    """Perform an index-synced file operation through EzExp.

    Args:
        action: One of 'mkdir', 'rename', 'move', 'copy', 'recycle'.
        path: Target file or folder path.
        dest: New name/path (for 'rename') or destination folder (for 'move'/'copy').
    """
    return _send_app_command("file_op", {"action": action, "path": path, "dest": dest})


@mcp.tool()
def manage_quicklaunch(action: str = "list", path: str = "") -> dict:
    """List, add, or remove Quick Launch pinned apps in EzExp.

    Args:
        action: 'list', 'add', or 'remove'.
        path: Application path (required for 'add' and 'remove').
    """
    return _send_app_command("manage_quicklaunch", {"action": action, "path": path})


@mcp.tool()
def manage_vaults(action: str = "list", path: str = "") -> dict:
    """List, add, or remove Obsidian vaults in EzExp's sidebar.

    Args:
        action: 'list', 'add', or 'remove'.
        path: Vault folder path (required for 'add' and 'remove').
    """
    return _send_app_command("manage_vaults", {"action": action, "path": path})


@mcp.tool()
def set_panel(panel: str, visible: bool | None = None) -> dict:
    """Show, hide, or toggle an EzExp UI panel.

    Args:
        panel: One of 'agent', 'details', or 'spotlight'.
        visible: True to open/show, False to close/hide, or None to toggle.
    """
    args: dict = {"panel": panel}
    if visible is not None:
        args["visible"] = visible
    return _send_app_command("set_panel", args)


@mcp.tool()
def set_sort_mode(mode: str = "default") -> dict:
    """Set EzExp's list-view sort order.

    Args:
        mode: One of 'default', 'name', 'newest', 'oldest', 'largest', or 'smallest'.
    """
    return _send_app_command("set_sort_mode", {"mode": mode})


@mcp.tool()
def select_item(path: str) -> dict:
    """Select an item in EzExp's current list view (updates the Details preview pane).

    Args:
        path: Full path of the file or folder to select.
    """
    return _send_app_command("select_item", {"path": path})


@mcp.tool()
def agent_dock(action: str = "status", message: str = "") -> dict:
    """Interact with EzExp's built-in Agent Dock panel.

    Args:
        action: 'status', 'read', 'send', or 'clear'.
        message: Prompt text to send (required when action='send').
    """
    return _send_app_command("agent_dock", {"action": action, "message": message})


@mcp.tool()
def graph_action(action: str = "refresh") -> dict:
    """Trigger EzExp graph-view or Obsidian backlink analysis.

    Args:
        action: 'refresh' (refresh graph) or 'analyze_links' (scan Obsidian wikilinks).
    """
    return _send_app_command("graph_action", {"action": action})


if __name__ == "__main__":
    mcp.run(transport="stdio")
