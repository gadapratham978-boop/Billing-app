"""Automatic daily backup of the SQLite database, keeping the newest copies."""
import os
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path

from django.conf import settings

KEEP = 30                 # copies kept
EVERY_HOURS = 24
_last_check = 0.0
_lock = threading.Lock()


def db_path():
    db = settings.DATABASES["default"]
    return str(db["NAME"]) if "sqlite" in db["ENGINE"] else None


def folder():
    p = db_path()
    return Path(p).parent / "backups" if p else None


def files():
    """Existing automatic backups, newest first: [(name, size_mb, datetime)]."""
    f = folder()
    if not f or not f.exists():
        return []
    out = []
    for x in f.glob("auto_*.sqlite3"):
        st = x.stat()
        out.append((x.name, round(st.st_size / 1048576, 2), datetime.fromtimestamp(st.st_mtime)))
    return sorted(out, key=lambda r: r[2], reverse=True)


def media_root():
    root = getattr(settings, "MEDIA_ROOT", None)
    return os.path.abspath(str(root)) if root else None


def build_zip(dest_path, stamp=None):
    """Write one restorable .zip (whole database + uploaded files) to dest_path."""
    import tempfile
    import zipfile
    stamp = stamp or datetime.now()
    src_path = db_path()
    snap = tempfile.NamedTemporaryFile(suffix=".sqlite3", delete=False)
    snap.close()
    src, dst = sqlite3.connect(src_path), sqlite3.connect(snap.name)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    try:
        with zipfile.ZipFile(dest_path, "w", zipfile.ZIP_DEFLATED) as z:
            z.write(snap.name, "database.sqlite3")
            media, count = media_root(), 0
            if media and os.path.isdir(media):
                for folder_, _, names in os.walk(media):
                    for n in names:
                        full = os.path.join(folder_, n)
                        z.write(full, "media/" + os.path.relpath(full, media).replace(os.sep, "/"))
                        count += 1
            z.writestr("manifest.txt", f"Billing backup\nCreated: {stamp:%d-%m-%Y %H:%M}\nUploaded files: {count}\n")
    finally:
        os.remove(snap.name)
    return dest_path


# ------------------------------------------------ extra copy (pen drive / OneDrive / Google Drive folder)
KEEP_EXTRA = 30


def _cfg(name):
    f = folder()
    return (f / name) if f else None


def extra_folder():
    p = _cfg("extra_folder.txt")
    try:
        return p.read_text(encoding="utf-8").strip() if p and p.exists() else ""
    except OSError:
        return ""


def set_extra_folder(path):
    p = _cfg("extra_folder.txt")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text((path or "").strip(), encoding="utf-8")


def extra_status():
    p = _cfg("extra_status.txt")
    try:
        return p.read_text(encoding="utf-8").strip() if p and p.exists() else ""
    except OSError:
        return ""


def _set_status(text):
    try:
        p = _cfg("extra_status.txt")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"{datetime.now():%d-%m-%Y %H:%M} - {text}", encoding="utf-8")
    except OSError:
        pass


def extra_files():
    target = extra_folder()
    if not target or not os.path.isdir(target):
        return []
    out = []
    for x in Path(target).glob("billing_backup_*.zip"):
        st = x.stat()
        out.append((x.name, round(st.st_size / 1048576, 2), datetime.fromtimestamp(st.st_mtime)))
    return sorted(out, key=lambda r: r[2], reverse=True)


def copy_extra():
    """Save a full .zip backup in the chosen extra folder. Never raises; the result is kept as a status line."""
    target = extra_folder()
    if not target:
        return None
    try:
        t = Path(target)
        if not t.exists():
            if t.parent.exists():
                t.mkdir()
            else:
                _set_status(f"NOT SAVED: folder {target} not found (is the pen drive connected?)")
                return None
        dest = t / f"billing_backup_{datetime.now():%Y%m%d_%H%M%S}.zip"
        build_zip(str(dest))
        for name, _, _ in extra_files()[KEEP_EXTRA:]:
            try:
                (t / name).unlink()
            except OSError:
                pass
        _set_status(f"saved {dest.name} in {target}")
        return str(dest)
    except Exception as e:                       # a missing drive or a full disk must never break the app
        _set_status(f"NOT SAVED: {e}")
        return None


def run(keep=KEEP):
    """Make one backup now and delete the oldest beyond `keep`. Returns the new file's path or None."""
    src_path, dest_dir = db_path(), folder()
    if not src_path or not os.path.exists(src_path):
        return None
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"auto_{datetime.now():%Y%m%d_%H%M%S}.sqlite3"
    src, dst = sqlite3.connect(src_path), sqlite3.connect(str(dest))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    for name, _, _ in files()[keep:]:
        try:
            (dest_dir / name).unlink()
        except OSError:
            pass
    copy_extra()
    return str(dest)


def maybe_run():
    """Called on page loads: starts a background backup if the newest one is over a day old."""
    global _last_check
    now = time.time()
    if now - _last_check < 600:          # look at most every 10 minutes
        return
    with _lock:
        if now - _last_check < 600:
            return
        _last_check = now
    try:
        have = files()
        if have and (datetime.now() - have[0][2]).total_seconds() < EVERY_HOURS * 3600:
            return
        threading.Thread(target=run, daemon=True).start()
    except Exception:
        pass
