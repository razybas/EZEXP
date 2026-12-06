"""Localhost IPC control server for driving a running EzExp instance.

Binds 127.0.0.1 on an ephemeral port, authenticates requests with a
per-session token stored in %LOCALAPPDATA%\\EzExp\\app_ipc.json, and
marshals UI/catalog actions safely onto the Qt main thread.
"""
import os
import json
import secrets
import socket
import threading

from PySide6.QtCore import QObject, Signal, Qt

from ezexp import APP_DIR
from ezexp.db import thread_conn, delete_tree, index_add_path, fts_rename
from ezexp.fsutil import join_path, split_path
from ezexp.settings_store import (
    get_quicklaunch, set_quicklaunch, remove_launch_count,
    get_vaults, set_vaults,
)
from ezexp.shell_win import reveal_in_explorer, recycle_path


def ipc_info_path():
    return os.path.join(APP_DIR, "app_ipc.json")


class _MainDispatcher(QObject):
    _call = Signal(object, object, object)

    def __init__(self, win, spot):
        super().__init__()
        self.win = win
        self.spot = spot
        self._call.connect(self._on_call, Qt.QueuedConnection)

    def invoke(self, cmd, args, timeout=10.0):
        ev = threading.Event()
        box = {}
        self._call.emit((cmd, args or {}), box, ev)
        if not ev.wait(timeout):
            return {"ok": False, "error": f"Timed out executing '{cmd}'"}
        return box.get("resp", {"ok": False, "error": "No response"})

    def _on_call(self, payload, box, ev):
        cmd, args = payload
        try:
            res = self._dispatch(cmd, args)
            box["resp"] = {"ok": True, "result": res}
        except Exception as exc:
            box["resp"] = {"ok": False, "error": str(exc)}
        finally:
            ev.set()

    def _bring_to_front(self):
        if self.win.isMinimized():
            self.win.showNormal()
        self.win.show()
        self.win.raise_()
        self.win.activateWindow()

    def _dispatch(self, cmd, args):
        w = self.win
        if cmd == "ping":
            return {"pid": os.getpid()}

        if cmd == "get_ui_state":
            selected = []
            try:
                selected = [
                    it.data(0, Qt.UserRole)
                    for it in w.tree.selectedItems()
                    if it.data(0, Qt.UserRole)
                ]
            except Exception:
                pass
            return {
                "current_place": w.current_place or "",
                "search_query": w.titlebar.search.edit.text(),
                "category": getattr(w, "current_cat", "all"),
                "view_mode": getattr(w, "view_mode", "list"),
                "sort_mode": getattr(w, "_sort_mode", "default"),
                "details_visible": bool(hasattr(w, "details") and not w.details.isHidden()),
                "agent_panel_visible": bool(hasattr(w, "agent_dock") and not w.agent_dock.isHidden()),
                "selected_paths": selected,
                "spotlight_visible": bool(self.spot and self.spot.isVisible()),
                "indexer_running": bool(w._indexer and w._indexer.isRunning()),
                "usn_status": getattr(w, "_usn_live", ""),
            }

        if cmd == "navigate_to":
            path = (args.get("path") or "").strip()
            query = args.get("query")
            cat = (args.get("category") or "").strip()
            self._bring_to_front()
            if path:
                norm = os.path.normpath(path)
                if len(norm) == 2 and norm[1] == ":":
                    norm_disp = norm
                else:
                    norm_disp = norm
                name = os.path.basename(norm_disp) or norm_disp
                w.select_place(None, norm_disp, name)
            if cat:
                w.select_cat(cat)
            if query is not None:
                w.titlebar.search.edit.setText(str(query))
            return {
                "current_place": w.current_place or "",
                "search_query": w.titlebar.search.edit.text(),
                "category": getattr(w, "current_cat", "all"),
            }

        if cmd == "open_spotlight":
            query = args.get("query")
            self.spot.open_spotlight()
            if query is not None:
                self.spot.edit.setText(str(query))
            return {"spotlight_visible": True}

        if cmd == "scroll":
            direction = (args.get("direction") or "down").strip().lower()
            amount = int(args.get("amount") or 5)
            sb = w.tree.verticalScrollBar()
            step = max(1, sb.singleStep()) * max(1, amount)
            if direction == "down":
                sb.setValue(min(sb.maximum(), sb.value() + step))
            elif direction == "up":
                sb.setValue(max(sb.minimum(), sb.value() - step))
            elif direction == "top":
                sb.setValue(sb.minimum())
            elif direction == "bottom":
                sb.setValue(sb.maximum())
            else:
                raise ValueError(f"Unknown scroll direction: {direction!r}")
            return {"value": sb.value(), "maximum": sb.maximum()}

        if cmd == "set_view_mode":
            mode = (args.get("mode") or "list").strip().lower()
            cat = (args.get("category") or "all").strip()
            self._bring_to_front()
            if mode == "graph":
                w.btn_graph.setChecked(True)
                w.enter_graph_mode()
            elif mode == "list":
                w.enter_list_mode(cat or "all")
            else:
                raise ValueError(f"Unknown view mode: {mode!r}")
            return {"view_mode": w.view_mode, "category": getattr(w, "current_cat", "all")}

        if cmd == "go_back":
            w.go_back()
            return {"current_place": w.current_place or ""}

        if cmd == "launch_item":
            path = (args.get("path") or "").strip()
            if not path:
                raise ValueError("path is required")
            w.launch_path(path)
            return {"launched": path}

        if cmd == "reveal_in_explorer":
            path = (args.get("path") or "").strip()
            if not path:
                raise ValueError("path is required")
            reveal_in_explorer(path)
            return {"revealed": path}

        if cmd == "trigger_rescan":
            rebuild = bool(args.get("rebuild", False))
            w.start_indexer(rebuild, force_delta=not rebuild)
            return {"started": True, "rebuild": rebuild}

        if cmd == "file_op":
            action = (args.get("action") or "").strip().lower()
            path = os.path.normpath((args.get("path") or "").strip())
            dest = (args.get("dest") or "").strip()
            if not path:
                raise ValueError("path is required")
            conn = thread_conn()
            if action == "mkdir":
                os.makedirs(path, exist_ok=True)
                index_add_path(conn, path)
                conn.commit()
                w.refresh_view()
                return {"action": "mkdir", "path": path}
            if action == "rename":
                if not dest:
                    raise ValueError("dest (new name or full path) is required for rename")
                new_path = dest if os.path.dirname(dest) else join_path(os.path.dirname(path), dest)
                os.rename(path, new_path)
                old_p, old_n = split_path(path)
                new_p, new_n = split_path(new_path)
                row = conn.execute(
                    "SELECT id, is_dir FROM files WHERE parent=? AND name=?",
                    (old_p, old_n),
                ).fetchone()
                if row:
                    rid, is_dir = row
                    conn.execute("UPDATE files SET parent=?, name=? WHERE id=?", (new_p, new_n, rid))
                    fts_rename(conn, rid, old_n, new_n)
                    conn.commit()
                else:
                    index_add_path(conn, new_path)
                    conn.commit()
                w.refresh_view()
                return {"action": "rename", "old_path": path, "new_path": new_path}
            if action in ("move", "copy"):
                if not dest:
                    raise ValueError(f"dest folder is required for {action}")
                w.move_or_copy([path], os.path.normpath(dest), copy=(action == "copy"))
                return {"action": action, "path": path, "dest": os.path.normpath(dest)}
            if action == "recycle":
                recycle_path(path)
                delete_tree(conn, path)
                w.refresh_view()
                return {"action": "recycle", "path": path}
            raise ValueError(f"Unknown file_op action: {action!r}")

        if cmd == "manage_quicklaunch":
            action = (args.get("action") or "list").strip().lower()
            path = (args.get("path") or "").strip()
            if action == "list":
                return {"quicklaunch": get_quicklaunch()}
            if not path:
                raise ValueError("path is required")
            norm = os.path.normpath(path)
            if action == "add":
                apps = get_quicklaunch()
                if not any(a.lower() == norm.lower() for a in apps):
                    apps.append(norm)
                    set_quicklaunch(apps)
                w._build_sidebar()
                return {"quicklaunch": get_quicklaunch()}
            if action == "remove":
                w.remove_quicklaunch(norm)
                return {"quicklaunch": get_quicklaunch()}
            raise ValueError(f"Unknown manage_quicklaunch action: {action!r}")

        if cmd == "manage_vaults":
            action = (args.get("action") or "list").strip().lower()
            path = (args.get("path") or "").strip()
            if action == "list":
                return {"vaults": get_vaults()}
            if not path:
                raise ValueError("path is required")
            norm = os.path.normpath(path)
            if action == "add":
                if not os.path.isdir(norm):
                    raise ValueError(f"Not a directory: {norm}")
                vs = get_vaults()
                if not any(v.lower() == norm.lower() for v in vs):
                    vs.append(norm)
                    set_vaults(vs)
                w._build_sidebar()
                return {"vaults": get_vaults()}
            if action == "remove":
                set_vaults([v for v in get_vaults() if v.lower() != norm.lower()])
                w._build_sidebar()
                return {"vaults": get_vaults()}
            raise ValueError(f"Unknown manage_vaults action: {action!r}")

        if cmd == "set_panel":
            panel = (args.get("panel") or "").strip().lower()
            visible = args.get("visible", None)
            self._bring_to_front()
            if panel == "agent":
                w.toggle_agent_dock(visible)
                return {"panel": "agent", "visible": not w.agent_dock.isHidden()}
            if panel == "details":
                w.toggle_details(visible)
                return {"panel": "details", "visible": not w.details.isHidden()}
            if panel == "spotlight":
                cur = bool(self.spot and self.spot.isVisible())
                target = (not cur) if visible is None else bool(visible)
                if target:
                    self.spot.open_spotlight()
                else:
                    self.spot.hide()
                return {"panel": "spotlight", "visible": bool(self.spot and self.spot.isVisible())}
            raise ValueError(f"Unknown panel: {panel!r} (expected 'agent', 'details', or 'spotlight')")

        if cmd == "set_sort_mode":
            mode = (args.get("mode") or "default").strip().lower()
            if mode not in ("default", "name", "newest", "oldest", "largest", "smallest"):
                raise ValueError(f"Unknown sort mode: {mode!r}")
            w.set_sort_mode(mode)
            return {"sort_mode": getattr(w, "_sort_mode", mode)}

        if cmd == "select_item":
            path = (args.get("path") or "").strip()
            if not path:
                raise ValueError("path is required")
            norm = os.path.normpath(path).lower()
            for i in range(w.tree.topLevelItemCount()):
                it = w.tree.topLevelItem(i)
                row = it.data(0, Qt.UserRole)
                if isinstance(row, dict):
                    rp = os.path.normpath(join_path(row.get("parent", ""), row.get("name", ""))).lower()
                    if rp == norm:
                        w.tree.setCurrentItem(it)
                        w.tree.scrollToItem(it)
                        return {"selected": rp, "found": True}
            return {"selected": path, "found": False}

        if cmd == "agent_dock":
            action = (args.get("action") or "status").strip().lower()
            message = (args.get("message") or "").strip()
            if action == "status":
                w.update_agent_status()
                busy = bool(w._harness_worker is not None and w._harness_worker.isRunning())
                return {
                    "visible": not w.agent_dock.isHidden(),
                    "status": w.agent_status_lbl.text() if hasattr(w, "agent_status_lbl") else "",
                    "busy": busy,
                }
            if action == "read":
                return {
                    "transcript": w.dock_transcript.toPlainText() if hasattr(w, "dock_transcript") else "",
                    "message_count": len(getattr(w, "agent_messages", [])),
                }
            if action == "send":
                if not message:
                    raise ValueError("message is required for action='send'")
                self._bring_to_front()
                if w.agent_dock.isHidden():
                    w.toggle_agent_dock(True)
                w.dock_input.setText(message)
                w.send_agent_message()
                return {"sent": True, "message": message}
            if action == "clear":
                if hasattr(w, "dock_transcript"):
                    w.dock_transcript.clear()
                w.agent_messages = []
                return {"cleared": True}
            raise ValueError(f"Unknown agent_dock action: {action!r}")

        if cmd == "graph_action":
            action = (args.get("action") or "refresh").strip().lower()
            if action == "refresh":
                w.refresh_graph()
                return {"action": "refresh", "started": True}
            if action == "analyze_links":
                w.start_link_analyzer()
                return {"action": "analyze_links", "started": True}
            raise ValueError(f"Unknown graph_action: {action!r}")

        raise ValueError(f"Unknown command: {cmd!r}")


class AppControlServer:
    """Localhost TCP JSON-line server driving EzExp from external agents/MCP."""

    def __init__(self, win, spot):
        self._disp = _MainDispatcher(win, spot)
        self._token = secrets.token_hex(16)
        self._sock = None
        self._stop = False
        self._thread = None

    def start(self):
        os.makedirs(APP_DIR, exist_ok=True)
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(8)
        srv.settimeout(0.5)
        self._sock = srv
        port = srv.getsockname()[1]
        with open(ipc_info_path(), "w", encoding="utf-8") as fh:
            json.dump(
                {"host": "127.0.0.1", "port": port, "token": self._token, "pid": os.getpid()},
                fh,
            )
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        while not self._stop:
            try:
                conn, _addr = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        try:
            conn.settimeout(10.0)
            buf = b""
            while b"\n" not in buf and len(buf) < (1 << 20):
                chunk = conn.recv(4096)
                if not chunk:
                    break
                buf += chunk
            line = buf.split(b"\n", 1)[0].decode("utf-8", errors="replace").strip()
            if not line:
                return
            req = json.loads(line)
            if req.get("token") != self._token:
                resp = {"ok": False, "error": "Unauthorized"}
            else:
                resp = self._disp.invoke(req.get("cmd", ""), req.get("args") or {})
            conn.sendall((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
        except Exception as exc:
            try:
                conn.sendall((json.dumps({"ok": False, "error": str(exc)}) + "\n").encode("utf-8"))
            except Exception:
                pass
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def stop(self):
        self._stop = True
        if self._sock is not None:
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None
        try:
            if os.path.isfile(ipc_info_path()):
                os.remove(ipc_info_path())
        except OSError:
            pass


def send_app_command(cmd, args=None, timeout=10.0):
    """Send a command to the running EzExp instance over localhost IPC."""
    p = ipc_info_path()
    if not os.path.isfile(p):
        raise RuntimeError("EzExp GUI is not running (no app_ipc.json found).")
    with open(p, "r", encoding="utf-8") as fh:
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
