"""Rebuild the 'already generated' products from Google Drive, without the old database.

Two places hold approved shots:
- the file-backup folder ("Studio Backups"): flat files named like  final__<code>__<code>_standard_1-hero.jpg
- the Saved-output folder: one sub-folder per code holding  <code>_standard_1-hero.jpg  etc.
Each approved code becomes a 'saved' product with its four shots, so it is never queued again and can be pushed to Shopify.
"""
import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from .connectors import google, storage
from .db import Product, Shot, log

SHOT = re.compile(r"_(\d)-(hero|lifestyle|use_case|detail)\.(?:jpe?g|png|webp)$", re.I)


def _code(raw: str) -> str:
    return raw.strip().lstrip("'").strip()


def import_from_drive(s: Session, link: str, download: bool = True) -> dict:
    files = google.list_images(google.folder_id(link), recursive=True)
    by_code: dict[str, dict[int, dict]] = {}
    for f in files:
        name = f["name"]
        m = SHOT.search(name)
        if not m:
            continue
        if name.startswith("final__"):                      # backup folder: final__<code>__<file>
            parts = name.split("__")
            if len(parts) < 3:
                continue
            code = _code(parts[1])
        elif f.get("folder"):                               # saved-output folder: <code>/<file>
            code = _code(f["folder"])
        else:
            continue
        by_code.setdefault(code, {})[int(m.group(1))] = {**f, "kind": m.group(2).lower()}

    from .library import _index, resolve
    idx = _index(s)
    have = {(p.code or "").strip().lstrip("'").upper() for p in s.scalars(select(Product)) if p.stage == "saved"}
    added, skipped = [], []
    for code, shots in sorted(by_code.items()):
        if code.upper() in have:
            skipped.append(code)
            continue
        lp, _ = resolve(code, idx)
        p = Product(code=code, name=(lp.name if lp else code), stage="saved",
                    data={"v2": True, "lib_key": lp.key if lp else storage.safe(code), "recovered": True,
                          "shopify": {"status": "ready"}})
        s.add(p)
        s.flush()
        for no in sorted(shots):
            f = shots[no]
            rel = f"final/{storage.safe(code)}/{f['name'].split('__')[-1]}"
            if download:
                storage.save(rel, google.download(f["id"]))
            s.add(Shot(product_id=p.id, no=no, kind=f["kind"], status="approved", image_path=rel,
                       qc={"recovered": True}))
        added.append(code)
        s.commit()
    log(s, "system", f"Recovered {len(added)} approved product(s) from Drive" + (f"; {len(skipped)} already present" if skipped else ""))
    s.commit()
    return {"added": added, "skipped": skipped, "found": len(by_code)}
