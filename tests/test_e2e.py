"""End-to-end run with the mock AI provider. One path for every product: photos filed in the Library → one analysis
(memory, checklist gate, triage, four plans) → reuse / edit / generate → QC → saved. Run: python -m pytest -q"""
import os
import tempfile
from pathlib import Path

TMP = tempfile.mkdtemp()
os.environ.update({"AI_PROVIDER": "mock", "DATABASE_URL": os.environ.get("TEST_DATABASE_URL", f"sqlite:///{TMP}/t.db"), "STORAGE_DIR": f"{TMP}/store",
                   "RUN_WORKER": "false", "COOKIE_SECURE": "false", "OWNER_EMAIL": "owner@test.com",
                   "OWNER_PASSWORD": "pw-for-tests", "SECRET_KEY": "test", "SKIP_PRESETS": "1"})

from fastapi.testclient import TestClient  # noqa: E402
from app.main import app  # noqa: E402
from app import pipeline  # noqa: E402

SAMPLES = Path(__file__).parent / "samples"


def client():
    c = TestClient(app)
    c.__enter__()
    r = c.post("/api/login", json={"email": "owner@test.com", "password": "pw-for-tests"})
    assert r.status_code == 200, r.text
    c.put("/api/admin/settings", json={"hero_review": False,   # older tests generate all shots in one go
                                       "auto_prepare": False, "use_websites": False})   # never reach real websites
    return c


def wait_job(c, secs=60):
    import time
    for _ in range(int(secs / 0.1)):
        st = c.get("/api/library").json()
        if not st["job"]["running"]:
            return st
        time.sleep(0.1)
    raise AssertionError("library job did not finish")


def test_full_flow():
    c = client()
    assert c.get("/api/health").json()["ok"]
    files = [("files", (p.name, p.read_bytes(), "image/jpeg")) for p in sorted(SAMPLES.iterdir())]
    r = c.post("/api/sources/upload", files=files, data={"brand": "detect"})
    assert r.json()["added"] == 4, r.text
    st = c.get("/api/state").json()
    codes = {q["code"] for q in st["queue"]}
    assert codes == {"WAT-HEM-SSGT", "CAM-AOC-12", "PEB-OIL-SEL10", "FUJ-MINI-EVO"}
    brands = {q["code"]: q["brand"] for q in st["queue"]}
    assert brands["WAT-HEM-SSGT"] == "waterman" and brands["CAM-AOC-12"] == "camel"

    c.put("/api/admin/settings", json={"default_shots": [1, 2, 3, 4], "max_cost_product": 5, "daily_budget": 100,
                                       "retries": 2, "hero_gate": False, "qc_mode": "full"})
    c.post("/api/autopilot", json={"autopilot": True, "auto_approve": True})
    for _ in range(10):
        if not pipeline.tick():
            break
    st = c.get("/api/state").json()
    done = {q["code"]: q["stage"] for q in st["queue"] + st["review"] + st["saved"]}
    assert all(v in ("saved", "review") for v in done.values()), done
    saved = [q for q in st["saved"]]
    assert saved, "autopilot should save products whose QC passes"

    p = c.get(f"/api/products/{saved[0]['id']}").json()
    assert len(p["shots"]) == 4 and all(s["image"] for s in p["shots"])
    img = c.get(p["shots"][0]["image"])
    assert img.status_code == 200 and img.content[:2] == b"\xff\xd8"
    from PIL import Image
    import io
    assert Image.open(io.BytesIO(img.content)).size == (1200, 1500)
    sent = pipeline.SessionLocal().get(pipeline.Shot, 1).prompt
    assert sent.startswith("REFERENCE IMAGES") and "SLOT RULES:" in sent and "STUDIO LOOK" in sent
    assert "[1 STUDIO STANDARD" not in sent and "same angle as the main real photo" not in sent
    assert st["pipeline_mode"] == "v2" and all(q["v2"] for q in st["queue"] + st["review"] + st["saved"])   # uploads take the one path too

    # regenerate one shot with a note, then approve
    pid = saved[0]["id"]
    c.post("/api/autopilot", json={"autopilot": False})   # manual review mode
    c.post(f"/api/products/{pid}/regenerate", json={"shot": 3, "note": "warmer walnut"})
    assert pipeline.tick()
    p = c.get(f"/api/products/{pid}").json()
    assert p["stage"] == "review"
    assert c.post(f"/api/products/{pid}/approve").json()["ok"]
    assert c.get(f"/api/products/{pid}").json()["stage"] == "saved"


def test_admin():
    c = client()
    pv = c.get("/api/admin/rules/preview?shot=2").json()
    assert pv["kind"] == "lifestyle" and "SHOT 2 · LIFESTYLE" in pv["prompt"] and "[1 STUDIO STANDARD" not in pv["prompt"]
    assert len(c.get("/api/admin/library/brands").json()) >= 4
    c.put("/api/admin/library/brands/lamy", json={"brand_name": "LAMY", "detect_keywords": "lamy"})
    assert any(b["brand_id"] == "lamy" for b in c.get("/api/admin/library/brands").json())
    inv = c.post("/api/admin/team", json={"email": "two@test.com", "role": "admin"}).json()
    tok = inv["link"].split("invite=")[1]
    c2 = TestClient(app)
    assert c2.post("/api/invite/accept", json={"token": tok, "password": "long-password-1"}).json()["ok"]
    assert c2.get("/api/me").json()["role"] == "admin"
    assert c.post("/api/admin/repositories", json={"use": "Saved output", "type": "Google Drive", "name": "Final",
                                                    "path": "https://drive.google.com/drive/folders/abc"}).json()["ok"]
    assert c.get("/api/admin/settings").json()["output_drive_folder"].endswith("abc")
    u = c.get("/api/admin/usage").json()
    assert u["images"] >= 5 and u["spend_month"] > 0
    assert c.post("/api/admin/test/gemini").json()["ok"]
    c.put("/api/admin/keys", json={"name": "GEMINI_API_KEY", "value": "secret-value-123456"})
    k = {x["name"]: x for x in c.get("/api/admin/keys").json()}
    assert k["GEMINI_API_KEY"]["set"] and "secret" not in k["GEMINI_API_KEY"]["masked"]


def test_roles():
    c = TestClient(app)
    assert c.get("/api/state").status_code == 401
    assert c.get("/admin.html", follow_redirects=False).status_code in (302, 307)


def test_review_when_qc_fails():
    """A product with a failing shot must land in review, never be auto-saved."""
    from app.providers import mock
    orig = mock.MockProvider.qc
    mock.MockProvider.qc = lambda self, raw, gen, shot, rules: (
        {"checks": {**{k: True for k in mock.QC_CHECKS}, "label_text": shot["no"] != 3}, "reasons": {"label_text": "x"}})
    try:
        c = client()
        p = (SAMPLES / "CAM-AOC-12_front.png")
        c.post("/api/sources/upload", files=[("files", ("NEW-CODE-1_front.png", p.read_bytes(), "image/png"))])
        c.post("/api/autopilot", json={"autopilot": True})
        while pipeline.tick():
            pass
        st = c.get("/api/state").json()
        item = next(q for q in st["queue"] + st["review"] if q["code"] == "NEW-CODE-1")
        assert item["stage"] == "review"
        prod = c.get(f"/api/products/{item['id']}").json()
        assert prod["shots"][2]["status"] == "fail" and prod["shots"][2]["attempts"] == 2   # capped at 2 tries per shot
    finally:
        mock.MockProvider.qc = orig



def test_cost_controls():
    """Defaults: hero only, no retries, hero gate, per-product cap."""
    c = client()
    c.put("/api/admin/settings", json={"default_shots": [1], "retries": 0, "hero_gate": True, "qc_mode": "light",
                                       "max_cost_product": 0.30, "daily_budget": 100, "cost_mode": "economy"})
    p = SAMPLES / "PEB-OIL-SEL10_front.jpg"
    c.post("/api/sources/upload", files=[("files", ("COST-TEST-1_front.jpg", p.read_bytes(), "image/jpeg"))])
    pid = next(q["id"]  for q in (lambda j: j["queue"] + j["review"])(c.get("/api/state").json()) if q["code"] == "COST-TEST-1")
    c.post(f"/api/products/{pid}/run")
    pipeline.tick()
    prod = c.get(f"/api/products/{pid}").json()
    made = [s for s in prod["shots"] if s["image"]]
    assert len(made) == 1 and made[0]["attempts"] == 1 and "lite" in made[0]["model"]
    assert prod["cost"] < 0.08                              # one lite image + its check + the one analysis
    # on-demand: generate shot 5 only
    c.post(f"/api/products/{pid}/regenerate", json={"shot": 4})
    pipeline.tick()
    prod = c.get(f"/api/products/{pid}").json()
    assert [s["no"] for s in prod["shots"] if s["image"]] == [1, 4]
    # cap: a tiny limit stops generation before spending
    c.put("/api/admin/settings", json={"max_cost_product": 0.001})
    c.post(f"/api/products/{pid}/regenerate", json={"shot": 2})
    pipeline.tick()
    prod = c.get(f"/api/products/{pid}").json()
    # the per-product limit counts this run only: earlier spend on the product never blocks a picked regenerate
    assert prod["shots"][1]["image"] and "cost limit" not in (prod["error"] or "")


def test_vision_and_qc_failure_do_not_block():
    """If the vision model or QC is refused, the shot is still generated and sent to review."""
    from app.providers import mock
    oa, oq = mock.MockProvider.analyse, mock.MockProvider.qc
    def boom(*a, **k):
        raise RuntimeError("400 INVALID_ARGUMENT models/gemini-x is not supported")
    mock.MockProvider.analyse, mock.MockProvider.qc = boom, boom
    try:
        c = client()
        c.put("/api/admin/settings", json={"default_shots": [1], "max_cost_product": 5, "daily_budget": 100})
        p = SAMPLES / "FUJ-MINI-EVO_front.jpg"
        c.post("/api/sources/upload", files=[("files", ("VIS-FAIL-1_front.jpg", p.read_bytes(), "image/jpeg"))])
        pid = next(q["id"]  for q in (lambda j: j["queue"] + j["review"])(c.get("/api/state").json()) if q["code"] == "VIS-FAIL-1")
        c.post(f"/api/products/{pid}/run")
        pipeline.tick()
        prod = c.get(f"/api/products/{pid}").json()
        assert prod["shots"][0]["image"] and prod["shots"][0]["status"] == "unchecked"
        assert prod["stage"] == "review"
    finally:
        mock.MockProvider.analyse, mock.MockProvider.qc = oa, oq


def test_approve_hero_then_rest_stop_and_remove():
    """Approving a hero-only product makes the other shots; Stop halts work; Remove deletes from the queue."""
    c = client()
    c.put("/api/admin/settings", json={"default_shots": [1], "max_cost_product": 5, "daily_budget": 100,
                                       "hero_gate": True, "qc_mode": "light"})
    c.post("/api/autopilot", json={"autopilot": False})
    p = SAMPLES / "WAT-HEM-SSGT_front.png"
    c.post("/api/sources/upload", files=[("files", ("FLOW-TEST-1_front.jpg", p.read_bytes(), "image/jpeg")),
                                         ("files", ("FLOW-TEST-2_front.jpg", p.read_bytes(), "image/jpeg"))])
    q = {x["code"]: x["id"] for x in c.get("/api/state").json()["queue"]}
    pid = q["FLOW-TEST-1"]
    c.post(f"/api/products/{pid}/run"); pipeline.tick()
    assert c.get(f"/api/products/{pid}").json()["stage"] == "review"
    r = c.post(f"/api/products/{pid}/approve", json={"make": [2, 3, 4]}).json()
    assert r["generating"] == [2, 3, 4]
    pipeline.tick()
    prod = c.get(f"/api/products/{pid}").json()
    assert all(s["image"] for s in prod["shots"]) and prod["stage"] == "review"
    assert c.post(f"/api/products/{pid}/approve", json={}).json() == {"ok": True}
    assert c.get(f"/api/products/{pid}").json()["stage"] == "saved"
    # stop: queued run is cancelled and nothing runs
    pid2 = q["FLOW-TEST-2"]
    c.post(f"/api/products/{pid2}/run")
    c.post("/api/stop")
    assert not pipeline.tick()
    assert c.get("/api/state").json()["autopilot"]["autopilot"] is False
    # remove from queue
    assert c.delete(f"/api/products/{pid2}").json()["ok"]
    assert all(x["code"] != "FLOW-TEST-2" for x in c.get("/api/state").json()["queue"])
    c.post("/api/autopilot", json={"autopilot": False})
    pipeline.STOP.clear()


def test_library_phase1():
    """Master + shoot sheet + photos: matched by code, duplicates dropped, tray assign, report."""
    import io, time
    from PIL import Image
    c = client()
    LIB = Path(__file__).parent / "library"
    def png(color, size=(900, 900), alpha=False):
        im = Image.new("RGBA" if alpha else "RGB", size, (255, 255, 255, 0) if alpha else (255, 255, 255))
        from PIL import ImageDraw
        w, h = size
        ImageDraw.Draw(im).rectangle([w * 2 // 9, h * 5 // 18, w * 7 // 9, h * 13 // 18], fill=color + ((255,) if alpha else ()))
        b = io.BytesIO(); im.save(b, "PNG"); return b.getvalue()
    files = [("files", ("master.xlsx", (LIB / "master.xlsx").read_bytes(), "application/octet-stream")),
             ("files", ("shoot.xlsx", (LIB / "shoot.xlsx").read_bytes(), "application/octet-stream")),
             ("files", ("TRV20-GY_1.png", png((20, 20, 20)), "image/png")),
             ("files", ("TRV20-GY_1 copy.png", png((20, 20, 20), (600, 600)), "image/png")),   # duplicate, smaller
             ("files", ("PEN20 SI front.png", png((150, 150, 150)), "image/png")),
             ("files", ("IMG_0042.png", png((90, 30, 30)), "image/png"))]                    # no code -> tray
    assert c.post("/api/library/upload", files=files).json()["ok"]
    for _ in range(100):
        st = c.get("/api/library").json()
        if not st["job"]["running"]:
            break
        time.sleep(0.1)
    assert not st["job"]["error"], st["job"]
    rows = {r["code"]: r for r in st["rows"]}
    assert st["shoot"] == 13
    assert rows["TRV20/GY"]["images"] == 1 and rows["TRV20/GY"]["dups"] == 1
    assert rows["TRV20/GY"]["primary"]["w"] == 900
    assert rows["PEN20/SI"]["status"] == "ready" and rows["PIP25/BL"]["status"] == "needs_photo"
    assert len(st["unmatched"]) == 1
    assert c.get("/api/library/pending").json() == []          # the cut-out engine is retired: nothing is ever pending
    # tray: assign the unknown photo to PIP25/BL
    uid = st["unmatched"][0]["id"]
    assert c.post(f"/api/library/images/{uid}", json={"action": "assign", "code": "pip25-bl"}).json()["ok"]
    rows = {r["code"]: r for r in c.get("/api/library").json()["rows"]}
    assert rows["PIP25/BL"]["status"] == "ready"
    csv = c.get("/api/library/report.csv").text
    assert "TRV20/GY" in csv and "ready" in csv
    assert c.get("/library").status_code == 200


def test_shoot_sheet_queue_order_and_requested_shots():
    """Shoot-sheet codes are queued in sheet order; only the requested shots are made; the queue is editable; every
    image is written from the product's analysed plan (there is no cut-out / scene-pool engine)."""
    import io, time, openpyxl
    from PIL import Image, ImageDraw
    c = client()
    c.put("/api/admin/settings", json={"library_cutouts": True, "engine_mode": "accurate", "planner_on": False,
                                       "plan_review": "never"})          # old switches: must change nothing
    LIB = Path(__file__).parent / "library"
    def photo(color):
        im = Image.new("RGB", (1000, 1000), (255, 255, 255))
        ImageDraw.Draw(im).rectangle([250, 300, 750, 700], fill=color)
        b = io.BytesIO(); im.save(b, "PNG"); return b.getvalue()
    wb = openpyxl.Workbook(); ws = wb.active
    ws.append(["SHOOT", "SHOTS", "PRIORITY", "NOTE"])
    ws.append(["TRV20/GY", "1,3", 2, ""]); ws.append(["TRV20/BK", "1,3", 1, "black first"]); ws.append(["PIP25/BL", "", 3, ""])
    ws.append(["NOT-A-CODE", "", 4, ""])
    b = io.BytesIO(); wb.save(b)
    c.post("/api/library/upload", files=[("files", ("master.xlsx", (LIB / "master.xlsx").read_bytes(), "x/y")),
                                         ("files", ("v2shoot.xlsx", b.getvalue(), "x/y")),
                                         ("files", ("TRV20-GY.png", photo((90, 90, 100)), "image/png")),
                                         ("files", ("TRV20-BK.png", photo((10, 10, 10)), "image/png"))])
    for _ in range(100):
        if not c.get("/api/library").json()["job"]["running"]:
            break
        time.sleep(0.1)
    c.put("/api/admin/settings", json={"max_cost_product": 5, "daily_budget": 100, "default_shots": [1, 2, 3, 4]})
    c.post("/api/autopilot", json={"autopilot": False})
    r = c.post("/api/v2/load-shoot").json()
    assert r["total"] == 4 and r["missing"] == 1, r                            # no cut-out needed: a photo is enough
    st = c.get("/api/state").json()
    assert st["pipeline_mode"] == "v2"
    sheet = [q["code"] for q in st["queue"] + st["review"] if q["code"] in ("TRV20/BK", "TRV20/GY", "PIP25/BL", "NOT-A-CODE")]
    assert sheet[:2] == ["TRV20/BK", "TRV20/GY"] and len(sheet) == 4, sheet    # sheet priority order
    # editable queue: move GY to top, then pause it
    gy = next(q["id"] for q in st["queue"] + st["review"] if q["code"] == "TRV20/GY")
    bk = next(q["id"] for q in st["queue"] + st["review"] if q["code"] == "TRV20/BK")
    c.post(f"/api/products/{gy}/move", json={"to": "top"})
    assert c.get("/api/state").json()["queue"][0]["code"] == "TRV20/GY"
    c.post(f"/api/products/{bk}/move", json={"to": "top"})
    c.post(f"/api/products/{gy}/move", json={"to": "top"})
    c.post(f"/api/products/{gy}/pause", json={"paused": True})
    c.post("/api/autopilot", json={"autopilot": True, "auto_approve": True})
    assert pipeline.tick()                                   # paused GY skipped -> BK runs
    c.post("/api/autopilot", json={"autopilot": False})
    prod = c.get(f"/api/products/{bk}").json()
    assert prod["stage"] == "saved", prod["error"]
    made = [s for s in prod["shots"] if s["image"]]
    assert [s["no"] for s in made] == [1, 3]                  # only the shots in the sheet
    assert [s["kind"] for s in made] == ["hero", "use_case"]
    for s in made:                                            # written from the plan, or a supplied photo reused
        assert s["prompt"].startswith(("REFERENCE IMAGES", "Input photo used", "Edit this real product photograph")), s["prompt"][:80]
        assert s["qc"].get("how", {}).get("method") in ("fresh", "reused", "light_edit")
        assert "v2" not in s["qc"] and "product_exact" not in s["qc"]["checks"] or s["qc"]["how"]["method"] == "reused"
    c.post(f"/api/products/{gy}/pause", json={"paused": False})
    c.post(f"/api/products/{gy}/run"); assert pipeline.tick()
    gyp = c.get(f"/api/products/{gy}").json()
    assert [s["no"] for s in gyp["shots"] if s["image"]] == [1, 3]
    c.put("/api/admin/settings", json={"library_cutouts": False, "engine_mode": "classic", "planner_on": True})


def test_v2_queue_codes_and_clear_stuck():
    """Typing specific codes queues only those (not the whole shoot sheet), and 'clear stuck' removes just the
    error/needs_photo rows without touching anything else in the queue."""
    import io, openpyxl
    from PIL import Image, ImageDraw
    c = client()
    LIB = Path(__file__).parent / "library"
    def photo(color):
        im = Image.new("RGB", (1000, 1000), (255, 255, 255))
        ImageDraw.Draw(im).rectangle([250, 300, 750, 700], fill=color)
        b = io.BytesIO(); im.save(b, "PNG"); return b.getvalue()
    wb = openpyxl.Workbook(); ws = wb.active
    ws.append(["SHOOT", "SHOTS", "PRIORITY", "NOTE"])
    # BCO64/GY and BG044/DB are real master-sheet codes untouched by any other test; QC-NOPE is not in the master
    ws.append(["BCO64/GY", "", 1, ""]); ws.append(["BG044/DB", "", 2, ""]); ws.append(["QC-NOPE", "", 3, ""])
    b = io.BytesIO(); wb.save(b)
    c.post("/api/library/upload", files=[("files", ("master.xlsx", (LIB / "master.xlsx").read_bytes(), "x/y")),
                                         ("files", ("qcshoot.xlsx", b.getvalue(), "x/y")),
                                         ("files", ("BCO64-GY front.jpg", photo((90, 90, 100)), "image/jpeg"))])
    wait_job(c)
    # typing just one code queues only that one, not the whole 3-code sheet
    r = c.post("/api/v2/queue-codes", json={"text": "BCO64/GY\nNOT-REAL-CODE"}).json()
    assert r["total"] == 1 and r["not_found"] == ["NOT-REAL-CODE"], r
    st = c.get("/api/state").json()
    codes = {q["code"] for q in st["queue"]}
    assert "BCO64/GY" in codes and "BG044/DB" not in codes and "QC-NOPE" not in codes, codes
    gy_id = next(q["id"] for q in st["queue"] + st["review"] if q["code"] == "BCO64/GY")
    assert st["queue"][0]["id"] == gy_id                         # typed code floats to the top
    # now bulk-load the whole sheet so the error/needs_photo rows exist, then clear just those
    c.post("/api/v2/load-shoot")
    before = c.get("/api/state").json()["queue"]
    assert any(q["code"] == "QC-NOPE" for q in before)           # not in master -> error row present
    r = c.post("/api/v2/clear-stuck").json()
    assert r["removed"] >= 2, r                                  # QC-NOPE (error) + BG044/DB (needs_photo)
    after = c.get("/api/state").json()["queue"]
    after_codes = {q["code"] for q in after}
    assert "QC-NOPE" not in after_codes and "BG044/DB" not in after_codes
    assert "BCO64/GY" in after_codes                              # the healthy, ready row is left alone


def test_v2_queue_codes_routes_unresearched_code_to_library_not_studio():
    """Typing a code into Studio's own 'queue just these codes' box used to push it straight into Studio even when
    the Library had never researched it - landing as a bare, photo-less 'No photo' row with nothing behind it. There
    is meant to be ONE research agent (the Library) that does every product's photos and analysis; Studio should
    only ever receive what that agent finished. A code that resolves but isn't ready yet must be sent to the
    Library's own queue instead - to be picked up by the normal research flow - and must NOT appear in Studio until
    it actually is ready."""
    import io, openpyxl
    c = client()
    LIB = Path(__file__).parent / "library"
    wb = openpyxl.Workbook(); ws = wb.active
    ws.append(["SHOOT"]); ws.append(["BBG64/GY"])             # a real master-sheet code untouched by other tests
    b = io.BytesIO(); wb.save(b)
    c.post("/api/library/upload", files=[("files", ("master.xlsx", (LIB / "master.xlsx").read_bytes(), "x/y")),
                                         ("files", ("bbgshoot.xlsx", b.getvalue(), "x/y"))])
    wait_job(c)
    # no photo has ever been fetched for this code - queue_codes must not push it to Studio
    r = c.post("/api/v2/queue-codes", json={"text": "BBG64/GY"}).json()
    assert r["total"] == 0 and r["sent_to_library"] == ["BBG64/GY"], r
    st = c.get("/api/state").json()
    assert "BBG64/GY" not in {q["code"] for q in st["queue"]}        # not in Studio
    lq = {x["code"]: x for x in c.get("/api/library").json()["lqueue"]}
    assert lq["BBG64/GY"]["prep"]["state"] == "waiting"              # picked up by the Library's own queue instead


def test_v2_load_shoot_sheet_skips_unresearched_codes():
    """'Load shoot sheet into queue' used to call load_items() with EVERY code in the shoot sheet, ready or not - so
    pressing it right after importing a sheet (before the Library's research had run) filled Studio with a wall of
    bare 'No photo' rows. This was the fourth, independent door into Studio that bypassed the one research agent,
    on top of the manual-push confirmation, the hidden auto_sync_queue, and the 'queue just these codes' box already
    fixed this session. A code that isn't ready yet must be left in the Library's own queue, not pushed to Studio as
    a broken row."""
    import io, openpyxl
    c = client()
    LIB = Path(__file__).parent / "library"
    wb = openpyxl.Workbook(); ws = wb.active
    ws.append(["SHOOT"]); ws.append(["BBG64/GY"])             # a real master-sheet code, never researched
    b = io.BytesIO(); wb.save(b)
    c.post("/api/library/upload", files=[("files", ("master.xlsx", (LIB / "master.xlsx").read_bytes(), "x/y")),
                                         ("files", ("bbgshoot2.xlsx", b.getvalue(), "x/y"))])
    wait_job(c)
    r = c.post("/api/v2/load-shoot").json()
    assert r["added"] == 0 and r["not_ready"] == 1, r
    st = c.get("/api/state").json()
    assert "BBG64/GY" not in {q["code"] for q in st["queue"]}        # not in Studio
    lq = {x["code"]: x for x in c.get("/api/library").json()["lqueue"]}
    state = (lq["BBG64/GY"].get("prep") or {}).get("state", "waiting")   # untouched import: no prep yet = waiting
    assert state == "waiting", state                                 # still sitting in the Library's own queue


def test_v2_load_items_shows_the_typed_code_not_the_internal_product_id():
    """Studio must show the exact code typed/pasted in the Library, so a person can match a row in one queue to the
    other by eye. A product imported from a store export keeps a separate, internal `product_id` (a derived SKU
    segment) alongside the real `item_code` - pushing that product to Studio used to put `product_id` in the
    Studio row's code instead of the code that was actually typed, so the two queues could show different text for
    the same product."""
    from app import v2
    from app.db import SessionLocal, LibProduct, Product
    from sqlalchemy import select
    c = client()  # app/db tables are created as a side effect of importing+using the app
    with SessionLocal() as s:
        lp = LibProduct(key="MISMATCH1", product_id="SKU-SEGMENT-9", item_code="76618", name="Test Pen", brand="Troika",
                        category="pen_everyday", data={})
        s.add(lp)
        s.commit()
        v2.load_items(s, [{"key": "MISMATCH1", "code": "76618", "shots": [], "note": "", "priority": 1}])
        p = next((p for p in s.scalars(select(Product)) if (p.data or {}).get("lib_key") == "MISMATCH1"), None)
        assert p is not None and p.code == "76618", p.code if p else None   # not "SKU-SEGMENT-9"


def test_v2_autoqueue_is_off_by_default():
    """v2_autoqueue bypasses both the Library's own 'ready' gate (full checklist/plan analysis) and the manual
    'Push ready codes to Studio' button, queuing a code into Studio the instant it has merely A photo - which is
    exactly how products kept landing in Studio as 'No photo' or 'Shot plan needs approval' moments after research
    even started, before anyone had pressed anything to send them there. There has never been a setting in Admin to
    see or turn this off, so it must default off - pushing to Studio stays something that only happens through the
    Library's own ready-gate and its manual push button."""
    from app import v2
    from app.db import SessionLocal
    c = client()
    with SessionLocal() as s:
        assert v2.auto_sync_queue(s) == 0


def test_v2_auto_queue_picks_up_newly_ready_codes_without_a_click():
    """When explicitly turned on (there is no UI for this - it's set directly), the Studio queue fills itself in as
    codes become ready - no 'Load shoot sheet' click, no waiting on any timer - and it must never touch a product
    that's already in the queue (so a manual pause/reorder sticks)."""
    import io, openpyxl
    from PIL import Image, ImageDraw
    from app import v2
    from app.db import SessionLocal, set_setting
    c = client()
    with SessionLocal() as s:
        set_setting(s, "v2_autoqueue", True)
        s.commit()
    LIB = Path(__file__).parent / "library"
    def photo(color):
        im = Image.new("RGB", (1000, 1000), (255, 255, 255))
        ImageDraw.Draw(im).rectangle([250, 300, 750, 700], fill=color)
        b = io.BytesIO(); im.save(b, "PNG"); return b.getvalue()
    wb = openpyxl.Workbook(); ws = wb.active
    ws.append(["SHOOT", "SHOTS", "PRIORITY", "NOTE"])
    ws.append(["CBO30/DG", "", 1, ""]); ws.append(["CBO60/BR", "", 2, ""])
    b = io.BytesIO(); wb.save(b)
    # neither code has a photo yet - nothing should be auto-queued
    c.post("/api/library/upload", files=[("files", ("master.xlsx", (LIB / "master.xlsx").read_bytes(), "x/y")),
                                         ("files", ("autoq.xlsx", b.getvalue(), "x/y"))])
    wait_job(c)
    with SessionLocal() as s:
        assert v2.auto_sync_queue(s) == 0
    assert "CBO30/DG" not in {q["code"]  for q in (lambda j: j["queue"] + j["review"])(c.get("/api/state").json())}
    # drop a photo for just one of them - the next tick should queue only that one, automatically
    c.post("/api/library/upload", files=[("files", ("CBO30-DG front.jpg", photo((40, 120, 40)), "image/jpeg"))])
    wait_job(c)
    with SessionLocal() as s:
        assert v2.auto_sync_queue(s) == 1
    st = c.get("/api/state").json()
    q = {x["code"]: x for x in st["queue"]}
    assert "CBO30/DG" in q and "CBO60/BR" not in q
    # pause + bump priority by hand, then run auto-sync again - it must leave this row alone
    pid = q["CBO30/DG"]["id"]
    c.post(f"/api/products/{pid}/pause", json={"paused": True})
    with SessionLocal() as s:
        from app.db import Product
        p = s.get(Product, pid)
        p.data = {**(p.data or {}), "priority": 42}
        s.commit()
    with SessionLocal() as s:
        assert v2.auto_sync_queue(s) == 0                  # already known -> never re-touched
    st = c.get("/api/state").json()
    row = next(x for x in st["queue"] if x["code"] == "CBO30/DG")
    assert row["priority"] == 42 and row["paused"] is True
    with SessionLocal() as s:
        set_setting(s, "v2_autoqueue", False)               # restore the default so later tests aren't affected
        s.commit()


def test_saved_hero_only_can_make_more():
    """A product auto-saved with only the hero can still get shots 2-5 from the approve button."""
    c = client()
    c.post("/api/autopilot", json={"autopilot": False})
    c.put("/api/admin/settings", json={"default_shots": [1], "max_cost_product": 5, "daily_budget": 100, "hero_gate": False})
    p = SAMPLES / "CAM-AOC-12_front.png"
    c.post("/api/sources/upload", files=[("files", ("MORE-TEST-1_front.png", p.read_bytes(), "image/png"))])
    pid = next(q["id"]  for q in (lambda j: j["queue"] + j["review"])(c.get("/api/state").json()) if q["code"] == "MORE-TEST-1")
    c.post(f"/api/products/{pid}/run"); pipeline.tick()
    c.post(f"/api/products/{pid}/approve", json={"save_now": True})
    assert c.get(f"/api/products/{pid}").json()["stage"] == "saved"
    r = c.post(f"/api/products/{pid}/approve", json={"make": [2, 3, 4]}).json()
    assert r["generating"] == [2, 3, 4]
    pipeline.tick()
    prod = c.get(f"/api/products/{pid}").json()
    assert all(s["image"] for s in prod["shots"])



def test_shoot_sheet_with_original_photos():
    """Default (no cut-outs): Library keeps originals grouped by code; shoot sheet drives v1 AI generation with
    several reference photos; only listed codes and shots are generated."""
    import io, time, openpyxl
    from PIL import Image, ImageDraw
    from app.providers import mock
    c = client()
    c.put("/api/admin/settings", json={"library_cutouts": False, "max_cost_product": 5, "daily_budget": 100,
                                       "default_shots": [1, 2, 3, 4], "hero_gate": False, "engine_mode": "classic"})
    c.post("/api/library/clear")
    LIB = Path(__file__).parent / "library"
    def photo(color, size=1200, side=False):
        im = Image.new("RGB", (size, size), (250, 250, 250))
        d = ImageDraw.Draw(im)
        if side:
            d.rectangle([size // 10, size // 2 - size // 20, size * 9 // 10, size // 2 + size // 20], fill=color)
        else:
            d.ellipse([size // 4, size // 4, size * 3 // 4, size * 3 // 4], fill=color)
        b = io.BytesIO(); im.save(b, "JPEG"); return b.getvalue()
    wb = openpyxl.Workbook(); ws = wb.active
    ws.append(["SHOOT", "SHOTS", "PRIORITY", "NOTE"])
    ws.append(["PEN20/YE", "1,2", 1, ""]); ws.append(["PEN20/RD", "", 2, ""]); ws.append(["PEN20/BK", "", 3, ""])
    b = io.BytesIO(); wb.save(b)
    c.post("/api/library/upload", files=[("files", ("master.xlsx", (LIB / "master.xlsx").read_bytes(), "x/y")),
                                         ("files", ("orig_shoot.xlsx", b.getvalue(), "x/y")),
                                         ("files", ("PEN20-YE front.jpg", photo((240, 200, 0)), "image/jpeg")),
                                         ("files", ("PEN20-YE side.jpg", photo((230, 190, 0), 900, True), "image/jpeg")),
                                         ("files", ("PEN20-YE side copy.jpg", photo((230, 190, 0), 600, True), "image/jpeg")),
                                         ("files", ("PEN20_RD.jpg", photo((200, 0, 0)), "image/jpeg"))])
    for _ in range(100):
        st = c.get("/api/library").json()
        if not st["job"]["running"]:
            break
        time.sleep(0.1)
    assert st["cutouts"] is False and c.get("/api/library/pending").json() == []
    rows = {r["code"]: r for r in st["rows"]}
    assert rows["PEN20/YE"]["status"] == "ready" and rows["PEN20/YE"]["images"] == 2 and rows["PEN20/YE"]["dups"] == 1
    assert rows["PEN20/RD"]["status"] == "ready" and rows["PEN20/BK"]["status"] == "needs_photo"
    seen = {}
    orig = mock.MockProvider.generate
    def spy(self, prompt, raw, model, size="1K", refs=None, style=None):
        seen.setdefault("refs", []).append(len(refs or []))
        return orig(self, prompt, raw, model, size)
    mock.MockProvider.generate = spy
    try:
        c.post("/api/autopilot", json={"pipeline_mode": "v2", "autopilot": True, "auto_approve": True})
        r = c.post("/api/v2/load-shoot").json()
        # PEN20/BK has had no photo fetched at all - it stays in the Library's own queue rather than landing in
        # Studio as a bare "needs_photo" row (see load_shoot_sheet()'s docstring).
        assert r["total"] == 2 and r["not_ready"] == 1 and r["waiting"] == 0, r
        while pipeline.tick():
            pass
    finally:
        mock.MockProvider.generate = orig
        c.post("/api/autopilot", json={"autopilot": False})
    c.post("/api/autopilot", json={"pipeline_mode": "v2"})
    st = c.get("/api/state").json()
    allp = {q["code"]: q for q in st["queue"] + st["review"] + st["saved"]}
    ye = c.get(f"/api/products/{allp['PEN20/YE']['id']}").json()
    rd = c.get(f"/api/products/{allp['PEN20/RD']['id']}").json()
    assert [s["no"] for s in ye["shots"] if s["image"]] == [1, 2]                  # only the listed shots
    assert [s["no"] for s in rd["shots"] if s["image"]] == [1, 2, 3, 4]            # blank = default (all 4)
    assert "PEN20/BK" not in allp                                                 # never researched -> not in Studio
    assert 1 in seen["refs"]                                                       # YE got its second angle
    c.post("/api/autopilot", json={"autopilot": False})


def test_lost_unmirrored_photo_lands_as_needs_photo_not_a_crash():
    """planner.photos_for() only keeps a photo that actually restores (locally, or from the Drive mirror) - so a
    product whose real file is gone AND was never mirrored (the exact state of anything saved before a 'Saved
    output' Drive repository existed) makes planner.make_plan() raise ValueError('No usable photos for this
    product'). That used to be uncaught in pipeline.process(), crashing all the way out to tick()'s generic handler
    as a bare 'error' badge. It must land as the same clean, actionable 'needs_photo' state (with Retry as the next
    step) as every other missing-photo case."""
    from app.db import SessionLocal, LibImage
    from app.connectors import storage
    from sqlalchemy import select
    c = client()
    c.put("/api/admin/settings", json={"default_shots": [1], "max_cost_product": 5, "daily_budget": 100})
    c.post("/api/sources/upload", files=[("files", ("LOST-1_front.jpg", (SAMPLES / "WAT-HEM-SSGT_front.png").read_bytes(), "image/jpeg"))])
    pid = next(q["id"]  for q in (lambda j: j["queue"] + j["review"])(c.get("/api/state").json()) if q["code"] == "LOST-1")
    with SessionLocal() as s:
        img = s.scalar(select(LibImage).where(LibImage.key == "LOST1"))
        assert img and not img.drive_id                        # never mirrored
        (storage.STORAGE_DIR / img.path).unlink()               # simulate the redeploy wiping the disk
    c.post(f"/api/products/{pid}/run")
    assert pipeline.tick()
    prod = c.get(f"/api/products/{pid}").json()
    assert prod["stage"] == "needs_photo", prod                 # not "error"
    assert "gone" in prod["error"] and "Retry" in prod["error"]


def test_files_survive_wipe_via_drive_mirror():
    """Files saved locally are mirrored to Drive and restored when the local disk is wiped (redeploy)."""
    import time
    from app.connectors import mirror, google, storage
    client()                                                # creates the tables
    store = {}
    orig = (google.upload, google.download, mirror.enabled, mirror._folder)
    google.upload = lambda folder, name, data, mime="image/jpeg": store.setdefault(name, data) and f"id-{name}"
    google.download = lambda fid: store[fid[3:]]
    mirror.enabled = lambda: True
    mirror._folder = lambda: "folder"
    try:
        rel = storage.save("shots/TEST/1-hero.jpg", b"jpegbytes")
        from app.db import SessionLocal, FileMirror
        for _ in range(200):                                    # wait for the background upload to be recorded
            with SessionLocal() as s:
                if s.get(FileMirror, rel):
                    break
            time.sleep(0.05)
        (storage.STORAGE_DIR / rel).unlink()                # simulate the redeploy wiping the disk
        assert storage.read(rel) == b"jpegbytes"
    finally:
        google.upload, google.download, mirror.enabled, mirror._folder = orig



def test_mirror_folder_not_permanently_cached_as_missing():
    """_folder() used to cache an empty result exactly like a real one: the first call made before anyone had added
    a 'Saved output' Google Drive repository locked the mirror 'off' in memory for the rest of the process's life -
    adding the repository afterwards changed the database setting immediately, but the mirror kept answering from
    its stale cache until the next restart, with nothing anywhere saying a restart was needed. A later call, once
    the setting exists, must find the real folder - not the stale empty answer from before."""
    from app.connectors import mirror, google
    from app.db import SessionLocal, set_setting
    client()                                                 # creates the tables
    mirror._folder_cache.clear()
    with SessionLocal() as s:
        set_setting(s, "output_drive_folder", "")             # nothing configured yet - as it was for this user
        s.commit()
    assert mirror._folder() == ""                             # correctly empty: no "Saved output" repo yet
    assert mirror._folder_cache.get("id") != ""                # must NOT have cached the empty result as final
    og = (google.drive, google.ensure_subfolder, google.folder_id)
    google.folder_id = lambda link: "OUT123"
    google.drive = lambda: type("D", (), {"files": lambda self: type("F", (), {
        "get": lambda self, **kw: type("R", (), {"execute": lambda self: {"parents": ["PARENT1"]}})()})()})()
    google.ensure_subfolder = lambda parent, name: "STUDIODATA1"
    try:
        with SessionLocal() as s:
            set_setting(s, "output_drive_folder", "https://drive.google.com/drive/folders/OUT123")  # user just added it
            s.commit()
        assert mirror._folder() == "STUDIODATA1"               # now resolves, same running process, no restart needed
        assert mirror._folder() == "STUDIODATA1"                # and stays cached once it's a real answer
    finally:
        google.drive, google.ensure_subfolder, google.folder_id = og
        mirror._folder_cache.clear()


def test_queue_drag_order():
    c = client()
    c.post("/api/autopilot", json={"pipeline_mode": "v2"})
    q = c.get("/api/state").json()["queue"]
    if len(q) >= 2:
        ids = [x["id"] for x in q][::-1]
        assert c.post("/api/queue/order", json={"ids": ids}).json()["ok"]
        assert [x["id"] for x in c.get("/api/state").json()["queue"]][:len(ids)] == ids
    c.post("/api/autopilot", json={"pipeline_mode": "v1"})


def test_brand_layer_golden_upload_and_unbranded_rule():
    import io
    from PIL import Image
    c = client()
    st = c.get("/api/style").json()
    keys = {b["key"] for b in st["brands"]}
    assert {"_default", "troika", "milan", "apli"} <= keys
    b = io.BytesIO(); Image.new("RGB", (800, 1000), (240, 236, 228)).save(b, "JPEG")
    r = c.post("/api/style/brands/troika/golden", files=[("files", ("gold.jpg", b.getvalue(), "image/jpeg"))]).json()
    assert len(r["golden"]) == 1 and c.get(r["golden"][0]).status_code == 200
    assert c.get("/brands").status_code == 200
    # unbranded product: the one prompt system forbids invented branding; a branded product does not get that line
    from types import SimpleNamespace as NS
    from app import planner
    plan = {"shots": {"hero": {"goal": "clear view"}}, "identity": {}, "appearance": {}}
    un = planner.render(planner.for_product(plan, NS(brand="Made in China")), "hero", planner.DEFAULT_STATIC, anchored=False)
    assert "UNBRANDED PRODUCT" in un and "Made in China" in un
    br = planner.render(planner.for_product({**plan, "_brand": {"brand_name": "TROIKA"}}, NS(brand="TROIKA")), "hero",
                        planner.DEFAULT_STATIC, anchored=False)
    assert "UNBRANDED PRODUCT" not in br


def test_product_memory_quality_gate_and_learning():
    import io, time, openpyxl
    from PIL import Image, ImageDraw, ImageFilter
    from app.providers import mock
    c = client()
    c.post("/api/library/clear")
    c.put("/api/admin/settings", json={"library_cutouts": False, "max_cost_product": 5, "daily_budget": 100,
                                       "default_shots": [1, 2], "hero_gate": False, "retries": 0, "qc_mode": "light",
                                       "engine_mode": "classic"})
    LIB = Path(__file__).parent / "library"
    def photo(color, size=1400, blur=0):
        im = Image.new("RGB", (size, size), (250, 250, 250))
        ImageDraw.Draw(im).rectangle([size // 3, size // 5, size * 2 // 3, size * 4 // 5], fill=color)
        if blur:
            im = im.filter(ImageFilter.GaussianBlur(blur))
        b = io.BytesIO(); im.save(b, "JPEG"); return b.getvalue()
    wb = openpyxl.Workbook(); ws = wb.active
    ws.append(["SHOOT", "SHOTS"]); ws.append(["PIP25/BL", "1,2"]); ws.append(["PIP25/YE", "1"])
    b = io.BytesIO(); wb.save(b)
    c.post("/api/library/upload", files=[("files", ("master.xlsx", (LIB / "master.xlsx").read_bytes(), "x/y")),
                                         ("files", ("mem_shoot.xlsx", b.getvalue(), "x/y")),
                                         ("files", ("PIP25-BL front.jpg", photo((20, 60, 200)), "image/jpeg")),
                                         ("files", ("PIP25-YE.jpg", photo((240, 200, 0), 600, blur=4), "image/jpeg"))])
    st = wait_job(c)
    rows = {r["code"]: r for r in st["rows"]}
    assert rows["PIP25/BL"]["status"] == "ready"
    assert rows["PIP25/YE"]["status"] == "ready" and "blurry" in rows["PIP25/YE"]["notes"]   # flagged, but usable
    # the one analysis writes the product memory too (there is no separate study step); then edit + approve it
    assert c.post("/api/library/plan-all").status_code == 200
    st = wait_job(c)
    bl = next(r for r in st["rows"] if r["code"] == "PIP25/BL" and r["in_shoot"] and r["images"])
    assert bl["memory"]["facts"]["summary"] and bl["primary"]["angle"] == "front"
    m = c.put(f"/api/library/products/{bl['key']}/memory", json={"facts": {"text": ["TROIKA", "LILIPUT"]}, "approved": True}).json()
    assert m["memory"]["approved"] and m["memory"]["facts"]["text"] == ["TROIKA", "LILIPUT"]
    # generation: facts reach the prompt; a QC fail is learned
    seen = []
    og, oq = mock.MockProvider.generate, mock.MockProvider.qc
    def gen(self, prompt, raw, model, size="1K", refs=None, style=None):
        seen.append(prompt); return og(self, prompt, raw, model, size)
    def qc(self, raw, img, shot, rules):
        assert "TROIKA" in shot["facts"]
        return {"checks": {"label_text": shot["no"] != 2, "shape_match": True, "no_artifacts": True},
                "reasons": {"label_text": "logo misspelt as TROlKA"}}
    mock.MockProvider.generate, mock.MockProvider.qc = gen, qc
    try:
        from app.db import SessionLocal as _SL, Product as _P
        from sqlalchemy import select
        hidden = []
        with _SL() as _s:                                          # earlier tests saved these codes; already-done
            for _p in _s.scalars(select(_P)):                       # codes are skipped, so hide them while regenerating
                if _p.stage == "saved" and (_p.data or {}).get("lib_key"):
                    hidden.append((_p.id, _p.data["lib_key"]))
                    _p.data = {**_p.data, "lib_key": _p.data["lib_key"] + "#hidden"}
            _s.commit()
        c.post("/api/autopilot", json={"autopilot": True, "auto_approve": False})
        r = c.post("/api/v2/load-shoot").json()
        assert r["waiting"] == 0                                   # quality flags are advisory: nothing held back
        while pipeline.tick():
            pass
    finally:
        mock.MockProvider.generate, mock.MockProvider.qc = og, oq
        c.post("/api/autopilot", json={"autopilot": False})
        with _SL() as _s:
            for pid_, key_ in hidden:
                _p = _s.get(_P, pid_)
                _p.data = {**_p.data, "lib_key": key_}
            _s.commit()
    assert seen and "PRODUCT FACTS" in seen[0] and "TROIKA" in seen[0]
    watch = next(r for r in c.get("/api/library").json()["rows"] if r["code"] == "PIP25/BL" and r["in_shoot"] and r["images"])["memory"]["facts"]["watch"]
    assert any("TROlKA" in w for w in watch)


def test_shopify_queue_push_by_barcode_and_draft():
    import io, time, json as _j
    from app.connectors import shopify
    c = client()
    calls = []
    prod1 = {"id": "gid://shopify/Product/1", "title": "Existing title", "descriptionHtml": "", "productType": "",
             "vendor": "", "tags": ["old"], "templateSuffix": None, "status": "ACTIVE", "category": None,
             "collections": {"nodes": []}, "variants": {"nodes": [{"id": "v9", "sku": "", "barcode": "EXIST"}]},
             "media": {"nodes": []}}
    store = {"barcode:EXIST": prod1}
    def fake_call(q, v=None):
        calls.append((q, v))
        if "productVariants(first:2" in q:
            p = store.get(v["q"])
            return {"productVariants": {"nodes": [{"id": "v9", "sku": "", "barcode": "", "product": p}] if p else []}}
        if "product(id:" in q:
            return {"product": prod1 if v["id"].endswith("/1") else {**prod1, "id": v["id"], "media": {"nodes": []}}}
        if "taxonomy" in q:
            return {"taxonomy": {"categories": {"nodes": [{"id": "gid://shopify/TaxonomyCategory/os-1", "fullName": "Office Supplies > Pencil Cases"}]}}}
        if "collections(first:5" in q:
            return {"collections": {"nodes": [{"id": "gid://shopify/Collection/7", "title": "School"}] if "School" in v["q"] else []}}
        if "stagedUploadsCreate" in q:
            return {"stagedUploadsCreate": {"stagedTargets": [{"url": "https://up", "resourceUrl": "https://res/1", "parameters": []}]}}
        if "productCreateMedia" in q:
            return {"productCreateMedia": {"mediaUserErrors": []}}
        if "productUpdate(" in q:
            return {"productUpdate": {"userErrors": []}}
        if "collectionAddProducts" in q:
            return {"collectionAddProducts": {"userErrors": []}}
        if "productCreate(" in q:
            return {"productCreate": {"product": {"id": "gid://shopify/Product/2", "variants": {"nodes": [{"id": "v1"}]}}, "userErrors": []}}
        if "productVariantsBulkUpdate" in q:
            return {"productVariantsBulkUpdate": {"userErrors": []}}
        raise AssertionError(q[:80])
    orig_call, orig_post = shopify._call, shopify.httpx.post
    class R:
        def raise_for_status(self): pass
    shopify._call, shopify.httpx.post = fake_call, (lambda *a, **k: R())
    try:
        q = c.get("/api/shopify/queue").json()
        assert q["items"] and q["listing"]["count"] == 0 and q["in_sheet_not_ready"] == []
        ids = [x["id"] for x in q["items"][:2]]
        # listing sheet: first product listed with category + collections; one code that is not ready
        import openpyxl
        wb = openpyxl.Workbook(); ws = wb.active
        ws.append(["Code", "Category", "Collections", "Tags"])
        ws.append([q["items"][0]["code"], "Pencil cases", "School | Not-a-collection", "back-to-school"])
        ws.append(["BBL64/BK", "", "", ""])
        b = io.BytesIO(); wb.save(b)
        assert c.post("/api/shopify/listing", files={"file": ("list.xlsx", b.getvalue(), "x/y")}).json()["products"] == 2
        q = c.get("/api/shopify/queue").json()
        assert [x["id"] for x in q["ready_in_sheet"]] == [ids[0]] and ids[1] in [x["id"] for x in q["ready_not_in_sheet"]]
        assert any(x["code"] in ("BBL64/BK", "BBL64BK") for x in q["in_sheet_not_ready"])
        pv = c.get(f"/api/shopify/preview/{ids[0]}").json()
        assert "rows" in pv, pv
        acts = {r["field"]: r["action"] for r in pv["rows"]}
        assert acts["Price / inventory"] == "none" and acts["Category"] in ("fill", "same")
        assert not any("productUpdate" in x[0] or "productCreate" in x[0] for x in calls)      # preview writes nothing
        assert c.post("/api/shopify/push", json={"ids": ids}).json()["ok"]
        for _ in range(100):
            j = c.get("/api/shopify/queue").json()
            if not j["job"]["running"]:
                break
            time.sleep(0.05)
        done = {x["id"]: x for x in c.get("/api/shopify/queue").json()["items"]}
        assert all(done[i]["shopify_status"] == "pushed" for i in ids), [(done[i].get("shopify_status"), done[i].get("shopify_error")) for i in ids]
        assert any("new draft" in done[i]["shopify_how"] for i in ids)
        sent = _j.dumps([x[1] for x in calls])
        assert '"price"' not in sent and "inventoryQuantit" not in sent           # never price or stock
        assert '"collectionAddProducts"' not in sent and any("collectionAddProducts" in x[0] and x[1]["id"].endswith("/7") for x in calls)
        assert not any("collectionCreate" in x[0] for x in calls)                 # existing collections only
        # pushing again never re-uploads shots that are already on the product
        info = {"title": "T", "barcode": "EXIST", "skus": []}
        store["barcode:EXIST"]["media"]["nodes"] = [{"alt": "A | Hero"}]
        r = shopify.push(info, [("a.jpg", b"x", "A | Hero"), ("b.jpg", b"y", "A | Detail")])
        assert r == {"product_id": "gid://shopify/Product/1", "how": "barcode EXIST", "added": 1, "skipped": 1}
        assert c.get("/shopify").status_code == 200
        c.delete("/api/shopify/listing")
    finally:
        shopify._call, shopify.httpx.post = orig_call, orig_post


def test_brand_workspace_queue_and_order():
    import io, openpyxl
    c = client()
    LIB = Path(__file__).parent / "library"
    c.post("/api/library/upload", files=[("files", ("master.xlsx", (LIB / "master.xlsx").read_bytes(), "x/y"))])
    wait_job(c)
    tiles = {b["key"]: b for b in c.get("/api/brands").json()}
    assert {"milan", "troika", "apli", "orom", "suckuk", "montmarte", "lamy"} <= set(tiles)
    assert tiles["troika"]["in_master"] > 100 and tiles["milan"]["website"].startswith("https://www.milan.es")
    d = c.get("/api/brands/troika?q=pencil").json()
    assert d["available"] and all("PENCIL" in x["name"].upper() for x in d["available"])
    r = c.post("/api/brands/troika/queue/add", json={"codes": ["TRV20/GY", "pen20-si", "NOPE-1"]}).json()
    assert r["added"] == ["TRV20/GY", "PEN20/SI"] and r["unknown"] == ["NOPE-1"]
    q = [x["key"] for x in c.get("/api/brands/troika").json()["queue"]]
    c.put("/api/brands/troika/queue", json={"keys": q[::-1]})                     # drag & drop reorder
    assert [x["code"] for x in c.get("/api/brands/troika").json()["queue"]] == ["PEN20/SI", "TRV20/GY"]
    assert all(x["key"] not in q for x in c.get("/api/brands/troika").json()["available"])   # queued items leave the list
    c.put("/api/brands-order", json={"keys": ["apli", "troika"]})                 # Apli #1, Troika #2
    ranks = {b["key"]: b["rank"] for b in c.get("/api/brands").json()}
    assert ranks["apli"] == 1 and ranks["troika"] == 2 and ranks["milan"] is None
    c.post("/api/autopilot", json={"pipeline_mode": "v2"})
    r = c.post("/api/brands/troika/send").json()
    assert r["sent"] == 2
    # 'send' now queues the brand's products in the Library's main agent, not straight into the Studio queue -
    # they only reach the Studio once the agent has actually researched them (photos + an analysis)
    lq = {x["code"]: x for x in c.get("/api/library").json()["lqueue"]}
    assert {"PEN20/SI", "TRV20/GY"} <= set(lq)
    mine = [lq["PEN20/SI"], lq["TRV20/GY"]]
    assert [x["code"] for x in sorted(mine, key=lambda x: x["priority"])] == ["PEN20/SI", "TRV20/GY"]
    assert all(2000 < x["priority"] < 3000 for x in mine)                         # brand #2 block
    assert all(x.get("send_when_ready") for x in mine)        # will reach the Studio queue on its own once ready
    assert c.get("/brands/troika").status_code == 200
    from app.db import SessionLocal
    from app.library import focus_index
    with SessionLocal() as s:
        assert {p.key for p in focus_index(s).values()} >= {"PEN20SI", "TRV20GY"}   # Library scans brand-queue products
    c.post("/api/autopilot", json={"pipeline_mode": "v1"})



def test_old_engine_switches_do_not_change_the_path():
    """'Accurate', 'hybrid', real-pixel hero and cut-outs were separate image methods. They are gone: whatever those
    settings say, the hero is generated from the analysed plan and checked, and a clean photo is never pasted."""
    import io, openpyxl
    from PIL import Image, ImageDraw
    from app.providers import mock
    c = client()
    c.post("/api/library/clear")
    c.put("/api/admin/settings", json={"engine_mode": "accurate", "hero_real_pixels": True, "library_cutouts": False,
                                       "planner_on": False, "plan_review": "never", "max_cost_product": 5,
                                       "daily_budget": 100, "default_shots": [1], "hero_gate": False, "retries": 0})
    LIB = Path(__file__).parent / "library"
    im = Image.new("RGB", (1800, 1800), (248, 248, 248)); d = ImageDraw.Draw(im)
    d.rectangle([540, 360, 1260, 1440], fill=(20, 60, 200)); d.text((860, 900), "TROIKA", fill=(255, 255, 255))
    pb = io.BytesIO(); im.save(pb, "JPEG", quality=95)
    wb = openpyxl.Workbook(); ws = wb.active
    ws.append(["SHOOT", "SHOTS"]); ws.append(["BBG64/GY", "1"])
    b = io.BytesIO(); wb.save(b)
    c.post("/api/library/upload", files=[("files", ("master.xlsx", (LIB / "master.xlsx").read_bytes(), "x/y")),
                                         ("files", ("eng_shoot.xlsx", b.getvalue(), "x/y")),
                                         ("files", ("BBG64-GY front.jpg", pb.getvalue(), "image/jpeg"))])
    wait_job(c)
    calls = {"edit": 0, "generate": 0, "qc": 0, "plan": 0}
    oe, og, oq, op = mock.MockProvider.edit, mock.MockProvider.generate, mock.MockProvider.qc, mock.MockProvider.plan_product
    def e(self, *a, **k): calls["edit"] += 1; return oe(self, *a, **k)
    def g(self, *a, **k): calls["generate"] += 1; return og(self, *a, **k)
    def q(self, *a, **k): calls["qc"] += 1; return oq(self, *a, **k)
    def pl(self, *a, **k): calls["plan"] += 1; return op(self, *a, **k)
    mock.MockProvider.edit, mock.MockProvider.generate, mock.MockProvider.qc, mock.MockProvider.plan_product = e, g, q, pl
    try:
        c.post("/api/v2/load-shoot")
        st = c.get("/api/state").json()
        pid = next(x["id"] for x in st["queue"] if x["code"] == "BBG64/GY")
        c.post(f"/api/products/{pid}/run"); assert pipeline.tick()
    finally:
        mock.MockProvider.edit, mock.MockProvider.generate, mock.MockProvider.qc, mock.MockProvider.plan_product = oe, og, oq, op
        c.put("/api/admin/settings", json={"engine_mode": "classic", "hero_real_pixels": False, "planner_on": True})
    prod = c.get(f"/api/products/{pid}").json()
    hero = prod["shots"][0]
    assert hero["image"] and hero["qc"]["how"]["method"] == "fresh", hero["qc"]
    assert hero["prompt"].startswith("REFERENCE IMAGES") and "SHOT 1 · HERO" in hero["prompt"]
    assert calls["plan"] == 1 and calls["generate"] == 1 and calls["edit"] == 0 and calls["qc"] == 1, calls
    assert prod["trace"]["plan"] is not None                  # the analysis ran although 'planner_on' was off
    img = c.get(hero["image"]).content
    assert Image.open(io.BytesIO(img)).size == (1200, 1500)


def test_product_kit_angles_need_approval():
    import io
    from PIL import Image, ImageDraw
    c = client()
    LIB = Path(__file__).parent / "library"
    im = Image.new("RGB", (1600, 1600), (250, 250, 250)); ImageDraw.Draw(im).ellipse([500, 400, 1100, 1200], fill=(200, 30, 30))
    b = io.BytesIO(); im.save(b, "JPEG")
    c.post("/api/library/upload", files=[("files", ("master.xlsx", (LIB / "master.xlsx").read_bytes(), "x/y")),
                                         ("files", ("KR18-05-BR.jpg", b.getvalue(), "image/jpeg"))])
    wait_job(c)
    row = next(r for r in c.get("/api/library").json()["rows"] if r["code"] == "KR18-05/BR")
    assert set(row["kit"]["missing"]) == {"angle", "side"}
    assert c.post(f"/api/library/products/{row['key']}/kit").json()["ok"]
    wait_job(c)
    row = next(r for r in c.get("/api/library").json()["rows"] if r["code"] == "KR18-05/BR")
    pend = [i for i in row["all"] if i["kit"] == "pending"]
    assert len(pend) == 2 and row["primary"]["kit"] == ""                      # a real photo stays the main one
    from app.db import SessionLocal
    from app.library import refs_with_angles
    with SessionLocal() as s:
        assert all(r["angle"] not in ("angle", "side") for r in refs_with_angles(s, row["key"]))   # unapproved: unused
    c.post(f"/api/library/images/{pend[0]['id']}", json={"action": "kit_approve"})
    c.post(f"/api/library/images/{pend[1]['id']}", json={"action": "kit_reject"})
    with SessionLocal() as s:
        angles = {r["angle"] for r in refs_with_angles(s, row["key"])}
    assert pend[0]["angle"] in angles and pend[1]["angle"] not in angles
    row = next(r for r in c.get("/api/library").json()["rows"] if r["code"] == "KR18-05/BR")
    assert row["kit"]["missing"] == [pend[1]["angle"]] and not row["kit"]["pending"]


def test_shots_2_to_4_are_anchored_to_the_approved_hero():
    from app.providers import mock
    c = client()
    c.put("/api/admin/settings", json={"default_shots": [1], "max_cost_product": 5, "daily_budget": 100,
                                       "hero_gate": True, "qc_mode": "light", "cost_mode": "max"})
    c.post("/api/autopilot", json={"autopilot": False})
    p = SAMPLES / "WAT-HEM-SSGT_front.png"
    c.post("/api/sources/upload", files=[("files", ("ANCHOR-1_front.jpg", p.read_bytes(), "image/jpeg"))])
    pid = {x["code"]: x["id"] for x in c.get("/api/state").json()["queue"]}["ANCHOR-1"]
    seen = []
    og = mock.MockProvider.generate
    def spy(self, prompt, raw, model, size="1K", refs=None, style=None):
        seen.append({"prompt": prompt, "refs": len(refs or []), "style": style, "model": model})
        return og(self, prompt, raw, model, size, refs, style)
    mock.MockProvider.generate = spy
    try:
        c.post(f"/api/products/{pid}/run"); pipeline.tick()
        hero_prompt = seen[0]["prompt"]
        anchor = "Image 2 is our approved hero shot of the same product"
        assert hero_prompt.startswith("REFERENCE IMAGES") and "PRODUCT - DO NOT CHANGE" in hero_prompt
        assert anchor not in hero_prompt and seen[0]["style"] is None
        c.post(f"/api/products/{pid}/approve", json={"make": [2, 3, 4]}); pipeline.tick()
        later = seen[1:]
        prod = c.get(f"/api/products/{pid}").json()
        assert all(s["image"] for s in prod["shots"])
        generated = [s for s in prod["shots"][1:] if s["qc"]["how"]["method"] == "fresh"]
        assert len(later) == len(generated) >= 1               # a supplied photo that fits a slot is reused instead
        for g in later:
            assert anchor in g["prompt"] and g["refs"] >= 1 and g["style"] is None
            assert "pro" in g["model"]                     # Max mode: the best model for every shot
        for s in generated:
            assert s["sent_hero"]
    finally:
        mock.MockProvider.generate = og


def test_per_shot_model_and_upgrade_on_qc_fail():
    from app.providers import mock
    c = client()
    c.put("/api/admin/settings", json={"default_shots": [1], "max_cost_product": 5, "daily_budget": 100, "retries": 0,
                                       "qc_mode": "light", "model_hero": "openrouter:black-forest-labs/flux.2-pro:free",
                                       "escalate_model": "gemini-3-pro-image", "use_openrouter": True})
    c.post("/api/autopilot", json={"autopilot": False})
    c.post("/api/sources/upload", files=[("files", ("ESC-1_front.jpg", (SAMPLES / "WAT-HEM-SSGT_front.png").read_bytes(), "image/jpeg"))])
    pid = {x["code"]: x["id"] for x in c.get("/api/state").json()["queue"]}["ESC-1"]
    used = []
    og, oq = mock.MockProvider.generate, mock.MockProvider.qc
    def spy(self, prompt, raw, model, size="1K", refs=None, style=None):
        used.append(model)
        return og(self, prompt, raw, model, size, refs, style)
    def qc(self, raw, gen, shot, rules):
        ok = len(used) > 1
        return {"checks": {"shape_match": ok, "label_text": True, "no_artifacts": True}, "reasons": {} if ok else {"shape_match": "redrawn"}}
    mock.MockProvider.generate, mock.MockProvider.qc = spy, qc
    try:
        c.post(f"/api/products/{pid}/run"); pipeline.tick()
        assert used == ["openrouter:black-forest-labs/flux.2-pro:free", "gemini-3-pro-image"], used
        hero = c.get(f"/api/products/{pid}").json()["shots"][0]
        assert hero["status"] == "pass" and hero["model"] == "gemini-3-pro-image"
    finally:
        mock.MockProvider.generate, mock.MockProvider.qc = og, oq
        c.put("/api/admin/settings", json={"model_hero": "", "escalate_model": ""})


def test_model_error_falls_back_to_upgrade_model():
    from app.providers import mock
    c = client()
    c.put("/api/admin/settings", json={"default_shots": [1], "max_cost_product": 5, "daily_budget": 100, "retries": 0,
                                       "qc_mode": "light", "model_hero": "openrouter:black-forest-labs/flux.2-pro:free",
                                       "escalate_model": "gemini-3-pro-image", "use_openrouter": True})
    c.post("/api/autopilot", json={"autopilot": False})
    c.post("/api/sources/upload", files=[("files", ("ERR-1_front.jpg", (SAMPLES / "WAT-HEM-SSGT_front.png").read_bytes(), "image/jpeg"))])
    pid = {x["code"]: x["id"] for x in c.get("/api/state").json()["queue"]}["ERR-1"]
    og = mock.MockProvider.generate
    def spy(self, prompt, raw, model, size="1K", refs=None, style=None):
        if model.startswith("openrouter:"):
            raise RuntimeError("OpenRouter failed (404)")
        return og(self, prompt, raw, model, size, refs, style)
    mock.MockProvider.generate = spy
    try:
        c.post(f"/api/products/{pid}/run"); pipeline.tick()
        j = c.get(f"/api/products/{pid}").json()
        assert j["shots"][0]["image"] and j["shots"][0]["model"] == "gemini-3-pro-image" and "404" not in (j.get("error") or "")
    finally:
        mock.MockProvider.generate = og
        c.put("/api/admin/settings", json={"model_hero": "", "escalate_model": ""})


def test_planner_verifies_photos_plans_shots_and_gates_review():
    """One best-model call per product: wrong photos go to Discarded, 4 shot plans are stored, prompts are rendered
    from the plan (labelled sentences, never JSON), risky plans wait for approval, new photos make the plan stale."""
    import io, openpyxl
    from PIL import Image, ImageDraw
    from app.providers import mock
    from app.db import SessionLocal, LibProduct
    from sqlalchemy import select
    c = client()
    c.post("/api/library/clear")
    c.put("/api/admin/settings", json={"engine_mode": "classic", "planner_on": True, "plan_review": "flagged",
                                       "max_cost_product": 5, "daily_budget": 100, "default_shots": [1], "hero_gate": False,
                                       "retries": 0, "model_hero": "", "escalate_model": ""})
    LIB = Path(__file__).parent / "library"
    def photo(col):
        im = Image.new("RGB", (1600, 2000), col); ImageDraw.Draw(im).rectangle([400, 500, 1200, 1500], fill=(20, 20, 20))
        b = io.BytesIO(); im.save(b, "JPEG", quality=92); return b.getvalue()
    wb = openpyxl.Workbook(); ws = wb.active
    ws.append(["SHOOT", "SHOTS"]); ws.append(["KR18/05/BR", "1"])
    b = io.BytesIO(); wb.save(b)
    c.post("/api/library/upload", files=[("files", ("master.xlsx", (LIB / "master.xlsx").read_bytes(), "x/y")),
                                         ("files", ("plan_shoot.xlsx", b.getvalue(), "x/y")),
                                         ("files", ("KR18-05-BR front.jpg", photo((240, 240, 240)), "image/jpeg")),
                                         ("files", ("KR18-05-BR 2.jpg", photo((230, 30, 30)), "image/jpeg"))])
    wait_job(c)
    seen = []
    og = mock.MockProvider.generate
    def g(self, prompt, raw, model, size="1K", refs=None, style=None):
        seen.append(prompt); return og(self, prompt, raw, model, size, refs, style)
    mock.MockProvider.generate = g
    try:
        c.post("/api/autopilot", json={"autopilot": True, "auto_approve": False})
        c.post("/api/v2/load-shoot")
        while pipeline.tick():
            pass
    finally:
        mock.MockProvider.generate = og
        c.post("/api/autopilot", json={"autopilot": False})
    row = next(r for r in c.get("/api/library").json()["rows"] if r["code"] == "KR18-05/BR")
    assert row["plan"]["status"] == "ok" and set(row["plan"]["json"]["shots"]) == {"hero", "detail", "use_case", "lifestyle"}
    assert len(row["discarded"]) == 1 and len(row["all"]) == 1                    # the red one is another colourway
    assert seen and "SHOT 1 · HERO" in seen[0] and "PRODUCT - DO NOT CHANGE" in seen[0] and '{"' not in seen[0]
    # a new photo for this code makes the plan stale; restoring the discarded photo too
    with SessionLocal() as s:
        lp = s.scalar(select(LibProduct).where(LibProduct.key == row["key"]))
        assert not lp.data["plan"]["stale"]
    c.post(f"/api/library/images/{row['discarded'][0]['id']}", json={"action": "restore"})
    row = next(r for r in c.get("/api/library").json()["rows"] if r["code"] == "KR18-05/BR")
    assert row["plan"]["stale"] and len(row["all"]) == 2 and not row["discarded"]
    # flagged plans wait for approval, approval releases them to the queue
    import json as _j
    plan = dict(row["plan"]["json"]); plan["review_needed"] = True; plan["review_reason"] = "fine text"
    r = c.put(f"/api/library/products/{row['key']}/plan", json={"json_text": _j.dumps(plan)}).json()
    assert r["plan"]["edited"] and not r["plan"]["approved"]
    with SessionLocal() as s:
        lp = s.scalar(select(LibProduct).where(LibProduct.key == row["key"]))
        lp.data = {**lp.data, "plan": {**lp.data["plan"], "stale": False}}
        s.commit()
    from app.db import Product
    with SessionLocal() as s:
        p = next(x for x in s.scalars(select(Product)) if (x.data or {}).get("lib_key") == row["key"])
        pid = p.id
        p.stage = "queue"
        for sh in p.shots:
            sh.image_path, sh.status = "", "wait"
        s.commit()
    c.post(f"/api/products/{pid}/run"); pipeline.tick()
    j = c.get(f"/api/products/{pid}").json()
    assert j["stage"] == "plan" and "approval" in j["error"]
    # the block must be reachable from the Library, not just visible in Studio - this code's Library-queue row
    # (last left as "ready"/"sent" by load-shoot) is put back into "review" so the Approve-plan button appears there
    lq = {x["code"]: x for x in c.get("/api/library").json()["lqueue"]}
    assert lq["KR18/05/BR"]["prep"]["state"] == "review", lq["KR18/05/BR"]["prep"]
    assert c.put(f"/api/library/products/{row['key']}/plan", json={"approved": True}).json()["released"] == 1
    assert c.get(f"/api/products/{pid}").json()["stage"] == "queue"
    assert c.put(f"/api/library/products/{row['key']}/plan", json={"json_text": "{bad"}).status_code == 400


def test_inspector_trace_prompt_override_and_hero_gate():
    from app.providers import mock
    c = client()
    c.put("/api/admin/settings", json={"hero_review": True, "default_shots": [1, 2, 3, 4], "max_cost_product": 5,
                                       "daily_budget": 100, "hero_gate": False, "qc_mode": "light", "retries": 0,
                                       "model_hero": "", "escalate_model": ""})
    c.post("/api/autopilot", json={"autopilot": False})
    c.post("/api/sources/upload", files=[("files", ("INSP-1_front.jpg", (SAMPLES / "WAT-HEM-SSGT_front.png").read_bytes(), "image/jpeg"))])
    pid = {x["code"]: x["id"] for x in c.get("/api/state").json()["queue"]}["INSP-1"]
    seen = []
    og = mock.MockProvider.generate
    def g(self, prompt, raw, model, size="1K", refs=None, style=None):
        seen.append(prompt); return og(self, prompt, raw, model, size, refs, style)
    mock.MockProvider.generate = g
    try:
        c.post(f"/api/products/{pid}/run"); pipeline.tick()
        j = c.get(f"/api/products/{pid}").json()
        assert len(seen) == 1 and "Approve the hero first" in j["error"]           # 2-4 wait for a person
        hero = j["shots"][0]
        assert hero["prompt"] and hero["sent"] and "trace" in j
        # your own prompt for the hero is used verbatim on regenerate
        assert c.put(f"/api/products/{pid}/prompt/1", json={"prompt": "MY OWN HERO PROMPT"}).json()["ok"]
        c.post(f"/api/products/{pid}/regenerate", json={"shot": 1, "note": "warmer"}); pipeline.tick()
        assert seen[-1].startswith("MY OWN HERO PROMPT") and "warmer" in seen[-1]
        j = c.get(f"/api/products/{pid}").json()
        assert j["shots"][0]["override"] == "MY OWN HERO PROMPT" and j["shots"][0]["prompt"].startswith("MY OWN")
        c.put(f"/api/products/{pid}/prompt/1", json={"prompt": ""})
        assert c.get(f"/api/products/{pid}").json()["shots"][0]["override"] == ""
        c.post(f"/api/products/{pid}/approve", json={}); pipeline.tick()
        j = c.get(f"/api/products/{pid}").json()
        assert all(s["image"] for s in j["shots"]) and all(s["sent_hero"] for s in j["shots"][1:])
    finally:
        mock.MockProvider.generate = og
        c.put("/api/admin/settings", json={"hero_review": False})


def test_website_reader_ladder_and_brand_reset():
    import io
    from PIL import Image, ImageDraw
    from app.connectors import website
    from app import library
    from app.db import SessionLocal, LibProduct, LibImage
    from sqlalchemy import select
    html = '''<html><head><meta property="og:title" content="Filled double decker pencil case Be Wool orange">
      <meta name="description" content="Double decker pencil case 19 x 13 x 6 cm">
      <meta property="og:image" content="https://www.milan.es/cdnassets/productsImages/aa_081264bw_01_m.webp"></head>
      <body><h1>Filled double decker</h1><p>Ref: 081264BW</p><p>EAN: 8411574089070</p><p>Size 19 x 13 x 6 cm</p>
      <img src="/cdnassets/productsImages/831e2656d07037a673764d9f1ee9fbdfccc1a196_081264bw_01_l.webp">
      <img src="/cdnassets/productsImages/831e2656d07037a673764d9f1ee9fbdfccc1a196_081264bw_01_m.webp">
      <img src="/cdnassets/productsImages/7b51ce76e60ec16072da3b5c1f5f6c5c8aa6b521_081264bw_02_adl.webp">
      <img src="/img/logo.png"><img src="/cdnassets/productsImages/ff_999999zz_01_l.webp"></body></html>'''
    f = website.page_facts(html)
    assert "081264BW" in f["refs"] and "8411574089070" in f["eans"] and f["dimensions"]
    imgs = website.page_images(html, "https://www.milan.es/en/x", ["081264BW"])
    assert len(imgs) == 2 and all("081264bw" in u for u in imgs) and any(u.endswith("_01_l.webp") for u in imgs)
    idx = {"pages": {"https://www.milan.es/en/x": {"r": ["081264BW"], "e": ["8411574089070"]}}}
    assert website.lookup(idx, "8411574089070", []) == "https://www.milan.es/en/x"
    assert website.lookup(idx, "", ["081264bw"]) == "https://www.milan.es/en/x"
    # a page that does not show the product's code/EAN is refused
    og = website._get
    website._get = lambda url, client: html
    try:
        try:
            website.fetch_product("https://www.milan.es/en/x", "8400000000000", ["ZZZ999"])
            assert False, "should refuse"
        except ValueError:
            pass
        assert website.fetch_product("https://www.milan.es/en/x", "8411574089070", [])["verified_by"] == "EAN"
    finally:
        website._get = og
    # matching ladder: article number + a colour suffix that fits exactly one product
    class P:
        def __init__(s, k): s.key, s.product_id = k, k
    lidx = {k: P(k) for k in ["185010920LV", "176568920SN", "176568920FN", "6110224MET"]}
    p, how, sugg = library.match_name("Raw input/Milan/185010920_04.jpg", lidx)
    assert p and p.key == "185010920LV" and "article number" in how
    p, how, sugg = library.match_name("176568920_01.jpg", lidx)
    assert p is None and set(sugg) == {"176568920SN", "176568920FN"}
    assert library.match_name("176541125_01.jpg", lidx) == (None, "", [])
    # brand reset removes photos and unfinished queue items, keeps master rows
    c = client()
    def ph():
        im = Image.new("RGB", (900, 900), (240, 240, 240)); ImageDraw.Draw(im).rectangle([200, 200, 700, 700], fill=(9, 9, 9))
        b = io.BytesIO(); im.save(b, "JPEG"); return b.getvalue()
    c.post("/api/library/upload", files=[("files", ("master.xlsx", (Path(__file__).parent / "library" / "master.xlsx").read_bytes(), "x/y")),
                                         ("files", ("KR18-05-BR reset.jpg", ph(), "image/jpeg"))])
    wait_job(c)
    with SessionLocal() as s:
        lp = s.scalar(select(LibProduct).where(LibProduct.key == "KR1805BR"))
        assert lp is not None
        from app.brands import brand_key_for, brand_rows
        bk = brand_key_for(lp, brand_rows(s))
        before = s.query(LibProduct).count()
    r = c.post(f"/api/brands/{bk}/reset").json()
    assert r["ok"] and r["photos"] >= 1
    with SessionLocal() as s:
        assert s.query(LibProduct).count() == before
        assert not list(s.scalars(select(LibImage).where(LibImage.key == "KR1805BR")))


def test_openrouter_switched_off_means_gemini_only():
    from app.providers import mock
    c = client()
    c.put("/api/admin/settings", json={"default_shots": [1], "max_cost_product": 5, "daily_budget": 100, "retries": 0,
                                       "qc_mode": "light", "model_hero": "openrouter:black-forest-labs/flux.2-pro",
                                       "escalate_model": "", "use_openrouter": False, "cost_mode": "max"})
    c.post("/api/autopilot", json={"autopilot": False})
    c.post("/api/sources/upload", files=[("files", ("OFF-1_front.jpg", (SAMPLES / "WAT-HEM-SSGT_front.png").read_bytes(), "image/jpeg"))])
    pid = {x["code"]: x["id"] for x in c.get("/api/state").json()["queue"]}["OFF-1"]
    used = []
    og = mock.MockProvider.generate
    def spy(self, prompt, raw, model, size="1K", refs=None, style=None):
        used.append(model); return og(self, prompt, raw, model, size, refs, style)
    mock.MockProvider.generate = spy
    try:
        c.post(f"/api/products/{pid}/run"); pipeline.tick()
        assert used and not any(m.startswith("openrouter:") for m in used) and "pro" in used[0]
        c.put("/api/admin/settings", json={"use_shopify": False})
        assert c.post("/api/shopify/push", json={"ids": [pid]}).status_code == 400
        assert c.get("/api/admin/settings").json()["use_openrouter"] is False
    finally:
        mock.MockProvider.generate = og
        c.put("/api/admin/settings", json={"model_hero": "", "use_shopify": True})


def test_analysis_model_gated_by_openrouter_switch():
    """model_planner (analysis + shot-prompt drafting, and the SEO title/description it feeds) only reaches
    OpenRouter when the switch is on; off, an 'openrouter:...' box is treated as unset (best Gemini), the same
    rule already applied to the per-shot image model boxes."""
    from app.db import SessionLocal, set_setting
    from app.dataset import or_gate
    with SessionLocal() as s:
        set_setting(s, "use_openrouter", False); s.commit()
        assert or_gate(s, "openrouter:openai/gpt-5") == ""
        assert or_gate(s, "gemini-3-pro") == "gemini-3-pro"
        assert or_gate(s, "") == ""
        set_setting(s, "use_openrouter", True); s.commit()
        assert or_gate(s, "openrouter:openai/gpt-5") == "openrouter:openai/gpt-5"
    c = client()
    from app.providers import mock
    seen = []
    og = mock.MockProvider.seo_title
    def spy(self, ctx):
        seen.append(ctx.get("model")); return og(self, ctx)
    mock.MockProvider.seo_title = spy
    try:
        c.put("/api/admin/settings", json={"model_planner": "openrouter:openai/gpt-5", "use_openrouter": False})
        c.post("/api/sources/upload", files=[("files", ("GATE-1_front.jpg", (SAMPLES / "WAT-HEM-SSGT_front.png").read_bytes(), "image/jpeg"))],
               data={"brand": "detect"})
        c.put("/api/admin/settings", json={"default_shots": [1], "max_cost_product": 5, "daily_budget": 100, "hero_gate": False})
        c.post("/api/autopilot", json={"autopilot": True, "auto_approve": True})
        for _ in range(10):
            if not pipeline.tick():
                break
        from app.db import SessionLocal as SL, Product as P
        from sqlalchemy import select
        from app import shopq
        with SL() as s:
            prod = next((x for x in s.scalars(select(P)) if x.code == "GATE-1"), None)
            assert prod is not None
            shopq.seo_title_for(s, prod, shopq._lp(s, (prod.data or {}).get("lib_key")))
        assert seen and seen[-1] == ""                              # switched off: gated to blank, not openrouter
        c.put("/api/admin/settings", json={"use_openrouter": True})
        with SL() as s:
            prod = next((x for x in s.scalars(select(P)) if x.code == "GATE-1"), None)
            lp = shopq._lp(s, (prod.data or {}).get("lib_key"))
            lp.data = {**(lp.data or {}), "ai_title": None}         # force a fresh write, bypassing the cache
            del lp.data["ai_title"]
            s.commit()
            shopq.seo_title_for(s, prod, lp)
        assert seen[-1] == "openrouter:openai/gpt-5"                # switched on: reaches the provider as-is
    finally:
        mock.MockProvider.seo_title = og
        c.put("/api/admin/settings", json={"model_planner": "", "use_openrouter": False})


def test_library_queue_codes_any_brand_website_first_then_studio():
    import io
    from PIL import Image, ImageDraw
    from app.connectors import website
    from app.db import SessionLocal, LibProduct, LibImage, Product, set_setting
    from app.brands import brand_rows
    from sqlalchemy import select
    c = client()
    c.post("/api/library/clear")
    c.post("/api/library/upload", files=[("files", ("master.xlsx", (Path(__file__).parent / "library" / "master.xlsx").read_bytes(), "x/y"))])
    wait_job(c)
    with SessionLocal() as s:                                   # Troika gets a website + a ready index
        row = brand_rows(s)["troika"]
        row.data = {**row.data, "website": "https://www.troika.example"}
        set_setting(s, "webindex:troika", {"urls": ["https://www.troika.example/p/kr18", "https://www.troika.example/p/new1"],
                                           "done": 2, "pages": {"https://www.troika.example/p/kr18": {"r": ["KR1805BR"], "e": []},
                                                                "https://www.troika.example/p/new1": {"r": ["NEWPEN77"], "e": []}}})
        s.commit()
    def pic(col, big=True):
        im = Image.new("RGB", (1600, 1600) if big else (900, 900), (248, 248, 248))
        ImageDraw.Draw(im).rectangle([500, 400, 1100, 1200], fill=col); b = io.BytesIO(); im.save(b, "JPEG"); return b.getvalue()
    pages = {"https://www.troika.example/p/kr18": "<p>Art.-Nr.: KR18/05/BR</p><img src='/img/kr1805br_01_l.jpg'><img src='/img/kr1805br_02_l.jpg'>",
             "https://www.troika.example/p/new1": "<title>New pen</title><p>Ref: NEWPEN77</p><img src='/img/newpen77_01_l.jpg'>"}
    og, od = website._get, website.download
    website._get = lambda url, client: pages[url]
    website.download = lambda url: pic((20, 60, 200)) if "_01_" in url else pic((240, 180, 10)).replace(b"\xff\xd9", b"") + _shape()
    def _shape():
        im = Image.new("RGB", (1600, 1600), (248, 248, 248)); ImageDraw.Draw(im).ellipse([300, 300, 1300, 1300], fill=(240, 180, 10))
        b = io.BytesIO(); im.save(b, "JPEG"); return b.getvalue()
    website.download = lambda url: pic((20, 60, 200)) if "_01_" in url else _shape()
    c.put("/api/admin/settings", json={"use_websites": True, "planner_on": True, "plan_review": "never"})
    c.put("/api/library/queue-settings", json={"auto_prepare": True, "auto_send_studio": True})
    try:
        # a raw photo already filed under the same code joins the cluster too
        c.post("/api/library/upload", files=[("files", ("KR18-05-BR raw.jpg", pic((200, 30, 30), big=False), "image/jpeg"))])
        wait_job(c)
        c.post("/api/library/codes", json={"text": "KR18/05/BR\nNEWPEN77\nNOPE-123", "replace": True})
        wait_job(c, 90)
    finally:
        website._get, website.download = og, od
        c.put("/api/admin/settings", json={"use_websites": False})
        c.put("/api/library/queue-settings", json={"auto_prepare": False, "auto_send_studio": False})
    q = {i["code"]: i for i in c.get("/api/library").json()["lqueue"]}
    assert q["KR18/05/BR"]["prep"]["state"] == "sent" and q["KR18/05/BR"]["prep"]["website_photos"] == 2
    assert q["KR18/05/BR"]["prep"]["photos"] == 3                       # website + raw photo in one cluster
    assert q["NEWPEN77"]["prep"]["state"] == "sent" and "official website" in q["NEWPEN77"]["match"]
    assert q["NOPE-123"]["prep"]["state"] == "not_found"
    with SessionLocal() as s:
        prim = s.scalar(select(LibImage).where(LibImage.key == "KR1805BR", LibImage.primary == True))  # noqa: E712
        assert prim.source == "website"                                     # official photo is the main one
        assert s.scalar(select(LibProduct).where(LibProduct.key == "NEWPEN77")).brand
        queued = {(p.data or {}).get("lib_key") for p in s.scalars(select(Product))}
        assert {"KR1805BR", "NEWPEN77"} <= queued


def test_libqueue_auto_tick_reject_restore():
    """The main agent advances the Library queue on its own, tick by tick - no 'Prepare now' click needed - never
    silently drops a code it can't finish (it stays with its reason instead), and a rejected code moves out of the
    main table into its own Rejected section until someone restores it."""
    from app import libqueue
    from app.db import SessionLocal
    c = client()
    c.post("/api/library/upload", files=[("files", ("master.xlsx", (Path(__file__).parent / "library" / "master.xlsx").read_bytes(), "x/y"))])
    wait_job(c)
    c.put("/api/admin/settings", json={"auto_prepare": True})
    c.post("/api/library/codes", json={"text": "PIP20/BL\nPEN56/BK"})
    wait_job(c)
    with SessionLocal() as s:                              # isolate auto_tick itself: put both back to 'waiting'
        libqueue.reset_item(s, "PIP20/BL"); libqueue.reset_item(s, "PEN56/BK")
    with SessionLocal() as s:
        libqueue.auto_tick(s)                               # one tick -> exactly one code moves off 'waiting'
    q = {i["code"]: i for i in c.get("/api/library").json()["lqueue"]}
    moved = [k for k in ("PIP20/BL", "PEN56/BK") if q[k]["prep"]["state"] != "waiting"]
    assert len(moved) == 1, q
    with SessionLocal() as s:
        libqueue.auto_tick(s)                               # next tick -> the other one moves too
    q = {i["code"]: i for i in c.get("/api/library").json()["lqueue"]}
    assert q["PIP20/BL"]["prep"]["state"] == "needs_photo" and q["PIP20/BL"]["prep"]["why"]
    assert q["PEN56/BK"]["prep"]["state"] == "needs_photo" and q["PEN56/BK"]["prep"]["why"]
    r = c.post("/api/library/queue/reject", json={"text": "PIP20/BL", "reason": "wrong product line"}).json()
    assert r["rejected"] == 1
    q = {i["code"]: i for i in c.get("/api/library").json()["lqueue"]}
    assert q["PIP20/BL"]["prep"]["state"] == "rejected"
    with SessionLocal() as s:
        libqueue.auto_tick(s)                               # a rejected code is never touched again on its own
    q = {i["code"]: i for i in c.get("/api/library").json()["lqueue"]}
    assert q["PIP20/BL"]["prep"]["state"] == "rejected"
    c.post("/api/library/queue/restore", json={"text": "PIP20/BL"})
    q = {i["code"]: i for i in c.get("/api/library").json()["lqueue"]}
    assert q["PIP20/BL"]["prep"]["state"] == "waiting"      # back in play for the agent


def test_brand_reference_photo_filed_via_website_ean():
    import io
    from PIL import Image, ImageDraw
    from app.db import SessionLocal, LibImage, set_setting
    from sqlalchemy import select
    c = client()
    c.post("/api/library/clear")
    c.post("/api/library/upload", files=[("files", ("master.xlsx", (Path(__file__).parent / "library" / "master.xlsx").read_bytes(), "x/y"))])
    wait_job(c)
    with SessionLocal() as s:     # Troika site index: brand ref BX99123 is printed on a page together with KR18/05/BR's EAN
        set_setting(s, "webindex:troika", {"urls": ["https://t.example/a", "https://t.example/b"], "done": 2,
                                           "pages": {"https://t.example/a": {"r": ["BX99123"], "e": ["4024023270109"]},
                                                     "https://t.example/b": {"r": ["ZZ55501"], "e": ["9999999999999"]}}})
        s.commit()
    c.put("/api/admin/settings", json={"use_websites": True})
    im = Image.new("RGB", (1200, 1200), (250, 250, 250)); ImageDraw.Draw(im).rectangle([300, 300, 900, 900], fill=(30, 30, 30))
    b = io.BytesIO(); im.save(b, "JPEG")
    try:
        c.post("/api/library/upload", files=[("files", ("Troika Raw Data/BX99123_01.jpg", b.getvalue(), "image/jpeg")),
                                             ("files", ("Troika Raw Data/ZZ55501_02.jpg", b.getvalue()[:-2] + b"\xff\xd9", "image/jpeg"))])
        wait_job(c)
    finally:
        c.put("/api/admin/settings", json={"use_websites": False})
    with SessionLocal() as s:
        a = s.scalar(select(LibImage).where(LibImage.src_name.like("%BX99123%")))
        z = s.scalar(select(LibImage).where(LibImage.src_name.like("%ZZ55501%")))
        assert a.key == "KR1805BR" and "EAN 4024023270109" in a.meta["match"]
        assert z is None or (z.key == "" and "not in your master sheet" in (z.meta or {}).get("web_note", ""))


def test_store_first_then_brand_site_and_master_sheet_columns():
    import io, openpyxl
    from PIL import Image, ImageDraw
    from app.connectors import shopify, website
    from app.db import SessionLocal, LibProduct, LibImage
    from sqlalchemy import select
    c = client()
    c.post("/api/library/clear")
    # company sheet layout: Item Code, Item Name, Product ID, Short Name, HSN Code, GST Tax Perc, E-code, costs, stock
    wb = openpyxl.Workbook(); ws = wb.active; ws.title = "MILAN"
    ws.append(["Item Code", "Item Name", "Product ID", "Short Name", "HSN Code", "GST Tax Perc", "E-code", "Landing Cost", "Selling Cost", "Stock"])
    ws.append([77001, "MILAN PENCIL CASE GREEN - 081264FRS", "081264FRS", "PENCIL CASE", 4202, "GST 18%", 8411574089070, 500.5, 999, 12])
    b = io.BytesIO(); wb.save(b)
    c.post("/api/library/upload", files=[("files", ("company.xlsx", b.getvalue(), "x/y"))])
    wait_job(c)
    with SessionLocal() as s:
        lp = s.scalar(select(LibProduct).where(LibProduct.key == "081264FRS"))
        assert lp.item_code == "77001" and lp.ean == "8411574089070"
        assert "prices" not in (lp.data or {}) and "500.5" not in str(lp.data) and "999" not in str(lp.data)
    def pic(col):
        im = Image.new("RGB", (1600, 1600), (250, 250, 250)); ImageDraw.Draw(im).rectangle([400, 400, 1200, 1200], fill=col)
        o = io.BytesIO(); im.save(o, "JPEG"); return o.getvalue()
    seen = {}
    oc, osp, od = shopify.configured, shopify.store_product, website.download
    def fake_store(barcode="", skus=None):
        seen["q"] = (barcode, skus)
        return {"id": "gid://shopify/Product/9", "title": "Pencil case", "description": "<p>Green</p>", "url": "",
                "images": ["https://cdn.shop/081264frs_1.jpg"], "matched_by": "barcode", "media": []}
    shopify.configured, shopify.store_product = (lambda: True), fake_store
    website.download = lambda u: pic((20, 160, 60))
    c.put("/api/admin/settings", json={"use_websites": True, "use_shopify": True, "planner_on": True, "plan_review": "never"})
    try:
        c.post("/api/library/codes", json={"text": "77001", "replace": True})    # the SkyBlue item code works too
        wait_job(c, 60)
        assert c.post("/api/library/prepare").status_code == 200
        wait_job(c, 60)
    finally:
        shopify.configured, shopify.store_product, website.download = oc, osp, od
        c.put("/api/admin/settings", json={"use_websites": False})
    q = {i["code"]: i for i in c.get("/api/library").json()["lqueue"]}
    prep = q["77001"]["prep"]
    assert q["77001"]["key"] == "081264FRS" and prep["state"] == "ready", prep
    assert prep["store_photos"] == 1 and "not needed" in prep["web"] and seen["q"][0] == "8411574089070"
    with SessionLocal() as s:
        prim = s.scalar(select(LibImage).where(LibImage.key == "081264FRS", LibImage.primary == True))  # noqa: E712
        assert prim.source == "store"
    # images this tool pushed earlier are never used as the real-product reference
    oc2 = shopify._call
    shopify._call = lambda q, v=None: {"productVariants": {"nodes": [{"id": "v", "sku": "", "barcode": "", "product": {
        "id": "p", "title": "t", "handle": "h", "descriptionHtml": "", "onlineStoreUrl": "", "media": {"nodes": [
            {"id": "m1", "alt": "X | Hero", "image": {"url": "https://cdn/ai.jpg", "width": 1, "height": 1}},
            {"id": "m2", "alt": "real", "image": {"url": "https://cdn/real.jpg", "width": 1, "height": 1}}]}}}]}}
    try:
        assert shopify.store_product("123")["images"] == ["https://cdn/real.jpg"]
    finally:
        shopify._call = oc2


def test_store_export_csv_identifies_codes_and_gives_photos():
    import io, csv
    from PIL import Image, ImageDraw
    from app.connectors import website
    c = client()
    c.post("/api/library/clear")
    out = io.StringIO(); w = csv.writer(out)
    w.writerow(["Handle", "Title", "Vendor", "Type", "Variant SKU", "Variant Barcode", "Image Src", "Image Position", "Image Alt Text"])
    w.writerow(["cross-pen", "Cross Bailey Pen Black", "CROSS", "Pen", "CROSS_PEN_AT0452-7_2726", "'0012345678905", "https://cdn.shop/cross1.jpg", "1", ""])
    w.writerow(["cross-pen", "", "", "", "", "", "https://cdn.shop/cross2.jpg", "2", ""])
    w.writerow(["cross-pen", "", "", "", "", "", "https://cdn.shop/old-ai.jpg", "3", "Cross Bailey | Hero"])
    w.writerow(["lamy-safari", "LAMY safari fountain pen", "LAMY", "Pen", "LAMY_FP_L14_2429", "", "https://cdn.shop/lamy1.jpg", "1", ""])
    c.post("/api/library/upload", files=[("files", ("products_export.csv", out.getvalue().encode(), "text/csv"))])
    wait_job(c)
    def pic(u):
        im = Image.new("RGB", (1400, 1400), (250, 250, 250)); col = (20, 20, 20) if "1" in u else (200, 30, 30)
        ImageDraw.Draw(im).rectangle([300, 300, 1100, 1100] if "1" in u else [200, 500, 1200, 900], fill=col)
        b = io.BytesIO(); im.save(b, "JPEG"); return b.getvalue()
    od = website.download
    website.download = pic
    c.put("/api/admin/settings", json={"planner_on": True, "plan_review": "never", "use_websites": False})
    try:
        c.post("/api/library/codes", json={"text": "2726\n2429\n99999", "replace": True})
        wait_job(c); assert c.post("/api/library/prepare").status_code == 200; wait_job(c, 60)
    finally:
        website.download = od
    q = {i["code"]: i for i in c.get("/api/library").json()["lqueue"]}
    assert q["2726"]["prep"]["state"] == "ready" and q["2726"]["prep"]["store_photos"] == 2, q["2726"]
    assert q["2429"]["prep"]["state"] == "ready"
    assert q["99999"]["prep"]["state"] == "not_found"


def test_zip_with_store_export_csv():
    import io, csv, zipfile
    c = client()
    out = io.StringIO(); w = csv.writer(out)
    w.writerow(["Handle", "Title", "Vendor", "Type", "Variant SKU", "Variant Barcode", "Image Src", "Image Position", "Image Alt Text"])
    w.writerow(["zip-pen", "Zip Pen", "PARKER", "Pen", "PARKER_PEN_ZP1_9558", "", "https://cdn.shop/z1.jpg", "1", ""])
    zb = io.BytesIO()
    with zipfile.ZipFile(zb, "w") as z:
        z.writestr("products_export_1.csv", out.getvalue())
    c.post("/api/library/upload", files=[("files", ("export.zip", zb.getvalue(), "application/zip"))])
    st = wait_job(c)
    assert "store export" in st["job"]["msg"]
    from app.db import SessionLocal, LibProduct
    from sqlalchemy import select
    with SessionLocal() as s:
        assert s.scalar(select(LibProduct).where(LibProduct.item_code == "9558")).brand == "PARKER"


def test_store_export_with_very_long_codes_does_not_fail():
    import io, csv
    c = client()
    out = io.StringIO(); w = csv.writer(out)
    w.writerow(["Handle", "Title", "Vendor", "Type", "Variant SKU", "Variant Barcode", "Image Src", "Image Position", "Image Alt Text"])
    long = "SET_" + "VERYLONGCOMBOCODE" * 8
    w.writerow(["h-" + "x" * 150, "Long one", "V" * 120, "T" * 120, long, "1" * 60, "https://cdn.shop/l1.jpg", "1", ""])
    w.writerow(["ok-pen", "Ok Pen", "LAMY", "Pen", "LAMY_PEN_L1_8480", "", "https://cdn.shop/o1.jpg", "1", ""])
    c.post("/api/library/upload", files=[("files", ("products_export.csv", out.getvalue().encode(), "text/csv"))])
    st = wait_job(c)
    assert not st["job"]["error"] and "2 products" in st["job"]["msg"], st["job"]


def test_checkpoint_gate_and_input_reuse():
    from app import planner
    ok = {"checks": {"A1_facts": {"pass": True}, **{f"B{i}": True for i in range(1, 12)}}}
    assert planner.gate(ok)["ok"]
    bad_a = {"checks": {"A4_views": {"pass": False, "note": "no bottom view"}, **{f"B{i}": True for i in range(1, 12)}}}
    g = planner.gate(bad_a)
    assert not g["ok"] and "A4_views" in g["why"]
    low_b = {"checks": {"A1_facts": {"pass": True}, **{f"B{i}": i > 3 for i in range(1, 12)}}}
    assert not planner.gate(low_b)["ok"]                      # 8/11 < 9
    assert planner.gate({})["ok"]                             # older plans still pass
    rec = {"photos": [11, 12, 13], "json": {"photos": [
        {"index": 0, "triage": {"verdict": "reference", "slot": "none"}},
        {"index": 1, "triage": {"verdict": "edit", "slot": "detail", "only_this_product": True, "edits": ["remove the 95gr icon"]}},
        {"index": 2, "triage": {"verdict": "use", "slot": "detail", "only_this_product": True, "why": "back cover text"}},
        {"index": 0, "triage": {"verdict": "use", "slot": "lifestyle", "only_this_product": False}},
        {"index": 1, "triage": {"verdict": "use", "slot": "hero", "only_this_product": True}}]}}
    assert planner.reuse_for(rec, "detail")["image_id"] == 13          # 'use' beats 'edit'
    assert planner.reuse_for(rec, "hero") is None                       # hero is always staged
    assert planner.reuse_for(rec, "lifestyle") is None                  # other products visible
    assert list(planner.SHOTS) == ["hero", "lifestyle", "use_case", "detail"]
    assert "top-down" in planner.SLOT_STATIC["hero"]


def test_input_photo_reused_for_a_slot_without_generation():
    import io, openpyxl
    from PIL import Image, ImageDraw
    c = client()
    c.post("/api/library/clear")
    c.put("/api/admin/settings", json={"engine_mode": "classic", "planner_on": True, "plan_review": "never",
                                       "max_cost_product": 5, "daily_budget": 100, "hero_gate": False, "hero_review": False,
                                       "retries": 0, "model_hero": "", "escalate_model": "", "reuse_inputs": True})
    im = Image.new("RGB", (1600, 2000), (240, 236, 230)); ImageDraw.Draw(im).rectangle([500, 500, 1100, 1500], fill=(20, 60, 200))
    b = io.BytesIO(); im.save(b, "JPEG", quality=95)
    wb = openpyxl.Workbook(); ws = wb.active; ws.append(["SHOOT", "SHOTS"]); ws.append(["KR18/05/BR", "4"]); sb = io.BytesIO(); wb.save(sb)
    c.post("/api/library/upload", files=[("files", ("master.xlsx", (Path(__file__).parent / "library" / "master.xlsx").read_bytes(), "x/y")),
                                         ("files", ("re_shoot.xlsx", sb.getvalue(), "x/y")),
                                         ("files", ("KR18-05-BR REUSEME.jpg", b.getvalue(), "image/jpeg"))])
    wait_job(c)
    try:
        c.post("/api/autopilot", json={"autopilot": True, "auto_approve": False})
        c.post("/api/v2/load-shoot")
        while pipeline.tick():
            pass
    finally:
        c.post("/api/autopilot", json={"autopilot": False})
    from app.db import SessionLocal, Product
    from PIL import Image as _I
    from app.connectors import storage as _st
    with SessionLocal() as s:
        pid = max((x for x in s.query(Product).all() if (x.data or {}).get("lib_key") == "KR1805BR"), key=lambda x: x.id).id
    with SessionLocal() as s:                                # the shoot sheet of an earlier test may ask for shot 1 only
        made = any(sh.no == 4 and sh.image_path for sh in s.get(Product, pid).shots)
    if not made:
        pipeline.process(pid, only=[4])                      # first time this shot is made: reuse is allowed
    with SessionLocal() as s:
        p = s.get(Product, pid)
        det = next(sh for sh in p.shots if sh.no == 4)
        assert det.kind == "detail" and (det.qc or {}).get("how", {}).get("method") == "reused"
        assert _I.open(io.BytesIO(_st.read(det.image_path))).size == (1200, 1500)


def test_shopify_seo_title_and_replace_images():
    """A product with no human-written title gets a proper AI title (never the raw internal name), cached on the
    Library product; an automatic Shopify push configured to replace images removes the old ones only after the
    new shots are safely uploaded."""
    c = client()
    files = [("files", (p.name, p.read_bytes(), "image/jpeg")) for p in sorted(SAMPLES.iterdir())]
    c.post("/api/sources/upload", files=files, data={"brand": "detect"})
    c.put("/api/admin/settings", json={"default_shots": [1, 2, 3, 4], "max_cost_product": 5, "daily_budget": 100,
                                       "hero_gate": False, "qc_mode": "full"})
    c.post("/api/autopilot", json={"autopilot": True, "auto_approve": True})
    for _ in range(10):
        if not pipeline.tick():
            break

    from app.db import SessionLocal
    from app import shopq
    with SessionLocal() as s:
        from sqlalchemy import select
        from app.db import Product as P
        prod = s.scalars(select(P).where(P.stage == "saved")).first()
        assert prod, "a product should have been saved"
        lp = shopq._lp(s, (prod.data or {}).get("lib_key"))
        assert lp is not None
        # nothing has been typed as a title anywhere: info_for must fall back to an AI-written one, not the raw name
        assert not (lp.data or {}).get("titles")
        info = shopq.info_for(s, prod)
        raw = (lp.name or "") or prod.name or prod.code
        assert info["title"] and info["title"] != raw
        assert (lp.data or {}).get("ai_title") == info["title"]        # cached, not re-generated every call
        info2 = shopq.info_for(s, prod)
        assert info2["title"] == info["title"]

        # automatic Shopify push after approval: replace_images should reach push_one as True by default
        calls = []
        orig = shopq.push_one
        shopq.push_one = lambda s, p, overwrite=False, replace_images=False: (calls.append(replace_images) or
                                                                               {"product_id": "x", "how": "t", "added": 0, "skipped": 0})
        try:
            from app import pipeline as _pl
            with SessionLocal() as s2:
                prod2 = s2.get(P, prod.id)
                c.put("/api/admin/settings", json={"publish_shopify": True, "use_shopify": True, "shopify_replace_images": True})
                _pl.approve(s2, prod2, "test")
        finally:
            shopq.push_one = orig
        assert calls and calls[-1] is True


def test_openrouter_free_tier_falls_back_to_paid_on_no_endpoint():
    """A ':free' image model can 404 "No endpoint found for model ..." when OpenRouter's free-tier capacity for
    it has emptied out, even though the exact same model string worked moments earlier with no code change —
    this is a provider-routing gap, not a bad model name. generate() must retry once on the paid (non-':free')
    model and report back which one actually produced the image, so the caller's cost/model bookkeeping is
    accurate. A genuinely bad/unknown model name (never worked) should NOT get this retry treatment — only this
    specific "no endpoint" shape on a ':free' model does."""
    import httpx
    from app.providers import openrouter

    calls = []

    class FakeResp:
        def __init__(self, status, payload=None, text=""):
            self.status_code = status
            self._payload = payload or {}
            self.text = text

        def json(self):
            return self._payload

    def fake_post(url, json=None, timeout=None, headers=None):
        calls.append(json["model"])
        if json["model"] == "black-forest-labs/flux.2-pro:free":
            return FakeResp(404, text='{"error":{"message":"No endpoint found for model \\"%s\\"","code":404}}' % json["model"])
        if json["model"] == "some/unknown-model":
            return FakeResp(404, text='{"error":{"message":"No endpoint found for model \\"%s\\"","code":404}}' % json["model"])
        return FakeResp(200, {"data": [{"b64_json": "AAAA"}], "usage": {"cost": 0.05}})

    og_post, og_key = httpx.post, openrouter._key
    httpx.post, openrouter._key = fake_post, lambda: "test-key"
    try:
        img, cost, used = openrouter.generate("black-forest-labs/flux.2-pro:free", "a product photo", [])
        assert calls == ["black-forest-labs/flux.2-pro:free", "black-forest-labs/flux.2-pro"], calls
        assert used == "black-forest-labs/flux.2-pro"      # paid variant actually served it
        assert cost == 0.05                                # real billed cost from the fallback call, not free
        assert img == b"\x00\x00\x00"

        # a non-free model with the same error should NOT retry (nothing to fall back to) - it must raise
        calls.clear()
        try:
            openrouter.generate("some/unknown-model", "a product photo", [])
            assert False, "expected a RuntimeError"
        except RuntimeError as e:
            assert calls == ["some/unknown-model"]
            assert "404" in str(e)
    finally:
        httpx.post, openrouter._key = og_post, og_key


def test_dialect_strips_jargon_only_for_openrouter_models():
    """Gemini's own image model is already tuned for the dense photographic jargon (focal length, f-stop, Kelvin)
    in planner.render()'s template; FLUX/gpt-image (via OpenRouter) read that jargon less reliably. dialect()
    should leave a Gemini prompt untouched, and for an openrouter: model strip the jargon to plain language and
    bookend the 'PRODUCT - DO NOT CHANGE' constraint at both ends."""
    from app import planner
    sample = ("PRODUCT - DO NOT CHANGE: a green pencil case.\n"
              "CAMERA: 85-100mm look, f/8-f/11 so the whole product is sharp.\n"
              "STUDIO LOOK: neutral white balance (about 5200 K); whites stay white.")
    assert planner.dialect(sample, "gemini-3-pro-image") == sample          # untouched for Gemini
    out = planner.dialect(sample, "openrouter:black-forest-labs/flux.2-pro")
    assert "mm look" not in out and "f/8" not in out and "5200 K" not in out
    assert out.count("PRODUCT - DO NOT CHANGE: a green pencil case.") == 3  # original line + bookended start and end
    assert out.splitlines()[0] == "PRODUCT - DO NOT CHANGE: a green pencil case."
    assert out.splitlines()[-1] == "PRODUCT - DO NOT CHANGE: a green pencil case."


def test_colour_check_catches_outright_mismatch_cheaply():
    """Deterministic, non-LLM pre-check: does any pixel in the generated image fall near a locked hex colour?
    Catches an outright wrong colour (the Nov 2026 blue-logo-instead-of-white case) before paying for a QC call."""
    import io
    from PIL import Image
    from app import planner

    plan = {"appearance": {"colours": [{"name": "white", "hex": "#FFFFFF", "where": "logo"}]}}

    def solid(rgb):
        b = io.BytesIO()
        Image.new("RGB", (40, 40), rgb).save(b, "JPEG")
        return b.getvalue()

    ok, note = planner.colour_check(solid((255, 255, 255)), plan)
    assert ok and note == ""                                    # the locked colour is right there
    ok, note = planner.colour_check(solid((20, 20, 200)), plan)  # rendered blue instead of white
    assert not ok and "#FFFFFF" in note

    # nothing locked to check against -> never blocks
    ok, _ = planner.colour_check(solid((20, 20, 200)), {"appearance": {}})
    assert ok


def test_already_generated_codes_never_requeue():
    from app.db import SessionLocal, Product
    from app import v2
    with SessionLocal() as s:
        s.add(Product(code="DONE-1", name="x", stage="saved", data={"v2": True, "lib_key": "DONEKEY1"}))
        s.commit()
        n = s.query(Product).count()
        r = v2.load_items(s, [{"key": "DONEKEY1", "code": "DONE-1"}])
        assert r["already_done"] == ["DONE-1"] and s.query(Product).count() == n


def test_refresh_queue_drops_already_generated_duplicates():
    from app.db import SessionLocal, Product
    c = client()
    with SessionLocal() as s:
        s.add(Product(code="DUP-1", name="x", stage="saved", data={"v2": True, "lib_key": "DUPKEY1"}))
        s.add(Product(code="DUP-1", name="x", stage="queue", data={"v2": True, "lib_key": "DUPKEY1"}))
        s.add(Product(code="KEEP-1", name="y", stage="queue", data={"v2": True, "lib_key": "KEEPKEY1"}))
        s.commit()
    r = c.post("/api/v2/refresh-queue").json()
    assert r["removed"] == ["DUP-1"], r
    codes = [q["code"]  for q in (lambda j: j["queue"] + j["review"])(c.get("/api/state").json())]
    assert "DUP-1" not in codes and "KEEP-1" in codes


def test_copy_from_research_and_reviewed_copy_wins():
    from app.db import SessionLocal, LibProduct, Product
    from app import shopq
    from sqlalchemy import select
    with SessionLocal() as s:
        lp = LibProduct(key="COPYT1", product_id="COPY-T1", name="Test notebook", brand="ACME", category="notebook",
                        data={"plan": {"json": {"identity": {"type": "notebook"}, "in_the_box": ["1 notebook"]}},
                              "web": {"description": "A5 dotted notebook"}})
        s.add(lp); s.flush()
        f = shopq.research_facts(lp)
        assert f["identity"]["type"] == "notebook" and f["brand_website"]["description"] == "A5 dotted notebook"
        out = shopq.prepare_copy(s, lp)
        assert out["title"] and out["description"]
        p = Product(code="COPY-T1", name="Test notebook", data={"lib_key": "COPYT1"})
        s.add(p); s.commit()
        lp.data = {**lp.data, "copy_edited": {"title": "My title", "description": "<p>Mine</p>"}}
        s.commit()
        assert shopq.info_for(s, p)["title"] == "My title"
        assert shopq.description_for(s, p) == "<p>Mine</p>"


def test_recover_from_drive_rebuilds_saved_products(monkeypatch):
    from app.connectors import google
    from app import recover
    from app.db import SessionLocal, Product
    monkeypatch.setattr(google, "list_images", lambda fid, recursive=True: [
        {"id": "a", "name": "final__REC77__'REC77_standard_1-hero.jpg", "folder": ""},
        {"id": "b", "name": "final__REC77__'REC77_standard_2-lifestyle.jpg", "folder": ""},
        {"id": "c", "name": "REC88_standard_1-hero.jpg", "folder": "REC88"},
        {"id": "d", "name": "shots__REC77__1-hero-a2.jpg", "folder": ""}])
    monkeypatch.setattr(google, "download", lambda fid: b"\xff\xd8img")
    with SessionLocal() as s:
        r = recover.import_from_drive(s, "https://drive.google.com/drive/folders/X")
        assert sorted(r["added"]) == ["REC77", "REC88"]
        p = s.query(Product).filter_by(code="REC77").one()
        assert p.stage == "saved" and [sh.kind for sh in p.shots] == ["hero", "lifestyle"]
        assert recover.import_from_drive(s, "x")["skipped"] == ["REC77", "REC88"]


def test_dbsync_backup_and_restore_roundtrip(monkeypatch, tmp_path):
    import sqlite3
    from app.connectors import dbsync
    from app import config
    store = {}

    class Req:
        def __init__(self, fn): self.fn = fn
        def execute(self): return self.fn()

    class Files:
        def list(self, **k): return Req(lambda: {"files": [{"id": "F"}] if "F" in store else []})
        def create(self, body, media_body, **k):
            store["F"] = media_body._fd.getvalue(); return Req(lambda: {"id": "F"})
        def update(self, fileId, media_body, **k):
            store["F"] = media_body._fd.getvalue(); return Req(lambda: {})
        def get_media(self, fileId, **k): return ("media", fileId)

    class Svc:
        def files(self): return Files()

    class DL:
        def __init__(self, buf, req): self.buf = buf
        def next_chunk(self):
            self.buf.write(store["F"]); return None, True

    db = tmp_path / "t.db"
    sqlite3.connect(db).executescript("create table x(v); insert into x values (42);")
    monkeypatch.setattr(config, "DATABASE_URL", f"sqlite:///{db}")
    monkeypatch.setenv("DB_BACKUP_FOLDER_ID", "folder")
    monkeypatch.setenv("GOOGLE_SERVICE_ACCOUNT_JSON", "{}")
    monkeypatch.setattr(dbsync, "_drive", lambda: Svc())
    import googleapiclient.http as gh
    monkeypatch.setattr(gh, "MediaIoBaseDownload", DL)
    dbsync._state.update(file_id="", blocked=False, last_sig=None)
    assert dbsync.backup(force=True) and "F" in store
    db.unlink()
    assert dbsync.restore_on_boot() == "restored"
    assert sqlite3.connect(db).execute("select v from x").fetchone()[0] == 42


def test_own_photo_and_extra_images():
    """Studio: upload our own photo (becomes the main reference) and add a raw photo as an optional extra image."""
    c = client()
    files = [("files", (p.name, p.read_bytes(), "image/jpeg")) for p in sorted(SAMPLES.iterdir())]
    c.post("/api/sources/upload", files=files, data={"brand": "detect"})
    st = c.get("/api/state").json()
    q = next(x for x in st["queue"] + st["review"] + st["saved"] if x["code"] == "CAM-AOC-12")
    sample = sorted(SAMPLES.iterdir())[0].read_bytes()
    r = c.post(f"/api/products/{q['id']}/photo", files={"file": ("mine.jpg", sample, "image/jpeg")})
    assert r.status_code == 200, r.text
    with pipeline.SessionLocal() as s:
        from app import library as lib
        from sqlalchemy import select
        p = s.get(pipeline.Product, q["id"])
        key = (p.data or {}).get("lib_key")
        mine = s.scalars(select(lib.LibImage).where(lib.LibImage.key == key, lib.LibImage.source == "manual")).all()
        assert mine, "uploaded photo is filed under the product's code"
        other = s.scalars(select(lib.LibImage).where(lib.LibImage.key == key)).first()
        iid = other.id
    r = c.post(f"/api/products/{q['id']}/extras", json={"image_id": iid})
    assert r.status_code == 200, r.text
    p = c.get(f"/api/products/{q['id']}").json()
    assert len(p["extras"]) == 1
    from PIL import Image
    import io
    img = c.get(p["extras"][0]["url"])
    assert Image.open(io.BytesIO(img.content)).size == (1200, 1500)
    r = c.post(f"/api/products/{q['id']}/extras/{iid}/restyle")
    assert r.status_code == 200, r.text
    assert r.json()["extras"][0].get("original") and "styled" in r.json()["extras"][0]["path"]
    r = c.post(f"/api/products/{q['id']}/extras/{iid}/original")
    assert "original" not in r.json()["extras"][0]
    # per-shot photos: pick one for the detail shot, then hand it back to the research
    r = c.put(f"/api/products/{q['id']}/shot-refs", json={"kind": "detail", "ids": [iid]})
    assert r.status_code == 200 and r.json()["shot_refs"]["detail"]["how"] == "yours", r.text
    r = c.put(f"/api/products/{q['id']}/shot-refs", json={"kind": "detail", "ids": []})
    assert r.json()["shot_refs"]["detail"]["how"] != "yours"
    # manual split: the research's picks are not used or shown; an empty box falls back to the main photo
    c.put("/api/admin/settings", json={"auto_photo_split": False})
    v = c.get(f"/api/products/{q['id']}").json()["shot_refs"]
    assert v["_auto"] is False and all(v[k]["how"] in ("auto", "yours") for k in ("hero", "lifestyle", "use_case", "detail"))
    c.put("/api/admin/settings", json={"auto_photo_split": True})
    assert c.delete(f"/api/products/{q['id']}/extras/{iid}").json()["extras"] == []
    # thumbnails: ?w= gives a small cached copy, no w = the full image
    th = c.get(p["extras"][0]["url"].split("?")[0] + "?w=200") if p["extras"] else None
    full_url = c.get(f"/api/products/{q['id']}").json()["trace"]["photos"][0]["src"]
    small = c.get(full_url + ("&" if "?" in full_url else "?") + "w=200")
    assert small.status_code == 200 and Image.open(io.BytesIO(small.content)).width <= 200
    # remove an input photo from the product, then restore it
    assert c.post(f"/api/products/{q['id']}/photos/{iid}/remove").status_code == 200
    tr = c.get(f"/api/products/{q['id']}").json()["trace"]
    assert iid in [x["id"] for x in tr["discarded"]] and iid not in [x["id"] for x in tr["photos"]]
    assert c.post(f"/api/library/images/{iid}", json={"action": "restore"}).status_code == 200
    tr = c.get(f"/api/products/{q['id']}").json()["trace"]
    assert iid in [x["id"] for x in tr["photos"]]


def test_copy_rewrite_researches_on_the_spot():
    """Shopify preview: a product with no Library research gets researched from its own photos, then copy is written."""
    c = client()
    files = [("files", (p.name, p.read_bytes(), "image/jpeg")) for p in sorted(SAMPLES.iterdir())]
    c.post("/api/sources/upload", files=files, data={"brand": "detect"})
    st = c.get("/api/state").json()
    q = next(x for x in st["queue"] + st["review"] + st["saved"] if x["code"] == "PEB-OIL-SEL10")
    with pipeline.SessionLocal() as s:              # cut it off from the Library, like a recovered product
        p = s.get(pipeline.Product, q["id"])
        p.data = {**(p.data or {}), "lib_key": "NOSUCHKEY"}
        p.code = "ZZ-NEW-999"
        s.commit()
    r = c.post(f"/api/shopify/copy/{q['id']}/rewrite")
    assert r.status_code == 200, r.text
    assert r.json().get("title")


def test_colour_variant_reuses_shots_and_recolours_hero():
    """Variant: shots 2-4 are taken from the base product; only the hero is generated, as a recolour of the base hero."""
    c = client()
    files = [("files", (p.name, p.read_bytes(), "image/jpeg")) for p in sorted(SAMPLES.iterdir())]
    c.post("/api/sources/upload", files=files, data={"brand": "detect"})
    c.put("/api/admin/settings", json={"default_shots": [1, 2, 3, 4], "max_cost_product": 5, "daily_budget": 100,
                                       "retries": 0, "hero_gate": False, "hero_review": False})
    c.post("/api/autopilot", json={"autopilot": True, "auto_approve": True})
    for _ in range(10):
        if not pipeline.tick():
            break
    c.post("/api/autopilot", json={"autopilot": False})
    st = c.get("/api/state").json()
    allp = {q["code"]: q for q in st["queue"] + st["review"] + st["saved"]}
    base, var = allp["CAM-AOC-12"], allp["FUJ-MINI-EVO"]
    r = c.post(f"/api/products/{var['id']}/variant-of", json={"base": "CAM-AOC-12"})
    assert r.status_code == 200 and r.json()["shared"] == [2, 3, 4], r.text
    assert pipeline.tick()
    p = c.get(f"/api/products/{var['id']}").json()
    assert p["variant_of"] == "CAM-AOC-12"
    shots = {s["no"]: s for s in p["shots"]}
    assert shots[1]["image"] and all(shots[n]["status"] == "approved" for n in (2, 3, 4))
    with pipeline.SessionLocal() as s:
        sent = next(x for x in s.get(pipeline.Product, var["id"]).shots if x.no == 1).prompt
    assert sent.startswith("COLOUR VARIANT - RECOLOUR ONLY")


def test_review_tab_list_claim_diagnose_lock_regen_and_lane():
    """Review tab: list, 'being reviewed by', root-cause card, lock per shot, regenerate from review, lock all & save.
    The separate review lane stays idle unless the review_lane switch is on."""
    from app.providers import mock
    orig = mock.MockProvider.qc
    mock.MockProvider.qc = lambda self, raw, gen, shot, rules: (
        {"checks": {**{k: True for k in mock.QC_CHECKS}, "label_text": shot["no"] != 3}, "reasons": {"label_text": "logo wrong"}})
    try:
        c = client()
        assert c.get("/review").status_code == 200
        p = (SAMPLES / "CAM-AOC-12_front.png")
        c.post("/api/sources/upload", files=[("files", ("REV-CODE-1_front.png", p.read_bytes(), "image/png"))])
        c.post("/api/autopilot", json={"autopilot": True})
        while pipeline.tick():
            pass
    finally:
        mock.MockProvider.qc = orig
    r = c.get("/api/review").json()
    item = next(x for x in r["items"] if x["code"] == "REV-CODE-1")
    assert item["fails"] == 1 and item["made"] == [1, 2, 3, 4] and r["lane"] is False
    pid = item["id"]
    assert c.post(f"/api/products/{pid}/claim").json()["by"] is None
    d = c.post(f"/api/products/{pid}/shots/3/diagnose").json()
    assert d["cause"] and d["todo"]
    shot3 = c.get(f"/api/products/{pid}").json()["shots"][2]
    assert shot3["qc"]["diagnosis"]["cause"] == d["cause"]
    assert c.post(f"/api/products/{pid}/shots/1/lock").json()["status"] == "approved"
    # regenerate from the Review tab: stays in the list while it runs; review lane idle while the switch is off
    c.post("/api/autopilot", json={"autopilot": False})
    assert c.post(f"/api/products/{pid}/regenerate", json={"shot": 3, "note": "logo as in the photo", "from_review": True}).json()["ok"]
    assert next(x for x in c.get("/api/review").json()["items"] if x["id"] == pid)["busy"]
    with pipeline.SessionLocal() as s:
        assert pipeline.next_job(s, lane="review") is None
    c.put("/api/admin/settings", json={"review_lane": True})
    with pipeline.SessionLocal() as s:
        assert pipeline.next_job(s, lane="review") is not None and pipeline.next_job(s, lane="main") != pid
    assert pipeline.tick(lane="review")
    c.put("/api/admin/settings", json={"review_lane": False})
    p = c.get(f"/api/products/{pid}").json()
    assert p["stage"] == "review" and p["shots"][0]["status"] == "approved"
    for s in p["shots"]:
        if s["status"] != "approved":
            c.post(f"/api/products/{pid}/shots/{s['no']}/lock")
    assert c.post(f"/api/products/{pid}/approve", json={"save_now": True}).json()["ok"]
    assert all(x["id"] != pid for x in c.get("/api/review").json()["items"])


def test_regenerate_never_hands_back_the_reused_input_photo():
    """A regenerate (note + chosen photos) must make a new AI image, not reuse the input photo as-is."""
    from app import pipeline as pl
    calls = {"reuse": 0}
    orig = pl._reuse_input
    def spy(*a, **k):
        calls["reuse"] += 1
        return orig(*a, **k)
    pl._reuse_input = spy
    try:
        c = client()
        p = (SAMPLES / "CAM-AOC-12_front.png")
        c.post("/api/sources/upload", files=[("files", ("REUSE-T-1_front.png", p.read_bytes(), "image/png"))])
        c.post("/api/autopilot", json={"autopilot": True})
        while pl.tick():
            pass
        pid = next(x["id"] for x in c.get("/api/review").json()["items"] if x["code"] == "REUSE-T-1")
        calls["reuse"] = 0
        assert c.post(f"/api/products/{pid}/regenerate", json={"shot": 4, "note": "closer crop", "from_review": True}).json()["ok"]
        while pl.tick():
            pass
        assert calls["reuse"] == 0
    finally:
        pl._reuse_input = orig


def test_image_model_choice_keeps_openrouter_image_models(monkeypatch):
    """GPT Image (an image-only model) must stay usable for shots; it is only refused as a checking/writing model."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "x")
    from app.db import SessionLocal, set_setting
    from app.dataset import text_gate
    with SessionLocal() as s:
        for k in ("model_hero", "model_lifestyle", "model_use_case", "model_detail"):
            set_setting(s, k, "openrouter:openai/gpt-image-2.6-sunburst")
        set_setting(s, "use_openrouter", False)
        s.commit()
        for k in ("hero", "lifestyle", "use_case", "detail"):
            assert pipeline._model_for(s, k)[0] == "openrouter:openai/gpt-image-2.6-sunburst"
        assert text_gate(s, "openrouter:openai/gpt-image-2.6-sunburst") == ""
        for k in ("model_hero", "model_lifestyle", "model_use_case", "model_detail"):
            set_setting(s, k, "")
        s.commit()
