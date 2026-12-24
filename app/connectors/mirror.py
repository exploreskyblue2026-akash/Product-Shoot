"""Keep every stored file safe in Google Drive ("Studio data" folder) and bring it back when the local disk is wiped.

Render's free disk is erased on every redeploy/restart. With a Postgres DATABASE_URL the records survive, and this
mirror makes the files (raw photos, shots, finals) survive too: uploads run in the background, reads restore on demand.
"""
import queue
import threading

from ..config import STORAGE_DIR, env

_q: "queue.Queue[str]" = queue.Queue()
_started = False
_folder_cache: dict = {}


def enabled() -> bool:
    if env("STORAGE_MIRROR", "true").lower() != "true":
        return False
    try:
        from ..secrets import get_secret
        return bool(get_secret("GOOGLE_SERVICE_ACCOUNT_JSON")) and bool(_folder())
    except Exception:
        return False


def _folder() -> str:
    """'Studio data' folder: from STORAGE_DRIVE_FOLDER_ID, or created next to the Final output folder.

    Only a FOUND folder id is cached (for the life of the process, to avoid re-hitting Drive on every save/read).
    A not-yet-configured result is deliberately never cached: this used to cache the empty string as readily as a
    real id, which meant the very first photo saved (or the mirror-sweep thread's first tick) before anyone had
    added a "Saved output" Google Drive repository locked the mirror "off" in memory for the rest of that process's
    life - adding the repository in Admin afterwards changed the database setting immediately, but this function
    kept returning the stale empty answer from its cache until the next restart/redeploy, with nothing in Admin
    showing that a restart was still needed."""
    if _folder_cache.get("id"):
        return _folder_cache["id"]
    fid = env("STORAGE_DRIVE_FOLDER_ID")
    if not fid:
        from ..config import OUTPUT_DRIVE_FOLDER_ID
        out = OUTPUT_DRIVE_FOLDER_ID
        if not out:
            try:
                from ..db import SessionLocal, get_setting
                with SessionLocal() as s:
                    out = get_setting(s, "output_drive_folder", "") or ""
            except Exception:
                out = ""
        if out:
            from . import google
            out = google.folder_id(out)
            parent = google.drive().files().get(fileId=out, fields="parents", supportsAllDrives=True).execute()
            par = (parent.get("parents") or [out])[0]
            fid = google.ensure_subfolder(par, "Studio data")
    if fid:
        _folder_cache["id"] = fid
    return fid or ""


def _name(rel: str) -> str:
    return rel.replace("/", "__")[-250:]


def queue_upload(rel: str):
    global _started
    if not enabled():
        return
    _q.put(rel)
    if not _started:
        _started = True
        threading.Thread(target=_worker, daemon=True, name="drive-mirror").start()


def _worker():
    from ..db import FileMirror, SessionLocal
    from . import google
    while True:
        rel = _q.get()
        try:
            p = STORAGE_DIR / rel
            if not p.exists():
                continue
            with SessionLocal() as s:
                if s.get(FileMirror, rel):
                    continue
                mime = "image/png" if rel.endswith(".png") else "image/jpeg" if rel.endswith((".jpg", ".jpeg")) else "application/octet-stream"
                did = google.upload(_folder(), _name(rel), p.read_bytes(), mime)
                s.add(FileMirror(rel=rel, drive_id=did))
                s.commit()
        except Exception as e:
            print(f"[mirror] upload failed for {rel}: {str(e)[:160]}")


import threading as _th

_RESTORE_SLOTS = _th.BoundedSemaphore(3)      # at most 3 downloads from Drive at once (a page of 200 thumbnails after a
_path_locks: dict = {}                        # restart used to start 200 at once and starve the database pool)
_locks_guard = _th.Lock()
_missing: dict = {}                           # rel -> time it was found missing on Drive too (don't ask again for 10 min)


def restore(rel: str) -> bool:
    """Bring a file back from Drive if the local copy is gone. Returns True when the file exists afterwards.
    The same file is only downloaded once even if many requests ask for it at the same moment."""
    import time
    p = STORAGE_DIR / rel
    if p.exists():
        return True
    if time.time() - _missing.get(rel, 0) < 600:
        return False
    with _locks_guard:
        lk = _path_locks.setdefault(rel, _th.Lock())
    if not lk.acquire(timeout=45):
        return p.exists()
    try:
        if p.exists():                            # another request just brought it back
            return True
        if not _RESTORE_SLOTS.acquire(timeout=40):
            return False
        try:
            ok = _restore(rel, p)
        finally:
            _RESTORE_SLOTS.release()
        if not ok:
            _missing[rel] = time.time()
        return ok
    finally:
        lk.release()
        with _locks_guard:
            if not lk.locked():
                _path_locks.pop(rel, None)


def _restore(rel: str, p) -> bool:
    try:
        from ..db import FileMirror, SessionLocal
        with SessionLocal() as s:
            m = s.get(FileMirror, rel)
            did = m.drive_id if m else ""
            if not did:                                   # not mirrored yet: fall back to the original in Raw input
                from sqlalchemy import select
                from ..db import LibImage
                li = s.scalars(select(LibImage).where(LibImage.path == rel, LibImage.drive_id != "")).first()
                did = li.drive_id if li else ""
            if not did:
                return False
        from . import google
        data = google.download(did)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return True
    except Exception as e:
        print(f"[mirror] restore failed for {rel}: {str(e)[:160]}")
        return False


def pending() -> int:
    return _q.qsize()


def sweep_forever(every: int = 300):
    """Safety net: any stored file without a Drive copy (e.g. an upload cut short by a restart) is queued again."""
    import time
    from ..db import FileMirror, SessionLocal
    while True:
        time.sleep(every)
        from .. import config as _cfg
        if _cfg.idle():
            continue                                    # nobody here: let the database sleep
        try:
            if not enabled():
                continue
            with SessionLocal() as s:
                done = {r for (r,) in s.query(FileMirror.rel)}
            for p in STORAGE_DIR.rglob("*"):
                if p.is_file():
                    rel = p.relative_to(STORAGE_DIR).as_posix()
                    if rel not in done:
                        queue_upload(rel)
        except Exception as e:
            print(f"[mirror] sweep failed: {str(e)[:160]}")
