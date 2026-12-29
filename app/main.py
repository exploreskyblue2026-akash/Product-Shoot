"""FastAPI app: serves the approved UI and the API behind it. Start: uvicorn app.main:app"""
import re
import threading
from datetime import datetime, timedelta, timezone
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload
from starlette.middleware.sessions import SessionMiddleware

from . import config
from .auth import RANK, current_user, hash_pw, login, need, new_token
from .connectors import storage, dbsync
from .dataset import LIB_TABLES, seed
from .db import (Activity, LibProduct, LibraryRow, Product, Repository, SessionLocal, Shot, Source, Usage, User,
                 get_setting, init_db, log, now, set_setting)
from . import ingest, pipeline, secrets

from contextlib import asynccontextmanager


def _switch(name: str, label: str, default: bool = True):
    """Admin -> API & models -> Connections: a switched-off connection is never called."""
    with SessionLocal() as s:
        if not get_setting(s, name, default):
            raise HTTPException(400, f"{label} is switched off in Admin → API & models → Connections.")


def _keep_awake():
    """Render's free plan sleeps after 15 idle minutes, which also stops background jobs. Ping our own public URL every
    10 minutes (Render sets RENDER_EXTERNAL_URL). Turn off with KEEP_AWAKE=false."""
    import os
    import time
    import httpx
    url = os.environ.get("RENDER_EXTERNAL_URL") or os.environ.get("KEEP_AWAKE_URL")
    if not url or os.environ.get("KEEP_AWAKE", "true").lower() == "false":
        return
    while True:
        time.sleep(600)
        try:
            httpx.get(url.rstrip("/") + "/api/health", timeout=20)
        except Exception as e:
            print(f"[keep-awake] ping failed: {str(e)[:120]}")


def _adopt_shoot_rules_v4(s):
    """One time: the approved v4 shoot rules (house look + studio rules) replace older Admin-edited text; the old text is
    kept under *_before_v4 so nothing is lost. Plans made with the old rules are marked stale so they are redone."""
    from .db import get_setting, set_setting, LibProduct
    if get_setting(s, "shoot_rules_version", 0) >= 4:
        return
    for k in ("static_rules", "house_look"):
        old = (get_setting(s, k, "") or "").strip()
        if old:
            set_setting(s, f"{k}_before_v4", old)
            set_setting(s, k, "")
    for lp in s.query(LibProduct).all():
        if (lp.data or {}).get("plan"):
            lp.data = {**lp.data, "plan": {**lp.data["plan"], "stale": True}}
    set_setting(s, "shoot_rules_version", 4)
    s.commit()


@asynccontextmanager
async def lifespan(_app):
    from .connectors import dbsync
    dbsync.restore_on_boot()                        # free plan: the database file lives on Drive
    init_db()
    with SessionLocal() as s:
        seed(s, config.OWNER_EMAIL.lower(), hash_pw(config.OWNER_PASSWORD))
        _adopt_shoot_rules_v4(s)
    if config.RUN_WORKER:
        pipeline.start_background()
        import threading
        from .connectors import mirror
        threading.Thread(target=mirror.sweep_forever, daemon=True, name="mirror-sweep").start()
        threading.Thread(target=_keep_awake, daemon=True, name="keep-awake").start()
    import threading as _th
    _th.Thread(target=dbsync.loop_forever, daemon=True, name="db-backup").start()
    yield
    dbsync.backup(force=True)                       # last copy on shutdown / redeploy


app = FastAPI(title="Skyblue Product Studio", docs_url="/api/docs", lifespan=lifespan)
from fastapi.middleware.gzip import GZipMiddleware
app.add_middleware(GZipMiddleware, minimum_size=1000)


@app.middleware("http")
async def _activity(request: Request, call_next):
    if not request.url.path.startswith("/api/health"):
        config.touch()                              # a person is using the tool
    return await call_next(request)
app.add_middleware(SessionMiddleware, secret_key=config.SECRET_KEY, same_site="lax",
                   https_only=config.env("COOKIE_SECURE", "true") == "true", max_age=60 * 60 * 24 * 14)

PAGES = {"index": "index.html", "admin": "admin.html", "login": "login.html"}


@app.exception_handler(HTTPException)
def http_err(request: Request, exc: HTTPException):
    if exc.status_code == 401 and not request.url.path.startswith("/api/"):
        return RedirectResponse("/login")
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)


# ---------------------------------------------------------------- pages
@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    if not current_user(request):
        return RedirectResponse("/login")
    return FileResponse(config.WEB_DIR / "index.html")


@app.get("/index.html")
def index_alias():
    return RedirectResponse("/")


@app.get("/admin.html")
def admin_page(u=Depends(need("admin"))):
    return FileResponse(config.WEB_DIR / "admin.html")


@app.get("/login", response_class=HTMLResponse)
def login_page():
    return FileResponse(config.WEB_DIR / "login.html")


@app.get("/zoom.js")
def zoom_js():
    return FileResponse(config.WEB_DIR / "zoom.js", media_type="application/javascript")


@app.get("/ux.js")
def ux_js():
    return FileResponse(config.WEB_DIR / "ux.js", media_type="application/javascript")


@app.get("/studio.css")
def css():
    return FileResponse(config.WEB_DIR / "studio.css", media_type="text/css")


@app.get("/files/{rel:path}")
def files(rel: str, w: int = 0, u=Depends(need("viewer"))):
    """?w=<px>: a small, cached copy for thumbnails and the gallery (much faster pages); no w = the full image."""
    try:
        p = storage.path(rel)
    except ValueError:
        raise HTTPException(404)
    if not p.exists():
        raise HTTPException(404)
    if w and rel.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
        w = max(120, min(int(w), 1200))
        tp = storage.path(f"_thumbs/{w}/{rel}")
        try:
            if not tp.exists() or tp.stat().st_mtime < p.stat().st_mtime:
                from PIL import Image, ImageOps
                im = ImageOps.exif_transpose(Image.open(p)).convert("RGB")
                if im.width > w:
                    im = im.resize((w, max(1, round(im.height * w / im.width))), Image.LANCZOS)
                tp.parent.mkdir(parents=True, exist_ok=True)
                im.save(tp.with_suffix(".tmp"), "JPEG", quality=82)
                tp.with_suffix(".tmp").replace(tp)
            return FileResponse(tp, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})
        except Exception:
            pass                                          # any problem: serve the original
    return FileResponse(p, headers={"Cache-Control": "private, max-age=86400"})


@app.get("/api/health")
def health():
    from .connectors import mirror
    from .connectors import dbsync as _ds
    db = ("postgres (permanent)" if config.DATABASE_URL.startswith("postgresql")
          else "sqlite, backed up to Drive" if _ds.enabled() else "sqlite (wiped on redeploy)")
    return {"ok": True, "version": config.APP_VERSION, "provider": config.PROVIDER, "worker": config.RUN_WORKER,
            "database": db, "mirror_pending": mirror.pending(), "idle": config.idle(),
            "db_backup": __import__("app.connectors.dbsync", fromlist=["status"]).status(),
            "vision_model": config.model_name(config.MODEL_VISION)}


# ---------------------------------------------------------------- auth
class LoginIn(BaseModel):
    email: str
    password: str


@app.post("/api/login")
def api_login(body: LoginIn, request: Request):
    u = login(body.email, body.password)
    if not u:
        raise HTTPException(400, "Email or password is wrong")
    request.session["uid"] = u.id
    return {"ok": True, "role": u.role}


@app.post("/api/logout")
def api_logout(request: Request):
    request.session.clear()
    return {"ok": True}


@app.get("/api/me")
def me(u=Depends(need("viewer"))):
    return {"email": u.email, "role": u.role}


class AcceptIn(BaseModel):
    token: str
    password: str


@app.post("/api/invite/accept")
def accept(body: AcceptIn, request: Request):
    if len(body.password) < 10:
        raise HTTPException(400, "Use at least 10 characters")
    with SessionLocal() as s:
        u = s.scalars(select(User).where(User.invite_token == body.token, User.invite_token != "")).first()
        if not u:
            raise HTTPException(400, "This invite link is no longer valid")
        u.password_hash, u.invite_token, u.active = hash_pw(body.password), "", True
        log(s, u.email, "Accepted invite")
        s.commit()
        request.session["uid"] = u.id
    return {"ok": True}


# ---------------------------------------------------------------- studio
def img_url(rel: str) -> str:
    """?v=<file time>: a regenerated image saved under the same name gets a new URL, so the browser shows it fresh"""
    if not rel:
        return ""
    try:     # never restore from Drive here: a list of 200 products used to download every missing file inside one request
        p = config.STORAGE_DIR / rel
        v = int(p.stat().st_mtime) if p.exists() else 0
    except Exception:
        v = 0
    return f"/files/{rel}?v={v}"


def product_brief(p: Product) -> dict:
    done = sum(1 for sh in p.shots if sh.status in ("pass", "fail", "approved", "unchecked"))
    d = p.data or {}
    return {"id": p.id, "code": p.code, "name": p.name, "brand": d.get("brand_label") or p.brand_id, "stage": p.stage,
            "done": done, "error": p.error, "updated": p.updated.isoformat() if p.updated else "",
            "v2": bool(d.get("v2")), "priority": d.get("priority"), "paused": bool(d.get("paused")),
            "shots_wanted": d.get("shots") or [],
            "sv": [[sh.no, sh.attempts or 0, sh.status, sh.image_path or ""] for sh in p.shots]}   # Studio refreshes on change


def v2_summary(s) -> dict:
    from .db import LibImage as _LI
    items = get_setting(s, "shoot_list", []) or []
    keys = [i["key"] for i in items if i.get("key")]
    # one query, not one per shoot-sheet code (144 round trips to the database on every 2.5s refresh)
    have = set(s.scalars(select(_LI.key).where(_LI.primary == True, _LI.cut_status.in_(["pending", "ok", "check"]))))  # noqa: E712
    ready = sum(1 for k in keys if k in have)
    return {"shoot": len(items), "in_master": len(keys), "ready": ready, "cutouts": False}


@app.get("/api/state")
def state(u=Depends(need("viewer"))):
    with SessionLocal() as s:
        today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        spend_today = float(s.scalar(select(func.coalesce(func.sum(Usage.cost), 0.0)).where(Usage.ts >= today)) or 0)
        prods = list(s.scalars(select(Product).where(Product.stage != "rejected")
                               .options(selectinload(Product.shots)).order_by(Product.id)))   # one query, not one per product
        srcs = list(s.scalars(select(Source).order_by(Source.id.desc())))
        mode = "v2"                                       # one flow: every product goes through the Library and its analysis
        counts = {}
        for p in prods:
            counts.setdefault(p.source_id, 0)
            counts[p.source_id] += 1
        return {
            "user": {"email": u.email, "role": u.role},
            "autopilot": {k: get_setting(s, k) for k in ("autopilot", "auto_approve", "retries", "publish_shopify")},
            "spend_today": round(spend_today, 2), "spend_month": round(pipeline.month_spend(s), 2),
            "usd_inr": get_setting(s, "usd_inr", 88.0), "daily_budget": get_setting(s, "daily_budget", 3.0),
            "cost_mode": get_setting(s, "cost_mode", "economy"),
            "budget": get_setting(s, "budget_month", 150),
            "sources": [{"id": x.id, "type": x.type, "name": x.name, "detail": x.detail, "watch": x.watch,
                         "status": x.status, "error": x.error, "count": counts.get(x.id, 0)} for x in srcs],
            # products waiting for review (or regenerating from the Review tab) live on the Review page only
            "queue": sorted([product_brief(p) for p in prods if p.stage in ("queue", "gen", "error", "needs_photo")
                             and (p.data or {}).get("v2") and not (p.data or {}).get("from_review")],
                            key=lambda q: (q["priority"] if q["priority"] is not None else 10_000, q["id"])),
            "review": [product_brief(p) for p in prods if (p.stage == "review" or (p.data or {}).get("from_review"))
                       and p.stage in ("queue", "gen", "review", "error") and (p.data or {}).get("v2")],
            "review_count": sum(1 for p in prods if p.stage == "review" and (p.data or {}).get("v2")),
            "pipeline_mode": mode, "v2": v2_summary(s),
            # Saved output = approved and not yet on Shopify; once pushed it lives on the Shopify page only
            "saved": [product_brief(p) for p in reversed(prods) if p.stage == "saved" and not p.shopify_id
                      and ((p.data or {}).get("shopify") or {}).get("status") != "pushed"][:200],
        }


@app.get("/api/products/{pid}")
def product(pid: int, u=Depends(need("viewer"))):
    with SessionLocal() as s:
        p = s.get(Product, pid)
        if not p:
            raise HTTPException(404, "Product not found")
        shots = {sh.no: sh for sh in p.shots}
        _key = (p.data or {}).get("lib_key") or ""
        _sent = {r for sh in p.shots for r in (((sh.qc or {}).get("sent") or {}).get("photos") or [])}
        id_of = {i.path: i.id for i in s.scalars(select(library.LibImage).where(
            library.LibImage.key == _key, library.LibImage.path.in_(list(_sent))))} if _sent and _key else {}
        return {**product_brief(p), "raw": img_url(p.raw_path), "shot_refs": _shot_refs_view(s, p),
                "variant_of": (p.data or {}).get("variant_base_code") if (p.data or {}).get("variant_of") else None,
                "variant_suggest": _variant_suggestions(s, p),
                "extras": [{**e, "url": img_url(e["path"])} for e in ((p.data or {}).get("extras") or []) if e.get("path")], "analysis": p.analysis, "data": p.data, "cost": round(p.cost, 3),
                "category": p.category_id, "shopify_id": p.shopify_id,
                "shots": [{"no": no, "kind": (shots[no].kind if no in shots else kind),      # the label follows the stored shot
                           "status": shots[no].status if no in shots else "wait",
                           "image": img_url(shots[no].image_path) if no in shots else "",
                           "qc": shots[no].qc if no in shots else {}, "attempts": shots[no].attempts if no in shots else 0,
                           "model": shots[no].model if no in shots else "",
                           "prompt": shots[no].prompt if no in shots else "",
                           "override": ((p.data or {}).get("prompt_override") or {}).get(str(no), ""),
                           "sent": [img_url(r) for r in (((shots[no].qc or {}).get("sent") or {}).get("photos") or [])]
                                   if no in shots else [],
                           "sent_ids": [id_of.get(r) for r in (((shots[no].qc or {}).get("sent") or {}).get("photos") or [])]
                                       if no in shots else [],
                           "sent_hero": bool(((shots[no].qc or {}).get("sent") or {}).get("hero")) if no in shots else False}
                          for no, kind in pipeline.SHOT_NAMES.items()],
                "trace": _trace(s, p)}


def _trace(s, p) -> dict:
    """Everything the tool used for this product, stage by stage, so a person can see where accuracy is lost."""
    from .db import LibImage as _LI, LibProduct as _LP
    key = (p.data or {}).get("lib_key")
    if not key:
        return {"photos": [], "discarded": [], "plan": None}
    lp = s.scalar(select(_LP).where(_LP.key == key))
    imgs = list(s.scalars(select(_LI).where(_LI.key == key, _LI.dup_of.is_(None))))
    row = lambda i: {"id": i.id, "src": img_url(i.path), "name": i.src_name, "w": i.w, "h": i.h, "source": i.source,  # noqa: E731
                     "angle": (i.meta or {}).get("angle", ""), "sharpness": (i.meta or {}).get("sharpness"),
                     "flags": (i.meta or {}).get("flags", []), "primary": i.primary,
                     "override": bool((i.meta or {}).get("override")),
                     "reason": ((i.meta or {}).get("discarded") or {}).get("reason", "")}
    rec = (lp.data or {}).get("plan") if lp else None
    plan = None
    if rec:
        j = rec.get("json") or {}
        plan = {"model": rec.get("model"), "at": rec.get("at"), "approved": rec.get("approved"), "stale": rec.get("stale"),
                "review": bool(j.get("review_needed")), "why": j.get("review_reason", ""),
                "identity": j.get("identity"), "appearance": j.get("appearance"), "must_keep": j.get("must_keep"),
                "risks": j.get("risks"), "best_reference": j.get("best_reference"), "key": key}
    return {"photos": [row(i) for i in imgs if not (i.meta or {}).get("discarded") and i.cut_status != "skip"],
            "discarded": [row(i) for i in imgs if (i.meta or {}).get("discarded") or i.cut_status == "skip"],
            "plan": plan, "key": key}


class PromptIn(BaseModel):
    prompt: str = ""


@app.put("/api/products/{pid}/prompt/{no}")
def set_prompt(pid: int, no: int, body: PromptIn, u=Depends(need("editor"))):
    """Your own version of one shot's prompt (empty = go back to the planned prompt)."""
    if no not in pipeline.SHOT_NAMES:
        raise HTTPException(400, "Shot must be 1-4")
    with SessionLocal() as s:
        p = _get(s, pid)
        ov = dict((p.data or {}).get("prompt_override") or {})
        if body.prompt.strip():
            ov[str(no)] = body.prompt.strip()[:8000]
        else:
            ov.pop(str(no), None)
        p.data = {**(p.data or {}), "prompt_override": ov}
        log(s, u.email, f"{p.code} shot {no}: prompt {'edited' if body.prompt.strip() else 'reset to the plan'}")
        s.commit()
    return {"ok": True}


class SourceIn(BaseModel):
    type: str
    link: str = ""
    brand: str = ""
    code_from: str = ""
    watch: bool = True


TYPE_NAMES = {"drive": "Google Drive", "catalogue": "Brand catalogue", "files": "Uploaded files",
              "sheet": "Sheet / CSV", "shopify": "Shopify", "url": "Web link"}


def _scan_async(sid: int):
    def run():
        with SessionLocal() as s:
            ingest.scan(s, s.get(Source, sid))
    threading.Thread(target=run, daemon=True).start()


@app.post("/api/sources")
def add_source(body: SourceIn, u=Depends(need("editor"))):
    if body.type not in TYPE_NAMES or body.type == "files":
        raise HTTPException(400, "Unknown input type")
    if body.type != "shopify" and not body.link.strip():
        raise HTTPException(400, "Paste a link first")
    with SessionLocal() as s:
        src = Source(type=body.type, name=TYPE_NAMES[body.type], detail=body.link.replace("https://", "")[:200],
                     config={"link": body.link.strip(), "brand": "" if body.brand.lower() in ("", "detect") else body.brand.lower(),
                             "code_from": body.code_from}, watch=body.watch and body.type in ("drive", "sheet", "shopify"))
        s.add(src)
        log(s, u.email, f"Added {src.name}: {src.detail}")
        s.commit()
        sid = src.id
    _scan_async(sid)
    return {"ok": True, "id": sid}


@app.post("/api/sources/upload")
async def upload(files: list[UploadFile] = File(...), brand: str = Form(""), u=Depends(need("editor"))):
    payload = [(f.filename or "file", await f.read()) for f in files]
    with SessionLocal() as s:
        src = Source(type="files", name="Uploaded files", detail=f"{len(payload)} file(s) · {payload[0][0]}"[:200],
                     config={"brand": "" if brand.lower() in ("", "detect") else brand.lower()}, status="ok", last_scan=now())
        s.add(src)
        s.flush()
        n = ingest.ingest_files(s, src, payload)
        log(s, u.email, f"Uploaded {len(payload)} file(s): {n} product codes")
        s.commit()
    return {"ok": True, "added": n}


@app.delete("/api/sources/{sid}")
def del_source(sid: int, u=Depends(need("editor"))):
    with SessionLocal() as s:
        src = s.get(Source, sid)
        if src:
            src.watch = False
            log(s, u.email, f"Stopped watching {src.name}")
            s.commit()
    return {"ok": True}


@app.post("/api/sources/{sid}/rescan")
def rescan(sid: int, u=Depends(need("editor"))):
    _scan_async(sid)
    return {"ok": True}


class AutoIn(BaseModel):
    pipeline_mode: str | None = None
    autopilot: bool | None = None
    auto_approve: bool | None = None
    publish_shopify: bool | None = None
    retries: int | None = None


@app.post("/api/autopilot")
def autopilot(body: AutoIn, u=Depends(need("editor"))):
    with SessionLocal() as s:
        for k, v in body.model_dump(exclude_none=True).items():
            if k != "pipeline_mode":                      # there is one flow now; an old switch value is ignored
                set_setting(s, k, v)
        if body.autopilot:
            pipeline.STOP.clear()
        if body.autopilot is not None:
            log(s, u.email, "Autopilot " + ("on" if body.autopilot else "off"))
        s.commit()
    return {"ok": True}


def _get(s, pid) -> Product:
    p = s.get(Product, pid)
    if not p:
        raise HTTPException(404, "Product not found")
    return p


@app.post("/api/products/{pid}/run")
def run_now(pid: int, u=Depends(need("editor"))):
    with SessionLocal() as s:
        p = _get(s, pid)
        if not p.raw_path:
            raise HTTPException(400, "This product has no raw photo yet")
        p.data, p.stage, p.error = {**(p.data or {}), "run_now": True}, "queue", ""
        s.commit()
    pipeline.STOP.clear()
    return {"ok": True}


# ---------------------------------------------------------------- Review tab
CLAIM_SECONDS = 120


def _claim_of(p, me: str = ""):
    c = (p.data or {}).get("review_by") or {}
    try:
        fresh = c and (datetime.utcnow() - datetime.fromisoformat(c.get("at", ""))).total_seconds() < CLAIM_SECONDS
    except ValueError:
        fresh = False
    return c.get("email") if fresh and c.get("email") != me else None


@app.get("/api/review")
def review_list(u=Depends(need("viewer"))):
    """Products waiting for review (and the ones regenerating from the Review tab), oldest first."""
    with SessionLocal() as s:
        prods = [p for p in s.scalars(select(Product).where(Product.stage.in_(["review", "queue", "gen", "error"]))
                                     .options(selectinload(Product.shots)).order_by(Product.id))
                 if p.stage == "review" or (p.data or {}).get("from_review")]
        out = []
        for p in prods:
            shots = sorted((sh for sh in p.shots if sh.image_path), key=lambda x: x.no)
            fails = sum(1 for sh in shots if sh.status == "fail")
            out.append({"id": p.id, "code": p.code, "name": p.name, "stage": p.stage,
                        "brand": (p.data or {}).get("brand_label") or p.brand_id,
                        "thumb": img_url(shots[0].image_path) if shots else "",
                        "made": [sh.no for sh in shots], "locked": [sh.no for sh in shots if sh.status == "approved"],
                        "fails": fails, "busy": p.stage in ("queue", "gen"), "error": p.error if p.stage == "error" else "",
                        "by": _claim_of(p, u.email), "updated": p.updated.isoformat() if p.updated else ""})
        return {"items": out, "lane": bool(get_setting(s, "review_lane", False))}


@app.post("/api/products/{pid}/claim")
def review_claim(pid: int, u=Depends(need("editor"))):
    """'Being reviewed by …': refreshed every 30 s while a person has the product open; expires after 2 minutes."""
    with SessionLocal() as s:
        p = _get(s, pid)
        other = _claim_of(p, u.email)
        if not other:
            p.data = {**(p.data or {}), "review_by": {"email": u.email, "at": datetime.utcnow().isoformat()}}
            s.commit()
        return {"ok": True, "by": other}


@app.post("/api/products/{pid}/shots/{no}/lock")
def review_lock(pid: int, no: int, u=Depends(need("editor"))):
    """Lock (approve) one shot, or unlock it again."""
    with SessionLocal() as s:
        p = _get(s, pid)
        sh = next((x for x in p.shots if x.no == no and x.image_path), None)
        if sh is None:
            raise HTTPException(400, "That shot has no image yet")
        if sh.status == "approved":
            sh.status = "pass" if all(((sh.qc or {}).get("checks") or {"x": True}).values()) else "fail"
        else:
            sh.status = "approved"
        log(s, u.email, f"{'Locked' if sh.status == 'approved' else 'Unlocked'} {p.code} shot {no}")
        dbsync.soon()
        s.commit()
        return {"ok": True, "status": sh.status}


@app.post("/api/products/{pid}/shots/{no}/diagnose")
def review_diagnose(pid: int, no: int, u=Depends(need("editor"))):
    """Find the root cause of a weak shot before regenerating it: one vision check of the shot against the input photos,
    the QC result and the brief. The answer is kept on the shot (the 'flashcard')."""
    from . import planner
    from .providers import get_provider
    with SessionLocal() as s:
        p = _get(s, pid)
        sh = next((x for x in p.shots if x.no == no and x.image_path), None)
        if sh is None:
            raise HTTPException(400, "That shot has no image yet")
        key = (p.data or {}).get("lib_key") or ""
        sent = list((((sh.qc or {}).get("sent") or {}).get("photos") or []))
        imgs = list(s.scalars(select(library.LibImage).where(library.LibImage.key == key, library.LibImage.dup_of.is_(None),
                                                             library.LibImage.cut_status != "skip"))) if key else []
        by_path = {i.path: i for i in imgs}
        order = [by_path[r] for r in sent if r in by_path] + [i for i in imgs if i.path not in sent]
        photos = []
        for i in order[:6]:
            try:
                photos.append((i.id, storage.read(i.path), "sent" if i.path in sent else "other"))
            except Exception:
                continue
        qc = sh.qc or {}
        fails = [f"{k}: {(qc.get('reasons') or {}).get(k, 'failed')}" for k, v in (qc.get("checks") or {}).items() if not v]
        lp = s.scalar(select(LibProduct).where(LibProduct.key == key)) if key else None
        plan = (((lp.data or {}).get("plan") or {}).get("json") or {}) if lp else {}
        info = {"kind": sh.kind, "qc_text": "; ".join(fails) if fails else "all checks passed",
                "facts": planner.qc_facts(plan) if plan else "", "brief": sh.prompt or ""}
        gen = storage.read(sh.image_path)
        s.commit()
    prov = get_provider()
    try:
        d = prov.diagnose_shot(gen, photos, info)
    except Exception as e:
        raise HTTPException(502, f"Couldn't analyse this shot: {str(e)[:200]}")
    with SessionLocal() as s:
        p = _get(s, pid)
        sh = next((x for x in p.shots if x.no == no), None)
        d["at"] = datetime.utcnow().isoformat()
        sh.qc = {**(sh.qc or {}), "diagnosis": d}
        pipeline._charge(s, p, "qc", config.model_name(config.MODEL_VISION), config.COST_VISION, sh)
        log(s, u.email, f"Root-cause check on {p.code} shot {no}: {d.get('cause')}")
        s.commit()
    return d


class ApproveIn(BaseModel):
    save_now: bool = False
    make: list[int] | None = None       # shots the button says it will make (from the screen)


@app.post("/api/products/{pid}/approve")
def approve(pid: int, body: ApproveIn | None = None, u=Depends(need("editor"))):
    body = body or ApproveIn()
    with SessionLocal() as s:
        p = _get(s, pid)
        if not any(sh.image_path for sh in p.shots):
            raise HTTPException(400, "Nothing generated yet")
        have = {sh.no for sh in p.shots if sh.image_path}
        missing = [n for n in pipeline.requested_shots(s, p) if n not in have]
        if body.make:
            have = {sh.no for sh in p.shots if sh.image_path}
            missing = sorted({int(n) for n in body.make if int(n) in pipeline.SHOT_NAMES and int(n) not in have})
        if missing and not body.save_now:
            # approve what exists, then make the remaining shots; the product is saved once they are done
            for sh in p.shots:
                if sh.image_path:
                    sh.status = "approved"
            p.data = {**(p.data or {}), "run_now": True, "only_shots": missing}
            p.stage, p.error = "queue", ""
            log(s, u.email, f"Approved {p.code} so far, generating shots {missing}")
            s.commit()
            pipeline.STOP.clear()
            return {"ok": True, "generating": missing}
        pipeline.approve(s, p, u.email)
        dbsync.soon()
    return {"ok": True}


@app.post("/api/stop")
def stop(u=Depends(need("editor"))):
    """Stop button: autopilot off, cancel waiting jobs, current product stops before its next image."""
    pipeline.STOP.set()
    with SessionLocal() as s:
        set_setting(s, "autopilot", False)
        for p in s.scalars(select(Product).where(Product.stage.in_(["queue", "gen"]))):
            if (p.data or {}).get("run_now"):
                p.data = {k: v for k, v in p.data.items() if k not in ("run_now", "only_shots")}
        log(s, u.email, "Stopped all generation")
        s.commit()
    return {"ok": True}


@app.delete("/api/products/{pid}")
def remove(pid: int, u=Depends(need("editor"))):
    with SessionLocal() as s:
        p = _get(s, pid)
        if p.stage == "gen":
            raise HTTPException(400, "This product is generating. Press Stop first, then remove it.")
        log(s, u.email, f"Removed {p.code} from the queue")
        s.delete(p)
        s.commit()
    return {"ok": True}


class RegenIn(BaseModel):
    shot: int
    note: str = ""
    from_review: bool = False         # Review tab: the product stays in the Review list while it regenerates


@app.post("/api/products/{pid}/regenerate")
def regenerate(pid: int, body: RegenIn, u=Depends(need("editor"))):
    with SessionLocal() as s:
        p = _get(s, pid)
        for sh in p.shots:
            if sh.no == body.shot:
                sh.status, sh.note = "wait", body.note.strip()[:500]
                scene = ((sh.qc or {}).get("v2") or {}).get("scene")
                if scene and "pool" in ((sh.qc or {}).get("v2") or {}).get("how", ""):
                    from .v2 import retire_scene
                    retire_scene(s, scene)          # you didn't like it: never reuse it for other products
        if body.shot != 1:
            # asking for shot 2/3/4 again means the hero is accepted: it becomes the approved anchor for the new shot
            for sh in p.shots:
                if sh.no == 1 and sh.image_path and sh.status in ("pass", "unchecked", "fail"):
                    sh.status = "approved"
        p.data = {**{k: v for k, v in (p.data or {}).items() if k != "from_review"}, "run_now": True,
                  "only_shots": [body.shot], "paused": False, **({"from_review": True} if body.from_review else {})}
        p.stage, p.error = "queue", ""
        log(s, u.email, f"Regenerate {p.code} shot {body.shot}" + (f": {body.note[:80]}" if body.note else ""))
        s.commit()
    pipeline.STOP.clear()
    return {"ok": True}


@app.post("/api/products/{pid}/reject")
def reject(pid: int, u=Depends(need("editor"))):
    with SessionLocal() as s:
        p = _get(s, pid)
        p.stage = "rejected"
        log(s, u.email, f"Rejected {p.code}")
        s.commit()
    return {"ok": True}


# ---------------------------------------------------------------- admin: live prompt preview
@app.get("/api/admin/rules/preview")
def preview(shot: int = 1, product_id: int | None = None, u=Depends(need("admin"))):
    """The prompt that is really sent for this product and slot: written from its analysed plan, the fixed slot rules
    and the house look. (The old rule-sheet preview showed a prompt that generation never used.)"""
    from . import planner
    from .db import LibProduct as _LP
    with SessionLocal() as s:
        kind = pipeline.SHOT_NAMES.get(max(1, min(4, shot)), "hero")
        cands = [s.get(Product, product_id)] if product_id else list(s.scalars(select(Product).order_by(Product.id.desc()).limit(60)))
        p = lp = rec = None
        for c in cands:                                   # the most recent product that has been analysed
            if c is None:
                continue
            l = s.scalar(select(_LP).where(_LP.key == ((c.data or {}).get("lib_key") or "")))
            r = ((l.data or {}).get("plan") if l else None) or {}
            p = p or c
            if r.get("status") == "ok":
                p, lp, rec = c, l, r
                break
        if not p:
            return {"prompt": "Add a product first to preview its prompt."}
        if not rec:
            return {"product": p.code, "version": 0, "prompt": "This product has not been analysed yet. Its prompt is written from the analysis."}
        return {"product": p.code, "version": 0, "kind": kind,
                "prompt": planner.render(planner.for_product(rec["json"], lp), kind, planner.static_rules(s), anchored=kind != "hero",
                                         look=planner.house_look(s))}


# ---------------------------------------------------------------- admin: library
@app.get("/api/admin/library/{table}")
def lib_list(table: str, u=Depends(need("admin"))):
    if table not in LIB_TABLES:
        raise HTTPException(404)
    with SessionLocal() as s:
        return [r.data for r in s.scalars(select(LibraryRow).where(LibraryRow.table == table).order_by(LibraryRow.key))]


@app.put("/api/admin/library/{table}/{key}")
def lib_put(table: str, key: str, row: dict, u=Depends(need("admin"))):
    if table not in LIB_TABLES:
        raise HTTPException(404)
    row[LIB_TABLES[table]] = key
    if table == "brands" and "shots" in row and not isinstance(row["shots"], dict):
        # the generic table editor sends every field as text: keep shot cards as cards, never as a string
        try:
            v = __import__("json").loads(row["shots"]) if isinstance(row["shots"], str) else None
        except Exception:
            v = None
        if isinstance(v, dict):
            row["shots"] = v
        else:
            row.pop("shots")
    with SessionLocal() as s:
        r = s.scalars(select(LibraryRow).where(LibraryRow.table == table, LibraryRow.key == key)).first()
        if r:
            r.data = {**r.data, **row}
        else:
            s.add(LibraryRow(table=table, key=key, data=row))
        log(s, u.email, f"Saved {table[:-1]} {key}")
        restaled = 0
        if table == "brands":
            # A brand edit (props, scenes, palette...) must reach the next generation: plans made before it are
            # cached and were silently reused, so the change never showed up. Re-analyse this brand's products.
            from .brands import products_of
            from .planner import mark_stale
            s.flush()
            prods = list(s.scalars(select(LibProduct))) if key == "_default" else products_of(s, key)
            for lp in prods:
                if (lp.data or {}).get("plan"):
                    mark_stale(s, lp.key)
                    restaled += 1
        s.commit()
    return {"ok": True, "replanned": restaled}


@app.delete("/api/admin/library/{table}/{key}")
def lib_del(table: str, key: str, u=Depends(need("admin"))):
    with SessionLocal() as s:
        r = s.scalars(select(LibraryRow).where(LibraryRow.table == table, LibraryRow.key == key)).first()
        if r:
            s.delete(r)
            log(s, u.email, f"Deleted {table[:-1]} {key}")
            s.commit()
    return {"ok": True}


# ---------------------------------------------------------------- admin: keys, settings, tests
@app.get("/api/admin/keys")
def keys(u=Depends(need("admin"))):
    return secrets.masked()


class KeyIn(BaseModel):
    name: str
    value: str


@app.put("/api/admin/keys")
def put_key(body: KeyIn, u=Depends(need("owner"))):
    if body.name not in secrets.KNOWN:
        raise HTTPException(400, "Unknown key")
    secrets.set_secret(body.name, body.value.strip())
    with SessionLocal() as s:
        log(s, u.email, f"Updated {body.name}")
        s.commit()
    return {"ok": True}


@app.post("/api/admin/test/{what}")
def test_conn(what: str, u=Depends(need("admin"))):
    try:
        if what == "gemini":
            from .providers import get_provider
            return {"ok": True, "message": get_provider().test()}
        if what == "google":
            from .connectors import google
            return {"ok": True, "message": google.test()}
        if what == "openrouter":
            from .providers import openrouter
            return {"ok": True, "message": openrouter.test()}
        if what == "shopify":
            from .connectors import shopify
            return {"ok": True, "message": shopify.test()}
    except Exception as e:
        return {"ok": False, "message": str(e)[:400]}
    raise HTTPException(404)


SETTING_KEYS = ["library_autoscan", "library_focus", "library_drive_copy", "auto_approve", "retries", "publish_shopify", "shopify_replace_images", "budget_month", "budget_action", "model_hero_detail",
                "model_other", "file_naming", "min_raw_px", "output_drive_folder", "cost_mode", "default_shots",
                "max_cost_product", "daily_budget", "hero_gate", "qc_mode", "usd_inr",
                "model_hero", "model_detail", "model_use_case", "model_lifestyle", "escalate_model",
                "plan_review", "model_planner", "model_vision", "hero_real_pixels", "reuse_inputs", "max_attempts_shot", "reuse_min_px", "model_edit", "static_rules", "house_look", "house_sets", "hero_review",
                "use_openrouter", "use_shopify", "use_drive", "use_websites", "auto_prepare", "auto_send_studio", "store_first", "auto_photo_split", "review_lane"]


@app.get("/api/admin/settings")
def get_settings(u=Depends(need("admin"))):
    from .planner import static_rules
    with SessionLocal() as s:
        out = {k: get_setting(s, k) for k in SETTING_KEYS}
        out["static_rules"] = static_rules(s)
        from .planner import house_look
        out["house_look"] = house_look(s)
        from .planner import house_sets
        out["house_sets"] = house_sets(s)
        out["plan_review"] = get_setting(s, "plan_review", "never")
        out["auto_photo_split"] = get_setting(s, "auto_photo_split", True)
        out["review_lane"] = bool(get_setting(s, "review_lane", False))
        for k, d in (("use_openrouter", False), ("use_shopify", True), ("use_drive", True), ("use_websites", True)):
            out[k] = get_setting(s, k, d)
        return out


@app.put("/api/admin/settings")
def put_settings(body: dict, u=Depends(need("admin"))):
    from .providers.gemini import _image_only
    for k in ("model_vision", "model_planner"):
        if _image_only(str(body.get(k) or "")):
            raise HTTPException(400, f"'{body[k]}' only makes pictures - it can't check images or write text. "
                                     f"Use it in the image (shot) model fields only; for "
                                     f"{'Vision / QC' if k == 'model_vision' else 'Research / planner'} use e.g. "
                                     f"openrouter:google/gemini-3-flash-preview.")
    with SessionLocal() as s:
        for k, v in body.items():
            if k in SETTING_KEYS:
                set_setting(s, k, v)
        log(s, u.email, "Updated settings: " + ", ".join(k for k in body if k in SETTING_KEYS))
        s.commit()
    return {"ok": True}


# ---------------------------------------------------------------- admin: repositories
class RepoIn(BaseModel):
    use: str
    type: str
    name: str
    path: str
    watch: bool = True


@app.get("/api/admin/repositories")
def repos(u=Depends(need("admin"))):
    with SessionLocal() as s:
        return [{"id": r.id, "use": r.use, "type": r.type, "name": r.name, "path": r.path, "watch": r.watch, "status": r.status}
                for r in s.scalars(select(Repository).order_by(Repository.id))]


@app.post("/api/admin/repositories")
def add_repo(body: RepoIn, u=Depends(need("admin"))):
    with SessionLocal() as s:
        r = Repository(**body.model_dump())
        s.add(r)
        if body.use == "Saved output" and body.type == "Google Drive":
            set_setting(s, "output_drive_folder", body.path)
        if body.use.startswith("Input") and body.type in ("Google Drive", "Google Sheet"):
            t = "drive" if body.type == "Google Drive" else "sheet"
            s.add(Source(type=t, name=body.name, detail=body.path[:200], config={"link": body.path}, watch=body.watch))
        r.status = "ok"
        log(s, u.email, f"Added repository {body.name}")
        s.commit()
        return {"ok": True, "id": r.id}


@app.delete("/api/admin/repositories/{rid}")
def del_repo(rid: int, u=Depends(need("admin"))):
    with SessionLocal() as s:
        r = s.get(Repository, rid)
        if r:
            s.delete(r)
            log(s, u.email, f"Removed repository {r.name}")
            s.commit()
    return {"ok": True}


# ---------------------------------------------------------------- admin: team, usage, activity
class InviteIn(BaseModel):
    email: str
    role: str = "editor"


@app.get("/api/admin/team")
def team(u=Depends(need("admin"))):
    with SessionLocal() as s:
        return [{"id": x.id, "email": x.email, "role": x.role, "active": x.active, "pending": bool(x.invite_token)}
                for x in s.scalars(select(User).order_by(User.id))]


@app.post("/api/admin/team")
def invite(body: InviteIn, request: Request, u=Depends(need("admin"))):
    if body.role not in ("admin", "editor", "viewer"):
        raise HTTPException(400, "Role must be admin, editor or viewer")
    email = body.email.strip().lower()
    with SessionLocal() as s:
        x = s.scalars(select(User).where(User.email == email)).first() or User(email=email)
        x.role, x.invite_token, x.active = body.role, new_token(), False
        s.add(x)
        log(s, u.email, f"Invited {email} as {body.role}")
        s.commit()
        link = str(request.base_url).rstrip("/") + f"/login?invite={x.invite_token}"
    return {"ok": True, "link": link}


@app.patch("/api/admin/team/{uid}")
def set_role(uid: int, body: dict, u=Depends(need("admin"))):
    with SessionLocal() as s:
        x = s.get(User, uid)
        if not x or x.role == "owner":
            raise HTTPException(400, "The owner cannot be changed")
        if body.get("role") in ("admin", "editor", "viewer"):
            x.role = body["role"]
        if body.get("remove"):
            x.active, x.invite_token = False, ""
        log(s, u.email, f"Updated {x.email}")
        s.commit()
    return {"ok": True}


@app.get("/api/admin/usage")
def usage(u=Depends(need("admin"))):
    with SessionLocal() as s:
        start = datetime.now(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        by_model = s.execute(select(Usage.model, func.sum(Usage.cost), func.count()).where(Usage.ts >= start)
                             .group_by(Usage.model)).all()
        images = s.scalar(select(func.count()).select_from(Usage).where(Usage.ts >= start, Usage.kind == "image")) or 0
        saved = s.scalar(select(func.count()).select_from(Product).where(Product.stage == "saved")) or 0
        shots = list(s.scalars(select(Shot).where(Shot.image_path != "")))
        first_pass = sum(1 for sh in shots if sh.attempts == 1 and sh.status in ("pass", "approved"))
        spend = pipeline.month_spend(s)
        return {"usd_inr": get_setting(s, "usd_inr", 88.0), "spend_month": round(spend, 2), "budget": get_setting(s, "budget_month", 150), "images": images,
                "saved_products": saved, "cost_per_product": round(spend / saved, 2) if saved else 0,
                "first_pass_rate": round(100 * first_pass / len(shots)) if shots else 0,
                "by_model": [{"model": m, "cost": round(c or 0, 2), "calls": n} for m, c, n in by_model]}


@app.get("/api/admin/activity")
def activity(u=Depends(need("admin"))):
    with SessionLocal() as s:
        return [{"ts": a.ts.isoformat(), "who": a.who, "what": a.what}
                for a in s.scalars(select(Activity).order_by(Activity.id.desc()).limit(200))]


# ---------------------------------------------------------------- v2 · Product Library
from . import library  # noqa: E402
from .db import LibImage  # noqa: E402
from fastapi.responses import PlainTextResponse  # noqa: E402

_lib_job = {"running": False, "msg": "", "error": ""}


@app.get("/vendor/{name}")
def vendor(name: str):
    p = (config.WEB_DIR / "vendor" / name).resolve()
    if p.parent != (config.WEB_DIR / "vendor").resolve() or not p.exists():
        raise HTTPException(404)
    return FileResponse(p, media_type="text/javascript" if name.endswith(".mjs") else None,
                        headers={"Cache-Control": "public, max-age=604800"})


@app.get("/library")
def library_page(u=Depends(need("editor"))):
    return FileResponse(config.WEB_DIR / "library.html")


_lib_queue: list[tuple[str, object]] = []    # (name, fn) jobs waiting their turn behind the one currently running


def _bg(name: str, fn):
    """Long jobs (Drive scans, big catalogues, researching the queue) run in the background so the page never times
    out. Only one runs at a time, but asking for a second one while the first is still going no longer refuses it
    outright - that used to mean pasting one more code, or a routine Drive re-scan, while a big batch was still
    being researched got flatly rejected with "Another library job is still running", including the ordinary case
    of just adding codes. It's queued instead and starts the moment the current job finishes, so every request
    that comes in eventually runs - nothing is ever silently dropped or bounced."""
    if _lib_job["running"]:
        if not any(n == name for n, _ in _lib_queue):   # don't pile up repeats of the same job (e.g. double-clicks)
            _lib_queue.append((name, fn))
        return
    _lib_job.update(running=True, msg=name + "…", error="")

    def run():
        try:
            with SessionLocal() as s:
                r = fn(s)
            _lib_job["msg"] = f"{name}: done · {r}"
        except Exception as e:
            import traceback
            traceback.print_exc()                        # the full trace in Render's logs, not just the message
            _lib_job["error"] = f"{name} failed: {str(e)[:300]}"
        finally:
            _lib_job["running"] = False
            if _lib_queue:
                nxt_name, nxt_fn = _lib_queue.pop(0)
                _bg(nxt_name, nxt_fn)
    threading.Thread(target=run, daemon=True).start()


def _auto_prepare(s, r):
    """After new files or a code sheet: prepare waiting codes straight away (website first, analysis, ready)."""
    from . import libqueue
    try:                                                # unmatched photos: ladder + brand-website bridge, every time
        rm = library.rematch_unmatched(s, grow=False)   # quick: never reads websites after an upload
        if rm["matched"]:
            r = f"{r} · {rm['matched']} unmatched photo(s) filed"
    except Exception as e:
        print(f"[library] re-match failed: {e}")
    waiting = [it for it in (get_setting(s, "shoot_list", []) or []) if (it.get("prep") or {}).get("state", "waiting")
               in ("waiting", "needs_photo")]
    if waiting and get_setting(s, "auto_prepare", True):
        if any((it.get("prep") or {}).get("state") == "needs_photo" for it in waiting):
            for it in waiting:                          # new photos may have arrived for these
                if (it.get("prep") or {}).get("state") == "needs_photo":
                    libqueue.reset_item(s, it["code"])
        _lib_job["msg"] = "Preparing the Library queue…"
        return f"{r} · queue: {libqueue.prepare(s)}"
    return r


class MasterIn(BaseModel):
    link: str


@app.post("/api/library/master-link")
def master_link(body: MasterIn, u=Depends(need("admin"))):
    """Connect the company master sheet (Google Sheets link, shared read-only with the tool's service account)."""
    _switch("use_drive", "Google Drive")
    _bg("Syncing the master sheet", lambda s: _auto_prepare(s, library.sync_master_link(s, body.link, force=True)))
    return {"ok": True}


class CodesIn(BaseModel):
    text: str
    replace: bool = False


@app.post("/api/library/codes")
def library_codes(body: CodesIn, u=Depends(need("editor"))):
    """Paste product codes (any brand, one per line): they join the Library queue and are prepared automatically.
    Added codes show up in the Input queue right away (add_codes runs first, synchronously); if research is already
    under way for an earlier batch this one simply queues up behind it rather than being refused."""
    from . import libqueue
    with SessionLocal() as s:
        r = libqueue.add_codes(s, body.text, body.replace)

    def run(s):
        return _auto_prepare(s, f"{r['added']} code(s) added")
    _bg("Adding codes", run)
    return {"ok": True, **r}


@app.post("/api/library/prepare")
def library_prepare(u=Depends(need("editor"))):
    from . import libqueue
    libqueue.STOP["on"] = False
    _bg("Preparing the Library queue", lambda s: libqueue.prepare(s))
    return {"ok": True}


class QueueSetIn(BaseModel):
    auto_prepare: bool | None = None
    auto_send_studio: bool | None = None
    store_first: bool | None = None
    use_websites: bool | None = None


@app.put("/api/library/queue-settings")
def library_queue_settings(body: QueueSetIn, u=Depends(need("editor"))):
    with SessionLocal() as s:
        for k in ("auto_prepare", "auto_send_studio", "store_first", "use_websites"):
            v = getattr(body, k)
            if v is not None:
                set_setting(s, k, v)
        s.commit()
    return {"ok": True}


@app.post("/api/library/queue/wipe")
def library_wipe(u=Depends(need("owner"))):
    """Empties the Library's main-agent queue completely - every waiting, researched, ready, sent and rejected code
    is dropped from the queue list. This does not touch the photos or product records already filed in the Library
    (those took real research/API calls to build and are reused, not redone); it only clears the queue screen so you
    can restart it from a blank slate."""
    from . import libqueue
    with SessionLocal() as s:
        n = len(get_setting(s, "shoot_list", []) or [])
        set_setting(s, "shoot_list", [])
        log(s, u.email, f"Library queue wiped: {n} code(s) removed")
        s.commit()
    return {"ok": True, "removed": n}


class SendIn(BaseModel):
    keys: list[str] | None = None


@app.post("/api/library/send")
def library_send(body: SendIn, u=Depends(need("editor"))):
    from . import libqueue
    with SessionLocal() as s:
        return {"ok": True, **libqueue.send(s, body.keys)}


@app.post("/api/library/queue/retry")
def library_retry(body: CodesIn, u=Depends(need("editor"))):
    from . import libqueue
    with SessionLocal() as s:
        for c in [x.strip() for x in body.text.split("\n") if x.strip()]:
            libqueue.reset_item(s, c)
    libqueue.STOP["on"] = False
    _bg("Preparing the Library queue", lambda s: libqueue.prepare(s))
    return {"ok": True}


@app.post("/api/library/stop")
def library_stop(u=Depends(need("editor"))):
    """Stop researching: the code in progress finishes, nothing new starts, auto-research is switched off."""
    from . import libqueue
    libqueue.STOP["on"] = True
    with SessionLocal() as s:
        set_setting(s, "auto_prepare", False)
        s.commit()
    return {"ok": True}


class RejectIn(BaseModel):
    text: str = ""       # one code per line
    reason: str = ""


@app.post("/api/library/queue/reject")
def library_reject(body: RejectIn, u=Depends(need("editor"))):
    from . import libqueue
    with SessionLocal() as s:
        n = 0
        for c in [x.strip() for x in body.text.split("\n") if x.strip()]:
            libqueue.reject_item(s, c, body.reason)
            n += 1
    return {"ok": True, "rejected": n}


@app.post("/api/library/queue/restore")
def library_restore(body: CodesIn, u=Depends(need("editor"))):
    from . import libqueue
    with SessionLocal() as s:
        n = 0
        for c in [x.strip() for x in body.text.split("\n") if x.strip()]:
            libqueue.restore_item(s, c)
            n += 1
    return {"ok": True, "restored": n}


@app.get("/api/library")
def library_state(u=Depends(need("viewer"))):
    job = dict(_lib_job)                    # read first: a job that is finished here is in the data below
    with SessionLocal() as s:
        r = library.report(s)
        r["job"] = job
        r["drive_link"] = get_setting(s, "library_drive_link", "")
        r["cutouts_folder"] = bool(get_setting(s, "cutouts_drive_folder", ""))
        r["lqueue"] = [{k: it.get(k) for k in ("code", "key", "match", "prep", "priority", "send_when_ready")}
                       for it in (get_setting(s, "shoot_list", []) or [])]
        r["auto_prepare"] = get_setting(s, "auto_prepare", True)
        r["auto_send_studio"] = get_setting(s, "auto_send_studio", False)
        r["master_link"] = get_setting(s, "master_sheet_link", "")
        r["master_synced"] = get_setting(s, "master_sheet_synced", "")
        r["store_first"] = get_setting(s, "store_first", True)
        r["use_websites"] = get_setting(s, "use_websites", True)
        return r


@app.post("/api/library/upload")
async def library_upload(files: list[UploadFile] = File(...), u=Depends(need("editor"))):
    payload = [(f.filename or "file", await f.read()) for f in files]
    def run(s):
        r = library.add_files(s, payload)
        return _auto_prepare(s, r)
    _bg(f"Upload of {len(payload)} file(s)", run)
    return {"ok": True}


@app.post("/api/products/{pid}/photo")
async def product_photo(pid: int, file: UploadFile = File(...), u=Depends(need("editor"))):
    """Studio: upload our own clear photo of this product. It becomes the main reference for every shot from the
    next generation, and the analysis is refreshed with it."""
    data = await file.read()
    with SessionLocal() as s:
        p = s.get(Product, pid)
        if not p:
            raise HTTPException(404)
        key = (p.data or {}).get("lib_key") or ""
        if not key:
            from .library import _index, resolve
            lp, _ = resolve(p.code, _index(s))
            key = lp.key if lp else ""
        if not key:
            raise HTTPException(400, "This product is not linked to a Library code, so the photo has nowhere to go")
        img = library.add_image(s, data, f"studio-upload-{p.code}-{file.filename or 'photo.jpg'}", source="manual", key=key)
        if img is None:
            raise HTTPException(400, "That file is not a usable image (too small or not a picture)")
        img.meta = {**(img.meta or {}), "manual": True, "by": u.email}
        if img.dup_of:                     # the same picture already exists: still make this the leading one
            img.dup_of = None
        log(s, u.email, f"Uploaded own photo for {p.code}")
        s.commit()
    return {"ok": True}


SHOT_KINDS = ("hero", "lifestyle", "use_case", "detail")


def _shot_refs_view(s, p) -> dict:
    """Per shot: the photos it will copy - the team's own pick (drag & drop) or the analysis's pick."""
    key = (p.data or {}).get("lib_key") or ""
    manual = (p.data or {}).get("shot_refs") or {}
    lp = s.scalar(select(LibProduct).where(LibProduct.key == key)) if key else None
    rec = ((lp.data or {}).get("plan") or {}) if lp else {}
    ids, plan = rec.get("photos") or [], rec.get("json") or {}
    auto = get_setting(s, "auto_photo_split", True)
    out = {"_auto": auto}
    for k in SHOT_KINDS:
        chosen, how = list(manual.get(k) or []), "yours"
        if not chosen and auto:
            how = "research"
            for ix in ((plan.get("shots") or {}).get(k) or {}).get("reference_photos") or []:
                try:
                    chosen.append(ids[int(ix)])
                except (ValueError, TypeError, IndexError):
                    pass
        photos = []
        for iid in chosen[:3]:
            img = s.get(library.LibImage, iid) if isinstance(iid, int) else None
            if img is not None and img.path and img.key == key:
                photos.append({"id": img.id, "url": img_url(img.path)})
        out[k] = {"how": how if photos else "auto", "photos": photos}
    return out


@app.post("/api/products/{pid}/photos/{image_id}/remove")
def product_photo_remove(pid: int, image_id: int, u=Depends(need("editor"))):
    """Studio: take an input photo away from this product (it is never used again unless restored)."""
    with SessionLocal() as s:
        p, img = s.get(Product, pid), s.get(library.LibImage, image_id)
        if not p or not img or img.key != ((p.data or {}).get("lib_key") or ""):
            raise HTTPException(404, "Photo not found for this product")
        img.cut_status = "skip"
        img.meta = {**(img.meta or {}), "removed": True,
                    "discarded": {"reason": f"removed in the Studio by {u.email}", "manual": True}}
        refs = {k: [i for i in v if i != image_id] for k, v in ((p.data or {}).get("shot_refs") or {}).items()}
        p.data = {**(p.data or {}), "shot_refs": {k: v for k, v in refs.items() if v}}
        log(s, u.email, f"Removed an input photo from {p.code}")
        s.commit()
        return {"ok": True}


@app.post("/api/products/{pid}/photos/{image_id}/restore")
def product_photo_restore(pid: int, image_id: int, u=Depends(need("editor"))):
    with SessionLocal() as s:
        p, img = s.get(Product, pid), s.get(library.LibImage, image_id)
        if not p or not img or img.key != ((p.data or {}).get("lib_key") or ""):
            raise HTTPException(404, "Photo not found for this product")
        m = dict(img.meta or {})
        m.pop("removed", None)
        m.pop("discarded", None)
        img.meta, img.cut_status = m, "ok"
        s.commit()
        return {"ok": True}


class ShotRefsIn(BaseModel):
    kind: str
    ids: list[int]


@app.put("/api/products/{pid}/shot-refs")
def product_shot_refs(pid: int, body: ShotRefsIn, u=Depends(need("editor"))):
    """Studio drag & drop: the photos one shot copies (first = main). An empty list hands it back to the research."""
    if body.kind not in SHOT_KINDS:
        raise HTTPException(400, "Unknown shot")
    with SessionLocal() as s:
        p = s.get(Product, pid)
        if not p:
            raise HTTPException(404)
        key = (p.data or {}).get("lib_key") or ""
        ok = [i for i in dict.fromkeys(body.ids)
              if (img := s.get(library.LibImage, i)) is not None and img.key == key and img.path][:3]
        refs = dict((p.data or {}).get("shot_refs") or {})
        if ok:
            refs[body.kind] = ok
        else:
            refs.pop(body.kind, None)
        p.data = {**(p.data or {}), "shot_refs": refs}
        s.commit()
        return {"ok": True, "shot_refs": _shot_refs_view(s, p)}


@app.post("/api/products/{pid}/shot-photo/{kind}")
async def product_shot_photo(pid: int, kind: str, file: UploadFile = File(...), u=Depends(need("editor"))):
    """Drop a NEW photo straight onto one shot: filed under the product's code, used by that shot only."""
    if kind not in SHOT_KINDS:
        raise HTTPException(400, "Unknown shot")
    data = await file.read()
    with SessionLocal() as s:
        p = s.get(Product, pid)
        key = ((p.data or {}).get("lib_key") or "") if p else ""
        if not key:
            raise HTTPException(400, "This product is not linked to a Library code")
        img = library.add_image(s, data, f"shot-{kind}-{p.code}-{file.filename or 'photo.jpg'}", source="shot", key=key)
        if img is None:
            raise HTTPException(400, "That file is not a usable image")
        if img.dup_of:
            img.dup_of = None
        refs = dict((p.data or {}).get("shot_refs") or {})
        refs[kind] = ([img.id] + [i for i in (refs.get(kind) or []) if i != img.id])[:3]
        p.data = {**(p.data or {}), "shot_refs": refs}
        s.commit()
        return {"ok": True, "shot_refs": _shot_refs_view(s, p)}


class VariantIn(BaseModel):
    base: str = ""          # code of the already-shot product; empty = stop being a variant


def _variant_suggestions(s, p) -> list[str]:
    """Other products that look like colour ways of this one (same code before '-', '_' or '/')."""
    import re as _re
    stem = _re.split(r"[-_/ ]", (p.code or "").strip().lstrip("'"))[0]
    if len(stem) < 4:
        return []
    out = []
    for q in s.scalars(select(Product).where(Product.id != p.id, Product.code.like(f"%{stem}%")).limit(40)):
        if any(sh.no == 1 and sh.image_path for sh in q.shots) and _re.split(r"[-_/ ]", q.code.strip().lstrip("'"))[0] == stem:
            out.append(q.code)
    return out[:10]


@app.post("/api/products/{pid}/variant-of")
def product_variant_of(pid: int, body: VariantIn, u=Depends(need("editor"))):
    """Colour variant: shots 2-4 are taken from the already-shot base product as they are; only the hero is made
    again - the base hero with ONLY the product's colour changed. One generation instead of four."""
    from .library import norm
    from . import pipeline as pl
    with SessionLocal() as s:
        p = s.get(Product, pid)
        if not p:
            raise HTTPException(404)
        d = dict(p.data or {})
        if not body.base.strip():
            d.pop("variant_of", None)
            p.data = d
            s.commit()
            return {"ok": True, "variant_of": None}
        want = norm(body.base)
        base = next((q for q in s.scalars(select(Product).where(Product.id != pid, Product.code.like(f"%{body.base.strip().lstrip(chr(39))[:20]}%")))
                     if norm(q.code) == want), None)
        if base is None:
            raise HTTPException(404, f"No product with code {body.base} in the Studio")
        bshots = {sh.no: sh for sh in base.shots if sh.image_path}
        if 1 not in bshots:
            raise HTTPException(400, f"{base.code} has no hero yet - shoot it first")
        mine = {sh.no: sh for sh in p.shots}
        for no, kind in pl.SHOT_NAMES.items():
            if no not in mine:
                mine[no] = Shot(no=no, kind=kind)
                p.shots.append(mine[no])
        shared = []
        for no in (2, 3, 4):
            src = bshots.get(no)
            if src is None:
                continue
            rel = storage.save(f"shots/{storage.safe(p.code)}/{storage.safe(p.code)}_{no}-{src.kind}-from-{storage.safe(base.code)}.jpg",
                               storage.read(src.image_path))
            sh = mine[no]
            sh.image_path, sh.status, sh.model, sh.qc = rel, "approved", f"shared from {base.code}", {}
            sh.note = ""
            shared.append(no)
        h = mine[1]
        h.status, h.image_path, h.qc = "wait", "", {}
        d.update({"variant_of": base.id, "variant_base_code": base.code, "only_shots": [1], "run_now": True, "paused": False})
        p.data, p.stage, p.error = d, "queue", ""
        log(s, u.email, f"{p.code} set as a colour variant of {base.code}: shots {shared} shared, hero recoloured")
        s.commit()
        return {"ok": True, "variant_of": base.code, "shared": shared}


class ExtraIn(BaseModel):
    image_id: int


@app.post("/api/products/{pid}/extras")
def product_extra_add(pid: int, body: ExtraIn, u=Depends(need("editor"))):
    """Optional: use one of the product's raw photos as an extra listing image (fitted to 4:5, pushed after the 4 shots)."""
    from .extras import fit_45
    with SessionLocal() as s:
        p, img = s.get(Product, pid), s.get(library.LibImage, body.image_id)
        if not p or not img or not img.path:
            raise HTTPException(404, "Photo not found")
        ex = list((p.data or {}).get("extras") or [])
        if any(e.get("image_id") == img.id for e in ex):
            return {"ok": True, "extras": ex}
        data, how = fit_45(storage.read(img.path))
        rel = storage.save(f"final/{storage.safe(p.code)}/{storage.safe(p.code)}_extra-{img.id}.jpg", data)
        ex.append({"image_id": img.id, "path": rel, "how": how})
        p.data = {**(p.data or {}), "extras": ex}
        log(s, u.email, f"Added an extra listing image to {p.code} ({how})")
        s.commit()
        return {"ok": True, "extras": ex}


@app.post("/api/products/{pid}/extras/{image_id}/restyle")
def product_extra_restyle(pid: int, image_id: int, u=Depends(need("editor"))):
    """Optional: redo an extra image in our house style - same picture, same product, same content; only the light,
    colour and finish brought in line with the shoot (the approved hero is the style reference)."""
    from . import planner, pipeline as pl
    from .providers import get_provider
    with SessionLocal() as s:
        p, img = s.get(Product, pid), s.get(library.LibImage, image_id)
        if not p or not img or not img.path:
            raise HTTPException(404, "Photo not found")
        ex = list((p.data or {}).get("extras") or [])
        e = next((x for x in ex if x.get("image_id") == image_id), None)
        if e is None:
            raise HTTPException(400, "Add the photo as an extra image first")
        hero = next((sh for sh in p.shots if sh.no == 1 and sh.image_path), None)
        style = storage.read(hero.image_path) if hero else None
        model, size = pl._model_for(s, "detail")
        prompt = ("RESTYLE TO OUR SHOOT: recreate image 1 as a photograph from the same product shoot. Keep its "
                  "composition, viewpoint, framing, the product and every object, label, printed word and number "
                  "EXACTLY as they are - nothing added, removed, moved or redrawn. Change only the light, colour "
                  "grading, background tone and finish so it matches the house look" +
                  (" and the style reference" if style else "") + ". 4:5 portrait, 1200 x 1500.\n\nHOUSE LOOK:\n" +
                  planner.house_look(s))
        raw = storage.read(img.path)
        s.commit()
        prov = get_provider()
        try:
            out = prov.generate(planner.dialect(prompt, model), raw, model, size, refs=[], style=style)
        except Exception as x:
            raise HTTPException(502, f"Restyle failed: {str(x)[:200]}")
        out = storage.to_output(out)
        used = getattr(prov, "last_model", None) or model
        real = getattr(prov, "last_cost", None)
        pl._charge(s, p, "image", used, real if real is not None else config.image_cost(used, size))
        rel = storage.save(f"final/{storage.safe(p.code)}/{storage.safe(p.code)}_extra-{img.id}-styled.jpg", out)
        e.update({"original": e.get("original") or e["path"], "path": rel, "how": "restyled to the shoot's look"})
        p.data = {**(p.data or {}), "extras": ex}
        log(s, u.email, f"Restyled an extra image of {p.code}")
        s.commit()
        return {"ok": True, "extras": ex}


@app.post("/api/products/{pid}/extras/{image_id}/original")
def product_extra_original(pid: int, image_id: int, u=Depends(need("editor"))):
    """Go back to the photo as given (fitted to 4:5) instead of the restyled one."""
    with SessionLocal() as s:
        p = s.get(Product, pid)
        ex = list(((p.data or {}).get("extras") or [])) if p else []
        for e in ex:
            if e.get("image_id") == image_id and e.get("original"):
                e.update({"path": e.pop("original"), "how": "as given, fitted to 4:5"})
        if p:
            p.data = {**(p.data or {}), "extras": ex}
            s.commit()
        return {"ok": True, "extras": ex}


@app.delete("/api/products/{pid}/extras/{image_id}")
def product_extra_remove(pid: int, image_id: int, u=Depends(need("editor"))):
    with SessionLocal() as s:
        p = s.get(Product, pid)
        if not p:
            raise HTTPException(404)
        ex = [e for e in ((p.data or {}).get("extras") or []) if e.get("image_id") != image_id]
        p.data = {**(p.data or {}), "extras": ex}
        s.commit()
        return {"ok": True, "extras": ex}


class LinkIn(BaseModel):
    link: str


@app.post("/api/library/scan")
def library_scan(body: LinkIn, u=Depends(need("editor"))):
    _switch("use_drive", "Google Drive")
    _bg("Drive scan", lambda s: _auto_prepare(s, library.scan_drive(s, body.link, reread=True)))
    return {"ok": True}


@app.get("/api/library/pending")
def library_pending(u=Depends(need("editor"))):
    with SessionLocal() as s:
        return [{"id": i.id, "key": i.key, "src": f"/files/{i.path}"} for i in library.pending(s)]


@app.post("/api/library/images/{iid}/cutout")
async def library_cutout(iid: int, file: UploadFile = File(...), u=Depends(need("editor"))):
    data = await file.read()
    with SessionLocal() as s:
        img = s.get(LibImage, iid)
        if not img:
            raise HTTPException(404, "Image not found")
        library.save_cutout(s, img, data)
        s.commit()
        return {"ok": True, "status": img.cut_status, "note": img.cut_note}


class ImgAct(BaseModel):
    action: str          # ok | redo | skip | primary
    code: str = ""


@app.post("/api/library/images/{iid}")
def library_image(iid: int, body: ImgAct, u=Depends(need("editor"))):
    with SessionLocal() as s:
        img = s.get(LibImage, iid)
        if not img:
            raise HTTPException(404, "Image not found")
        if body.action == "ok":
            img.cut_status = "ok"
        elif body.action == "redo":
            img.cut_status, img.cut_path, img.cut_note = "pending", "", ""
        elif body.action == "skip":
            img.cut_status = "skip"
            if not library.cutouts_on(s):
                img.primary = False
                library.pick_primary(s, img.key)        # next-best photo of the same product takes over
        elif body.action == "primary":
            library.pick_primary(s, img.key, force_id=img.id)
        elif body.action == "assign":
            try:
                key = library.assign(s, iid, body.code)
            except ValueError as e:
                raise HTTPException(400, str(e))
            log(s, u.email, f"Library: image {iid} assigned to {key}")
        elif body.action in ("kit_approve", "kit_reject"):
            img.meta = {**(img.meta or {}), "kit": "approved" if body.action == "kit_approve" else "rejected"}
            if body.action == "kit_reject":
                img.cut_status = "skip"
            log(s, u.email, f"Product Kit {img.key}: {(img.meta or {}).get('angle')} view {'approved' if body.action == 'kit_approve' else 'rejected'}")
        elif body.action == "use_anyway":
            img.meta = {**(img.meta or {}), "override": True}
            s.flush()                                # so load_items()'s own query below sees the override
            from . import v2
            stuck = [p for p in s.scalars(select(Product))
                     if (p.data or {}).get("v2") and (p.data or {}).get("lib_key") == img.key and p.stage == "needs_photo"]
            for p in stuck:                          # re-run the exact same queueing logic that would normally
                d = p.data or {}                      # pick this up, so a product stuck via the Studio's own
                v2.load_items(s, [{"key": img.key, "code": p.code, "shots": d.get("shots", []),  # "queue just
                                    "note": d.get("note", ""), "priority": d.get("priority", 0)}])  # these codes"
            log(s, u.email, f"Library: photo {iid} marked 'use anyway' for {img.key}" + (f" ({len(stuck)} queued item(s) re-synced)" if stuck else ""))
        elif body.action == "restore":              # back from the Discarded section; the AI never discards it again
            m = {k: v for k, v in (img.meta or {}).items() if k not in ("discarded", "removed")}
            img.meta = {**m, "keep": True}
            if img.cut_status == "skip" and img.source != "marker":   # removed in the Studio: usable again
                img.cut_status = "ok"
            from .planner import mark_stale
            mark_stale(s, img.key)
            log(s, u.email, f"Library: photo {iid} restored for {img.key}")
        elif body.action == "not_product":          # you: this photo is not this product -> Discarded
            img.meta = {**(img.meta or {}), "discarded": {"reason": "marked by you", "by": u.email}, "keep": False}
            img.primary = False
            from .library import pick_primary
            from .planner import mark_stale
            pick_primary(s, img.key)
            mark_stale(s, img.key)
        elif body.action == "discard":
            img.key, img.cut_status, img.primary = "", "skip", False
            img.dup_of = img.dup_of or -1          # hidden from the tray
        else:
            raise HTTPException(400, "Unknown action")
        s.commit()
    return {"ok": True}


@app.get("/api/library/report.csv")
def library_csv(u=Depends(need("viewer"))):
    with SessionLocal() as s:
        return PlainTextResponse(library.report_csv(s), media_type="text/csv",
                                 headers={"Content-Disposition": "attachment; filename=library-report.csv"})


@app.post("/api/library/clear")
def library_clear(u=Depends(need("admin"))):
    with SessionLocal() as s:
        library.clear(s)
        log(s, u.email, "Library images cleared")
        s.commit()
    return {"ok": True}



# ---------------------------------------------------------------- v2 · studio queue from the shoot sheet
@app.post("/api/v2/load-shoot")
def v2_load(u=Depends(need("editor"))):
    from . import v2
    with SessionLocal() as s:
        try:
            r = v2.load_shoot_sheet(s)
        except ValueError as e:
            raise HTTPException(400, str(e))
        log(s, u.email, f"Loaded shoot sheet into the queue ({r['total']} codes)")
        s.commit()
    pipeline.STOP.clear()
    return {"ok": True, **r}


class CodesIn(BaseModel):
    text: str = ""


@app.post("/api/v2/queue-codes")
def v2_queue_codes(body: CodesIn, u=Depends(need("editor"))):
    from . import v2
    codes = [c.strip() for c in re.split(r"[\n,]+", body.text) if c.strip()]
    with SessionLocal() as s:
        try:
            r = v2.queue_codes(s, codes)
        except ValueError as e:
            raise HTTPException(400, str(e))
        log(s, u.email, f"Queued {len(codes) - len(r['not_found'])} typed code(s)")
        s.commit()
    pipeline.STOP.clear()
    return {"ok": True, **r}


@app.post("/api/v2/clear-stuck")
def v2_clear_stuck(u=Depends(need("editor"))):
    from . import v2
    with SessionLocal() as s:
        n = v2.clear_stuck(s)
        log(s, u.email, f"Cleared {n} stuck ('no photo'/'error') item(s) from the queue")
        s.commit()
    return {"ok": True, "removed": n}


@app.post("/api/v2/refresh-queue")
def v2_refresh_queue(u=Depends(need("editor"))):
    """Manual queue refresh: drop already-generated codes and re-queue rows whose photos are now usable."""
    from . import v2
    with SessionLocal() as s:
        gone = v2.drop_already_generated(s)
        pipeline._heal_needs_photo(s)
        s.commit()
    return {"ok": True, "removed": gone}


class RecoverIn(BaseModel):
    link: str


@app.post("/api/admin/recover-from-drive")
def recover_from_drive(body: RecoverIn, u=Depends(need("admin"))):
    """Rebuild already-generated products from the Drive backup / saved-output folder (no old database needed)."""
    from . import recover
    with SessionLocal() as s:
        try:
            return {"ok": True, **recover.import_from_drive(s, body.link)}
        except Exception as e:
            raise HTTPException(400, f"Couldn't read that Drive folder: {str(e)[:200]}")


class MoveIn(BaseModel):
    to: str = "up"          # up | down | top | bottom


@app.post("/api/products/{pid}/move")
def move(pid: int, body: MoveIn, u=Depends(need("editor"))):
    with SessionLocal() as s:
        p = _get(s, pid)
        q = [x for x in s.scalars(select(Product).where(Product.stage.in_(["queue", "gen", "review", "error", "needs_photo"])))
             if (x.data or {}).get("v2")]
        q.sort(key=lambda x: ((x.data or {}).get("priority", 10_000), x.id))
        i = q.index(p)
        j = {"up": max(0, i - 1), "down": min(len(q) - 1, i + 1), "top": 0, "bottom": len(q) - 1}.get(body.to, i)
        q.insert(j, q.pop(i))
        for n, x in enumerate(q, 1):
            x.data = {**(x.data or {}), "priority": n}
        s.commit()
    return {"ok": True}


class PauseIn(BaseModel):
    paused: bool


@app.post("/api/products/{pid}/pause")
def pause(pid: int, body: PauseIn, u=Depends(need("editor"))):
    with SessionLocal() as s:
        p = _get(s, pid)
        p.data = {**(p.data or {}), "paused": body.paused}
        log(s, u.email, f"{'Paused' if body.paused else 'Resumed'} {p.code}")
        s.commit()
    return {"ok": True}



class OrderIn(BaseModel):
    ids: list[int]


@app.post("/api/queue/order")
def queue_order(body: OrderIn, u=Depends(need("editor"))):
    """Drag & drop: the queue's new order, top first."""
    with SessionLocal() as s:
        for n, pid in enumerate(body.ids, 1):
            p = s.get(Product, pid)
            if p:
                p.data = {**(p.data or {}), "priority": n}
        s.commit()
    return {"ok": True}



# ---------------------------------------------------------------- brand & category style: golden reference shots
@app.post("/api/style/{table}/{key}/golden")
async def golden_add(table: str, key: str, files: list[UploadFile] = File(...), u=Depends(need("admin"))):
    if table not in ("brands", "categories"):
        raise HTTPException(404)
    payload = [(f.filename or "ref.jpg", await f.read()) for f in files]
    with SessionLocal() as s:
        r = s.scalars(select(LibraryRow).where(LibraryRow.table == table, LibraryRow.key == key)).first()
        if not r:
            raise HTTPException(404, f"No {table[:-1]} {key}")
        golden = list((r.data or {}).get("golden") or [])
        for name, data in payload:
            try:
                rel = storage.save(f"style/{table}/{storage.safe(key)}/{len(golden) + 1}-{storage.safe(name)}.jpg",
                                   storage.normalise_raw(data))
            except Exception:
                raise HTTPException(400, f"{name} is not an image")
            golden.append(rel)
        r.data = {**r.data, "golden": golden[-3:]}           # keep the 3 most recent
        log(s, u.email, f"Golden reference added to {table[:-1]} {key}")
        s.commit()
        return {"ok": True, "golden": [img_url(x) for x in r.data["golden"]]}


@app.delete("/api/style/{table}/{key}/golden/{n}")
def golden_del(table: str, key: str, n: int, u=Depends(need("admin"))):
    with SessionLocal() as s:
        r = s.scalars(select(LibraryRow).where(LibraryRow.table == table, LibraryRow.key == key)).first()
        if not r:
            raise HTTPException(404)
        g = list((r.data or {}).get("golden") or [])
        if 0 <= n < len(g):
            g.pop(n)
        r.data = {**r.data, "golden": g}
        s.commit()
    return {"ok": True}


@app.get("/api/style")
def style_list(u=Depends(need("viewer"))):
    """Brand profiles and category styles for the Brands page."""
    with SessionLocal() as s:
        out = {}
        for table in ("brands", "categories"):
            rows = s.scalars(select(LibraryRow).where(LibraryRow.table == table)).all()
            out[table] = [{"key": r.key, **{k: v for k, v in (r.data or {}).items() if k != "golden"},
                           "golden": [img_url(x) for x in (r.data or {}).get("golden") or []]} for r in rows]
        return out


@app.get("/brands")
def brands_page(u=Depends(need("editor"))):
    return FileResponse(config.WEB_DIR / "brands.html")



# ---------------------------------------------------------------- product memory
@app.post("/api/library/products/{key}/study")
def study_one(key: str, u=Depends(need("editor"))):
    from .providers import get_provider

    def run(s):
        library.study_product(s, key, get_provider())
        s.add(Usage(product_id=None, kind="memory", model=config.model_name(config.MODEL_VISION), cost=config.COST_VISION * 2))
        s.commit()
        return "memory ready"
    _bg(f"Studying {key}", run)
    return {"ok": True}


@app.post("/api/library/products/{key}/plan")
def plan_product(key: str, u=Depends(need("editor"))):
    """Analyse this product's photos and plan its 4 shots (best model, one call)."""
    from .providers import get_provider
    from . import planner

    def run(s):
        rec = planner.make_plan(s, key, get_provider())
        from .db import Usage
        s.add(Usage(kind="plan", model=rec["model"], cost=config.COST_PLANNER))
        s.commit()
        return {"plan": rec["status"], "discarded": len(rec["discarded"])}
    _bg("Analysing product", run)
    return {"ok": True}


class PlanIn(BaseModel):
    json_text: str | None = None
    approved: bool | None = None


@app.put("/api/library/products/{key}/plan")
def edit_plan(key: str, body: PlanIn, u=Depends(need("editor"))):
    """Edit the plan JSON and/or approve it. Approving releases products waiting for it back into the queue."""
    import json as _json
    from .db import LibProduct as _LP
    from . import planner
    with SessionLocal() as s:
        lp = s.scalar(select(_LP).where(_LP.key == key))
        if not lp or not (lp.data or {}).get("plan"):
            raise HTTPException(404, "No plan yet for this product")
        rec = dict(lp.data["plan"])
        if body.json_text is not None:
            try:
                new = _json.loads(body.json_text)
            except ValueError as e:
                raise HTTPException(400, f"Not valid JSON: {e}")
            if not isinstance(new, dict) or not isinstance(new.get("shots"), dict):
                raise HTTPException(400, "The plan must be a JSON object with a 'shots' section")
            rec.update(json=new, edited=True, edited_by=u.email, approved=False)
            lp.data = {**lp.data, "memory": {**((lp.data or {}).get("memory") or {}),
                                             "facts": planner.memory_facts(new, lp.data)}}
        if body.approved is not None:
            rec.update(approved=body.approved, approved_by=u.email if body.approved else "")
        lp.data = {**lp.data, "plan": rec}
        released = 0
        if rec.get("approved"):
            for p in s.scalars(select(Product).where(Product.stage == "plan")):
                if (p.data or {}).get("lib_key") == key:
                    p.stage, p.error = "queue", ""
                    released += 1
        log(s, u.email, f"Shot plan {'approved' if rec.get('approved') else 'edited'}: {lp.product_id or key}")
        s.commit()
        return {"ok": True, "released": released, "plan": rec}


@app.post("/api/library/study-shoot")
def study_shoot(u=Depends(need("editor"))):
    """Study every shoot-sheet product that has photos but no memory yet (≈ ₹0.3 each, once)."""
    from .providers import get_provider
    from .db import LibProduct as _LP

    def run(s):
        prov, done = get_provider(), 0
        for it in get_setting(s, "shoot_list", []) or []:
            k = it.get("key")
            lp = s.scalar(select(_LP).where(_LP.key == k)) if k else None
            if not lp or ((lp.data or {}).get("memory") or {}).get("facts"):
                continue
            try:
                library.study_product(s, k, prov)
                s.add(Usage(product_id=None, kind="memory", model=config.model_name(config.MODEL_VISION), cost=config.COST_VISION * 2))
                s.commit()
                done += 1
            except ValueError:
                continue
        return f"{done} products studied"
    _bg("Studying shoot-sheet products", run)
    return {"ok": True}


@app.post("/api/library/plan-all")
def plan_all(u=Depends(need("editor"))):
    """Analyse every shoot-sheet / brand-queue product that has photos and no plan yet (or whose photos changed)."""
    from .providers import get_provider
    from .db import LibProduct as _LP
    from . import planner
    from .brands import queued_keys

    def run(s):
        prov, done, failed = get_provider(), 0, 0
        keys = [it.get("key") for it in (get_setting(s, "shoot_list", []) or []) if it.get("key")]
        keys += sorted(queued_keys(s))
        for k in dict.fromkeys(keys):
            lp = s.scalar(select(_LP).where(_LP.key == k))
            rec = (lp.data or {}).get("plan") if lp else None
            if not lp or (rec and not rec.get("stale") and rec.get("status") == "ok"):
                continue
            try:
                r = planner.make_plan(s, k, prov)
                s.add(Usage(product_id=None, kind="plan", model=r["model"], cost=config.COST_PLANNER))
                s.commit()
                done += 1
            except ValueError:
                continue
            except Exception as e:
                failed += 1
                print(f"[planner] {k}: {e}")
        return f"{done} products analysed" + (f", {failed} failed" if failed else "")
    _bg("Analysing products", run)
    return {"ok": True}


@app.post("/api/library/rematch")
def rematch(u=Depends(need("editor"))):
    _bg("Re-matching unmatched photos", lambda s: library.rematch_unmatched(s))
    return {"ok": True}


@app.post("/api/library/products/{key}/web")
def web_one(key: str, u=Depends(need("editor"))):
    _switch("use_websites", "Brand websites")
    _bg(f"Fetching {key} from the brand website", lambda s: library.web_fetch(s, key))
    return {"ok": True}


@app.post("/api/library/web-queue")
def web_queue(u=Depends(need("editor"))):
    _switch("use_websites", "Brand websites")
    """Fetch official photos for every shoot-sheet / brand-queue product (brands with a website)."""
    from .brands import queued_keys

    def run(s):
        keys = [it.get("key") for it in (get_setting(s, "shoot_list", []) or []) if it.get("key")] + sorted(queued_keys(s))
        ok = miss = 0
        notes = []
        for k in dict.fromkeys(keys):
            try:
                r = library.web_fetch(s, k)
                ok += 1 if r["added"] else 0
            except Exception as e:
                s.rollback()
                miss += 1
                notes.append(f"{k}: {str(e)[:80]}")
        return f"{ok} products got official photos, {miss} not found" + (f" (e.g. {notes[0]})" if notes else "")
    _bg("Fetching official photos", run)
    return {"ok": True}


@app.post("/api/brands/{key}/web-index")
def brand_web_index(key: str, u=Depends(need("editor"))):
    _switch("use_websites", "Brand websites")
    """Read the brand's sitemap and product pages once (resumable), so products can be found by EAN / reference."""
    import time as _t

    def run(s):
        t0, r = _t.time(), {}
        while _t.time() - t0 < 25 * 60:
            r = library.web_index(s, key, budget=150)
            if r["indexed"] >= r["pages"]:
                break
        return f"{r.get('indexed', 0)} of {r.get('pages', 0)} pages read, {r.get('products_found', 0)} product pages found"
    _bg(f"Indexing the {key} website", run)
    return {"ok": True}


@app.post("/api/brands/{key}/reset")
def brand_reset(key: str, u=Depends(need("admin"))):
    with SessionLocal() as s:
        try:
            return {"ok": True, **library.reset_brand(s, key)}
        except ValueError as e:
            raise HTTPException(400, str(e))


class MemoryIn(BaseModel):
    facts: dict | None = None
    approved: bool | None = None


@app.put("/api/library/products/{key}/memory")
def memory_put(key: str, body: MemoryIn, u=Depends(need("editor"))):
    from .db import LibProduct as _LP
    with SessionLocal() as s:
        lp = s.scalar(select(_LP).where(_LP.key == key))
        if not lp:
            raise HTTPException(404, "Unknown product")
        mem = dict((lp.data or {}).get("memory") or {})
        if body.facts is not None:
            mem["facts"] = {**(mem.get("facts") or {}), **body.facts}
            mem["edited_by"] = u.email
        if body.approved is not None:
            mem["approved"] = body.approved
            mem["approved_by"] = u.email if body.approved else ""
        lp.data = {**(lp.data or {}), "memory": mem}
        import json as _json
        storage.save(f"memory/{storage.safe(lp.product_id or key)}.json", _json.dumps(mem, ensure_ascii=False, indent=1).encode())
        log(s, u.email, f"Product memory {'approved' if mem.get('approved') else 'edited'}: {lp.product_id or key}")
        s.commit()
        return {"ok": True, "memory": mem}



# ---------------------------------------------------------------- Shopify queue
_shop_job = {"running": False, "msg": "", "error": ""}


@app.get("/review")
def review_page(u=Depends(need("viewer"))):
    return FileResponse(config.WEB_DIR / "review.html")


@app.get("/shopify")
def shopify_page(u=Depends(need("editor"))):
    return FileResponse(config.WEB_DIR / "shopify.html")


@app.get("/api/shopify/queue")
def shopify_queue(u=Depends(need("viewer"))):
    from . import shopq
    with SessionLocal() as s:
        q = shopq.queue(s)
        return {**q, "items": q["ready_in_sheet"] + q["ready_not_in_sheet"], "job": dict(_shop_job)}


@app.post("/api/shopify/listing")
async def shopify_listing(file: UploadFile = File(...), u=Depends(need("editor"))):
    from . import shopq
    data = await file.read()
    with SessionLocal() as s:
        try:
            return {"ok": True, **shopq.load_listing(s, data, file.filename or "listing.xlsx")}
        except ValueError as e:
            raise HTTPException(400, str(e))


@app.delete("/api/shopify/listing")
def shopify_listing_clear(u=Depends(need("editor"))):
    with SessionLocal() as s:
        set_setting(s, "shopify_listing", {})
        s.commit()
    return {"ok": True}


class TemplateIn(BaseModel):
    template: str = ""


@app.put("/api/shopify/template")
def shopify_template(body: TemplateIn, u=Depends(need("editor"))):
    with SessionLocal() as s:
        set_setting(s, "shopify_template", body.template.strip())
        s.commit()
    return {"ok": True}


@app.get("/api/shopify/preview/{pid}")
def shopify_preview(pid: int, overwrite: bool = False, u=Depends(need("editor"))):
    _switch("use_shopify", "Shopify")
    from . import shopq
    with SessionLocal() as s:
        p = s.get(Product, pid)
        if not p:
            raise HTTPException(404, "Not found")
        try:
            pl = shopq.plan(s, p, overwrite)
        except Exception as e:
            raise HTTPException(502, f"Shopify: {str(e)[:300]}")
        lp = shopq._lp(s, (p.data or {}).get("lib_key"))
        info = shopq.info_for(s, p)
        copy = {"title": info["title"], "description": shopq.description_for(s, p),
                "edited": bool(((lp.data or {}).get("copy_edited") if lp else None))}
        imgs = [{"no": sh.no, "kind": sh.kind, "url": img_url(sh.image_path)}
                for sh in sorted(p.shots, key=lambda x: x.no) if sh.image_path and sh.status == "approved"]
        imgs += [{"no": 4 + i + 1, "kind": "extra photo", "url": img_url(e["path"])}
                 for i, e in enumerate((p.data or {}).get("extras") or []) if e.get("path")]
        return {"code": p.code, "name": p.name, "found": pl["found"], "how": pl["how"], "rows": pl["rows"],
                "copy": copy, "images": imgs}


class CopyIn(BaseModel):
    title: str
    description: str


@app.put("/api/shopify/copy/{pid}")
def shopify_copy_put(pid: int, body: CopyIn, u=Depends(need("editor"))):
    """Your reviewed title/description: used for the Shopify push instead of the AI draft."""
    from . import shopq
    with SessionLocal() as s:
        p = s.get(Product, pid)
        lp = shopq._lp(s, (p.data or {}).get("lib_key")) if p else None
        if lp is None:
            raise HTTPException(404, "No Library product for this item")
        lp.data = {**(lp.data or {}), "copy_edited": {"title": body.title.strip()[:250], "description": body.description.strip()}}
        log(s, u.email, f"Edited Shopify copy for {p.code}")
        s.commit()
    return {"ok": True}


def _research_here(s, p, lp):
    """Shopify preview: a product with no Library research (not in the master sheet, recovered from Drive...) gets
    researched on the spot - filed under its code, its own photos (raw photo, approved shots) added, then analysed."""
    from . import planner
    from .library import norm, add_image
    from .providers import get_provider
    if lp is None:
        key = norm(p.code)
        lp = s.scalar(select(LibProduct).where(LibProduct.key == key))
        if lp is None:
            lp = LibProduct(key=key, product_id=p.code[:80], name=(p.name or p.code)[:300],
                            brand=(p.brand_id or "")[:80], data={"added_from": "shopify preview"})
            s.add(lp)
            s.flush()
    p.data = {**(p.data or {}), "lib_key": lp.key}
    if ((lp.data or {}).get("plan") or {}).get("json"):
        return lp                                  # already researched
    have = s.scalar(select(func.count()).select_from(library.LibImage).where(library.LibImage.key == lp.key)) or 0
    if not have:
        paths = [p.raw_path] + [sh.image_path for sh in sorted(p.shots, key=lambda x: x.no)
                                if sh.image_path and sh.status in ("approved", "pass")]
        for i, rel in enumerate(x for x in paths if x):
            try:
                add_image(s, storage.read(rel), f"{p.code}-own-{i + 1}.jpg", source="own", key=lp.key)
            except Exception:
                continue
    s.flush()
    planner.make_plan(s, lp.key, get_provider())
    s.flush()
    return lp


@app.post("/api/shopify/copy/{pid}/rewrite")
def shopify_copy_rewrite(pid: int, u=Depends(need("editor"))):
    """Throw away the draft (and any edit) and write it again from the full research."""
    from . import shopq
    with SessionLocal() as s:
        p = s.get(Product, pid)
        if p is None:
            raise HTTPException(404, "Product not found")
        lp = shopq._lp(s, (p.data or {}).get("lib_key"))
        if lp is None:                                # recovered / older products: find it by its code
            from .library import _index, resolve
            lp, _ = resolve(p.code, _index(s))
        try:
            lp = _research_here(s, p, lp)             # no research yet: do it now, from this product's own photos
        except Exception as e:
            raise HTTPException(502, f"Couldn't research this product: {str(e)[:200]}")
        lp.data = {k: v for k, v in (lp.data or {}).items() if k != "copy_edited"}
        try:
            return {"ok": True, **shopq.prepare_copy(s, lp, force=True)}
        except Exception as e:
            raise HTTPException(502, f"Couldn't write the copy: {str(e)[:200]}")


class PushIn(BaseModel):
    ids: list[int]
    overwrite: bool = False
    replace_images: bool = False


@app.post("/api/shopify/push")
def shopify_push(body: PushIn, u=Depends(need("editor"))):
    _switch("use_shopify", "Shopify")
    from . import shopq
    if _shop_job["running"]:
        raise HTTPException(409, "A push is already running")
    _shop_job.update(running=True, msg=f"Pushing {len(body.ids)} product(s)…", error="")

    def run():
        ok = fail = 0
        try:
            for pid in body.ids:
                with SessionLocal() as s:
                    p = s.get(Product, pid)
                    if not p:
                        continue
                    try:
                        shopq.push_one(s, p, body.overwrite, body.replace_images)
                        ok += 1
                    except Exception as e:
                        s.rollback()
                        p = s.get(Product, pid)
                        p.data = {**(p.data or {}), "shopify": {"status": "failed", "error": str(e)[:300]}}
                        s.commit()
                        fail += 1
                _shop_job["msg"] = f"Pushed {ok}, failed {fail} of {len(body.ids)}"
        finally:
            _shop_job["running"] = False
    threading.Thread(target=run, daemon=True).start()
    return {"ok": True}


@app.post("/api/shopify/skip")
def shopify_skip(body: PushIn, u=Depends(need("editor"))):
    with SessionLocal() as s:
        for pid in body.ids:
            p = s.get(Product, pid)
            if p:
                p.data = {**(p.data or {}), "shopify": {"status": "skipped"}}
        s.commit()
    return {"ok": True}


@app.post("/api/shopify/back-to-studio")
def shopify_back_to_studio(body: PushIn, u=Depends(need("editor"))):
    """A pushed (or ready) product goes back to the Studio review so images can be regenerated; the next push
    replaces the images on the same Shopify product (it is found again by barcode / SKU)."""
    n = 0
    with SessionLocal() as s:
        for pid in body.ids:
            p = s.get(Product, pid)
            if not p:
                continue
            d = dict(p.data or {})
            d["shopify_prev"] = {"id": p.shopify_id or "", **(d.get("shopify") or {})}
            d["shopify"] = {"status": "ready", "mode": "replace"}
            d["paused"] = False
            p.data, p.shopify_id, p.stage, p.error = d, None, "review", ""
            n += 1
        log(s, "shopify", f"{n} product(s) sent back to Studio for changes")
        s.commit()
    return {"ok": True, "moved": n}


# ---------------------------------------------------------------- brand workspace
from . import brands as brandws  # noqa: E402


@app.get("/brands/{key}")
def brand_page(key: str, u=Depends(need("editor"))):
    return FileResponse(config.WEB_DIR / "brand.html")


@app.get("/api/brands")
def brands_list(u=Depends(need("viewer"))):
    with SessionLocal() as s:
        return brandws.summary(s)


@app.get("/api/brands/{key}")
def brand_detail(key: str, q: str = "", u=Depends(need("viewer"))):
    with SessionLocal() as s:
        try:
            return brandws.detail(s, key, q)
        except KeyError:
            raise HTTPException(404, "Brand not found")


class KeysIn(BaseModel):
    keys: list[str]


class CodesIn(BaseModel):
    codes: list[str]


@app.put("/api/brands/{key}/queue")
def brand_queue_set(key: str, body: KeysIn, u=Depends(need("editor"))):
    """The brand queue in its new order (drag & drop add / remove / reorder)."""
    with SessionLocal() as s:
        if key not in brandws.brand_rows(s):
            raise HTTPException(404, "Brand not found")
        brandws.set_queue(s, key, body.keys)
        s.commit()
    return {"ok": True}


@app.post("/api/brands/{key}/queue/add")
def brand_queue_add(key: str, body: CodesIn, u=Depends(need("editor"))):
    with SessionLocal() as s:
        if key not in brandws.brand_rows(s):
            raise HTTPException(404, "Brand not found")
        r = brandws.add_codes(s, key, [c for c in body.codes if c.strip()])
        log(s, u.email, f"Brand queue {key}: added {len(r['added'])}")
        s.commit()
        return r


@app.put("/api/brands-order")
def brands_order(body: KeysIn, u=Depends(need("editor"))):
    """Which brand the studio works on first: keys in order, first = #1."""
    with SessionLocal() as s:
        brandws.set_rank(s, body.keys)
        log(s, u.email, "Brand order: " + " > ".join(body.keys))
        s.commit()
    return {"ok": True}


@app.post("/api/brands/{key}/send")
def brand_send(key: str, u=Depends(need("editor"))):
    """Send this brand's queue to the Library's main agent for research (key = 'all' sends every ranked brand in
    brand order). The main agent fetches each product's photos (SkyBlue store, the brand's own website, raw photos),
    analyses it and plans the shots, then pushes it on to the Studio queue on its own once it's ready."""
    with SessionLocal() as s:
        r = brandws.send_to_library(s, None if key == "all" else [key])
        s.commit()
    pipeline.STOP.clear()
    return {"ok": True, **r}


@app.post("/api/brands/{key}/logo")
async def brand_logo(key: str, file: UploadFile = File(...), u=Depends(need("admin"))):
    data = await file.read()
    with SessionLocal() as s:
        r = brandws.brand_rows(s).get(key)
        if not r:
            raise HTTPException(404, "Brand not found")
        try:
            from PIL import Image as _I
            import io as _io
            im = _I.open(_io.BytesIO(data)).convert("RGBA")
            im.thumbnail((600, 600))
            buf = _io.BytesIO()
            im.save(buf, "PNG")
        except Exception:
            raise HTTPException(400, "Not an image")
        rel = storage.save(f"style/brands/{storage.safe(key)}/logo.png", buf.getvalue())
        r.data = {**(r.data or {}), "logo": rel}
        s.commit()
    return {"ok": True, "logo": img_url(rel)}



# ---------------------------------------------------------------- automatic Library re-scan
def _autoscan_loop():
    """Every 30 min: if a Drive link was scanned before, scan it again (already-processed files are skipped)."""
    import time as _t
    from datetime import datetime as _dt, timezone as _tz
    while True:
        _t.sleep(300)
        try:
            if config.idle():
                continue                                 # nobody here: let the database sleep
            with SessionLocal() as s:
                link = get_setting(s, "library_drive_link", "")
                on = get_setting(s, "library_autoscan", True) and get_setting(s, "use_drive", True)
                last = get_setting(s, "library_last_scan", "") or ""
            with SessionLocal() as s:
                has_master = bool(get_setting(s, "master_sheet_link", ""))
            if not on or not (link or has_master) or _lib_job["running"]:
                continue
            if last and (_dt.now(_tz.utc) - _dt.fromisoformat(last)).total_seconds() < 1800:
                continue
            def _scan(s, link=link):
                ml = get_setting(s, "master_sheet_link", "")
                if ml:
                    try:
                        library.sync_master_link(s, ml)
                    except Exception as e:
                        print(f"[library] master sheet sync failed: {e}")
                if not link:
                    from datetime import datetime as _d2, timezone as _z2
                    set_setting(s, "library_last_scan", _d2.now(_z2.utc).isoformat())
                    s.commit()
                return _auto_prepare(s, library.scan_drive(s, link) if link else "master sheet checked")
            _bg("Automatic Drive scan", _scan)
        except Exception as e:
            print(f"[autoscan] {str(e)[:160]}")


if config.RUN_WORKER:
    threading.Thread(target=_autoscan_loop, daemon=True, name="library-autoscan").start()



# ---------------------------------------------------------------- Product Kit
@app.post("/api/library/products/{key}/kit")
def kit_build(key: str, u=Depends(need("editor"))):
    """Generate the missing reference angles for one product (≈ ₹2 each, once); they wait for approval."""
    from .providers import get_provider
    from .pipeline import _model_for

    def run(s):
        model, size = _model_for(s, "hero")
        r = library.build_kit(s, key, get_provider(), model, size)
        if r["cost"]:
            s.add(Usage(product_id=None, kind="kit", model=model, cost=r["cost"]))
            s.commit()
        return f"{r['made']} view(s) to approve"
    _bg(f"Product Kit for {key}", run)
    return {"ok": True}
