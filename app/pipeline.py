"""Autopilot pipeline, one path: Library photos → one analysis (memory, checklist gate, triage, 4 plans) →
reuse / edit / generate each slot → QC → approve → save (Drive/Shopify)."""
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from sqlalchemy import select, func
from sqlalchemy.orm import Session

from . import config
from .connectors import storage
from .dataset import live_rules
from .db import SessionLocal, Product, Shot, Source, Usage, get_setting, set_setting, log, now
from .providers import get_provider

SHOT_NAMES = {1: "hero", 2: "lifestyle", 3: "use_case", 4: "detail"}      # listing order: hero, lifestyle, use case, detail/feature
_lock = threading.Lock()
def _backup_soon():
    try:
        from .connectors import dbsync
        dbsync.soon()
    except Exception:
        pass


STOP = threading.Event()          # set by the Stop button: finish nothing new, stop between attempts


def _flag_library_state(s: Session, lib_key: str, state: str, why: str) -> None:
    """Put this code's Library-queue row (whatever state it was last in - 'sent' included) into `state`, with `why`
    as the shown reason, so the Researched table on the Library page reflects a block that happened inside Studio
    instead of leaving the row stuck on its old badge with nothing pointing back to the actual, actionable place."""
    items = list(get_setting(s, "shoot_list", []) or [])
    changed = False
    for it in items:
        if it.get("key") == lib_key:
            it["prep"] = {**(it.get("prep") or {}), "state": state, "why": why, "at": now().isoformat()}
            changed = True
    if changed:
        set_setting(s, "shoot_list", items)


def _flag_library_review(s: Session, lib_key: str, why: str) -> None:
    """A re-check triggered from inside Studio (regenerating a shot, or any run once a plan goes stale) decided this
    product needs a person's approval again. Without this, that had nowhere to surface for a product whose Library
    row had already moved past 'review' (e.g. to 'sent') - the row stayed stuck on its old badge and the Library had
    no Approve button to click."""
    _flag_library_state(s, lib_key, "review", why)


def _flag_library_needs_photo(s: Session, lib_key: str, why: str) -> None:
    """Studio found it can't actually get a usable photo for this product any more (the file is gone and has no
    Drive backup to restore from), even though the Library's own row may still say 'ready' or 'sent' from when the
    photo was last there. Bring that row back to 'needs_photo' so Retry - the thing that actually fixes this, by
    re-fetching from the store/website - is visible and one click away in the Library, not just a dead-end crash in
    Studio."""
    _flag_library_state(s, lib_key, "needs_photo", why)


def month_spend(s: Session) -> float:
    start = datetime.now(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return float(s.scalar(select(func.coalesce(func.sum(Usage.cost), 0.0)).where(Usage.ts >= start)) or 0.0)


def _charge(s: Session, p: Product, kind: str, model: str, cost: float, shot: Shot | None = None):
    s.add(Usage(product_id=p.id, kind=kind, model=model, cost=cost))
    p.cost = (p.cost or 0) + cost
    if shot is not None:
        shot.cost = (shot.cost or 0) + cost


CRITICAL = ("shape_match", "label_text", "no_artifacts")


def _passed(result: dict, mode: str) -> bool:
    checks = result.get("checks", {})
    keys = CRITICAL if mode == "light" else checks.keys()
    return all(checks.get(k, True) for k in keys)


def day_spend(s: Session) -> float:
    start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    return float(s.scalar(select(func.coalesce(func.sum(Usage.cost), 0.0)).where(Usage.ts >= start)) or 0.0)


def _model_for(s: Session, kind: str) -> tuple[str, str]:
    mode = get_setting(s, "cost_mode", "economy")
    hero_m, other_m, size = config.COST_MODES.get(mode, config.COST_MODES["economy"])
    own = (get_setting(s, f"model_{kind}", "") or "").strip()      # Admin: a model chosen for this one shot
    if own.startswith("openrouter:"):
        from .dataset import or_gate                               # same rule as everywhere else: allowed when the
        own = or_gate(s, own)                                      # OpenRouter switch is on OR an OpenRouter key exists
    if own:
        return (own if own.startswith("openrouter:") else config.model_name(own)), size
    pick = hero_m if kind in ("hero", "detail") else other_m
    # the model boxes in Admin -> API & models are what "pro" and "fast" mean (blank = built-in default)
    chosen = {"pro": get_setting(s, "model_hero_detail", ""), "fast": get_setting(s, "model_other", "")}.get(pick) or ""
    default = config.mode_model(pick)
    if default.startswith("openrouter:"):
        # A Cost mode (e.g. "gpt") can itself point at an OpenRouter model by default - gate it the same way a
        # per-shot override is gated above, so picking that Cost mode without also switching OpenRouter on falls
        # back to Gemini instead of failing with a missing-key error the first time a shot actually runs.
        from .dataset import or_gate
        default = or_gate(s, default) or config.MODEL_IMAGE_PRO
    return config.model_name(chosen.strip() or default), size


def _effective_cap(s: Session, p: Product) -> float:
    """The $ ceiling for one product's shots this run. "Max $ per product" in Admin is a hard safety limit, but its
    0.30 default was set with the cheap "economy" models in mind. Raise cost_mode to premium/max (Pro images at 2K)
    and the hero alone can already cost close to that - so the hero and one more shot would generate, the cap would
    be hit, and shots 3-4 would just silently never happen with no obvious reason why ("only hero and lifestyle are
    being generated"). The cap itself is still respected (never raised above what a person explicitly set it to if
    that's already enough) - this only raises the floor so the configured cost_mode can actually finish the shots
    it's supposed to make, instead of a stale default quietly cutting the run short."""
    configured = float(get_setting(s, "max_cost_product", 0.30))
    hero_m, other_m, size = config.COST_MODES.get(get_setting(s, "cost_mode", "economy"), config.COST_MODES["economy"])
    per = {"hero": config.image_cost(config.mode_model(hero_m), size), "other": config.image_cost(config.mode_model(other_m), size)}
    n = len(requested_shots(s, p)) or 1
    floor = (per["hero"] + per["other"] * max(0, n - 1) + config.COST_VISION * n) * 1.25
    if get_setting(s, "autopilot", False):
        floor *= 2          # room for the one corrected second try per shot, so all 4 shots always finish
    return max(configured, round(floor, 3))


def _sheet(images: list) -> bytes:
    """Reference photos side by side in one image, so QC compares against every view at once."""
    import io as _io
    from PIL import Image as _I
    ims = []
    for b in images:
        if not b:
            continue
        try:
            im = _I.open(_io.BytesIO(b)).convert("RGB")
            im.thumbnail((900, 900))
            ims.append(im)
        except Exception:
            pass
    if len(ims) <= 1:
        return images[0] if images else b""
    h = max(i.height for i in ims)
    out = _I.new("RGB", (sum(i.width for i in ims) + 20 * (len(ims) - 1), h), (255, 255, 255))
    x = 0
    for i in ims:
        out.paste(i, (x, (h - i.height) // 2))
        x += i.width + 20
    buf = _io.BytesIO()
    out.save(buf, "JPEG", quality=90)
    return buf.getvalue()


REVIEWER = "\n\nREVIEWER ADJUSTMENT (highest priority, never change the product): "
VARIANT_HERO = ("COLOUR VARIANT - RECOLOUR ONLY. Recreate image 1 exactly: the same scene, background, surface, props, "
                "light, shadows, camera angle, crop, product position, size and pose - pixel for pixel where possible. "
                "Change ONLY the product's own colours, printed pattern and colour-specific details so they match the real "
                "product in image 2 exactly (same shape - only the colour way differs). Do not touch the background, props "
                "or anything that is not the product. No new objects, no text. 4:5 portrait, 1200 x 1500.")


def requested_shots(s: Session, p: Product) -> list[int]:
    """The shots this product should get: the ones its shoot-sheet row asks for, else the default in Admin."""
    want = (p.data or {}).get("shots") or []
    if want:
        return sorted({int(x) for x in want if int(x) in SHOT_NAMES})
    return [int(x) for x in (get_setting(s, "default_shots", [1]) or [1]) if int(x) in SHOT_NAMES]


def process(pid: int, only: list[int] | None = None):
    """Generate (or regenerate) shots for one product. There is ONE path, the same for every product however it was
    added:  Library photos of its code -> one analysis (product memory, checklist gate, photo triage, four shot
    plans) -> each slot reused / lightly edited / generated from that plan -> QC.
    Commits after every step so the UI can follow along."""
    from . import library as lib, planner
    from .dataset import memory_block
    prov = get_provider()
    with SessionLocal() as s:
        p = s.get(Product, pid)
        p.stage, p.error = "gen", ""
        s.commit()
        # Visible heartbeat: this is the only point in the whole run where Render's logs say WHICH product the
        # single autopilot worker is on right now. Without it, a call that hangs (network blip, a provider that
        # never replies) looks identical from the logs to "nothing is happening" - there was no way to tell which
        # product, if any, was actually stuck holding the queue behind it.
        print(f"[pipeline] processing {p.code} (product {p.id})")
        # 1 · every product is a Library product: its photos are filed under its code
        key = lib.adopt_product(s, p)
        lp = s.scalar(select(lib.LibProduct).where(lib.LibProduct.key == key))
        # 2 · one analysis per product (re-used until its photos change or you ask for a new one)
        rec = (lp.data or {}).get("plan")
        if not rec or rec.get("stale") or rec.get("status") != "ok":
            try:
                rec = planner.make_plan(s, key, prov, charge=lambda used: _charge(s, p, "plan", used, config.COST_PLANNER))
            except ValueError as e:
                # planner.photos_for() only keeps a photo that actually restores (locally, or from the Drive mirror)
                # - so this fires for a product whose Library record still lists a photo, but the real file behind
                # it is gone AND was never mirrored to Drive (almost always: lost to a redeploy before the "Saved
                # output" Drive repository existed). Before this, that uncaught ValueError crashed all the way out
                # to tick()'s generic catch-all as a bare, unhelpful "error" - the exact same condition the
                # `if not kept` check further down (for a product that reaches that point) already handles cleanly
                # as "needs_photo". Give it the same clean landing here, and the same Library-visible flag used for
                # a review block above, so "Retry" (which re-fetches from the store/website) is the obvious next
                # step rather than a dead-end crash.
                why = "The photo on file is gone (likely lost in a past redeploy, before Drive backup was set up) " \
                      "and couldn't be restored. Press Retry in the Library to fetch it again."
                p.stage, p.error = "needs_photo", why
                p.data = {k: v for k, v in (p.data or {}).items() if k not in ("run_now", "only_shots")}
                _flag_library_needs_photo(s, key, why)
                s.commit()
                return
        if rec.get("status") != "ok":
            p.stage, p.error = "error", "Every photo of this product was discarded by the analysis. Check the Library."
            s.commit()
            return
        # 3 · the checklist gate: all A checks and enough B checks, otherwise a person reviews the plan first
        if planner.needs_review(s, rec):
            why = planner.review_reason(rec)
            p.stage = "plan"
            p.error = "Shot plan needs your approval in the Library: " + why
            p.data = {k: v for k, v in (p.data or {}).items() if k not in ("run_now", "only_shots")}
            _flag_library_review(s, key, why)  # surface it in the Library's own Researched table (see below):
            # this re-check can fire on ANY generation or regeneration, including one long after the product was
            # first pushed and already generated once - at that point its Library-queue row usually says "sent",
            # which never shows a Review/Approve button, so without this the product was stuck in Studio with no
            # way for a person to actually give the approval the error message asks for.
            s.commit()
            return
        s.refresh(lp)
        plan = planner.for_product(rec["json"], lp)
        static, look = planner.static_rules(s), planner.house_look(s)
        mem = (lp.data or {}).get("memory") or {}
        p.data = {**(p.data or {}), "memory": mem}
        rv = live_rules(s)                                # the automatic check's rules
        shots = {sh.no: sh for sh in p.shots}
        for no, kind in SHOT_NAMES.items():
            if no not in shots:
                shots[no] = Shot(no=no, kind=kind)
                p.shots.append(shots[no])
        s.commit()
        retries = int(get_setting(s, "retries", 0))
        if get_setting(s, "autopilot", False):
            retries = max(retries, 1)     # autopilot: a failed shot gets one corrected second try, then moves on
        qc_mode = get_setting(s, "qc_mode", "light")
        cap = _effective_cap(s, p)
        run_start = float(p.cost or 0)        # the limit is per run: earlier generations of this product don't count
        # Autopilot always makes every requested shot: a hero that fails QC is still shown for review with the rest,
        # instead of stopping after shot 1 and waiting for a click. The gate only applies to manual runs.
        hero_gate = bool(get_setting(s, "hero_gate", True)) and not get_setting(s, "autopilot", False)
        # only verified (not discarded) photos of this exact code: our store first, then the brand site, then the rest
        rank = {"front": 0, "unknown": 1, "": 1, "angle": 2, "side": 3}     # whole-product views first
        src_of = {i.path: i.source for i in s.scalars(select(lib.LibImage).where(
            lib.LibImage.key == key, lib.LibImage.source.in_(("store", "website"))))}
        kept = [r["path"] for r in sorted(lib.refs_with_angles(s, key, 6),
                                          key=lambda r: ({"store": 0, "website": 1}.get(src_of.get(r["path"]), 2),
                                                         rank.get(r["angle"] or "", 5)))]
        # a photo the team uploaded for this product in the Studio always leads: it is the main reference for every shot
        mine = [i.path for i in s.scalars(select(lib.LibImage).where(
            lib.LibImage.key == key, lib.LibImage.source == "manual", lib.LibImage.dup_of.is_(None),
            lib.LibImage.cut_status != "skip")
            .order_by(lib.LibImage.id.desc())) if i.path]
        if mine:
            kept = [mine[0]] + [k for k in kept if k != mine[0]]
        if not kept:
            p.stage, p.error = "needs_photo", "No usable photo in the Library for this code"
            s.commit()
            return
        ids = rec.get("photos") or []

        def _rel(ix):                                     # a photo the analysis pointed at (by its index)
            try:
                img = s.get(lib.LibImage, ids[int(ix)])
            except (ValueError, TypeError, IndexError):
                return None
            return img.path if img is not None and img.path in kept else None
        best = _rel(plan.get("best_reference"))
        if best and not mine:
            kept = [best] + [k for k in kept if k != best]
        plan_refs = {k: _rel(((plan.get("shots") or {}).get(k) or {}).get("reference_photo")) for k in SHOT_NAMES.values()}

        def _path_of(iid):
            img = s.get(lib.LibImage, iid) if isinstance(iid, int) else None
            return (img.path if img is not None and img.path and img.key == key and img.cut_status != "skip"
                    and not (img.meta or {}).get("removed") else None)

        def _plan_list(kind):                             # photos the analysis chose for this shot (any of the code's)
            out = []
            for ix in ((plan.get("shots") or {}).get(kind) or {}).get("reference_photos") or []:
                try:
                    rel = _path_of(ids[int(ix)])
                except (ValueError, TypeError, IndexError):
                    rel = None
                if rel and rel not in out:
                    out.append(rel)
            return out[:3]

        manual_refs = (p.data or {}).get("shot_refs") or {}
        auto_split = get_setting(s, "auto_photo_split", True)     # off: the research's per-shot photo picks are ignored
        # colour variant of an already-shot product: its hero is the base hero with ONLY the product's colour changed
        variant_hero = None
        vb = s.get(Product, (p.data or {}).get("variant_of")) if (p.data or {}).get("variant_of") else None
        vh = next((x for x in (vb.shots if vb else []) if x.no == 1 and x.image_path), None)
        if vh is not None:
            try:
                variant_hero = storage.read(vh.image_path)
            except Exception:
                variant_hero = None
        approved = ""
        if mem.get("approved") and mem.get("facts"):
            approved = memory_block(mem).replace("[PRODUCT FACTS: reproduce exactly, these override anything else]",
                                                 "[PRODUCT FACTS approved by a person: these override anything else]")
        facts = planner.qc_facts(plan)
        if mem.get("facts"):
            facts += "; " + memory_block(mem).split("\n", 1)[-1].replace("\n", "; ")
        todo = only or [no for no in requested_shots(s, p)
                        if shots[no].status in ("wait", "gen", "fail") or not shots[no].image_path]
        stop_reason = ""
        for no in sorted(todo):
            sh = shots[no]
            model, size = _model_for(s, sh.kind)
            note = (sh.note or "").strip()
            override = (((p.data or {}).get("prompt_override") or {}).get(str(no)) or "").strip()
            remake = bool(sh.image_path)                 # this shot already has an image: a person asked for a new one
            sh.status, sh.model, sh.rule_version, sh.qc = "gen", model, rv.version, {}
            s.commit()
            # a supplied photo that already fits this slot is used as it is, or after a small edit (never the hero)
            # ...but never when a person asked for a new image: a regenerate (with or without a note), or photos placed by
            # hand for this shot. Reusing there handed back the same input photo and ignored the note.
            asked = remake or bool(note) or bool((((p.data or {}).get("shot_refs") or {}).get(sh.kind)))
            if sh.kind != "hero" and not override and not asked and get_setting(s, "reuse_inputs", True):
                if _reuse_input(s, p, sh, rec, prov, model, size, rv, qc_mode):
                    continue
            hero_ref = None
            h = shots.get(1)
            # hero approval applies in autopilot too: autopilot makes the hero, then moves on to the next product's
            # hero; shots 2-4 are made only after a person approves this hero (Approve in the Studio)
            if (no != 1 and get_setting(s, "hero_review", True) and not only     # a picked Regenerate 2/3/4 always runs
                    and h is not None and h.image_path and h.status != "approved"):
                sh.status = "wait"
                s.commit()
                stop_reason = "Approve the hero first: shots 2-4 copy it, so a wrong hero would spoil all of them"
                break
            if no != 1 and h is not None and h.image_path and h.status in ("pass", "approved", "unchecked", "fail"):   # a kept hero is the listing's anchor
                try:
                    hero_ref = storage.read(h.image_path)
                except Exception:
                    hero_ref = None
            # which photos this shot copies: the team's own pick for this shot (Studio drag & drop) > the photo
            # uploaded for the whole product > the analysis's pick for this shot > the best photos in general
            picked = [x for x in (_path_of(i) for i in (manual_refs.get(sh.kind) or [])) if x]
            planned = _plan_list(sh.kind) if auto_split else []
            if picked:
                main_rel, pool = picked[0], picked[1:] + ([k for k in kept if k not in picked][:1] if len(picked) == 1 else [])
            elif mine:
                main_rel, pool = mine[0], [k for k in planned + kept if k != mine[0]]
            elif planned:
                main_rel, pool = planned[0], planned[1:] + [k for k in kept if k not in planned]
            elif not auto_split:                          # manual split, nothing placed for this shot: main photo
                main_rel = kept[0]
                pool = [k for k in kept if k != main_rel]
            else:
                main_rel = plan_refs.get(sh.kind) or kept[0]
                pool = [k for k in kept if k != main_rel]
            shot_raw = storage.read(main_rel)
            extra_rels, refs = [k for k in dict.fromkeys(pool) if k != main_rel], []
            for rel in extra_rels:
                try:
                    refs.append(storage.read(rel))
                except Exception:
                    pass
                if len(refs) >= 2:
                    break
            sent_rels = [main_rel] + extra_rels[:len(refs)]
            # the prompt: written from the analysed plan, the fixed slot rules and the house look. Nothing else.
            base_prompt = override or planner.render(plan, sh.kind, static, anchored=bool(hero_ref),
                                                     approved_facts=approved, look=look)
            if note:
                # the reviewer's change is written INTO the whole brief (brand rules, look, facts kept), then the
                # image is made from that rewritten brief; if the rewrite fails, the note is appended as before
                try:
                    from .dataset import text_gate
                    s.commit()
                    base_prompt = prov.rewrite_prompt(base_prompt, note, text_gate(s, get_setting(s, "model_planner", "")))
                except Exception as e:
                    print(f"[pipeline] prompt rewrite failed for {p.code} shot {no}, appending the note: {str(e)[:160]}")
                    base_prompt += REVIEWER + note
            prompt = base_prompt
            # order must match the prompt. The main product photo is passed separately and is always image 1, so:
            # image 2 = the approved hero (when there is one), then extra angles of the real product
            call_refs = ([hero_ref] if hero_ref else []) + refs[:2]
            gen_raw, gen_lead = shot_raw, None
            if no == 1 and variant_hero is not None:
                prompt = VARIANT_HERO + (REVIEWER + note if note else "")
                gen_raw, call_refs = variant_hero, [shot_raw] + refs[:1]
                gen_lead = ("Image 1 is our approved hero photo of this product in ANOTHER colour - keep everything in "
                            "it. Image 2 is the real product in the NEW colour - copy its colours, print and pattern. ")
            sh.prompt = prompt
            sent = {"photos": sent_rels, "hero": bool(hero_ref), "override": bool(override), "plan": True}
            result = None
            escalate = (get_setting(s, "escalate_model", "") or "").strip()
            if escalate.startswith("openrouter:") and not get_setting(s, "use_openrouter", False):
                escalate = ""
            escalated = False
            max_tries = max(1, int(get_setting(s, "max_attempts_shot", 2) or 2))   # hard cap per shot per run
            for attempt in range(min(max_tries, retries + 1 + (1 if escalate and escalate != model else 0))):
                if STOP.is_set():
                    stop_reason = "Stopped by you"
                    break
                est = config.image_cost(model, size) + config.COST_VISION
                if (p.cost - run_start) + est > cap:
                    stop_reason = f"Stopped at the ${cap:.2f} per-product cost limit"
                    break
                sh.attempts = (sh.attempts or 0) + 1
                try:
                    s.commit()  # end the DB transaction before a long AI call (Postgres kills idle-in-transaction sessions)
                    img = storage.to_output(prov.generate(planner.dialect(prompt, model), gen_raw, model, size, refs=call_refs, style=None, **({"lead": gen_lead} if gen_lead else {})))
                except Exception as e:                    # model unavailable / refused: use the upgrade model once
                    if result is not None:
                        # a RETRY failed (quota, refusal...): keep the image we already have for review and move on
                        # to the next shot, instead of stopping the whole product.
                        print(f"[pipeline] retry with {model} failed for {p.code} shot {no}, keeping first image: {str(e)[:160]}")
                        sh.qc = {**(sh.qc or {}), "retry_error": f"{model}: {str(e)[:200]}"}
                        break
                    if not escalate or escalated or escalate == model:
                        raise
                    print(f"[pipeline] {model} failed for {p.code} shot {no}, using {escalate}: {str(e)[:160]}")
                    model, escalated = escalate, True
                    s.commit()  # end the DB transaction before a long AI call (Postgres kills idle-in-transaction sessions)
                    img = storage.to_output(prov.generate(planner.dialect(prompt, model), gen_raw, model, size, refs=call_refs, style=None, **({"lead": gen_lead} if gen_lead else {})))
                used = getattr(prov, "last_model", None) or model     # may differ after a fallback
                real_cost = getattr(prov, "last_cost", None)          # OpenRouter's own reported cost, if it gave one
                sh.model = used
                _charge(s, p, "image", used, real_cost if real_cost is not None else config.image_cost(used, size), sh)
                rel = storage.save(f"shots/{storage.safe(p.code)}/{no}-{sh.kind}-a{sh.attempts}.jpg", img)
                _backup_soon()
                # cheap pixel check first, only when colour_match is actually enforced (CRITICAL in light mode
                # doesn't include it) - an outright wrong colour skips straight to retry/escalate without first
                # spending a vision QC call that would just confirm the same thing.
                colour_ok, colour_note = (True, "") if qc_mode == "light" else planner.colour_check(img, plan)
                if not colour_ok:
                    from .providers.gemini import QC_CHECKS
                    result = {"checks": {**{k: True for k in QC_CHECKS}, "colour_match": False},
                              "reasons": {"colour_match": colour_note}}
                else:
                    try:
                        qref = _sheet([hero_ref, shot_raw] if hero_ref else [shot_raw] + refs[:2])
                        s.commit()  # end the DB transaction before a long AI call (Postgres kills idle-in-transaction sessions)
                        result = prov.qc(qref, img, {"kind": sh.kind, "no": no, "facts": facts, "sheet": True,
                                                     "vs_hero": bool(hero_ref)}, rv.data)
                        _charge(s, p, "qc", config.model_name(config.MODEL_VISION), config.COST_VISION, sh)
                    except Exception as e:                   # keep the image; a person checks it instead
                        print(f"[pipeline] QC failed for {p.code} shot {no}: {e}")
                        result = {"checks": {}, "reasons": {"qc": f"Automatic QC unavailable: {str(e)[:200]}"},
                                  "unchecked": True}
                result["how"] = {"method": "fresh"}
                result["sent"] = {**sent, "model": sh.model or model, "size": size}
                sh.image_path, sh.qc = rel, result
                s.commit()
                if result.get("unchecked") or _passed(result, qc_mode):
                    break
                failed = [f"{k}: {result['reasons'].get(k, 'failed')}" for k, v in result["checks"].items()
                          if not v and (qc_mode != "light" or k in CRITICAL)]
                lib.learn_from_fail(s, key, [f"{sh.kind}: {r}" for r in failed])
                prompt = base_prompt + (
                    "\n\n[SECOND TRY - the previous image failed the quality check. Why it failed:]\n- "
                    + "\n- ".join(failed)
                    + "\nFix exactly these problems. Compare against the real product photo again, detail by detail "
                      "(shape, colours, every printed word, logo, parts, count). Keep everything that was already right.")
                if escalate and not escalated and escalate != model:      # cheap model failed: one try with the best
                    model, escalated = escalate, True
                    sh.model = model
                elif attempt >= retries:
                    break
            if result is None:
                sh.status = "wait"
            elif result.get("unchecked"):
                sh.status = "unchecked"
            else:
                sh.status = "pass" if _passed(result, qc_mode) else "fail"
            sh.note = ""
            s.commit()
            if stop_reason:
                break
            if STOP.is_set():
                stop_reason = "Stopped by you"
                break
            if hero_gate and no == 1 and sh.status == "fail" and not only:
                stop_reason = "Hero failed QC, other shots not generated (saves credits)"
                break
        _finish(s, p, stop_reason)


def _reuse_input(s: Session, p: Product, sh: Shot, rec: dict, prov, model: str, size: str, rv, qc_mode: str) -> bool:
    """Input-image triage: a supplied photo that already fits this slot is used as-is (crop / resize to 1200x1500, no
    credits) or after a small preserving edit (cheap). Returns True when the slot is filled this way."""
    from . import planner
    from .library import LibImage
    pick = planner.reuse_for(rec, sh.kind)
    if not pick:
        return False
    img = s.get(LibImage, pick["image_id"])
    if img is None or min(img.w or 0, img.h or 0) < int(get_setting(s, "reuse_min_px", 1000)):
        return False
    try:
        data = storage.read(img.path)
    except Exception:
        return False
    sh.attempts = (sh.attempts or 0) + 1
    if pick["verdict"] == "edit" and pick["edits"]:
        edit_model = (get_setting(s, "model_edit", "") or "").strip() or model
        prompt = planner.EDIT_PROMPT.format(edits="\n".join(f"- {e}" for e in pick["edits"]))
        try:
            s.commit()  # end the DB transaction before a long AI call (Postgres kills idle-in-transaction sessions)
            out = storage.to_output(prov.generate(planner.dialect(prompt, edit_model), data, edit_model, size, refs=[], style=None))
        except Exception as e:
            print(f"[pipeline] light edit failed for {p.code} {sh.kind}: {e}")
            return False
        used = getattr(prov, "last_model", None) or edit_model
        real_cost = getattr(prov, "last_cost", None)
        _charge(s, p, "image", used, real_cost if real_cost is not None else config.image_cost(used, size), sh)
        how = {"method": "light_edit", "source": img.path, "edits": pick["edits"]}
        try:
            s.commit()  # end the DB transaction before a long AI call (Postgres kills idle-in-transaction sessions)
            result = prov.qc(_sheet([data]), out, {"kind": sh.kind, "no": sh.no, "facts": planner.qc_facts(rec.get("json") or {}),
                                                   "sheet": True, "vs_hero": False}, rv.data)
            _charge(s, p, "qc", config.model_name(config.MODEL_VISION), config.COST_VISION, sh)
            status = "pass" if _passed(result, qc_mode) else "fail"
        except Exception as e:
            result, status = {"checks": {}, "reasons": {"qc": f"Automatic QC unavailable: {str(e)[:200]}"}, "unchecked": True}, "unchecked"
        sh.prompt, sh.model = prompt, used
    else:
        out = storage.to_output(data)                       # 4:5, 1200x1500, compressed: no credits
        how = {"method": "reused", "source": img.path, "exact": True}
        result, status = {"checks": {"product_exact": True}, "reasons": {}}, "pass"
        sh.prompt, sh.model = f"Input photo used as-is ({pick['why']})", "none"
    result["how"] = how
    result["sent"] = {"photos": [img.path], "reused": pick["verdict"], "why": pick["why"]}
    sh.image_path = storage.save(f"shots/{storage.safe(p.code)}/{sh.no}-{sh.kind}-a{sh.attempts}.jpg", out)
    sh.qc, sh.status, sh.note = result, status, ""
    s.commit()
    log(s, "pipeline", f"{p.code} {sh.kind}: {'input photo used as-is' if how['method'] == 'reused' else 'input photo with a small edit'}")
    return True


def _finish(s: Session, p: Product, stop_reason: str):
    p.error = stop_reason
    s.commit()
    s.refresh(p)
    made = [sh for sh in p.shots if sh.image_path]
    all_pass = bool(made) and all(sh.status in ("pass", "approved") for sh in made)
    all_pass = all_pass and all(any(sh.no == n and sh.image_path for sh in p.shots) for n in requested_shots(s, p))
    if all_pass and not p.error and get_setting(s, "auto_approve", True) and get_setting(s, "autopilot", False):
        approve(s, p, "autopilot")
    else:
        p.stage = "review"
        log(s, "autopilot" if get_setting(s, "autopilot", False) else "system", f"{p.code} ready for review")
    p.data = {k: v for k, v in (p.data or {}).items() if k != "run_now"}
    s.commit()


def approve(s: Session, p: Product, who: str):
    """Approve every shot, write the final files, copy to Drive and Shopify when configured."""
    naming = get_setting(s, "file_naming", "{code}_{colour}_{no}-{shot}.jpg")
    finals = []
    for sh in p.shots:
        if not sh.image_path:
            continue
        sh.status = "approved"
        name = naming.format(code=p.code, colour=storage.safe(p.colourway or "standard"), no=sh.no, shot=sh.kind)
        data = storage.read(sh.image_path)
        storage.save(f"final/{storage.safe(p.code)}/{name}", data)
        finals.append((name, data, f"{p.name} — {sh.kind.replace('_', ' ')}"))
    p.stage = "saved"
    errors = []
    folder = config.OUTPUT_DRIVE_FOLDER_ID or (get_setting(s, "output_drive_folder", "") or "")
    if folder:
        try:
            from .connectors import google
            sub = google.ensure_subfolder(google.folder_id(folder), p.code)
            for name, data, _ in finals:
                google.upload(sub, name, data)
        except Exception as e:
            errors.append(f"Drive upload failed: {e}")
    p.data = {**(p.data or {}), "shopify": {**((p.data or {}).get("shopify") or {}), "status": "ready"}}
    if get_setting(s, "publish_shopify", False) and get_setting(s, "use_shopify", True):   # optional: push straight away instead of via the Shopify queue
        try:
            from . import shopq
            shopq.push_one(s, p, replace_images=get_setting(s, "shopify_replace_images", True))
        except Exception as e:
            errors.append(f"Shopify push failed: {e}")
    p.error = " · ".join(errors)[:900]
    log(s, who, f"Approved {p.code}: {len(finals)} shots saved" + (f" ({p.error})" if errors else ""))
    s.commit()


def rescan_watched(s: Session):
    if not get_setting(s, "watch_sources", False):         # folders are not watched unless switched on
        return
    from .ingest import scan
    due = now() - timedelta(minutes=config.WATCH_INTERVAL_MIN)
    for src in s.scalars(select(Source).where(Source.watch == True)):  # noqa: E712
        last = src.last_scan.replace(tzinfo=timezone.utc) if src.last_scan and src.last_scan.tzinfo is None else src.last_scan
        if not last or last < due:
            scan(s, src)


_DEDUPE = {"at": 0.0}


def _heal_needs_photo(s: Session) -> None:
    """A Studio row stuck as "No photo" whose Library code now has a usable photo (quality flags are advisory - see
    v2._photo_usable) is put straight back in the queue, so photos the Inspector already shows are actually used."""
    from . import v2
    from .db import set_setting
    # one-time switch to the no-friction default for installs that saved the old "flagged" value, and release
    # anything already parked waiting for plan approval
    # whenever plan approval is (back) on "Never", nothing may stay parked waiting for it
    if get_setting(s, "plan_review", "never") == "never":
        parked = list(s.scalars(select(Product).where(Product.stage == "plan")))
        for p in parked:
            p.stage, p.error = "queue", ""
        if parked:
            log(s, "system", f"Plan approval is 'Never': {len(parked)} product(s) waiting for it released")
            s.commit()
    if not get_setting(s, "plan_review_v2", False):
        set_setting(s, "plan_review", "never")
        set_setting(s, "plan_review_v2", True)
        for p in s.scalars(select(Product).where(Product.stage == "plan")):
            p.stage, p.error = "queue", ""
        items = list(get_setting(s, "shoot_list", []) or [])
        for it in items:
            if (it.get("prep") or {}).get("state") == "review":
                it["prep"] = {**it["prep"], "state": "waiting"}
        set_setting(s, "shoot_list", items)
        log(s, "system", "Plan approval switched to 'Never': products waiting for approval released")
        s.commit()
    if time.time() - _DEDUPE["at"] > 60:              # once a minute: already-generated codes leave the queue
        _DEDUPE["at"] = time.time()
        v2.drop_already_generated(s)
    stuck = list(s.scalars(select(Product).where(Product.stage == "needs_photo")))
    items = [{"key": (p.data or {}).get("lib_key"), "code": p.code, "priority": (p.data or {}).get("priority", 10_000)}
             for p in stuck if (p.data or {}).get("lib_key") and v2._library_ready(s, p.data["lib_key"])]
    if items:
        v2.load_items(s, items)
        log(s, "v2", f"Re-queued {len(items)} product(s) whose Library photos are usable: " + ", ".join(i["code"] for i in items))
        s.commit()


def _in_lane(p: Product, lane: str, split: bool) -> bool:
    """Review lane (Admin switch, off by default): Review-tab regenerations get their own worker so they never hold up
    new products. Switched off, the one main worker does everything exactly as before."""
    if not split:
        return lane == "main"
    rev = bool((p.data or {}).get("from_review"))
    return rev if lane == "review" else not rev


def next_job(s: Session, lane: str = "main") -> int | None:
    if STOP.is_set():
        return None
    """Manual 'run now' jobs first; otherwise the oldest queued product while autopilot is on."""
    split = bool(get_setting(s, "review_lane", False))
    if lane == "review" and not split:
        return None
    if lane == "main":
        _heal_needs_photo(s)
    for p in s.scalars(select(Product).where(Product.stage.in_(["queue", "gen"])).order_by(Product.id)):
        if not _in_lane(p, lane, split):
            continue
        if (p.data or {}).get("run_now"):
            if day_spend(s) >= float(get_setting(s, "daily_budget", 3.0)):
                p.data, p.stage = {k: v for k, v in p.data.items() if k not in ("run_now", "only_shots")}, "error"
                p.error = "Daily budget reached. Raise it in Admin → Autopilot rules or wait until tomorrow."
                s.commit()
                return None
            return p.id
    if lane == "review" or not get_setting(s, "autopilot", False):
        return None                                     # the review lane only runs what a reviewer asked for
    over_day = day_spend(s) >= float(get_setting(s, "daily_budget", 3.0))
    if over_day or (get_setting(s, "budget_action", "pause") == "pause" and month_spend(s) >= float(get_setting(s, "budget_month", 150))):
        from .db import set_setting
        set_setting(s, "autopilot", False)
        log(s, "system", "Autopilot paused: " + ("daily" if over_day else "monthly") + " budget reached")
        s.commit()
        return None
    cands = [p for p in s.scalars(select(Product).where(Product.stage.in_(["gen", "queue"])))
             if (p.data or {}).get("v2") and not (p.data or {}).get("paused") and _in_lane(p, "main", split)]
    cands.sort(key=lambda p: (p.stage != "gen", (p.data or {}).get("priority", 10_000), p.id))   # resume first, then priority
    return cands[0].id if cands else None


_review_lock = threading.Lock()


def tick(lane: str = "main") -> bool:
    """One worker step. Returns True when it did work."""
    lk = _lock if lane == "main" else _review_lock
    if not lk.acquire(blocking=False):
        return False
    try:
        with SessionLocal() as s:
            if lane == "review":
                pid = next_job(s, "review")
                only = (s.get(Product, pid).data or {}).get("only_shots") if pid else None
                s.close()
                if not pid:
                    return False
                print(f"[review lane] {pid}")
                return _run(pid, only)
            rescan_watched(s)
            from . import v2, libqueue
            v2.auto_sync_queue(s)
            # The Library's "Run the agent" button runs libqueue.prepare() in its own background thread (so the
            # page doesn't hang waiting for it), completely separate from this worker tick. Without this guard,
            # auto_tick() fired here every few seconds the whole time that background job was running - so the
            # SAME first code in the queue was being picked up and researched a second time, concurrently, by two
            # independent code paths that didn't know about each other. That is exactly the "several products
            # researched at once" problem that was supposedly already fixed, just reintroduced through a second
            # door: it burned real API cost on the same code over and over, and because each one wrote back a
            # racing, half-finished copy of the queue, the visible count never moved - "stuck at 1/43 for hours"
            # with the credits still ticking up. Skip the automatic single-step tick entirely while a Library job
            # (prepare, a Drive scan, a sync) already owns the queue.
            from .main import _lib_job
            if not _lib_job["running"]:
                libqueue.auto_tick(s)
            pid = next_job(s)
            only = None
            if pid:
                only = (s.get(Product, pid).data or {}).get("only_shots")
        if not pid:
            return False
        return _run(pid, only)
    finally:
        lk.release()


def _run(pid: int, only) -> bool:
    if True:
        try:
            process(pid, only)
        except Exception as e:
            traceback.print_exc()
            transient = any(w in str(e) for w in ("IdleInTransaction", "terminating connection", "server closed the connection",
                                                  "SSL connection has been closed", "OperationalError"))
            with SessionLocal() as s:
                p = s.get(Product, pid)
                tries = int((p.data or {}).get("db_retries", 0))
                if transient and tries < 2:
                    # a dropped database connection is not the product's fault: put it back and carry on where it was
                    p.stage, p.error = "queue", ""
                    p.data = {**(p.data or {}), "db_retries": tries + 1}
                    for sh in p.shots:
                        if sh.status == "gen":
                            sh.status = "wait"
                    log(s, "system", f"{p.code}: database connection dropped, retrying automatically")
                    s.commit()
                    return True
                p.stage, p.error = "error", str(e)[:900]
                p.data = {k: v for k, v in (p.data or {}).items() if k not in ("run_now", "only_shots", "db_retries")}
                for sh in p.shots:
                    if sh.status == "gen":
                        sh.status = "wait"
                log(s, "system", f"{p.code} stopped: {p.error[:160]}")
                s.commit()
        return True


def run_forever(lane: str = "main"):
    while True:
        try:
            worked = tick(lane)
        except Exception:
            traceback.print_exc()
            worked = False
        if worked:
            config.touch()                              # still generating: stay active
            time.sleep(0.2)
        elif config.idle():
            time.sleep(60)                              # sleeps here; the database is not touched below
            while config.idle():
                time.sleep(30)
        else:
            time.sleep(config.WORKER_INTERVAL)


def start_background():
    threading.Thread(target=run_forever, daemon=True, name="autopilot").start()
    threading.Thread(target=run_forever, args=("review",), daemon=True, name="review-lane").start()   # idle unless switched on
