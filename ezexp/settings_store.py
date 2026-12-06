import os
import json
from PySide6.QtCore import QSettings

from ezexp import APP_DIR

def _settings():
    if os.environ.get("EZEXP_DB_DIR"):
        return QSettings(os.path.join(APP_DIR, "settings.ini"), QSettings.IniFormat)
    return QSettings("ezexp", "EzExp")

def get_vaults():
    v = _settings().value("vaults", [])
    if isinstance(v, str):
        v = [v]
    return [p for p in (v or []) if isinstance(p, str) and p and os.path.isdir(p)]

def set_vaults(paths):
    s = _settings()
    s.setValue("vaults", [os.path.normpath(p) for p in paths])
    s.sync()

APP_EXTS = {"exe", "lnk", "bat", "cmd", "msi"}

def get_quicklaunch():
    v = _settings().value("quicklaunch", [])
    if isinstance(v, str):
        v = [v]
    return [os.path.normpath(p) for p in (v or [])
            if isinstance(p, str) and p and os.path.exists(p)]

def set_quicklaunch(paths):
    s = _settings()
    s.setValue("quicklaunch", [os.path.normpath(p) for p in paths])
    s.sync()

def get_launch_counts():
    v = _settings().value("launch_counts", "")
    try:
        d = json.loads(v) if isinstance(v, str) and v else (v or {})
    except (ValueError, TypeError):
        d = {}
    out = {}
    for k, c in (d.items() if isinstance(d, dict) else []):
        try:
            out[k] = int(c)
        except (TypeError, ValueError):
            pass
    return out

def bump_launch_count(path):
    s = _settings()
    d = get_launch_counts()
    d[path] = d.get(path, 0) + 1
    s.setValue("launch_counts", json.dumps(d))
    s.sync()

def remove_launch_count(path):
    s = _settings()
    d = {p: c for p, c in get_launch_counts().items()
         if p.lower() != path.lower()}
    s.setValue("launch_counts", json.dumps(d))
    s.sync()
