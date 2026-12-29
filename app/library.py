"""Product Library (v2, phase 1).

Everything dumped in (master sheet, shoot sheet, photos, ZIPs, catalogue PDFs, a Drive folder) is sorted by product code:
images are matched to codes, duplicates dropped, the best image per product marked primary, cut-outs made in the
browser and stored here (+ Drive "Cutouts library"), and a report lists what is ready and what is missing.
"""
import io
import re
import zipfile
from difflib import get_close_matches

from PIL import Image
from sqlalchemy import select, delete, func
from sqlalchemy.orm import Session

from .connectors import storage
from .dataset import or_gate, text_gate
from .db import LibImage, LibProduct, get_setting, set_setting, log

IMG_EXT = (".jpg", ".jpeg", ".png", ".webp")
LOW_RES = 800            # long side below this = flagged "low resolution"
SKIP_FOLDERS = ("final output", "cutouts library", "product library", "studio data", "studio backups")  # tool's own folders


def norm(code) -> str:
    """'BCO64/GY', 'bco64-gy', 'BCO64 GY' -> 'BCO64GY'. Numbers from Excel (76618.0) -> '76618'."""
    if code is None:
        return ""
    if isinstance(code, float) and code.is_integer():
        code = int(code)
    return re.sub(r"[^A-Z0-9]", "", str(code).upper())


# ------------------------------------------------------------------ master sheet
ALIASES = {
    "product_id": ("product id", "productid", "reference", "model", "article", "art no", "sku code"),
    "item_code": ("item code", "itemcode", "item no", "code"),
    "ean": ("eancode", "ean code", "ean", "e-code", "e code", "ecode", "ean no", "ean number", "barcode", "gtin"),
    "name": ("item name", "product name", "name", "title"),
    "category": ("short name", "category", "type"),
}


def _header_map(head: list[str]) -> dict[str, int]:
    h = [str(x or "").strip().lower() for x in head]
    out = {}
    for field, names in ALIASES.items():
        for n in names:
            if n in h:
                out[field] = h.index(n)
                break
    return out


def _cell(row, i):
    return row[i] if i is not None and i < len(row) and row[i] is not None else ""


def import_master(s: Session, data: bytes, filename: str = "master.xlsx") -> dict:
    """Read every tab that has a Product ID or Item code column. Tab name = brand."""
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    added = updated = 0
    tabs = []
    _BRAND_WORDS.clear()
    for ws in wb.worksheets:
        rows = ws.iter_rows(values_only=True)
        try:
            head = next(rows)
        except StopIteration:
            continue
        m = _header_map(list(head))
        if "product_id" not in m and "item_code" not in m:
            continue
        tabs.append(ws.title)
        for r in rows:
            raw_pid = _cell(r, m.get("product_id"))
            pid = str(int(raw_pid)) if isinstance(raw_pid, float) and raw_pid.is_integer() else str(raw_pid).strip().lstrip("'").strip()
            item = norm(_cell(r, m.get("item_code")))
            key = (norm(pid) or item)[:80]
            if not key:
                continue
            ean = norm(_cell(r, m.get("ean")))
            p = s.scalar(select(LibProduct).where(LibProduct.key == key))
            if not p and isinstance(raw_pid, float):        # stored earlier as '612324.0': rename, keep its photos/memory
                p = s.scalar(select(LibProduct).where(LibProduct.key == key + "0"))
                if p:
                    for img in s.scalars(select(LibImage).where(LibImage.key == p.key)):
                        img.key = key
                    p.key = key
            if not p:
                p = LibProduct(key=key)
                s.add(p)
                added += 1
            else:
                updated += 1
            is_new = p.id is None
            # a brand-new row has None here until it's flushed (column defaults apply on insert), so fall back to ""
            p.product_id = (pid or p.product_id or "")[:80]
            p.item_code = (item or p.item_code or "")[:40]
            p.ean = (ean or p.ean or "")[:40]
            extra = {}
            for ci, h in enumerate(head):
                hl = str(h or "").strip().lower()
                v = r[ci] if ci < len(r) else None
                if v in (None, "") or str(v).startswith("="):
                    continue
                if "sku" in hl:
                    extra.setdefault("skus", []).append(str(v).strip())
                elif any(w in hl for w in ("cost", "price", "mrp", "stock", "gst", "tax", "margin", "qty", "new sp")):
                    continue                                # commercial data is never stored by the tool
                elif hl in ("seo optimised title", "seo optimized title", "product name on amazon"):
                    extra.setdefault("titles", {})[hl] = str(v).strip()
                elif hl in ("hsn code",):
                    extra["hsn"] = str(v)
                # Catalog facts the sheet already states — captured so the analysis step can treat them as ground
                # truth instead of re-guessing audience/material from pixels alone, and so origin/features/contents
                # (which no photo can show) reach the SEO listing at all, which they never did before this.
                elif hl in ("origin", "country of origin", "made in"):
                    extra["origin"] = str(v).strip()
                elif hl in ("material", "materials"):
                    extra["sheet_material"] = str(v).strip()
                elif hl in ("audience", "target audience", "user group", "age group"):
                    extra["sheet_audience"] = str(v).strip()
                elif hl in ("contents", "what's in the box", "in the box", "package contents"):
                    extra["contents"] = str(v).strip()
                elif hl in ("key features", "key feature", "features"):
                    extra["key_features"] = str(v).strip()
            p.data = {**{k: v for k, v in (p.data or {}).items() if k != "prices"}, **extra}
            name = str(_cell(r, m.get("name"))).strip()[:300]
            cat = str(_cell(r, m.get("category"))).strip()[:80]
            p.name = name or p.name or ""                   # a bare list of codes (e.g. 'Sheet2') never blanks real data
            p.category = cat or p.category or ""
            label = _brand_label(s, ws.title, p.name)[:80]
            if is_new or name or norm(label) in _BRAND_WORDS.get("words", {}):
                p.brand = label if (name or is_new) else p.brand
    s.commit()
    log(s, "library", f"Master sheet {filename}: {added} new, {updated} updated products from tabs {', '.join(tabs)}")
    s.commit()
    return {"added": added, "updated": updated, "tabs": tabs}


def focus_index(s: Session, idx: dict | None = None) -> dict:
    """Only the products in the shoot sheet (when one is loaded and focus is on): the scan touches nothing else."""
    idx = idx if idx is not None else _index(s)
    keys = {i["key"] for i in (get_setting(s, "shoot_list", []) or []) if i.get("key")}
    from .brands import queued_keys
    keys |= queued_keys(s)
    if not keys or not get_setting(s, "library_focus", False):     # default: process everything in Raw input
        return idx
    return {k: p for k, p in idx.items() if p.key in keys}


def _variants(key: str) -> set:
    """A code and its one-letter-off spellings (PPIP25RD ~ PIP25RD) for a quick 'is it on this page' test."""
    return {key} | {key[:i] + key[i + 1:] for i in range(len(key))} if len(key) >= 6 else {key}


_BRAND_WORDS: dict = {}


def _brand_label(s: Session, tab: str, name: str) -> str:
    """Brand of a master-sheet row: the tab name when it's a brand (MILAN, TROIKA…); for mixed tabs (GIFT BOX…)
    the brand found at the start of the product name ('MILAN CONIC TIP…' -> MILAN)."""
    from .db import LibraryRow
    if "words" not in _BRAND_WORDS:
        words = {}
        for r in s.scalars(select(LibraryRow).where(LibraryRow.table == "brands")):
            d = r.data or {}
            if r.key.startswith("_"):
                continue
            for w in [d.get("brand_name", "")] + str(d.get("detect_keywords", "")).split("|"):
                if w.strip():
                    words[norm(w)] = (d.get("brand_name") or r.key).upper()
        _BRAND_WORDS["words"] = words
    words = _BRAND_WORDS["words"]
    if norm(tab) in words:
        return tab.strip()
    first = norm(" ".join((name or "").split()[:2]))
    for w, label in words.items():
        if w and (first.startswith(w) or norm((name or "").split()[0] if name else "") == w):
            return label
    return tab.strip()


def _index(s: Session) -> dict[str, LibProduct]:
    """Every way a product can be referred to (product id, item code, EAN) -> product."""
    idx = {}
    for p in s.scalars(select(LibProduct)):
        for k in (p.key, p.item_code, p.ean):
            if k:
                idx.setdefault(k, p)
    return idx


def resolve(code, idx: dict[str, LibProduct]) -> tuple[LibProduct | None, str]:
    k = norm(code)
    if not k:
        return None, ""
    if k in idx:
        return idx[k], "exact"
    close = get_close_matches(k, [x for x in idx if len(x) >= 5], n=2, cutoff=0.88)
    close = [c for c in close if c[-3:] == k[-3:] and len(c) != len(k)]     # 'PIP25RD' ~ 'PPIP25RD' only;
    if len(close) == 1:                                                     # never another colour/variant
        return idx[close[0]], f"close match ({close[0]})"
    return None, ""


# ------------------------------------------------------------------ shoot sheet
def import_shoot(s: Session, data: bytes, filename: str = "shoot.xlsx") -> dict:
    """Columns: SHOOT (code), SHOTS (e.g. 1,3,5), PRIORITY, NOTE. Codes may be product ids, item codes or EANs."""
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    ws = wb.worksheets[0]
    rows = ws.iter_rows(values_only=True)
    head = [str(x or "").strip().lower() for x in next(rows)]
    col = lambda *names: next((head.index(n) for n in names if n in head), None)   # noqa: E731
    ci, si, pi, ni = col("shoot", "code", "product code", "product id", "item code"), col("shots"), col("priority"), col("note", "notes")
    if ci is None:
        ci = 0
    idx, items = _index(s), []
    for n, r in enumerate(rows):
        raw = _cell(r, ci)
        if raw in ("", None):
            continue
        p, how = resolve(raw, idx)
        shots = [int(x) for x in re.findall(r"[1-4]", str(_cell(r, si)))] or []
        try:
            prio = int(float(_cell(r, pi) or 0)) or (1000 + n)
        except ValueError:
            prio = 1000 + n
        items.append({"code": str(raw).strip() if not isinstance(raw, float) else str(int(raw)),
                      "key": p.key if p else "", "match": how or "not in master sheet",
                      "shots": sorted(set(shots)), "priority": prio, "note": str(_cell(r, ni)).strip()})
    items.sort(key=lambda x: x["priority"])
    set_setting(s, "shoot_list", items)
    log(s, "library", f"Shoot sheet {filename}: {len(items)} products, {sum(1 for i in items if i['key'])} found in master")
    s.commit()
    return {"items": len(items), "found": sum(1 for i in items if i["key"])}


# ------------------------------------------------------------------ images
SHARP_MIN = 80


def sharpness(im: Image.Image) -> int:
    """How crisp the product's edges are (0-255): the 90th percentile of edge strength over edge pixels only,
    so plain backgrounds don't count. Sharp photos score ~150-255, blurred ones < 60. 255 = can't judge."""
    from PIL import ImageFilter
    g = im.convert("L")
    g.thumbnail((800, 800))
    if min(g.size) < 10:
        return 0
    e = g.filter(ImageFilter.FIND_EDGES).crop((3, 3, g.width - 3, g.height - 3))
    hist = e.histogram()
    edge = hist[12:]
    n = sum(edge)
    if n < max(50, e.width * e.height * 0.0005):
        return 255                                   # almost no edges: nothing to judge
    acc = 0
    for v in range(255, 11, -1):
        acc += hist[v]
        if acc >= n * 0.10:
            return v
    return 12


def photo_quality(im: Image.Image, s: Session | None = None) -> dict:
    min_px = int(get_setting(s, "min_raw_px", 1000) or 1000) if s is not None else 1000
    sh = sharpness(im)
    flags = []
    if max(im.size) < min_px:
        flags.append(f"too small ({im.size[0]}×{im.size[1]}, need {min_px}px+)")
    if sh < SHARP_MIN:
        flags.append("blurry")
    return {"sharpness": sh, "flags": flags}


def dhash(im: Image.Image) -> str:
    g = im.convert("L").resize((9, 8), Image.LANCZOS)
    px = list(g.getdata())
    bits = 0
    for r in range(8):
        for c in range(8):
            bits = (bits << 1) | (px[r * 9 + c] > px[r * 9 + c + 1])
    return f"{bits:016x}"


def _ham(a: str, b: str) -> int:
    return bin(int(a, 16) ^ int(b, 16)).count("1") if a and b else 64


def key_from_name(name: str, idx: dict[str, LibProduct]) -> LibProduct | None:
    """Exact product code in a file or folder name, as whole words only: '6110224MET_front.jpg', 'BCO64-GY 2.png',
    '76618/IMG_1.jpg'. A code merely contained inside a longer word never counts (081264FRS != 081264FRSX)."""
    best = None
    for part in re.split(r"[\\/]", name)[::-1]:
        stem = re.sub(r"\.[a-z0-9]{3,4}$", "", part, flags=re.I)
        toks = [x for x in re.split(r"[^A-Za-z0-9]+", stem) if x]
        for i in range(len(toks)):
            for j in range(i + 1, min(len(toks), i + 4) + 1):        # a code may be split by - / _ : BCO64-GY
                k = norm("".join(toks[i:j]))
                if k in idx and (best is None or len(k) > len(best[0])):
                    best = (k, idx[k])
        if best:
            return best[1]                               # the file name wins over its folder names
    return None


def match_name(name: str, idx: dict) -> tuple[LibProduct | None, str, list[str]]:
    """The matching ladder for a file name. Returns (product, how, suggestions).
    1 exact code / EAN as a whole word  2 brand article base number + colour suffix (only if exactly one fits)."""
    p = key_from_name(name, idx)
    if p:
        return p, "code in file name", []
    stem = re.sub(r"\.[a-z0-9]{3,4}$", "", name.split("/")[-1], flags=re.I)
    toks = [x for x in re.split(r"[^A-Za-z0-9]+", stem) if len(x) >= 6 and any(ch.isdigit() for ch in x)]
    for tok in toks:
        base = norm(tok)
        fits = sorted({k for k in idx if k.startswith(base) and k != base and k[len(base):].isalpha() and len(k) - len(base) <= 5})
        if len(fits) == 1:
            return idx[fits[0]], f"article number {tok} + colour {fits[0][len(base):]}", []
        if fits:
            return None, "", [idx[k].product_id or k for k in fits][:8]
    return None, "", []


def add_image(s: Session, data: bytes, name: str, source: str = "file", key: str | None = None,
              drive_id: str = "", idx=None, how: str = "") -> LibImage | None:
    try:
        im = Image.open(io.BytesIO(data))
        im.load()
    except Exception:
        return None
    if min(im.size) < 120:                               # icons, logos, bullets in catalogues
        return None
    idx = idx if idx is not None else _index(s)
    sugg = []
    web_note = ""
    if key is None:
        p, how, sugg = match_name(name, idx)
        if not p and not sugg and get_setting(s, "use_websites", True):
            p, how, web_note = match_via_website(s, name, idx, grow=False)
        key = p.key if p else ""
    elif key and not how:
        how = {"catalogue": "catalogue page caption", "website": "official website", "store": "SkyBlue store",
               "kit": "AI view (approved by you)"}.get(source, "assigned")
    h = dhash(im)
    q = photo_quality(im, s)
    q = {**q, "match": how if key else "", **({"suggest": sugg} if sugg else {}), **({"web_note": web_note} if web_note else {})}
    rel = storage.save(f"library/raw/{storage.safe(key or 'unmatched')}/{storage.safe(name)[-120:]}",
                       storage.normalise_raw(data))
    img = LibImage(key=key, source=source, src_name=name[:300], drive_id=drive_id, path=rel,
                   w=im.size[0], h=im.size[1], phash=h, meta=q)
    for other in s.scalars(select(LibImage).where(LibImage.key == key, LibImage.dup_of.is_(None))):
        if _ham(other.phash, h) <= 5:                    # same picture (even resized / re-saved)
            if img.w * img.h > other.w * other.h:        # keep the bigger one as the original
                other.dup_of = None
                s.add(img)
                s.flush()
                other.dup_of = img.id
            else:
                img.dup_of = other.id
            break
    s.add(img)
    s.flush()
    if key:
        pick_primary(s, key)
        from .planner import mark_stale
        mark_stale(s, key)                            # a new photo for this code: re-analyse before the next shoot
        if img.dup_of is None and not cutouts_on(s) and get_setting(s, "library_drive_copy", False):
            save_original_to_drive(s, img, data)
    return img


def pick_primary(s: Session, key: str, force_id: int | None = None):
    """Biggest image wins, unless you chose one or the current primary already has its cut-out."""
    imgs = list(s.scalars(select(LibImage).where(LibImage.key == key, LibImage.dup_of.is_(None))))
    if not imgs:
        return
    cur = next((i for i in imgs if i.primary), None)
    best = next((i for i in imgs if i.id == force_id), None)
    if best is None:
        usable = [i for i in imgs if i.cut_status != "skip" and i.source != "kit"] or [i for i in imgs if i.source != "kit"] or imgs
        usable = [i for i in usable if not (i.meta or {}).get("discarded")] or usable
        good = [i for i in usable if not (i.meta or {}).get("flags")] or usable
        web = ([i for i in good if i.source == "store"] or            # 1 our own store, 2 the brand's official site
               [i for i in good if i.source == "website"])
        pool = web or good
        best = cur if (cur and cur.cut_status in ("ok", "check") and not web) else max(
            pool, key=lambda i: (i.w * i.h) * (2 if (i.meta or {}).get("angle") == "front" else 1)
            * (3 if re.search(r"_0?1[_.]", i.src_name or "") else 1))   # the site's first gallery image = main view
    for i in imgs:
        i.primary = i is best
    for i in s.scalars(select(LibImage).where(LibImage.key == key, LibImage.dup_of.is_not(None))):
        i.primary = False


def add_files(s: Session, files: list[tuple[str, bytes]]) -> dict:
    """Uploaded files: images, ZIPs, catalogue PDFs, master/shoot sheets (detected by their columns)."""
    stats = {"images": 0, "catalogue_images": 0, "sheets": [], "skipped": 0}
    idx = _index(s)
    for name, data in files:
        low = name.lower()
        if low.endswith((".xlsx", ".xlsm")):
            stats["sheets"].append(add_sheet(s, data, name))
            idx = _index(s)
        elif low.endswith(".csv"):
            r = import_store_csv(s, data, name)
            stats["sheets"].append(f"{name}: SkyBlue store export, {r['products']} products ({r['new']} new)")
            idx = _index(s)
        elif low.endswith(".zip"):
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                names = [n for n in z.namelist() if not n.startswith("__MACOSX")]
                for n in names:                              # sheets / store export first, so codes are known
                    if n.lower().endswith(".csv"):
                        r = import_store_csv(s, z.read(n), n)
                        stats["sheets"].append(f"{n}: SkyBlue store export, {r['products']} products ({r['new']} new)")
                        idx = _index(s)
                    elif n.lower().endswith((".xlsx", ".xlsm")):
                        stats["sheets"].append(add_sheet(s, z.read(n), n))
                        idx = _index(s)
                for n in names:
                    if n.lower().endswith(IMG_EXT):
                        stats["images"] += bool(add_image(s, z.read(n), n, "file", idx=idx))
        elif low.endswith(".pdf"):
            stats["catalogue_images"] += add_catalogue(s, data, name, idx=focus_index(s, idx))
        elif low.endswith(IMG_EXT):
            stats["images"] += bool(add_image(s, data, name, "file", idx=idx))
        else:
            stats["skipped"] += 1
    s.commit()
    return stats


def add_sheet(s: Session, data: bytes, name: str) -> str:
    """Decide whether an .xlsx is the master sheet or the shoot sheet from its first row."""
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True)
    head = [str(x or "").strip().lower() for x in next(wb.worksheets[0].iter_rows(values_only=True), [])]
    codeish = {"code", "codes", "product code", "product codes", "product id", "sku", "ean", "barcode", "item code"}
    if "shoot" in head or ("shots" in head and len(head) <= 6) or (len([h for h in head if h]) <= 3 and codeish & set(head)
                                                                   and "item name" not in head):
        r = import_shoot(s, data, name)
        return f"{name}: shoot sheet, {r['items']} products ({r['found']} found)"
    r = import_master(s, data, name)
    return f"{name}: master sheet, {r['added']} new + {r['updated']} updated products"


# ------------------------------------------------------------------ catalogue PDF
CAPTION = re.compile(r"[|#]\s*#?\s*([A-Z0-9]{2,}[A-Z0-9/\-]*[A-Z0-9])", re.I)


def add_catalogue(s: Session, pdf: bytes, filename: str, idx=None) -> int:
    """Each product picture has its caption ('NAME | CODE') just below it. Match by position; unmatched pictures
    go to the Unmatched tray. Full-width banners and backgrounds are ignored."""
    import fitz
    idx = idx if idx is not None else _index(s)
    doc = fitz.open(stream=pdf, filetype="pdf")
    added = 0
    want = set().union(*[_variants(p.key) for p in set(idx.values())]) if idx else set()
    for pno, page in enumerate(doc, 1):
        if want and len(idx) < 400:                    # focus mode: skip pages that mention none of the codes
            flat = norm(page.get_text())
            if not any(v in flat for v in want):
                continue
        W = page.rect.width
        pics = [i for i in page.get_image_info(xrefs=True)
                if i["xref"] and (i["bbox"][2] - i["bbox"][0]) < W * 0.7 and (i["bbox"][3] - i["bbox"][1]) > 40]
        caps = []
        for b in page.get_text("blocks"):
            text = b[4]
            codes = [c for c in CAPTION.findall(text)]
            codes += [t for t in re.findall(r"\b[A-Z0-9]{3,}(?:/[A-Z0-9]{1,4})?\b", text) if norm(t) in idx]
            for c in codes:
                p = idx.get(norm(c)) or idx.get(norm(re.sub(r"-[A-Z0-9]+$", "", c)))   # '#TRV20/BK-A037'
                if not p and "/" in c:
                    p = resolve(c, idx)[0]                     # PIP25/RD in the catalogue = PPIP25/RD in the sheet
                if p:
                    caps.append((b[:4], p))
                    break
        used = set()
        for (x0, y0, x1, y1), p in caps:
            best, gap = None, 1e9
            for n, im in enumerate(pics):
                bx0, by0, bx1, by1 = im["bbox"]
                overlap = min(x1, bx1) - max(x0, bx0)
                g = y0 - by1                                   # caption top minus picture bottom
                if overlap > 10 and -15 <= g < 120 and g < gap and n not in used:
                    best, gap = n, g
            if best is None:
                continue
            used.add(best)
            pix = fitz.Pixmap(doc, pics[best]["xref"])
            if pix.n - pix.alpha >= 4:
                pix = fitz.Pixmap(fitz.csRGB, pix)
            if add_image(s, pix.tobytes("png"), f"{filename} p{pno} {p.product_id or p.key}.png", "catalogue",
                         key=p.key, idx=idx):
                added += 1
        # pictures on a page with product codes that could not be placed: Unmatched tray, with the page's codes as hints
        if caps:
            hint = ", ".join(dict.fromkeys(p.product_id or p.key for _, p in caps))
            for n, im in enumerate(pics):
                if n in used or im["width"] < 200 or im["height"] < 150:
                    continue
                pix = fitz.Pixmap(doc, im["xref"])
                if pix.n - pix.alpha >= 4:
                    pix = fitz.Pixmap(fitz.csRGB, pix)
                add_image(s, pix.tobytes("png"), f"{filename} p{pno} (codes on page: {hint}) #{n}.png", "catalogue",
                          key="", idx=idx)
    log(s, "library", f"Catalogue {filename}: {added} product pictures matched")
    return added


# ------------------------------------------------------------------ Drive
def scan_drive(s: Session, link: str, reread: bool = False) -> dict:
    """Scan a Drive folder (or the whole Shared drive): sheets, PDFs and images. Final output / Cutouts library skipped."""
    from .connectors import google
    svc, root = google.drive(), google.folder_id(link)
    known = {i.drive_id for i in s.scalars(select(LibImage).where(LibImage.drive_id != ""))}
    files, stack = [], [(root, "")]
    while stack:
        cur, prefix = stack.pop()
        token = None
        while True:
            r = svc.files().list(q=f"'{cur}' in parents and trashed=false", pageToken=token, pageSize=200,
                                 fields="nextPageToken, files(id,name,mimeType,md5Checksum,modifiedTime)", supportsAllDrives=True,
                                 includeItemsFromAllDrives=True, corpora="allDrives").execute()
            for f in r.get("files", []):
                if f["mimeType"] == "application/vnd.google-apps.folder":
                    if f["name"].strip().lower() == "cutouts library":
                        set_setting(s, "cutouts_drive_folder", f["id"])
                    if f["name"].strip().lower() == "product library":
                        set_setting(s, "library_drive_folder", f["id"])
                    if f["name"].strip().lower() not in SKIP_FOLDERS:
                        stack.append((f["id"], f"{prefix}{f['name']}/"))
                else:
                    files.append({**f, "path": prefix + f["name"]})
            token = r.get("nextPageToken")
            if not token:
                break
    sheets = [f for f in files if f["name"].lower().endswith((".xlsx", ".xlsm"))
              or f["mimeType"] == "application/vnd.google-apps.spreadsheet"]
    stats = {"sheets": [], "images": 0, "catalogue_images": 0, "already": 0}
    # sheets first (master before shoot, so codes can be resolved)
    loaded = []
    seen = dict(get_setting(s, "sheet_versions", {}) or {})
    for f in sheets:
        ver = f.get("md5Checksum") or f.get("modifiedTime") or ""
        if ver and seen.get(f["id"]) == ver:            # unchanged since the last scan: skip
            continue
        seen[f["id"]] = ver
        if f["mimeType"] == "application/vnd.google-apps.spreadsheet":
            data = svc.files().export(fileId=f["id"], mimeType=(
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")).execute()
        else:
            data = google.download(f["id"])
        loaded.append((f["name"], data))
    loaded.sort(key=lambda x: 0 if _is_master(x[1]) else 1)
    for name, data in loaded:
        stats["sheets"].append(add_sheet(s, data, name))
    set_setting(s, "sheet_versions", seen)
    s.commit()
    idx = focus_index(s)
    focused = len(idx) < len(_index(s))
    stats["skipped_not_in_sheet"] = 0
    for f in files:
        low = f["name"].lower()
        if f["id"] in known and not (low.endswith(".pdf") and (loaded or reread)):
            stats["already"] += 1
            continue
        if low.endswith(".pdf"):                       # catalogues are re-read when the sheet changed (new codes)
            stats["catalogue_images"] += add_catalogue(s, google.download(f["id"]), f["name"], idx=idx)
            if f["id"] in known:
                s.commit()
                continue
            s.add(LibImage(key="", source="marker", drive_id=f["id"], cut_status="skip", src_name=f["name"]))
        elif f["mimeType"].startswith("image/") or low.endswith(IMG_EXT):
            p = match_name(f["path"], idx)[0]
            if focused and not p:                      # not a shoot-sheet product: don't even download it
                stats["skipped_not_in_sheet"] += 1
                continue
            if add_image(s, google.download(f["id"]), f["path"], "drive", key=None, drive_id=f["id"], idx=idx):
                stats["images"] += 1
        s.commit()
    set_setting(s, "library_drive_link", link)
    from datetime import datetime as _dt, timezone as _tz
    set_setting(s, "library_last_scan", _dt.now(_tz.utc).isoformat())
    log(s, "library", f"Drive scan: {stats['images']} photos, {stats['catalogue_images']} catalogue pictures, "
                      f"{len(stats['sheets'])} sheets")
    s.commit()
    return stats


def _is_master(data: bytes) -> bool:
    import openpyxl
    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True)
        head = [str(x or "").strip().lower() for x in next(wb.worksheets[0].iter_rows(values_only=True), [])]
        return "shoot" not in head
    except Exception:
        return False


# ------------------------------------------------------------------ cut-outs
def save_cutout(s: Session, img: LibImage, png: bytes) -> LibImage:
    """PNG with transparency from the browser. Flag weak results for a person to check."""
    im = Image.open(io.BytesIO(png)).convert("RGBA")
    a = im.split()[-1]
    hist = a.histogram()
    total = im.size[0] * im.size[1]
    solid = sum(hist[200:]) / total
    soft = sum(hist[20:200]) / total
    bbox = a.point(lambda v: 255 if v > 20 else 0).getbbox()
    notes = []
    if solid < 0.03:
        notes.append("almost nothing kept")
    if soft > 0.08:
        notes.append("soft or see-through edges")
    if bbox and (bbox[0] <= 1 or bbox[1] <= 1 or bbox[2] >= im.size[0] - 1 or bbox[3] >= im.size[1] - 1):
        notes.append("product touches the photo edge, may be cropped")
    if max(img.w, img.h) < LOW_RES:
        notes.append(f"low resolution ({img.w}×{img.h})")
    if bbox:
        im = im.crop(bbox)
    out = io.BytesIO()
    im.save(out, "PNG", optimize=True)
    data = out.getvalue()
    img.cut_path = storage.save(f"library/cutouts/{storage.safe(img.key or 'unmatched')}/{img.id}.png", data)
    img.cut_status = "check" if notes else "ok"
    img.cut_note = "; ".join(notes)
    folder = get_setting(s, "cutouts_drive_folder", "")
    if folder and img.key:
        try:
            from .connectors import google
            sub = google.ensure_subfolder(folder, img.key)
            google.upload(sub, f"{img.key}_{img.id}.png", data, "image/png")
        except Exception as e:                            # keep the local copy; report the Drive problem
            img.cut_note = (img.cut_note + "; " if img.cut_note else "") + f"Drive copy failed: {str(e)[:120]}"
    return img


def cutouts_on(s: Session) -> bool:
    """The cut-out + composite engine is retired: every product keeps its original photos and goes through the
    one analysis + generation path. Kept as a function (not inlined to True/False at each call site) only so the
    handful of callers that still branch on it don't need to change."""
    return False


def pending(s: Session, limit: int = 50) -> list[LibImage]:
    """Primary images of matched products that still need a cut-out (shoot-list products first)."""
    if not cutouts_on(s):
        return []
    order = {i["key"]: n for n, i in enumerate(get_setting(s, "shoot_list", []) or []) if i.get("key")}
    rows = list(s.scalars(select(LibImage).where(LibImage.primary == True, LibImage.cut_status == "pending",  # noqa: E712
                                                 LibImage.key != "", LibImage.dup_of.is_(None))))
    rows.sort(key=lambda i: (order.get(i.key, 10_000), i.id))
    return rows[:limit]


# ------------------------------------------------------------------ report
def _kit_from(imgs: list) -> dict:
    """kit_status() worked out from images already loaded (no query per row)."""
    imgs = [i for i in imgs if i.dup_of is None and i.cut_status != "skip"]
    real = {(i.meta or {}).get("angle") for i in imgs if i.source != "kit"}
    kit = [i for i in imgs if i.source == "kit"]
    have = real | {(i.meta or {}).get("angle") for i in kit if (i.meta or {}).get("kit") == "approved"}
    return {"missing": [a for a in KIT_ANGLES if a not in have],
            "pending": [i.id for i in kit if (i.meta or {}).get("kit") == "pending"],
            "real_angles": sorted(a for a in real if a)}


def report(s: Session) -> dict:
    imgs = list(s.scalars(select(LibImage).where(LibImage.source != "marker")))
    by = {}
    for i in imgs:
        by.setdefault(i.key, []).append(i)
    shoot = get_setting(s, "shoot_list", []) or []
    shoot_by = {}
    for i in shoot:
        if i.get("key"):
            shoot_by.setdefault(i["key"], i)
    cut = cutouts_on(s)
    keys = [i["key"] for i in shoot if i.get("key")] + sorted(k for k in by if k and k not in shoot_by)
    # only the products shown (not the whole master sheet, which can be thousands of rows with their JSON)
    prods = {}
    kl = list(dict.fromkeys(keys))
    for n in range(0, len(kl), 500):
        for p in s.scalars(select(LibProduct).where(LibProduct.key.in_(kl[n:n + 500]))):
            prods[p.key] = p
    total_products = s.scalar(select(func.count()).select_from(LibProduct)) or 0
    rows = []
    for item in shoot:
        if not item.get("key"):
            rows.append({"code": item["code"], "key": "", "name": "", "brand": "", "in_shoot": True,
                         "status": "not_in_master", "images": 0, "dups": 0, "primary": None,
                         "notes": "Code not found in the master sheet", "shots": item.get("shots", []),
                         "note": item.get("note", ""), "priority": item.get("priority")})
    for k in dict.fromkeys(keys):
        p, lst = prods.get(k), by.get(k, [])
        live = [i for i in lst if i.dup_of is None]
        prim = next((i for i in live if i.primary), None)
        sh = shoot_by.get(k)
        if not live:
            status, notes = "needs_photo", "No photo found: add one to Raw input named with the product id"
        elif not cut and prim and prim.cut_status != "skip" and (prim.meta or {}).get("flags") and not (prim.meta or {}).get("override"):
            status, notes = "ready", "Usable, but photo " + " and ".join(prim.meta["flags"]) + " (a better one would help)"
        elif not cut and prim and prim.cut_status != "skip":
            status, notes = "ready", ""
        elif prim and prim.cut_status == "ok":
            status, notes = "ready", ""
        elif prim and prim.cut_status == "check":
            status, notes = "check", prim.cut_note
        elif prim and prim.cut_status == "skip":
            status, notes = "skipped", "Skipped by you"
        else:
            status, notes = "cutting", "Waiting for cut-out (keep the Library page open)"
        if cut and prim and max(prim.w, prim.h) < LOW_RES and "low resolution" not in notes:
            notes = (notes + "; " if notes else "") + f"low resolution ({prim.w}×{prim.h})"
        mem = ((p.data or {}).get("memory") if p else None) or {}
        rows.append({"code": (p.product_id or k) if p else k, "key": k, "name": p.name if p else "",
                     "brand": p.brand if p else "", "category": p.category if p else "", "in_shoot": bool(sh),
                     "status": status, "images": len(live), "dups": len(lst) - len(live),
                     "primary": _img(prim) if prim else None, "notes": notes,
                     "shots": (sh or {}).get("shots", []), "note": (sh or {}).get("note", ""),
                     "priority": (sh or {}).get("priority"), "match": (sh or {}).get("match", ""),
                     "all": [_img(i) for i in live if not (i.meta or {}).get("discarded")],
                     "discarded": [_img(i) for i in live if (i.meta or {}).get("discarded")], "memory": mem,
                     "plan": ((p.data or {}).get("plan") if p else None),
                     "kit": _kit_from(lst) if live else {"missing": [], "pending": [], "real_angles": []}})
    unmatched = [_img(i) for i in by.get("", []) if i.dup_of is None]
    counts = {}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    return {"rows": rows, "unmatched": unmatched, "counts": counts, "products": total_products,
            "images": len([i for i in imgs if i.dup_of is None]), "shoot": len(shoot), "cutouts": cut}


def refs_with_angles(s: Session, key: str, limit: int = 4) -> list[dict]:
    live = [i for i in s.scalars(select(LibImage).where(LibImage.key == key, LibImage.dup_of.is_(None),
                                                         LibImage.cut_status != "skip"))
            if (i.meta or {}).get("kit") in (None, "approved") and not (i.meta or {}).get("discarded")]
    if any(i.source not in ("catalogue", "kit") for i in live):   # real photos of this exact code exist:
        live = [i for i in live if i.source != "catalogue"]         # never mix in catalogue pictures
    live.sort(key=lambda i: ({"store": 0, "website": 1}.get(i.source, 2), not i.primary, i.source == "kit", bool((i.meta or {}).get("flags")),
                             -(i.w * i.h)))
    from .connectors.mirror import restore
    live = [i for i in live if restore(i.path)]          # photo lost in a redeploy and not in Drive: skip it
    return [{"path": i.path, "angle": (i.meta or {}).get("angle", ""), "id": i.id} for i in live[:limit]]


KIT_ANGLES = ("angle", "side")


def kit_status(s: Session, key: str) -> dict:
    imgs = [i for i in s.scalars(select(LibImage).where(LibImage.key == key, LibImage.dup_of.is_(None),
                                                         LibImage.cut_status != "skip"))]
    real = {(i.meta or {}).get("angle") for i in imgs if i.source != "kit"}
    kit = [i for i in imgs if i.source == "kit"]
    have = real | {(i.meta or {}).get("angle") for i in kit if (i.meta or {}).get("kit") == "approved"}
    return {"missing": [a for a in KIT_ANGLES if a not in have],
            "pending": [i.id for i in kit if (i.meta or {}).get("kit") == "pending"],
            "real_angles": sorted(a for a in real if a)}


def build_kit(s: Session, key: str, prov, model: str, size: str = "1K") -> dict:
    """Make the missing reference angles (45°, side) from the real photos; each waits for a person's approval."""
    from . import engine
    st = kit_status(s, key)
    todo = [a for a in st["missing"] if a not in {(s.get(LibImage, i).meta or {}).get("angle") for i in st["pending"]}]
    if not todo:
        return {"made": 0, "cost": 0.0}
    refs = refs_with_angles(s, key, 4)
    if not refs:
        raise ValueError("No photo for this product")
    p = s.scalar(select(LibProduct).where(LibProduct.key == key))
    from .dataset import memory_block
    mem = ((p.data or {}).get("memory") or {}) if p else {}
    facts = memory_block(mem).split("\n", 1)[-1].replace("\n", "; ") if mem.get("facts") else ""
    main = storage.read(refs[0]["path"])
    extra = [storage.read(r["path"]) for r in refs[1:3]]
    made, cost = 0, 0.0
    from . import config
    for a in todo:
        data = prov.generate(engine.kit_prompt(a, facts), main, model, size, refs=extra)
        im = Image.open(io.BytesIO(data))
        rel = storage.save(f"library/kit/{storage.safe(key)}/{a}-{len(st['pending']) + made + 1}.png", data)
        s.add(LibImage(key=key, source="kit", src_name=f"AI {a} view", path=rel, w=im.width, h=im.height,
                       phash=dhash(im), meta={"angle": a, "kit": "pending"}, cut_status="pending"))
        made += 1
        cost += config.image_cost(model, size)
    s.commit()
    return {"made": made, "cost": cost}


MEMORY_SCHEMA = {
    "summary": "one sentence: what the product is",
    "text": ["every piece of printed text / logo exactly as written, e.g. 'TROIKA'"],
    "colours": ["main colours as names + hex"],
    "shape": "shape and proportions, e.g. slim hexagonal pen, length about 10x width",
    "parts": ["visible parts with counts, e.g. 1 metal clip, silver tip, stylus cap"],
    "material": "materials and finish (matte, glossy, brushed metal, fabric...)",
    "size": "real size if known or estimable, e.g. about 10 cm long",
    "must_keep": ["the details an image generator must never change"],
    "watch": ["details image generators often get wrong for this product"],
    "angles": ["for EACH photo in order, one of: front | side | angle | top | back | detail | packaging | in_use"],
    "has_brand_mark": "true if any brand name/logo is visible on the product itself, else false",
}


def study_product(s: Session, key: str, prov) -> dict:
    """Study all photos of one product once; store the memory (facts + angle of every photo)."""
    p = s.scalar(select(LibProduct).where(LibProduct.key == key))
    if not p:
        raise ValueError("Unknown product")
    refs = refs_with_angles(s, key, 4)
    if not refs:
        raise ValueError("No photos for this product")
    imgs = [storage.read(r["path"]) for r in refs]
    model = text_gate(s, get_setting(s, "model_planner", ""))
    facts = prov.study(imgs, {"name": p.name, "brand": p.brand, "category": p.category, "code": p.product_id,
                              "schema": MEMORY_SCHEMA, "model": model})
    angles = facts.pop("angles", []) or []
    for r, a in zip(refs, angles):
        img = s.get(LibImage, r["id"])
        if img:
            img.meta = {**(img.meta or {}), "angle": str(a).lower().strip()}
    old = (p.data or {}).get("memory") or {}
    watch = list(dict.fromkeys((old.get("facts") or {}).get("watch", []) + (facts.get("watch") or [])))[:8]
    facts["watch"] = watch
    mem = {"facts": facts, "approved": False, "auto": True, "photos": len(refs)}
    p.data = {**(p.data or {}), "memory": mem}
    pick_primary(s, key)
    import json
    storage.save(f"memory/{storage.safe(p.product_id or key)}.json", json.dumps(mem, ensure_ascii=False, indent=1).encode())
    s.commit()
    return mem


def learn_from_fail(s: Session, key: str, reasons: list[str]):
    """A QC fail becomes a 'watch out' note in the product memory, so the next run avoids it."""
    p = s.scalar(select(LibProduct).where(LibProduct.key == key))
    if not p or not reasons:
        return
    mem = dict((p.data or {}).get("memory") or {})
    facts = dict(mem.get("facts") or {})
    facts["watch"] = list(dict.fromkeys((facts.get("watch") or []) + [r[:140] for r in reasons]))[-8:]
    mem["facts"] = facts
    p.data = {**(p.data or {}), "memory": mem}


def refs_for(s: Session, key: str, limit: int = 3) -> list[str]:
    """Best photos of one product (primary first, then the largest others) to give the AI several angles."""
    live = [i for i in s.scalars(select(LibImage).where(LibImage.key == key, LibImage.dup_of.is_(None),
                                                         LibImage.cut_status != "skip"))]
    live.sort(key=lambda i: (not i.primary, -(i.w * i.h)))
    return [i.path for i in live[:limit]]


def save_original_to_drive(s: Session, img: LibImage, data: bytes):
    """Keep the untouched original in Drive, grouped by product code: <Product library>/<code>/<code>_<n>.<ext>."""
    folder = get_setting(s, "library_drive_folder", "") or get_setting(s, "cutouts_drive_folder", "")
    if not folder or not img.key or img.dup_of:
        return
    try:
        from .connectors import google
        p = s.scalar(select(LibProduct).where(LibProduct.key == img.key))
        code = storage.safe((p.product_id if p else img.key) or img.key)
        sub = google.ensure_subfolder(folder, code)
        ext = (re.search(r"\.(jpe?g|png|webp)$", img.src_name, re.I) or [None, "png"])[1].lower()
        name = f"{code}_{img.id}.{ext}"
        svc = google.drive()
        q = f"'{sub}' in parents and name='{name}' and trashed=false"
        if not svc.files().list(q=q, fields="files(id)", supportsAllDrives=True, includeItemsFromAllDrives=True).execute().get("files"):
            google.upload(sub, name, data, "image/png" if ext == "png" else f"image/{'jpeg' if ext.startswith('jp') else ext}")
    except Exception as e:
        img.cut_note = f"Drive copy failed: {str(e)[:120]}"


def _img(i: LibImage) -> dict:
    return {"id": i.id, "src": f"/files/{i.path}", "cut": f"/files/{i.cut_path}" if i.cut_path else "",
            "w": i.w, "h": i.h, "status": i.cut_status, "note": i.cut_note, "name": i.src_name,
            "source": i.source, "primary": i.primary, "angle": (i.meta or {}).get("angle", ""),
            "flags": (i.meta or {}).get("flags", []), "sharpness": (i.meta or {}).get("sharpness"),
            "kit": (i.meta or {}).get("kit", ""), "discarded": (i.meta or {}).get("discarded"),
            "match": (i.meta or {}).get("match", ""), "suggest": (i.meta or {}).get("suggest", []),
            "web": (i.meta or {}).get("web_url", ""), "web_note": (i.meta or {}).get("web_note", "")}


def report_csv(s: Session) -> str:
    import csv
    r = report(s)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Code", "Name", "Brand", "In shoot sheet", "Status", "Images", "Duplicates dropped",
                "Primary size", "Shots", "Note", "Issues"])
    for x in r["rows"]:
        pr = x["primary"]
        w.writerow([x["code"], x["name"], x["brand"], "yes" if x["in_shoot"] else "", x["status"], x["images"],
                    x["dups"], f"{pr['w']}x{pr['h']}" if pr else "", ",".join(map(str, x["shots"])) or "default",
                    x["note"], x["notes"]])
    w.writerow([])
    w.writerow([f"Unmatched images: {len(r['unmatched'])}"])
    for u in r["unmatched"]:
        w.writerow(["", u["name"]])
    return buf.getvalue()


def assign(s: Session, image_id: int, code: str) -> str:
    img = s.get(LibImage, image_id)
    p, how = resolve(code, _index(s))
    if not img or not p:
        raise ValueError("Code not found in the master sheet")
    img.key = p.key
    img.meta = {**(img.meta or {}), "by_hand": True, "match": "assigned by you"}
    pick_primary(s, p.key)
    if not cutouts_on(s):
        try:
            save_original_to_drive(s, img, storage.read(img.path))
        except Exception:
            pass
    s.commit()
    return p.key


def adopt_product(s: Session, p, photos: list[tuple[str, bytes]] | None = None) -> str:
    """One path for every product. A studio product that did not come from the Library queue (an uploaded file, a
    Drive folder, a sheet row, a link) is filed in the Library under its code, so it gets the same clustering,
    analysis and checklist gate as everything else. Returns its Library key.

    The code is matched exactly (product id, item code or EAN); a code the Library does not know gets its own entry,
    so a product outside the master sheet is never stuck. `photos` = every file found for this code (all angles)."""
    d = p.data or {}
    key = d.get("lib_key") or ""
    lp = s.scalar(select(LibProduct).where(LibProduct.key == key)) if key else None
    if lp is None:
        k = norm(p.code)
        lp = _index(s).get(k)
        if lp is None:
            from .dataset import library as _rows
            brand = ((_rows(s, "brands").get(p.brand_id) or {}).get("brand_name") or "") if p.brand_id else ""
            lp = LibProduct(key=k[:80], product_id=p.code[:80], name=(p.name or p.code)[:300],
                            brand=(brand or (p.brand_id if p.brand_id not in ("", "_default") else ""))[:80],
                            category=str(d.get("category") or "")[:80], data={"created_from": "studio input"})
            s.add(lp)
            s.flush()
    key = lp.key
    idx = {key: lp}
    for name, data in photos or []:
        add_image(s, data, name, "file", key=key, idx=idx, how="filed with its product code")
    has_photo = s.scalar(select(LibImage.id).where(LibImage.key == key, LibImage.dup_of.is_(None))) is not None
    if not has_photo and p.raw_path:
        try:
            add_image(s, storage.read(p.raw_path), f"{p.code}.jpg", "file", key=key, idx=idx, how="filed with its product code")
        except Exception as e:
            print(f"[library] could not file the photo of {p.code}: {e}")
    p.data = {**(p.data or {}), "lib_key": key, "v2": True}
    s.commit()
    return key


def clear(s: Session):
    s.execute(delete(LibImage))
    s.commit()


def recheck_matches(s: Session) -> dict:
    """One-time clean-up after exact matching: photos whose file name does not hold their product's exact code go
    back to Unmatched, and those products are studied again from the right photos only."""
    idx = _index(s)
    moved, touched = 0, set()
    for img in s.scalars(select(LibImage).where(LibImage.key != "", LibImage.source.in_(("drive", "file")))):
        if (img.meta or {}).get("by_hand"):
            continue
        name = img.src_name or img.path
        p = key_from_name(name, idx)
        if p is None and img.key not in norm(name):      # no code in the name at all: assigned by hand, keep it
            continue
        if p is None or p.key != img.key:
            touched.add(img.key)
            img.meta = {**(img.meta or {}), "was": img.key}
            img.key, img.primary = (p.key if p else ""), False
            if p:
                touched.add(p.key)
            moved += 1
    for key in touched:
        lp = s.scalar(select(LibProduct).where(LibProduct.key == key))
        if lp is not None:
            d = dict(lp.data or {})
            d.pop("memory", None)                         # re-learn the product from its correct photos
            lp.data = d
        imgs = list(s.scalars(select(LibImage).where(LibImage.key == key, LibImage.dup_of.is_(None))))
        if imgs and not any(i.primary for i in imgs):
            max(imgs, key=lambda i: i.w * i.h).primary = True
    log(s, "library", f"Exact-code re-check: {moved} photos re-filed, {len(touched)} products will be re-studied")
    s.commit()
    return {"moved": moved, "products": len(touched)}


def _brands_for_path(s: Session, name: str) -> list[str]:
    """Brands whose name / detect words appear in the file's folder path (e.g. 'Milan Raw Data'); else every brand."""
    from .brands import brand_rows
    low = (name or "").lower()
    hits, all_ = [], []
    for k, r in brand_rows(s).items():
        if k.startswith("_"):
            continue
        d = r.data or {}
        all_.append(k)
        words = [w.strip().lower() for w in str(d.get("detect_keywords", "")).split("|") if w.strip()]
        words += [str(d.get("brand_name") or k).lower()]
        if any(w and re.search(rf"(^|[^a-z]){re.escape(w)}([^a-z]|$)", low) for w in words):
            hits.append(k)
    return hits or all_


def _path_names_brand(s: Session, name: str) -> bool:
    from .brands import brand_rows
    return len(_brands_for_path(s, name)) < len([k for k in brand_rows(s) if not k.startswith("_")])


def match_via_website(s: Session, name: str, idx: dict, grow: bool = False) -> tuple[LibProduct | None, str, str]:
    """A file named with the BRAND's own reference (e.g. Milan '16529004_07.jpg'): find that reference on the brand's
    official site (index), read the EAN printed on that page, and match the EAN to the master sheet.
    Returns (product, how, note)."""
    stem = re.sub(r"\.[a-z0-9]{3,4}$", "", name.split("/")[-1], flags=re.I)
    toks = [norm(x) for x in re.split(r"[^A-Za-z0-9]+", stem) if len(x) >= 5 and any(ch.isdigit() for ch in x)]
    if not toks:
        return None, "", ""
    note = ""
    grow = grow and _path_names_brand(s, name)          # only read a site when the folder tells us the brand
    for bkey in _brands_for_path(s, name):
        for attempt in range(40 if grow else 1):
            wi = get_setting(s, f"webindex:{bkey}", {}) or {}
            for u, f in (wi.get("pages") or {}).items():
                refs = set(f.get("r") or [])
                if not any(t in refs for t in toks):
                    continue
                for e in f.get("e") or []:
                    p = idx.get(norm(e))
                    if p:
                        return p, f"brand website: ref {toks[0]} → EAN {e}", ""
                note = f"On the {bkey} website as ref {toks[0]}, but its EAN {', '.join(f.get('e') or ['(none)'])} is not in your master sheet"
                return None, "", note
            urls = wi.get("urls") or []
            if not grow or (urls and wi.get("done", 0) >= len(urls)):
                break
            before = (len(urls), wi.get("done", 0))
            try:
                r = web_index(s, bkey, budget=150)
            except Exception:
                break
            if (r["pages"], r["indexed"]) == before or not r["pages"]:
                break
    return None, "", note


def rematch_unmatched(s: Session, grow: bool = True) -> dict:
    """Run the matching ladder again over every unmatched photo (after a new sheet or a smarter ladder), including
    the brand-website bridge (brand reference -> official page -> EAN -> master sheet)."""
    idx = _index(s)
    matched = suggested = 0
    use_web = get_setting(s, "use_websites", True)
    for img in s.scalars(select(LibImage).where(LibImage.key == "", LibImage.source.in_(("drive", "file")),
                                                LibImage.dup_of.is_(None))):
        p, how, sugg = match_name(img.src_name or img.path, idx)
        if not p and use_web:
            p, how, note = match_via_website(s, img.src_name or img.path, idx, grow=grow)
            if note:
                img.meta = {**(img.meta or {}), "web_note": note}
        if p:
            img.key, img.meta = p.key, {**(img.meta or {}), "match": how}
            pick_primary(s, p.key)
            matched += 1
        elif sugg:
            img.meta = {**(img.meta or {}), "suggest": sugg}
            suggested += 1
    log(s, "library", f"Re-match: {matched} unmatched photos filed, {suggested} with suggestions")
    s.commit()
    return {"matched": matched, "suggested": suggested}


# ------------------------------------------------------------------ official brand websites
def _brand_of(s: Session, lp: LibProduct) -> tuple[str, dict]:
    from .brands import brand_key_for, brand_rows
    rows = brand_rows(s)
    k = brand_key_for(lp, rows)
    return k, ((rows[k].data or {}) if k in rows else {})


def web_index(s: Session, brand_key: str, budget: int = 250, stop=None) -> dict:
    from .brands import brand_rows
    from .connectors import website
    row = brand_rows(s).get(brand_key)
    site = ((row.data or {}).get("website") or "").strip() if row else ""
    if not site:
        raise ValueError("Add the brand's website on its Brands page first")
    if not site.startswith("http"):
        site = "https://" + site
    from urllib.parse import urlparse as _up
    site = f"https://{_up(site).netloc}"              # just the domain: a pasted link may carry ?srsltid=... tracking
    idx = website.crawl(site, get_setting(s, f"webindex:{brand_key}", {}) or {}, (row.data or {}).get("web_locale", ""),
                        budget=budget, stop=stop)
    set_setting(s, f"webindex:{brand_key}", idx)
    s.commit()
    return {"pages": len(idx.get("urls") or []), "indexed": idx.get("done", 0),
            "products_found": sum(1 for f in (idx.get("pages") or {}).values() if f.get("r") or f.get("e"))}


def web_fetch(s: Session, key: str) -> dict:
    """Find this exact product on its brand's official site, verify it, and add its photos to the cluster."""
    from .connectors import website
    lp = s.scalar(select(LibProduct).where(LibProduct.key == key))
    if lp is None:
        raise ValueError("Unknown product")
    bkey, b = _brand_of(s, lp)
    codes = [c for c in [lp.product_id, lp.item_code] + list(((lp.data or {}).get("skus") or [])) if c]
    idx = get_setting(s, f"webindex:{bkey}", {}) or {}
    url = website.lookup(idx, lp.ean, [lp.product_id])
    import time as _t
    deadline = _t.time() + 15 * 60
    while not url and b.get("website") and _t.time() < deadline:      # index not complete yet: keep reading the site
        urls = idx.get("urls") or []
        if urls and idx.get("done", 0) >= len(urls):
            break
        before = (len(urls), idx.get("done", 0))
        r = web_index(s, bkey, budget=150)
        idx = get_setting(s, f"webindex:{bkey}", {}) or {}
        url = website.lookup(idx, lp.ean, [lp.product_id])
        if (r["pages"], r["indexed"]) == before or not r["pages"]:
            break
    facts = None
    if not url and b.get("web_search"):
        for cand in website.search_candidates(b["web_search"], lp.product_id or lp.ean)[:8]:
            try:
                facts = website.fetch_product(cand, lp.ean, [lp.product_id])
                break
            except Exception:
                continue
    if not url and not facts:
        n = idx.get("done", 0)
        raise ValueError(f"Not found on {b.get('website') or 'the brand website'} (index has {n} pages; build or finish "
                         "the website index on the Brands page)" if b.get("website") else "No website set for this brand")
    facts = facts or website.fetch_product(url, lp.ean, [lp.product_id])
    have = {(i.meta or {}).get("web_url") for i in s.scalars(select(LibImage).where(LibImage.key == key))}
    added = 0
    for u in facts["images"]:
        if u in have:
            continue
        try:
            data = website.download(u)
        except Exception:
            continue
        name = f"web/{bkey}/{u.split('/')[-1].split('?')[0]}"
        img = add_image(s, data, name, "website", key=key, how=f"official website ({facts['verified_by']} on page)")
        if img is not None:
            img.meta = {**(img.meta or {}), "web_url": u}
            added += 1
    lp.data = {**(lp.data or {}), "web": {k: facts[k] for k in ("url", "title", "description", "dimensions", "verified_by")}}
    log(s, "library", f"{lp.product_id or key}: {added} photo(s) from {facts['url']} (verified by {facts['verified_by']})")
    s.commit()
    return {"url": facts["url"], "added": added, "verified_by": facts["verified_by"]}


def reset_brand(s: Session, brand_key: str) -> dict:
    """Remove a brand's photos, catalogue pictures, analyses and unfinished queue items. Master-sheet rows stay.
    Drive files are remembered as 'removed' so the next Drive scan does not bring them back."""
    from .brands import brand_rows, products_of
    from .db import Product
    rows = brand_rows(s)
    if brand_key not in rows:
        raise ValueError("Unknown brand")
    keys = {p.key for p in products_of(s, brand_key)}
    label = re.sub(r"[^a-z0-9]", "", str((rows[brand_key].data or {}).get("brand_name") or brand_key).lower())
    removed = 0
    for img in list(s.scalars(select(LibImage).where(LibImage.source != "marker"))):
        mine = img.key in keys or (not img.key and label and label in re.sub(r"[^a-z0-9]", "", (img.src_name or "").lower()))
        if not mine:
            continue
        if img.drive_id:
            s.add(LibImage(key="", source="marker", drive_id=img.drive_id, cut_status="skip", src_name=img.src_name))
        s.delete(img)
        removed += 1
    for lp in s.scalars(select(LibProduct).where(LibProduct.key.in_(keys))) if keys else []:
        lp.data = {k: v for k, v in (lp.data or {}).items() if k not in ("plan", "memory", "web", "ai_description")}
    dropped = 0
    for p in list(s.scalars(select(Product))):
        if (p.data or {}).get("lib_key") in keys and p.stage not in ("saved", "gen"):
            s.delete(p)
            dropped += 1
    log(s, "library", f"Brand reset {brand_key}: {removed} photos, {dropped} queue items removed; master rows kept")
    s.commit()
    return {"photos": removed, "queue_items": dropped, "products_kept": len(keys)}



def store_fetch(s: Session, key: str) -> dict:
    """Our own SkyBlue store first: the product's live images become source photos (source 'store')."""
    from .connectors import shopify, website
    lp = s.scalar(select(LibProduct).where(LibProduct.key == key))
    if lp is None:
        raise ValueError("Unknown product")
    skus = [c for c in list((lp.data or {}).get("skus") or []) + [lp.product_id, lp.item_code] if c]
    exported = list((lp.data or {}).get("store_images") or [])
    if exported:                                       # from the store export: no API call needed
        hit = {"id": "", "title": ((lp.data or {}).get("store") or {}).get("title", ""), "description": "", "url": "",
               "images": exported, "matched_by": "store export"}
    else:
        hit = shopify.store_product(lp.ean or "", skus) if shopify.configured() else None
    if not hit:
        raise ValueError("Not on the SkyBlue store (no product with this barcode / SKU)")
    have = {(i.meta or {}).get("web_url") for i in s.scalars(select(LibImage).where(LibImage.key == key))}
    added = 0
    for u in hit["images"]:
        if u in have:
            continue
        try:
            data = website.download(u)
        except Exception:
            continue
        img = add_image(s, data, f"store/{u.split('/')[-1].split('?')[0]}", "store", key=key,
                        how=f"SkyBlue store ({hit['matched_by']})")
        if img is not None:
            img.meta = {**(img.meta or {}), "web_url": u}
            added += 1
    lp.data = {**(lp.data or {}), "store": {k: hit[k] for k in ("id", "title", "url", "matched_by")},
               "store_description": re.sub(r"<[^>]+>", " ", hit.get("description") or "")[:1500]}
    log(s, "library", f"{lp.product_id or key}: {added} photo(s) from the SkyBlue store ({hit['matched_by']})")
    s.commit()
    return {"added": added, "matched_by": hit["matched_by"], "images": len(hit["images"])}


def sync_master_link(s: Session, link: str | None = None, force: bool = False) -> str:
    """The company master sheet connected by its Google Sheets (or Drive .xlsx) link: re-read when it changes.
    Only identifying columns are stored (codes, EAN, name, short name, HSN, SKUs); cost / price / stock never are."""
    from .connectors import google
    link = (link or get_setting(s, "master_sheet_link", "") or "").strip()
    if not link:
        raise ValueError("No master sheet link set")
    fid = google.sheet_id(link) if "/spreadsheets/" in link else google.folder_id(link.replace("/file/d/", "/folders/"))
    meta = google.drive().files().get(fileId=fid, fields="id,name,mimeType,modifiedTime,md5Checksum",
                                      supportsAllDrives=True).execute()
    ver = meta.get("md5Checksum") or meta.get("modifiedTime") or ""
    if not force and ver and ver == get_setting(s, "master_sheet_version", ""):
        return f"{meta['name']}: unchanged"
    if meta["mimeType"] == "application/vnd.google-apps.spreadsheet":
        data = google.drive().files().export(fileId=fid, mimeType=(
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")).execute()
    else:
        data = google.download(fid)
    r = import_master(s, data, meta["name"])
    set_setting(s, "master_sheet_link", link)
    set_setting(s, "master_sheet_version", ver)
    from datetime import datetime as _dt, timezone as _tz
    set_setting(s, "master_sheet_synced", _dt.now(_tz.utc).isoformat(timespec="minutes"))
    s.commit()
    return f"{meta['name']}: {r['added']} new, {r['updated']} updated products"


# ------------------------------------------------------------------ SkyBlue store export (Shopify products CSV)
def import_store_csv(s: Session, data: bytes, filename: str = "products_export.csv") -> dict:
    """Shopify admin -> Products -> Export (CSV). Every store product becomes a library product we can shoot:
    title, vendor (brand), type, SKUs, barcodes and its image links. The SkyBlue item code is read from the SKU
    (e.g. TROIKA_POUCH_BCO64/GY_75573 -> item code 75573, product id BCO64/GY). Images are downloaded later, per code."""
    import csv
    rows = list(csv.DictReader(io.StringIO(data.decode("utf-8-sig", "replace"))))
    if not rows or "Handle" not in rows[0]:
        raise ValueError("Not a Shopify products export (no Handle column)")
    by: dict[str, dict] = {}
    for r in rows:
        h = (r.get("Handle") or "").strip()
        if not h:
            continue
        d = by.setdefault(h, {"title": "", "vendor": "", "type": "", "skus": [], "barcodes": [], "images": []})
        d["title"] = d["title"] or (r.get("Title") or "").strip()
        d["vendor"] = d["vendor"] or (r.get("Vendor") or "").strip()
        d["type"] = d["type"] or (r.get("Type") or r.get("Product Category") or "").strip()
        if (r.get("Variant SKU") or "").strip():
            d["skus"].append(r["Variant SKU"].strip().lstrip("'"))
        if (r.get("Variant Barcode") or "").strip():
            d["barcodes"].append(re.sub(r"\D", "", r["Variant Barcode"]))
        src, alt = (r.get("Image Src") or "").strip(), (r.get("Image Alt Text") or "")
        if src and not re.search(r"\|\s*(Hero|Detail|In use|Lifestyle)\s*$", alt, re.I):   # never our own AI shots
            pos = int(r.get("Image Position") or 99) if str(r.get("Image Position") or "").isdigit() else 99
            d["images"].append((pos, src))
    idx = _index(s)
    added = linked = 0
    for h, d in by.items():
        imgs = [u for _, u in sorted(set(d["images"]))]
        sku = d["skus"][0] if d["skus"] else ""
        parts = [x for x in re.split(r"[_\s]+", sku) if x]
        item = next((x for x in reversed(parts) if re.fullmatch(r"\d{3,7}", x)), "")
        pid = (parts[-2] if item and len(parts) >= 3 else (sku if not item else ""))[:80]
        ean = (d["barcodes"][0] if d["barcodes"] else "")[:40]
        lp = None
        for c in (item, pid, ean):
            if c and norm(c) in idx:
                lp = idx[norm(c)]
                break
        if lp is None:
            key = (norm(pid) or norm(item) or norm(h))[:80]                  # database limits: never fail an import
            lp = idx.get(key)
            if lp is None:
                lp = LibProduct(key=key, product_id=(pid or item or h)[:80], item_code=norm(item)[:40], name=d["title"][:300],
                                brand=d["vendor"][:80], category=d["type"][:80], ean=norm(ean)[:40], data={})
                s.add(lp)
                added += 1
        else:
            linked += 1
        lp.item_code = (lp.item_code or norm(item))[:40]
        lp.ean = (lp.ean or norm(ean))[:40]
        lp.name = lp.name or d["title"][:300]
        lp.brand = lp.brand or d["vendor"][:80]
        lp.data = {**(lp.data or {}), "store_images": imgs[:12], "store": {"title": d["title"], "handle": h, "matched_by": "store export"},
                   "skus": list(dict.fromkeys(list((lp.data or {}).get("skus") or []) + d["skus"]))}
        for k in (lp.key, lp.item_code, lp.ean):        # keep the lookup up to date without re-reading the database
            if k:
                idx.setdefault(norm(k), lp)
    log(s, "library", f"Store export {filename}: {len(by)} products ({added} new, {linked} matched to the master sheet)")
    s.commit()
    return {"products": len(by), "new": added, "matched": linked}
