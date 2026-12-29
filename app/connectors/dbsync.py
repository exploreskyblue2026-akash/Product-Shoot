"""Keep the SQLite database file on Google Drive, so the tool can run on Render's free plan (no disk, no Neon).

On boot: the latest `studio.db` is downloaded from the Drive folder before the app opens the database.
While running: a consistent copy is uploaded every couple of minutes when something changed, and once more on shutdown.
Needs, as Render environment variables: GOOGLE_SERVICE_ACCOUNT_JSON and DB_BACKUP_FOLDER_ID (the shared-drive folder).
If the download fails for any reason other than "no backup yet", uploads stay off, so an empty database can never
overwrite a good backup.
"""
import io
import json
import os
import sqlite3
import tempfile
import threading
import time

from .. import config

NAME = "studio.db"
_state = {"file_id": "", "blocked": False, "last_sig": None, "last_ok": 0.0, "error": ""}
_lock = threading.Lock()


def _path() -> str:
    u = config.DATABASE_URL
    return u.split("sqlite:///", 1)[1] if u.startswith("sqlite:///") else ""


def enabled() -> bool:
    return bool(_path() and os.environ.get("DB_BACKUP_FOLDER_ID") and os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON"))


def _drive():
    from google.oauth2 import service_account
    from googleapiclient.discovery import build
    creds = service_account.Credentials.from_service_account_info(
        json.loads(os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"]), scopes=["https://www.googleapis.com/auth/drive"])
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def _find(svc) -> str:
    folder = os.environ["DB_BACKUP_FOLDER_ID"]
    r = svc.files().list(q=f"'{folder}' in parents and name='{NAME}' and trashed=false", orderBy="modifiedTime desc",
                         fields="files(id)", supportsAllDrives=True, includeItemsFromAllDrives=True).execute()
    f = r.get("files") or []
    return f[0]["id"] if f else ""


def _local_ok(p: str) -> bool:
    """A database already on this server's disk (persistent disk, or a restart that kept the files) is newer than the
    Drive backup, so it must not be replaced by it."""
    try:
        if not os.path.exists(p):
            return False
        con = sqlite3.connect(p, timeout=30)
        ok = con.execute("PRAGMA quick_check").fetchone()[0] == "ok" and \
            con.execute("SELECT count(*) FROM sqlite_master WHERE name='products'").fetchone()[0] == 1
        con.close()
        return ok
    except Exception:
        return False


def restore_on_boot() -> str:
    if not enabled():
        return "off"
    if _local_ok(_path()):
        print("[dbsync] using the database already on this server's disk (Drive backup kept as a safety copy)")
        return "local"
    try:
        from googleapiclient.http import MediaIoBaseDownload
        svc = _drive()
        fid = _find(svc)
        if not fid:
            _state["file_id"] = ""
            print("[dbsync] no database backup on Drive yet - starting fresh")
            return "fresh"
        buf = io.BytesIO()
        dl = MediaIoBaseDownload(buf, svc.files().get_media(fileId=fid, supportsAllDrives=True))
        done = False
        while not done:
            _, done = dl.next_chunk()
        p = _path()
        os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        for ext in ("-wal", "-shm"):
            if os.path.exists(p + ext):
                os.remove(p + ext)
        raw = buf.getvalue()
        if raw[:2] == b"\x1f\x8b":                      # backups are gzipped to save bandwidth
            import gzip
            raw = gzip.decompress(raw)
        with open(p, "wb") as fh:
            fh.write(raw)
        _state["file_id"] = fid
        print(f"[dbsync] restored database from Drive ({len(buf.getvalue()) // 1024} KB)")
        return "restored"
    except Exception as e:
        _state["blocked"] = True
        _state["error"] = str(e)[:200]
        print(f"[dbsync] RESTORE FAILED - uploads disabled so the backup is not overwritten: {str(e)[:200]}")
        return "failed"


def _sig():
    p = _path()
    return tuple(os.path.getmtime(p + x) if os.path.exists(p + x) else 0 for x in ("", "-wal"))


def backup(force: bool = False) -> bool:
    if not enabled() or _state["blocked"]:
        return False
    with _lock:
        sig = _sig()
        if not force and sig == _state["last_sig"]:
            return False
        try:
            from googleapiclient.http import MediaIoBaseUpload
            with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
                tmp_path = tmp.name
            src = sqlite3.connect(_path(), timeout=30)
            dst = sqlite3.connect(tmp_path)
            src.backup(dst)                                     # a consistent copy, even while the app writes
            dst.close()
            src.close()
            import gzip
            data = gzip.compress(open(tmp_path, "rb").read(), 6)   # ~4-6x smaller upload
            os.remove(tmp_path)
            svc = _drive()
            media = MediaIoBaseUpload(io.BytesIO(data), mimetype="application/x-sqlite3", resumable=False)
            if not _state["file_id"]:
                _state["file_id"] = _find(svc)
            if _state["file_id"]:
                svc.files().update(fileId=_state["file_id"], media_body=media, supportsAllDrives=True).execute()
            else:
                f = svc.files().create(body={"name": NAME, "parents": [os.environ["DB_BACKUP_FOLDER_ID"]]},
                                       media_body=media, fields="id", supportsAllDrives=True).execute()
                _state["file_id"] = f["id"]
            _state.update(last_sig=sig, last_ok=time.time(), error="")
            return True
        except Exception as e:
            _state["error"] = str(e)[:200]
            print(f"[dbsync] backup failed: {str(e)[:200]}")
            return False


_soon = threading.Event()


def soon():
    """An important change (a shot generated, locked or saved): back up within ~2 minutes instead of up to 15, so an
    out-of-memory restart can't roll a paid regeneration back to the old image."""
    _soon.set()


def loop_forever(every: int = 900, min_gap: int = 120):
    """Back up every 15 minutes when something changed, or ~2 minutes after an important change (never more often
    than every 2 minutes, to keep the upload traffic small)."""
    while True:
        _soon.wait(timeout=every)
        wait = min_gap - (time.time() - _state["last_ok"])
        if wait > 0:
            time.sleep(wait)
        _soon.clear()
        backup()


def status() -> dict:
    return {"on": enabled(), "blocked": _state["blocked"], "last_backup": _state["last_ok"], "error": _state["error"]}
