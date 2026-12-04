"""Shoot-sheet queueing: brand/category matching for products coming in from the master sheet or a brand queue,
and loading those items into the studio queue. Image generation itself lives in pipeline.py."""
import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import LibImage, LibProduct, Product, SceneAsset, get_setting, set_setting, log
from .dataset import brand_from_text, library

CATEGORY_WORDS = [
    ("pen_fine", ("fountain", "rollerball", "ink pen")),
    ("pen_everyday", ("pen", "pencil", "ballpoint", "ball pen", "stylus", "marker")),
    ("planner", ("planner", "organiser book", "agenda")),
    ("notebook", ("notebook", "diary", "journal", "notepad", "book", "pad")),
    ("art_paint", ("paint", "pastel", "colour", "color", "watercolour", "oil", "acrylic", "crayon")),
    ("art_tools", ("brush", "easel", "palette", "sketch", "eraser", "sharpener")),
    ("camera", ("camera", "instax", "film")),
    ("tech_acc", ("cable", "charger", "tech", "electronic", "usb", "connected", "power bank", "phone")),
    ("wallet", ("wallet", "card case", "card holder", "key", "keyring", "money clip", "purse")),
    ("bag_travel", ("pouch", "bag", "backpack", "travel", "case", "organizer", "organiser", "luggage")),
    ("desk_acc", ("stapler", "desk", "mat", "matt", "tray", "holder", "clip", "tape", "scissors", "ruler")),
    ("home_decor", ("decor", "vase", "candle", "figure", "frame", "gift", "mug", "bottle")),
]


def category_for(s: Session, text: str) -> str:
    cats = library(s, "categories")
    low = (text or "").lower()
    for cid, words in CATEGORY_WORDS:
        if cid in cats and any(re.search(rf"\b{re.escape(w)}", low) for w in words):
            return cid
    return next(iter(cats))


def brand_for(s: Session, text: str) -> str:
    b = brand_from_text(s, text or "")
    return b if b and b != "_default" else "_default"


# ------------------------------------------------------------------ queue from the shoot sheet
def auto_sync_queue(s: Session) -> int:
    """Off by default (see v2_autoqueue below). When turned on: runs on every worker tick (every few seconds, not on
    a timer of its own) and pushes a shoot-sheet code into the Studio queue the moment it merely has A photo in the
    Library - a far looser bar than the Library's own 'ready' state (which also requires the full checklist/plan
    analysis to pass with no review flag). That gap is exactly why a product could show up in Studio as 'No photo'
    or 'Shot plan needs approval' moments after landing there: this function queued it the instant a photo appeared,
    with no regard for whether research, the checklist gate, or anything else had actually finished - completely
    bypassing both the Library's own readiness check and the manual 'Push ready codes to Studio' button, with no
    setting in Admin to see or turn this off. Defaulting it off means the only things that ever reach Studio are
    whatever the Library itself marked 'ready' and the Library's own manual push button sent - consistent with
    pushing to Studio being manual. Unlike load_shoot_sheet()/load_items(), when enabled this NEVER touches a
    product already in the queue (no priority reset, no clobbering a manual drag-reorder or pause) - it only ever
    adds brand-new rows for codes that aren't in the Studio queue yet."""
    if get_setting(s, "pipeline_mode", "v1") != "v2" or not get_setting(s, "v2_autoqueue", False):
        return 0
    items = get_setting(s, "shoot_list", []) or []
    if not items:
        return 0
    known = {(p.data or {}).get("lib_key") for p in s.scalars(select(Product)) if (p.data or {}).get("v2")}
    top = max([(p.data or {}).get("priority", 0) for p in s.scalars(select(Product)) if (p.data or {}).get("v2")], default=0)
    added, n = 0, 0
    for it in items:
        key = it.get("key")
        if not key or key in known:
            continue
        from .library import pick_primary
        pick_primary(s, key)                             # re-derive the primary photo fresh: a product can genuinely
        # have several usable photos in the Library with none of them currently flagged primary (the flag can lag
        # behind research that just finished), and this was the exact cause of "has photos in the Library, shows no
        # photo in Studio" - trusting a possibly-stale flag here instead of recomputing it.
        img = s.scalar(select(LibImage).where(LibImage.key == key, LibImage.primary == True))  # noqa: E712
        q = (img.meta or {}) if img else {}
        ready = _photo_usable(img)
        if not ready:
            continue                                     # not yet - picked up automatically once it has a photo
        n += 1
        load_items(s, [{**it, "priority": top + n}])
        known.add(key)
        added += 1
    if added:
        log(s, "v2", f"Auto-queued {added} newly-ready code(s) from the shoot sheet")
        s.commit()
    return added


def _photo_usable(img) -> bool:
    """A photo the Library found is usable for generation unless it was skipped or discarded. Quality flags (too
    small, blurry) are ADVISORY only: the image models work fine from a 1200px or slightly soft reference, and
    blocking on them is what left researched products stuck in Studio as "No photo" with real photos on file."""
    return bool(img and img.cut_status != "skip" and not (img.meta or {}).get("discarded"))


def load_shoot_sheet(s: Session) -> dict:
    """Push the shoot-sheet codes into the Studio queue - but skip any code that resolves to a real Library product
    yet has had literally NO photo fetched for it at all (the exact state the Inspector shows as 'No library photos
    (added directly to the queue)').

    This used to call load_items() with EVERY code in the shoot sheet unconditionally, so pressing this button on a
    freshly-imported sheet - before the Library's research had any chance to even fetch a photo - filled Studio
    with a wall of bare, photo-less 'No photo' rows for products nobody had looked at yet: a fourth, independent
    door into Studio that bypassed the one research agent, on top of the manual-push confirmation (5.10.0), the
    hidden auto_sync_queue (5.10.3) and the 'Or queue just these codes' box (5.10.4) already closed this session.

    This check is deliberately narrower than "ready": a code whose Library research has actually run - it has a
    photo on file, even one flagged too small/blurry and awaiting a person's 'Use anyway' - still goes to Studio as
    'needs_photo', exactly as before; that judgement call belongs there. Only a code with zero research done at all
    is held back, left in the Library's own queue to be picked up by the normal research flow; nothing is lost."""
    items = get_setting(s, "shoot_list", []) or []
    if not items:
        raise ValueError("No shoot sheet loaded. Add it on the Product Library page first.")
    def _never_researched(key: str) -> bool:
        return bool(key) and s.scalar(select(LibImage.id).where(LibImage.key == key)) is None
    to_push, not_ready = [], 0
    for n, it in enumerate(items):
        if _never_researched(it.get("key")):
            not_ready += 1
            continue
        to_push.append({**it, "priority": n + 1})
    r = load_items(s, to_push) if to_push else {"added": 0, "updated": 0, "waiting": 0, "missing": 0, "total": 0}
    r["sheet_total"], r["not_ready"] = len(items), not_ready
    log(s, "v2", f"Shoot sheet loaded: {r['added']} new, {r['updated']} updated, {r['waiting']} waiting, {r['missing']} not in master"
                 + (f", {not_ready} never researched yet (left in the Library queue)" if not_ready else ""))
    s.commit()
    return r


def done_index(s: Session) -> tuple[set, set]:
    """Codes already generated and approved/saved (or pushed to Shopify), incl. products recovered from Drive:
    (library keys, normalised codes). The main agent checks this before researching a code."""
    from .library import norm
    keys, codes = set(), set()
    for p in s.scalars(select(Product)):
        d = p.data or {}
        if p.stage == "saved" or p.shopify_id or (d.get("shopify") or {}).get("status") == "pushed":
            if d.get("lib_key"):
                keys.add(d["lib_key"])
            if p.code:
                codes.add(norm(p.code))
    codes.discard("")
    return keys, codes


def load_items(s: Session, items: list[dict]) -> dict:
    """Queue exactly these products (from the shoot sheet or a brand queue). item: key, code, shots, note, priority."""
    added = updated = waiting = missing = 0
    allp = [p for p in s.scalars(select(Product)) if (p.data or {}).get("v2")]
    existing = {(p.data or {}).get("lib_key"): p for p in allp if p.stage not in ("saved", "rejected")}
    # Codes already generated and approved (or pushed to Shopify) never go back into the generation queue: before,
    # a saved product's code made a second, duplicate Studio row. Regenerate on the product itself is the way to redo.
    done = {(p.data or {}).get("lib_key") for p in allp if p.stage == "saved" or p.shopify_id
            or ((p.data or {}).get("shopify") or {}).get("status") == "pushed"} - {None, ""}
    done = done - set(existing)
    skipped = []
    for n, it in enumerate(items):
        key = it.get("key")
        if key and key in done:
            skipped.append(it.get("code") or key)
            continue
        lp = s.scalar(select(LibProduct).where(LibProduct.key == key)) if key else None
        from .library import refs_for, pick_primary
        if key:
            pick_primary(s, key)                          # re-derive fresh, same reasoning as auto_sync_queue() above:
            # a product can have usable photos in the Library with none currently flagged primary, which otherwise
            # pushes it to Studio as "no photo" even though the Library clearly shows photos for it.
        img = s.scalar(select(LibImage).where(LibImage.key == key, LibImage.primary == True)) if key else None  # noqa: E712
        q = (img.meta or {}) if img else {}
        ready = _photo_usable(img)
        # The code shown in Studio must be the exact code typed/pasted into the Library input, not the Library's
        # own internal product_id (a derived SKU segment that can differ from it) - otherwise a code you can see
        # and search for in the Library queue has no matching row in the Studio queue, by eye or by search.
        code = (it.get("code") or (lp.item_code if lp else "") or (lp.product_id if lp else ""))[:80]
        p = existing.get(key) if key else None
        if p is None:
            p = Product(code=code)
            s.add(p)
            added += 1
        else:
            p.code = code
            updated += 1
        text = " ".join(filter(None, [lp.name if lp else "", lp.category if lp else ""]))
        p.name = (lp.name if lp else it["code"])[:300]
        if it.get("brand_key"):
            p.brand_id = it["brand_key"]
        else:                                            # same brand matching as the Brands pages (tab name first)
            from .brands import brand_key_for, brand_rows
            bk = brand_key_for(lp, brand_rows(s)) if lp else "_default"
            p.brand_id = bk if bk != "_default" else brand_for(s, f"{lp.brand if lp else ''} {text}")
        p.category_id = category_for(s, text)
        p.data = {**(p.data or {}), "v2": True, "lib_key": key or "", "shots": it.get("shots") or [],
                  "note": it.get("note", ""), "priority": it.get("priority", n + 1), "brand_label": lp.brand if lp else "",
                  "paused": False, "refs": refs_for(s, key) if (ready and key) else []}
        if not key:
            p.stage, p.error = "error", f"{it['code']} is not in the master sheet"
            missing += 1
        elif not ready:
            p.stage, p.error = "needs_photo", ("Photo " + " and ".join((img.meta or {}).get("flags", [])) + ": add a better one or press 'Use anyway' in the Library"
                                               if img and (img.meta or {}).get("flags") else "No photo in the Library for this code")
            waiting += 1
        else:
            p.raw_path, p.stage, p.error = img.path, ("queue" if p.stage in ("needs_photo", "error", "queue", "") else p.stage), ""
    s.commit()
    return {"added": added, "updated": updated, "waiting": waiting, "missing": missing, "total": len(items),
            "already_done": skipped}


def _library_ready(s: Session, key: str) -> bool:
    """Same readiness test load_items()/auto_sync_queue() use: does this code already have a usable, un-flagged
    primary photo in the Library? (Re-derives the primary fresh - see the comment in load_items().)"""
    from .library import pick_primary
    pick_primary(s, key)
    img = s.scalar(select(LibImage).where(LibImage.key == key, LibImage.primary == True))  # noqa: E712
    q = (img.meta or {}) if img else {}
    return _photo_usable(img)


# ------------------------------------------------------------------ queue exact codes you type in
def queue_codes(s: Session, codes: list[str]) -> dict:
    """Queue the codes typed in. One path, same as everything else: a code already researched and ready in the
    Library goes straight to Studio, exactly as before. A code that exists but ISN'T ready yet - no usable photo,
    because the Library's own research hasn't run for it - is NOT pushed into Studio half-built (that used to land
    it there as a bare, unresearched 'No photo' row with nothing behind it, the exact thing this is meant to
    prevent: there is one Main Agent - the Library - that does every product's research, photos and analysis, and
    Studio only ever generates from what it finished). Instead that code is added to the Library's own queue, to be
    picked up by the same research agent as everything else, and reaches Studio only once it's actually ready - via
    the Library's manual push, same as any other code."""
    from .library import _index, resolve
    codes = [c.strip() for c in (codes or []) if c and c.strip()]
    if not codes:
        raise ValueError("Type at least one product code.")
    shoot_list = list(get_setting(s, "shoot_list", []) or [])
    sheet_by_key = {it["key"]: it for it in shoot_list if it.get("key")}
    idx = _index(s)
    ready_items, to_research, not_found = [], [], []
    for n, code in enumerate(codes):
        lp, how = resolve(code, idx)
        if not lp:
            not_found.append(code)
            continue
        sh = sheet_by_key.get(lp.key, {})
        if _library_ready(s, lp.key):
            ready_items.append({"key": lp.key, "code": sh.get("code", code), "shots": sh.get("shots", []),
                                "note": sh.get("note", ""), "priority": n - len(codes)})   # negative: floats to the top
        elif lp.key not in sheet_by_key:          # not already in the Library's own queue either - add it there
            to_research.append(code)
            shoot_list.append({"code": code, "key": lp.key, "match": how or "", "shots": [], "priority": 1000 + n,
                               "note": "", "prep": {"state": "waiting"}})
            sheet_by_key[lp.key] = shoot_list[-1]
        else:                                     # already queued in the Library, just not ready yet
            to_research.append(code)
            existing = sheet_by_key[lp.key]
            if not existing.get("prep"):           # make sure it's actually waiting to be picked up, not stuck
                existing["prep"] = {"state": "waiting"}
    if to_research:
        set_setting(s, "shoot_list", shoot_list)
    if not ready_items and not to_research:
        raise ValueError(f"None of those codes were found in the master sheet or Library: {', '.join(not_found)}")
    r = load_items(s, ready_items) if ready_items else {"added": 0, "updated": 0, "waiting": 0, "missing": 0, "total": 0}
    r["not_found"], r["sent_to_library"] = not_found, to_research
    log(s, "v2", f"Queued {len(codes)} typed code(s): {r['added']} new to Studio, {r['updated']} updated"
                 + (f", {len(to_research)} sent to the Library for research first" if to_research else "")
                 + (f"; not found: {', '.join(not_found)}" if not_found else ""))
    s.commit()
    return r


def clear_stuck(s: Session) -> int:
    """Remove v2 queue rows stuck as 'no photo' or 'error' (e.g. after loading the whole shoot sheet).
    Never touches anything mid-generation, under review, or already saved."""
    rows = [p for p in s.scalars(select(Product).where(Product.stage.in_(["error", "needs_photo"])))
            if (p.data or {}).get("v2")]
    n = len(rows)
    for p in rows:
        s.delete(p)
    s.commit()
    return n


def retire_scene(s: Session, scene_id: int):
    """Kept for the old scene pool's rows still sitting in the database; nothing writes new ones any more."""
    a = s.get(SceneAsset, scene_id)
    if a:
        a.retired = True
        s.commit()


def drop_already_generated(s: Session) -> list[str]:
    """Remove queue rows whose code is already generated: another row for the same Library code (or the same code)
    is approved/saved or pushed to Shopify. These are duplicates made before the queue skipped done codes. A row that
    has no generated image is deleted; one that has images is set aside as rejected (hidden from the queue)."""
    from .db import Shot
    prods = [p for p in s.scalars(select(Product)) if (p.data or {}).get("v2")]
    done = [p for p in prods if p.stage == "saved" or p.shopify_id
            or ((p.data or {}).get("shopify") or {}).get("status") == "pushed"]
    keys = {(p.data or {}).get("lib_key") for p in done} - {None, ""}
    codes = {(p.code or "").strip().upper() for p in done} - {""}
    out = []
    for p in prods:
        if p in done or p.stage not in ("queue", "gen", "review", "error", "needs_photo", "plan"):
            continue
        if (p.data or {}).get("run_now"):
            continue                                   # someone pressed Regenerate on purpose
        if (p.data or {}).get("lib_key") in keys or (p.code or "").strip().upper() in codes:
            if any(sh.image_path for sh in p.shots):
                p.stage, p.error = "rejected", "Duplicate: this code is already generated"
            else:
                for sh in list(p.shots):
                    s.delete(sh)
                s.delete(p)
            out.append(p.code)
    if out:
        log(s, "v2", f"Removed {len(out)} already-generated code(s) from the queue: " + ", ".join(out))
    s.commit()
    return out
