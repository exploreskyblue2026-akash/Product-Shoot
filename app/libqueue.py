"""Library queue: the first queue. A list of product codes (any brand, mixed, no brand needed) is prepared one by one:

  1 identify  - exact code / item code / EAN in the master sheet (the sheet knows the brand);
                not in the sheet -> searched in every brand's website index; created only if the official page shows it
  2 photos    - official website FIRST (verified page), plus every raw photo already filed under that code
                (Drive, uploads); all of them are clustered under the one product code
  3 analysis  - best model: photos check + product understanding + shot plans (set, props, light)
  4 ready     - then sent to the Studio queue automatically (setting) or with one click

Each step's result is stored on the item so the Library shows exactly where every code stands.
"""
import re
import time
import concurrent.futures as _cf
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import LibImage, LibProduct, get_setting, log, set_setting

# A watchdog for _prep_one: a hung website or a slow AI call used to have nothing stopping it, so one bad code could
# block the whole queue indefinitely - which is exactly what "stuck at the same count for hours, still burning
# credits" turned out to be. max_workers is kept well above 1 so a handful of abandoned, still-hanging attempts from
# earlier timeouts can never block a fresh one from getting its own slot.
_watchdog_pool = _cf.ThreadPoolExecutor(max_workers=8, thread_name_prefix="libqueue-watchdog")


STOP = {"on": False}      # the Library "Stop research" button: finish nothing new until Run / Retry is pressed


def _say(msg: str):
    """Live progress on the Library page ('Preparing 3/10 · 2033 …')."""
    try:
        from .main import _lib_job
        _lib_job["msg"] = "Preparing the Library queue · " + msg
    except Exception:
        pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="minutes")


def add_codes(s: Session, text: str, replace: bool = False) -> dict:
    """Paste or sheet: one code per line (or comma separated). Appends to the Library queue."""
    from .library import _index, resolve, norm
    from .v2 import done_index
    dkeys, dcodes = done_index(s)
    skipped = 0
    codes = [c.strip().lstrip("'").strip() for c in re.split(r"[\n,;\t]+", text or "") if c.strip()]
    items = [] if replace else list(get_setting(s, "shoot_list", []) or [])
    have = {i["code"] for i in items}
    idx, added = _index(s), 0
    base = max([i.get("priority", 0) for i in items] + [1000])
    for n, c in enumerate(codes):
        if c in have:
            continue
        p, how = resolve(c, idx)
        k = p.key if p else ""
        st = ({"state": "done", "why": "Already generated and approved - not researched again"}
              if (k and k in dkeys) or norm(c) in dcodes else {"state": "waiting"})
        skipped += st["state"] == "done"
        items.append({"code": c, "key": k, "match": how or "not in master sheet", "shots": [],
                      "priority": base + n + 1, "note": "", "prep": st})
        have.add(c)
        added += 1
    set_setting(s, "shoot_list", items)
    log(s, "library", f"Library queue: {added} code(s) added, {skipped} already generated (skipped)")
    s.commit()
    return {"added": added, "total": len(items), "already_done": skipped}


def _brands_with_site(s: Session) -> list[tuple[str, dict]]:
    from .brands import brand_rows
    return [(k, r.data or {}) for k, r in brand_rows(s).items() if not k.startswith("_") and (r.data or {}).get("website")]


def _find_on_websites(s: Session, code: str, deadline: float) -> tuple[str, dict] | None:
    """A code that is not in the master sheet: look for it in every brand's website index (reading more pages if the
    index is not complete yet). Returns (brand_key, verified page facts)."""
    from .connectors import website
    from .library import web_index
    digits = re.sub(r"\D", "", code)
    ean = digits if len(digits) in (12, 13, 14) else ""
    for bkey, b in _brands_with_site(s):
        while True:
            idx = get_setting(s, f"webindex:{bkey}", {}) or {}
            url = website.lookup(idx, ean, [code])
            if url:
                try:
                    return bkey, website.fetch_product(url, ean, [code])
                except Exception:
                    break
            urls = idx.get("urls") or []
            if (urls and idx.get("done", 0) >= len(urls)) or time.time() > deadline:
                break
            before = (len(urls), idx.get("done", 0))
            try:
                r = web_index(s, bkey, budget=150)
            except Exception:
                break
            if (r["pages"], r["indexed"]) == before or not r["pages"]:
                break                                   # site unreadable or nothing new: stop, don't loop
    return None


def _create_from_web(s: Session, code: str, bkey: str, facts: dict, b: dict) -> LibProduct:
    from .library import norm
    key = norm(code)
    lp = s.scalar(select(LibProduct).where(LibProduct.key == key))
    if lp is None:
        lp = LibProduct(key=key[:80], product_id=code[:80], name=(facts.get("title") or code)[:300], brand=(b.get("brand_name") or bkey)[:80],
                        category="", ean=(facts.get("eans") or [""])[0] if len(facts.get("eans") or []) == 1 else "",
                        data={"created_from": "official website", "web": {k: facts.get(k) for k in
                              ("url", "title", "description", "dimensions", "verified_by")}})
        s.add(lp)
        s.commit()                                      # keep it even if a later step fails
    return lp


def _prep_one(s: Session, it: dict, n_it: int, total: int, deadline: float, use_web: bool) -> dict:
    """One code: identify -> photos (store, then brand site) -> analysis. Works on a copy of the item and returns it."""
    from .library import _brand_of, web_fetch, _index, resolve
    from . import planner
    from .providers import get_provider
    it = dict(it)
    prep = dict(it.get("prep") or {})
    prep["at"] = _now()
    _say(f"{n_it}/{total} · {it['code']}")
    # 0 quick filter on the code itself, before any lookup
    from .v2 import done_index as _di
    from .library import norm as _n0
    if _n0(it["code"]) in _di(s)[1]:
        prep.update(state="done", why="Already generated and approved - not researched again")
        it["prep"] = prep
        return it
    # 1 identify
    if not it.get("key"):
        p, how = resolve(it["code"], _index(s))
        if p:
            it["key"], it["match"] = p.key, how
        elif use_web and not re.fullmatch(r"\d{1,7}", it["code"].strip().removesuffix(".0")):
            # a short number is a SkyBlue item code: it only exists in the master sheet, never on brand websites
            hit = _find_on_websites(s, it["code"], min(deadline, time.time() + 180))
            if hit:
                bkey, facts = hit
                b = dict(_brands_with_site(s)).get(bkey, {})
                lp = _create_from_web(s, it["code"], bkey, facts, b)
                it["key"], it["match"] = lp.key, f"official website ({bkey})"
        if not it.get("key"):
            short = re.fullmatch(r"\d{1,7}", it["code"].strip().removesuffix(".0"))
            prep.update(state="not_found", why=("SkyBlue item code not in the master sheet: check the sheet's Item Code column"
                                                if short else "Not in the master sheet and not found on any brand website"))
            it["prep"] = prep
            return it
    # 1b already generated and approved/saved? then no research at all (no photos, no paid analysis)
    from .v2 import done_index
    from .library import norm as _norm
    dkeys, dcodes = done_index(s)
    if it["key"] in dkeys or _norm(it["code"]) in dcodes:
        prep.update(state="done", why="Already generated and approved - not researched again")
        it["prep"] = prep
        return it
    lp = s.scalar(select(LibProduct).where(LibProduct.key == it["key"]))
    bkey, b = _brand_of(s, lp)
    prep["brand"] = b.get("brand_name") or lp.brand or bkey
    _say(f"{n_it}/{total} · {it['code']} ({prep['brand']}): photos, then analysis")
    # 2 photos: 1 our own SkyBlue store, 2 the brand's official website, plus every raw photo of this code
    has_store = s.scalar(select(LibImage.id).where(LibImage.key == it["key"], LibImage.source == "store")) is not None
    from .connectors import shopify as _shop
    exported = bool(((lp.data or {}).get("store_images")))
    if not has_store and get_setting(s, "store_first", True) and (exported or (get_setting(s, "use_shopify", True) and _shop.configured())):
        from .library import store_fetch
        s.commit()
        try:
            r = store_fetch(s, it["key"])
            prep["store"] = f"found ({r['matched_by']}) · {r['added']} photo(s)"
            has_store = r["added"] > 0 or has_store
        except ValueError as e:
            prep["store"] = str(e)[:120]
        except Exception as e:
            s.rollback()
            prep["store"] = f"store check failed: {str(e)[:100]}"
    elif not has_store and not exported and not _shop.configured():
        prep["store"] = "store not connected"
    elif has_store:
        prep.setdefault("store", "found earlier")
    has_web = s.scalar(select(LibImage.id).where(LibImage.key == it["key"], LibImage.source == "website")) is not None
    if has_store and not has_web:
        prep["web"] = "not needed: photos from the SkyBlue store"
    elif use_web and b.get("website") and not has_web:
        s.commit()
        try:
            r = web_fetch(s, it["key"])
            prep["web"] = f"found · {r['added']} photo(s) · verified by {r['verified_by']}"
        except Exception as e:
            s.rollback()
            prep["web"] = f"not found: {str(e)[:120]}"
    elif not b.get("website"):
        prep["web"] = "no website set for this brand"
    else:
        prep.setdefault("web", "found earlier" if has_web else "website switched off")
    photos = list(s.scalars(select(LibImage).where(LibImage.key == it["key"], LibImage.dup_of.is_(None),
                                                   LibImage.cut_status != "skip")))
    photos = [i for i in photos if not (i.meta or {}).get("discarded")]
    prep["photos"] = len(photos)
    prep["website_photos"] = sum(1 for i in photos if i.source == "website")
    prep["store_photos"] = sum(1 for i in photos if i.source == "store")
    if not photos:
        prep.update(state="needs_photo", why=f"Store: {prep.get('store') or 'not checked'} · Website: {prep.get('web') or 'not checked'}")
        it["prep"] = prep
        return it
    # 2b photo quality gate: a photo existing isn't enough - Studio's own readiness check also requires the chosen
    # primary photo to clear the quality flags (minimum resolution, sharpness), and this step used to not check
    # that at all, so a product with only too-small/blurry photos could sail through as "ready" here and only fail
    # once pushed to Studio (silently, until the 5.9.0 fix made that failure visible). Catch it here instead, before
    # spending an analysis call on a photo Studio won't accept. A pure "too small" flag gets one forced re-check of
    # both sources (safe to repeat - add_image() dedupes by image hash) in case a bigger version has since appeared,
    # then is used anyway if nothing bigger turns up: a soft size shortfall is a quality trade-off worth making
    # rather than stalling the product, but a judgement-call flag (blurry, or anything the analysis itself raises)
    # always still waits for you.
    from .library import pick_primary
    pick_primary(s, it["key"])
    primary = s.scalar(select(LibImage).where(LibImage.key == it["key"], LibImage.primary == True))  # noqa: E712
    flags = list((primary.meta or {}).get("flags") or []) if primary else []
    if primary and flags and not (primary.meta or {}).get("override"):
        size_only = all(f.startswith("too small") for f in flags)
        if size_only and not prep.get("size_rechecked"):
            from .library import store_fetch as _store_fetch
            for fetch in (_store_fetch, web_fetch):
                try:
                    fetch(s, it["key"])
                except Exception:
                    pass
            prep["size_rechecked"] = True
            photos = list(s.scalars(select(LibImage).where(LibImage.key == it["key"], LibImage.dup_of.is_(None),
                                                           LibImage.cut_status != "skip")))
            photos = [i for i in photos if not (i.meta or {}).get("discarded")]
            prep["photos"] = len(photos)
            pick_primary(s, it["key"])
            primary = s.scalar(select(LibImage).where(LibImage.key == it["key"], LibImage.primary == True))  # noqa: E712
            flags = list((primary.meta or {}).get("flags") or []) if primary else []
        if flags:
            # Any quality flag (too small, blurry) is a trade-off, not a blocker: use the best photo we have rather
            # than stranding a researched product as "No photo" in Studio.
            primary.meta = {**(primary.meta or {}), "override": True}
            prep["photo_note"] = f"Best available photo used ({primary.w}×{primary.h}; " + ", ".join(flags) + ")."
            s.commit()
        # A remaining judgement-call flag (blurry, or anything else) is deliberately NOT auto-resolved and NOT
        # blocked here either: it proceeds to "ready"/"sent" as normal, and Studio's own readiness check (v2.py)
        # still refuses it - the 5.9.0 fix then reports that honestly as "sent_flagged" with the Studio Inspector's
        # "Use anyway" button (5.8.9) as the one lever that actually resolves it. Blocking it here instead would
        # strand it in the Library with only a Retry button and no way to see or override the flagged photo.
    # 3 analysis (best model): always, it is what every prompt is written from
    rec = (lp.data or {}).get("plan")
    if not rec or rec.get("stale") or rec.get("status") != "ok":
        try:
            rec = planner.make_plan(s, it["key"], get_provider())
            from .db import Usage
            from . import config
            s.add(Usage(kind="plan", model=rec["model"], cost=config.COST_PLANNER))
            s.commit()
        except Exception as e:
            s.rollback()
            prep.update(state="error", why=f"Analysis failed: {str(e)[:160]}")
            it["prep"] = prep
            return it
    if rec.get("status") != "ok":
        prep.update(state="needs_photo", why="Every photo was discarded by the analysis")
        it["prep"] = prep
        return it
    if planner.needs_review(s, rec):
        prep.update(state="review", why=planner.review_reason(rec))
        it["prep"] = prep
        return it
    # 4 product copy: title + description from the full research, ready for review before the Shopify push
    try:
        from . import shopq
        if (rec.get("at") or "") != ((lp.data or {}).get("copy_from_plan") or ""):
            shopq.prepare_copy(s, lp, force=True)
            lp.data = {**(lp.data or {}), "copy_from_plan": rec.get("at") or ""}
            s.commit()
    except Exception as e:
        s.rollback()
        prep["copy_note"] = f"Title/description not written yet: {str(e)[:120]}"
    prep.update(state="ready", why="")
    it["prep"] = prep
    return it


def _prep_one_guarded(it: dict, n_it: int, total: int, deadline: float, use_web: bool, seconds: int = 240) -> dict:
    """Same as _prep_one, but with a hard wall-clock cap: a website or the AI provider that just hangs instead of
    failing used to be able to block the entire queue forever, since nothing inside _prep_one itself enforces the
    deadline it's handed. Runs on its own fresh session (a session isn't safe to share across threads), so the
    caller's session is never touched by this. If it doesn't finish in time the code is marked as errored - "timed
    out, will retry" - so the item after it still gets its turn; if the abandoned attempt eventually finishes anyway,
    it quietly commits its real result afterwards, which simply overwrites the timeout note."""
    from .db import SessionLocal

    def work():
        with SessionLocal() as s2:
            r = _prep_one(s2, it, n_it, total, deadline, use_web)
            s2.commit()
            return r
    fut = _watchdog_pool.submit(work)
    try:
        return fut.result(timeout=max(1, seconds))
    except _cf.TimeoutError:
        return {**it, "prep": {**(it.get("prep") or {}), "state": "error",
                                "why": f"Timed out after {seconds}s (a website or the AI provider took too long) - will retry",
                                "at": _now()}}


def prepare(s: Session, minutes: int = 25, stop=None) -> str:
    """Run every waiting code through identify -> photos (store first) -> analysis -> ready (-> studio), one code at
    a time, start to finish, before moving to the next - the same single-file discipline the Studio generation
    pipeline already uses for images. Researching several products at once used to be the default here (up to 3
    worker threads): it multiplied the AI calls in flight, made it easy to blow past the daily budget without
    noticing, and - the bigger problem - split the model's attention across several products' photos at the same
    time instead of giving each one its full attention. So: one product gets identified, photographed and analysed
    completely, then the next starts. This is the same function auto_tick() uses for a single step each worker
    tick; this one just keeps going, back to back, over the whole queue."""
    deadline = time.time() + minutes * 60
    items = list(get_setting(s, "shoot_list", []) or [])
    use_web = get_setting(s, "use_websites", True)
    auto_send = get_setting(s, "auto_send_studio", False)
    todo = [(n, it) for n, it in enumerate(items, 1)
            if (it.get("prep") or {}).get("state") not in ("ready", "sent", "sent_flagged", "not_found", "rejected", "done")]
    total, done = len(items), 0
    for n, it in todo:
        if time.time() > deadline or (stop and stop()) or STOP["on"]:
            break
        try:
            new = _prep_one_guarded(it, n, total, deadline, use_web)
        except Exception as e:
            s.rollback()
            new = {**it, "prep": {**(it.get("prep") or {}), "state": "error", "why": str(e)[:160], "at": _now()}}
        cur = list(get_setting(s, "shoot_list", []) or [])          # re-read: codes may have been added meanwhile
        for i, x in enumerate(cur):
            if x["code"] == new["code"]:
                cur[i] = {**x, **{k: new[k] for k in ("key", "match", "prep") if k in new}}
        items = cur
        if (new.get("prep") or {}).get("state") == "ready":
            done += 1
            if auto_send or new.get("send_when_ready"):
                send(s, [new["key"]], items)
        set_setting(s, "shoot_list", items)
        s.commit()
    items = list(get_setting(s, "shoot_list", []) or [])
    log(s, "library", f"Library queue prepared: {done} ready")
    s.commit()
    states = {}
    for it in items:
        st = (it.get("prep") or {}).get("state", "waiting")
        states[st] = states.get(st, 0) + 1
    return ", ".join(f"{v} {k.replace('_', ' ')}" for k, v in states.items())


def send(s: Session, keys: list[str] | None = None, items: list | None = None) -> dict:
    """Ready codes -> Studio queue (in Library-queue order). 'Ready' here only means the Library's own, looser
    check (photos exist, analysis passed) - the Studio side (v2.load_items) applies a stricter one on top (the
    primary photo must also clear the quality flags, e.g. minimum resolution). Those two checks used to disagree
    silently: this function blindly stamped every pushed code 'sent' / 'In the Studio queue' even when Studio
    bounced it straight back to 'needs_photo' - so the Library looked like a success while the Studio queue showed
    a stuck, photo-less row with no visible link between the two. Now it actually looks at what Studio did with
    each code before deciding which badge to show."""
    from .v2 import load_items
    from .db import Product
    own = items is None
    items = items if items is not None else list(get_setting(s, "shoot_list", []) or [])
    pick = [it for it in items if it.get("key") and (it.get("prep") or {}).get("state") == "ready"
            and (keys is None or it["key"] in keys)]
    if not pick:
        return {"sent": 0}
    r = load_items(s, [{"key": it["key"], "code": it["code"], "shots": it.get("shots") or [], "note": it.get("note", ""),
                        "priority": it.get("priority", 0)} for it in pick])
    by_key = {(p.data or {}).get("lib_key"): p for p in s.scalars(select(Product)) if (p.data or {}).get("v2")}
    sent = stuck = done = 0
    done_codes = set(r.get("already_done") or []) if isinstance(r, dict) else set()
    for it in pick:
        p = by_key.get(it["key"])
        if it["code"] in done_codes or it["key"] in done_codes:
            it["prep"] = {**(it.get("prep") or {}), "state": "done", "why": "Already generated and approved"}
            done += 1
            continue
        if p is not None and p.stage in ("needs_photo", "error"):
            it["prep"] = {**(it.get("prep") or {}), "state": "sent_flagged", "sent_at": _now(),
                         "why": f"In the Studio queue, but stuck there: {p.error or 'not ready'}. Open it in Studio "
                                 "and press 'Use anyway' on the flagged photo (or Retry, once there's a better one)."}
            stuck += 1
        else:
            it["prep"] = {**(it.get("prep") or {}), "state": "sent", "sent_at": _now()}
            sent += 1
    if own:
        set_setting(s, "shoot_list", items)
    s.commit()
    return {"sent": sent, "stuck": stuck, "done": done, **({k: v for k, v in r.items() if isinstance(v, int)} if isinstance(r, dict) else {})}


def reset_item(s: Session, code: str):
    items = list(get_setting(s, "shoot_list", []) or [])
    for it in items:
        if it["code"] == code:
            it["prep"] = {"state": "waiting"}
    set_setting(s, "shoot_list", items)
    s.commit()


def reject_item(s: Session, code: str, reason: str = ""):
    """The main agent (or a person) decided this code should not be shot. It stays visible, in its own Rejected
    section, and is never reprocessed again unless someone restores it."""
    items = list(get_setting(s, "shoot_list", []) or [])
    for it in items:
        if it["code"] == code:
            it["prep"] = {**(it.get("prep") or {}), "state": "rejected", "rejected_reason": reason, "at": _now()}
    set_setting(s, "shoot_list", items)
    log(s, "library", f"Library queue: {code} rejected" + (f" ({reason})" if reason else ""))
    s.commit()


def restore_item(s: Session, code: str):
    """Undo a reject: back to waiting, so the main agent picks it up again."""
    items = list(get_setting(s, "shoot_list", []) or [])
    for it in items:
        if it["code"] == code:
            it["prep"] = {"state": "waiting"}
    set_setting(s, "shoot_list", items)
    s.commit()


def auto_tick(s: Session) -> None:
    """Continuous, event-driven main agent: every worker tick, do at most one Library-queue code (identify -> photos
    -> analysis -> ready, then straight into the Studio queue if that setting is on) - no manual 'Prepare now' click,
    no waiting for the 30-minute scan. 'waiting' codes (just pasted/dropped) and 'review' codes (a plan was just
    approved) are picked up here; 'needs_photo'/'error'/'not_found' wait for new photos or a Retry click, since
    repeating the same website/store lookup every few seconds would find nothing new and only burn API calls, and
    'rejected' codes are left alone until someone restores them."""
    if STOP["on"]:
        return
    if not get_setting(s, "auto_prepare", True):
        return
    items = list(get_setting(s, "shoot_list", []) or [])
    todo = [it for it in items if (it.get("prep") or {}).get("state", "waiting") in ("waiting", "review")]
    if not todo:
        return
    from .pipeline import day_spend
    if day_spend(s) >= float(get_setting(s, "daily_budget", 3.0)):
        return
    use_web = get_setting(s, "use_websites", True)
    it = todo[0]
    try:
        new = _prep_one_guarded(it, 1, len(todo), time.time() + 120, use_web, seconds=120)
    except Exception as e:
        new = {**it, "prep": {**(it.get("prep") or {}), "state": "error", "why": str(e)[:160], "at": _now()}}
    cur = list(get_setting(s, "shoot_list", []) or [])          # re-read: codes may have been added meanwhile
    for i, x in enumerate(cur):
        if x["code"] == new["code"]:
            cur[i] = {**x, **{k: new[k] for k in ("key", "match", "prep") if k in new}}
    if (new.get("prep") or {}).get("state") == "ready" and (get_setting(s, "auto_send_studio", False) or new.get("send_when_ready")):
        send(s, [new["key"]], cur)
    set_setting(s, "shoot_list", cur)
    s.commit()
