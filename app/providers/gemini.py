"""Google Gemini: vision analysis, image generation (Nano Banana family) and QC review."""
import io
import json
import re
from PIL import Image
from google import genai
from google.genai import types

from ..config import GEMINI_API_KEY, MODEL_VISION as _MV, IMAGE_SIZE, model_name

MODEL_VISION = model_name(_MV)
from ..secrets import get_secret

QC_CHECKS = ["shape_match", "colour_match", "label_text", "soft_light", "attention_70_30",
             "props_ok", "no_artifacts", "margin_ok", "true_size"]


def _mime(data: bytes) -> str:
    fmt = (Image.open(io.BytesIO(data)).format or "JPEG").lower()
    return {"jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp"}.get(fmt, "image/jpeg")


def _json(text: str) -> dict:
    t = (text or "").strip()
    if t.startswith("```"):
        t = t.strip("`").split("\n", 1)[1] if "\n" in t else t
        t = t.rsplit("```", 1)[0]
    return json.loads(t)


def _pick(names: list[str], kind: str) -> str | None:
    bad = ("tts", "live", "embedding", "transcribe", "robotics", "lite", "aqa", "omni")
    if kind == "planner":                                   # analysis: Pro-level text/vision models only
        pro = [n for n in names if "pro" in n and not any(b in n for b in bad + ("image", "vision", "computer"))
               and not n.startswith(("gemini-1.", "gemini-2."))]
        pro.sort(key=lambda n: ("preview" in n or "exp" in n, [-int(x) if x.isdigit() else 0 for x in n.replace("-", ".").split(".")]))
        return pro[0] if pro else None
    if kind == "image":
        # cheapest first; never switch to the Pro image model automatically
        pref = [n for n in names if ("banana" in n or "image" in n) and "imagen" not in n and "pro" not in n
            and not n.startswith(("gemini-1.", "gemini-2."))]
        pref.sort(key=lambda n: (0 if "lite" in n else 1 if "banana" in n else 2, n))
        return pref[0] if pref else None
    pref = [n for n in names if "flash" in n and "image" not in n and not any(b in n for b in bad)
            and not n.startswith(("gemini-1.", "gemini-2."))]
    pref.sort(key=lambda n: ("preview" in n or "exp" in n, [-int(x) if x.isdigit() else 0 for x in n.replace("-", ".").split(".")]))
    return pref[0] if pref else None


def _tier(name: str) -> int:
    n = (name or "").lower()
    return 0 if "lite" in n else 2 if "pro" in n else 1


_VO = {"at": 0.0, "v": ""}


def _or_default() -> str:
    """OpenRouter-only setup: when no model is set but an OpenRouter key exists, never fall back to Google's API
    directly (it can fail with spend caps or 'User location is not supported')."""
    try:
        from ..secrets import get_secret
        return "openrouter:google/gemini-3-flash-preview" if get_secret("OPENROUTER_API_KEY") else ""
    except Exception:
        return ""


def _image_only(m: str) -> bool:
    """Models that only make pictures (OpenRouter's /images endpoint) - never usable for QC, analysis or text."""
    m = (m or "").lower()
    return any(x in m for x in ("gpt-image", "dall-e", "imagen", "flux", "seedream", "recraft", "ideogram", "sunburst"))


def _vision_override() -> str:
    """Admin 'Vision / QC model' (model_vision). When it names an OpenRouter model, every vision and text call that
    used Google's API directly (QC, product memory, titles, descriptions, style briefs) goes through OpenRouter."""
    import time
    if time.time() - _VO["at"] > 30:
        v = ""
        try:
            from ..db import SessionLocal, get_setting
            with SessionLocal() as s:
                v = (get_setting(s, "model_vision", "") or "").strip()
        except Exception:
            v = ""
        if _image_only(v):                    # an image-making model can't check images or write text: ignore it
            print(f"[gemini] 'Vision / QC model' is set to an image-generation model ({v}) - using the default checker instead")
            v = ""
        v = v or _or_default()
        if v and "/" in v and not v.startswith("openrouter:"):
            v = "openrouter:" + v
        _VO.update(at=time.time(), v=v if v.startswith("openrouter:") else "")
    return _VO["v"]


class _Txt:
    def __init__(self, text):
        self.text = text


def _openrouter_vision(model: str, kw: dict):
    from . import openrouter
    contents = kw.get("contents") or []
    if not isinstance(contents, list):
        contents = [contents]
    texts, imgs = [], []
    for c in contents:
        if isinstance(c, str):
            texts.append(c)
        elif getattr(c, "inline_data", None) is not None and c.inline_data.data:
            imgs.append(c.inline_data.data)
        elif getattr(c, "text", None):
            texts.append(c.text)
    cfg = kw.get("config")
    json_mode = bool(cfg is not None and getattr(cfg, "response_mime_type", None) == "application/json")
    temp = getattr(cfg, "temperature", None) if cfg is not None else None
    return _Txt(openrouter.complete(model.split(":", 1)[1], "\n".join(texts), imgs[:6], json_mode=json_mode,
                                    temperature=0.2 if temp is None else temp))


class GeminiProvider:
    _resolved: dict = {}

    def _available(self) -> list[str]:
        if "names" not in self._resolved:
            self._resolved["names"] = [m.name.split("/")[-1] for m in self.client.models.list()]
        return self._resolved["names"]

    def _call(self, model: str, kind: str, **kw):
        """Call a model with retries. Busy/limit errors (503, 429) wait and retry, then try another available
        model of the same kind. 'Not found' switches to the closest available model straight away."""
        import time
        if kind == "vision":
            ov = _vision_override()
            if ov:
                return _openrouter_vision(ov, kw)
        model = self._resolved.get(model, model)
        tried = [model]
        last = ""
        errors = []
        while True:
            for attempt in range(3):
                try:
                    r = self.client.models.generate_content(model=model, **kw)
                    self.last_model = model
                    return r
                except Exception as e:
                    msg = str(e)
                    last = f"{model}: {msg[:300]}"
                    if not errors or errors[-1][0] != model:
                        errors.append((model, msg[:300]))
                    low = msg.lower()
                    if msg.startswith("402") or " 402 " in msg or "'code': 402" in msg or "prepay" in low:
                        raise RuntimeError("Gemini credits are used up for this API key (402). Top up in AI Studio → "
                                           "Billing, or check the tool is using the key from the paid project.") from e
                    is429 = "429" in msg or "resource_exhausted" in low
                    if is429 and ("limit: 0" in low or "free_tier" in low):
                        # this model has no quota on this key/tier: treat like "not available", try the next model
                        print(f"[gemini] {model} has no quota on this key: {msg[:160]}")
                        break
                    if is429 and attempt < 2:
                        print(f"[gemini] {model} rate-limited, waiting 30s: {msg[:120]}")
                        time.sleep(30)
                        continue
                    if ("400" in msg or "INVALID_ARGUMENT" in msg) and "models/" in msg and (
                            "not found" in low or "not supported" in low or "is not" in low or "unsupported" in low):
                        print(f"[gemini] {model} rejected as a model: {msg[:160]}")
                        break
                    if "NOT_FOUND" in msg or " 404" in msg or msg.startswith("404"):
                        break
                    busy = any(t in msg for t in ("503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED", "overloaded",
                                                  "high demand", "500", "INTERNAL", "DEADLINE"))
                    if not busy:
                        raise
                    if attempt < 2:
                        wait = 10 * (2 ** attempt)         # 10s, 20s (a refused call is not billed)
                        print(f"[gemini] {model} busy ({msg[:60]}), retrying in {wait}s")
                        time.sleep(wait)
            alt = _pick([n for n in self._available() if n not in tried], kind)
            if kind == "image" and alt and _tier(alt) < _tier(tried[0]):
                alt = None                                 # never fall back to a cheaper image model silently
            if not alt:
                first = errors[0] if errors else (model, last)
                raise RuntimeError(f"{first[0]} failed: {first[1]}  (also tried: {', '.join(tried[1:]) or 'none'})")
            print(f"[gemini] switching {model} -> {alt} (this call only)")
            tried.append(alt)
            model = alt

    def __init__(self):
        key = get_secret("GEMINI_API_KEY") or GEMINI_API_KEY
        if not key:
            raise RuntimeError("Gemini API key missing. Add it in Admin → API & models or set GEMINI_API_KEY.")
        # Without an explicit timeout, the SDK's underlying HTTP call has none either - a single stalled request
        # (a dropped connection, a slow upstream, anything short of a clean error) hangs forever. Because every
        # product is generated one at a time under pipeline._lock, one such hang doesn't just fail one product -
        # it freezes the entire autopilot worker for every product behind it, with nothing in the logs to say why
        # ("main agent stuck, nothing completes"). 120s is generous for real image/vision calls but still finite,
        # so a genuinely stuck call now fails loudly (and gets retried/switched by _call() above) instead of
        # wedging the whole queue.
        self.client = genai.Client(api_key=key, http_options=types.HttpOptions(timeout=120_000))
        self.last_model = None
        self.last_cost = None          # real $ cost from OpenRouter's own usage figure, when it gave one

    def test(self) -> str:
        from .. import config
        names = sorted(m.name.split("/")[-1] for m in self.client.models.list())
        need = {"vision": MODEL_VISION, "image pro": model_name(config.MODEL_IMAGE_PRO), "image fast": model_name(config.MODEL_IMAGE_FAST)}
        status = "; ".join(f"{k}: {v} {'OK' if v in names else 'NOT AVAILABLE to this key'}" for k, v in need.items())
        imgs = [n for n in names if "image" in n or "banana" in n]
        flash = [n for n in names if "flash" in n and "image" not in n][:8]
        return f"Key works. {status}.\nImage models for this key: {', '.join(imgs) or 'none'}.\nVision/flash models: {', '.join(flash)}"

    def _vision(self, contents, temperature=0.2):
        """JSON-mode vision call; if Google rejects the config (400), retry once with a plain request."""
        try:
            return self._call(MODEL_VISION, "vision", contents=contents,
                              config=types.GenerateContentConfig(response_mime_type="application/json",
                                                                 temperature=temperature))
        except Exception as e:
            if "400" not in str(e) and "INVALID_ARGUMENT" not in str(e):
                raise
            print(f"[gemini] JSON-mode vision call rejected, retrying plain: {str(e)[:160]}")
            return self._call(MODEL_VISION, "vision", contents=contents)

    def analyse(self, raw: bytes, context: dict) -> dict:
        prompt = (
            "You are the product analyst for a product photo studio. Look at the raw product photo and the product data. "
            "Return ONLY JSON matching this schema (use ids from the allowed lists, never invent ids):\n"
            f"{json.dumps(context['schema'])}\n\nAllowed brand_id: {context['brands']}\nAllowed category_id: {context['categories']}\n"
            f"Allowed mood_id: {context['moods']}\nAllowed prop ids per category: {json.dumps(context['props'])}\n"
            f"Product data: {json.dumps(context['product'])}\nSelection rules: {json.dumps(context['rules'])}"
        )
        contents = [types.Part.from_bytes(data=raw, mime_type=_mime(raw)), prompt + "\nReply with JSON only."]
        r = self._vision(contents, temperature=0.2)
        return _json(r.text)

    def generate(self, prompt: str, raw: bytes, model: str, size: str = IMAGE_SIZE, refs: list | None = None,
                 style: bytes | None = None, lead: str | None = None) -> bytes:
        # "google/gemini-3.1-flash-image" is an OpenRouter-style name (provider/model). Google's own API doesn't know
        # it (404 Not Found), so a slash name without the "openrouter:" prefix is sent through OpenRouter.
        if "/" in str(model) and not str(model).startswith("openrouter:"):
            model = "openrouter:" + str(model).strip()
        if str(model).startswith("openrouter:"):               # FLUX.2, gpt-image-1 etc. through OpenRouter
            from . import openrouter
            imgs = [raw] + list(refs or [])[:3] + ([style] if style else [])   # style ref is a real input, not dropped
            lead = lead or "Image 1 is the real product (main reference). "
            img, cost, used = openrouter.generate(model.split(":", 1)[1], lead + prompt, imgs, size=size)
            self.last_model = f"openrouter:{used}"   # may differ from `model` if the :free pool had no endpoint
            self.last_cost = cost
            return img
        self.last_cost = None
        parts = [types.Part.from_bytes(data=raw, mime_type=_mime(raw))]
        for extra in (refs or [])[:3]:
            parts.append(types.Part.from_bytes(data=extra, mime_type=_mime(extra)))
        n = len(parts)
        lead = lead or "Image 1 above is the real product (main reference). "
        if style:
            parts.append(types.Part.from_bytes(data=style, mime_type=_mime(style)))
            lead += ("The LAST image is a STYLE REFERENCE ONLY: match its lighting, background, colour mood and "
                     "composition, but do NOT copy any object, product or text from it. ")
        r = self._call(model_name(model), "image",
            contents=parts + [lead + prompt],
            config=types.GenerateContentConfig(
                response_modalities=["IMAGE"],
                image_config=types.ImageConfig(aspect_ratio="4:5", image_size=size)))
        for cand in r.candidates or []:
            for part in (cand.content.parts if cand.content else []) or []:
                if part.inline_data and part.inline_data.data:
                    return part.inline_data.data
        reason = getattr(r.candidates[0], "finish_reason", "no image") if r.candidates else "no candidates"
        raise RuntimeError(f"Model returned no image ({reason})")

    def plan_product(self, images: list[bytes], prompt: str, model: str = "") -> tuple[dict, str]:
        """Analysis + 4 shot plans in ONE call with the best available Pro model (never a cheaper one)."""
        model = model or _or_default()
        if str(model).startswith("openrouter:"):
            from . import openrouter
            text = openrouter.complete(model.split(":", 1)[1], prompt + "\nReply with JSON only.", images, json_mode=True)
            return _json(text), model
        m = model or _pick(self._available(), "planner")
        if not m:
            raise RuntimeError("No Gemini Pro text model is available on this API key; set one in Admin → Planner model.")
        parts = [types.Part.from_bytes(data=b, mime_type=_mime(b)) for b in images]
        cfg = types.GenerateContentConfig(response_mime_type="application/json", temperature=0.2)
        try:
            r = self._call(m, "planner", contents=parts + [prompt], config=cfg)
        except Exception as e:
            if "400" in str(e) and "mime" in str(e).lower():
                r = self._call(m, "planner", contents=parts + [prompt + "\nReturn JSON only."])
            else:
                raise
        return _json(r.text), getattr(self, "last_model", m)

    def describe_product(self, ctx: dict) -> str:
        """Shopify description from the product memory only: no invented claims."""
        import json as _j
        prompt = (
            "Write a Shopify product description, in simple HTML (one or two <p> and one <ul> of 4-6 <li>), 110-180 words, for: "
            f"{ctx.get('title')} (brand {ctx.get('brand')}, type {ctx.get('type')}). Use ONLY these verified facts, never "
            f"invent sizes, materials, counts or claims that are not listed: {_j.dumps(ctx.get('facts') or {}, ensure_ascii=False)[:9000]}.\n\n"
            "Write like an in-house retail copywriter for an established store, not a dropshipper or an ad. Concretely: "
            "lead with what the product is and its single most useful fact, in plain declarative sentences; weave in the "
            "brand name, product type and one or two real material/use words naturally for search, without repeating any "
            "of them more than twice or listing them like tags; never use hype words (amazing, premium, must-have, best, "
            "perfect, revolutionize, elevate, game-changer), rhetorical questions, exclamation marks, emojis, or a 'feature: "
            "benefit' bullet formula; do not address the reader as 'you' more than once. The bullets state real facts "
            "(material, size, what's included, care), not sales lines. No price, no shipping, no made-up claims. "
            "Return only the HTML.")
        model = str(ctx.get("model") or "")
        if model.startswith("openrouter:"):
            from . import openrouter
            h = openrouter.complete(model.split(":", 1)[1], prompt)
        else:
            h = self._call(MODEL_VISION, "vision", contents=[prompt]).text or ""
        h = h.strip()
        if h.startswith("```"):
            h = h.strip("`").split("\n", 1)[-1].rsplit("```", 1)[0]
        return h.strip()[:4000]

    def rewrite_prompt(self, prompt: str, note: str, model: str = "") -> str:
        """A reviewer's change for one shot, merged INTO the full shot prompt (brand rules, house look, slot rules,
        product facts all kept) instead of being tacked on - so the image model gets one consistent brief."""
        ask = ("You edit image-generation briefs for an e-commerce product studio. Below is the full brief for one "
               "shot, then a change requested by the reviewer. Rewrite the brief so the change is fully applied: "
               "replace or remove any part of the brief that conflicts with the change, and keep EVERYTHING else - the "
               "product facts and 'never change' rules, brand rules, house look, light, slot rules, props, size and "
               "reference-image instructions - word for word where possible. Never let the change alter the product "
               "itself (shape, colours, print, logo, size) unless it explicitly asks to fix the product to match the "
               "real photos. Return ONLY the rewritten brief, no comments.\n\n=== BRIEF ===\n" + prompt +
               "\n\n=== CHANGE REQUESTED ===\n" + note)
        model = str(model or "")
        if model.startswith("openrouter:"):
            from . import openrouter
            out = openrouter.complete(model.split(":", 1)[1], ask)
        else:
            out = self._call(MODEL_VISION, "vision", contents=[ask]).text or ""
        out = (out or "").strip().strip("`").strip()
        if len(out) < len(prompt) * 0.6:                  # a cut-down answer would lose rules: don't trust it
            raise ValueError("rewrite came back too short")
        return out + "\n\nREVIEWER CHANGE (applied above): " + note

    def seo_title(self, ctx: dict) -> str:
        """A clean, professional Shopify product title when no human-written title is available."""
        import json as _j
        prompt = (
            "Write one Shopify product title, for: "
            f"{ctx.get('raw_name')} (brand {ctx.get('brand')}, type {ctx.get('type')}). Verified facts, use only what's "
            f"relevant, never invent: {_j.dumps(ctx.get('facts') or {}, ensure_ascii=False)[:2000]}.\n\n"
            "Pattern: Brand + specific product name/type + the one most useful distinguishing attribute (size, colour, "
            "pack count or material) if it's known. Title Case, 40-70 characters, no ALL CAPS, no internal SKU or item "
            "codes, no quotation marks, no emoji, no punctuation at the end, no keyword stuffing or repeated words, and "
            "no filler words (amazing, best, premium, new, perfect). It should read exactly like a title a real brand's "
            "own merchandiser would type into their store. Return only the title text, nothing else.")
        model = str(ctx.get("model") or "")
        if model.startswith("openrouter:"):
            from . import openrouter
            t = openrouter.complete(model.split(":", 1)[1], prompt)
        else:
            t = self._call(MODEL_VISION, "vision", contents=[prompt]).text or ""
        t = t.strip().strip('"').strip()
        return re.sub(r"\s+", " ", t)[:250]

    def describe_style(self, images: list[bytes]) -> str:
        """Golden shots -> a short written style brief (light, backdrop, colours, composition, prop TYPES)."""
        parts = [types.Part.from_bytes(data=b, mime_type=_mime(b)) for b in images]
        r = self._call(MODEL_VISION, "vision", contents=parts + [
            "These are reference photos of a brand's product photography. Write a style brief of at most 90 words for a "
            "photographer: lighting, backdrop colours and surfaces, colour palette, camera angles, composition and the "
            "TYPES of plain props used. Do not describe or name the products, logos or brand; describe props generically "
            "(e.g. 'plain pencils', 'a small succulent'). Plain text, no lists."])
        return (r.text or "").strip()[:900]

    def study(self, images: list[bytes], ctx: dict) -> dict:
        """Product memory: study every photo of one product once and return exact facts as JSON."""
        prompt = (
            f"You are a meticulous product cataloguer for an e-commerce studio. The {len(images)} photos above all show the "
            f"SAME product: '{ctx.get('name')}' (brand: {ctx.get('brand') or 'unknown'}, category: {ctx.get('category')}, "
            f"code: {ctx.get('code')}). Describe it so an image generator can reproduce it EXACTLY. Transcribe printed "
            "text letter by letter; only include what you can actually see. Return ONLY JSON with these keys:\n"
            + json.dumps(ctx["schema"]))
        model = str(ctx.get("model") or "")
        imgs = images[:4]
        if model.startswith("openrouter:"):
            from . import openrouter
            text = openrouter.complete(model.split(":", 1)[1], prompt + "\nReply with JSON only.", imgs, json_mode=True, temperature=0)
            return _json(text)
        parts = [types.Part.from_bytes(data=b, mime_type=_mime(b)) for b in imgs]
        r = self._vision(parts + [prompt + "\nReply with JSON only."], temperature=0)
        return _json(r.text)

    def diagnose_shot(self, gen: bytes, photos: list, shot: dict) -> dict:
        """Review tab: WHY a generated shot is wrong and what to change before regenerating it.
        photos = [(photo_id, bytes, 'sent'|'other')] - the input photos (the ones sent first)."""
        lines = [f"Image {i + 2}: input photo id {pid} ({'SENT to the image model' if tag == 'sent' else 'available, not sent'})"
                 for i, (pid, _, tag) in enumerate(photos)]
        prompt = (
            "You review AI product photos for an e-commerce studio. Image 1 is the GENERATED " + shot["kind"] +
            " shot. The other images are the real product's input photos:\n" + "\n".join(lines) +
            "\nAutomatic QC said: " + (shot.get("qc_text") or "no QC result") +
            ("\nKnown product facts: " + shot["facts"] if shot.get("facts") else "") +
            ("\nWhat the shot was asked to show (start of its brief): " + shot["brief"][:1500] if shot.get("brief") else "") +
            "\nFind the ROOT CAUSE of what is wrong in image 1. Common causes: input_photo (the photo sent is unclear, "
            "the wrong product or variant, packaging instead of the product, a bad angle, too small), brief (the instructions "
            "asked for something wrong or unclear), product_facts (the research got size, colour, text or parts wrong), "
            "model (the image model ignored correct instructions), none (the shot is actually fine). "
            "Return ONLY JSON: {\"ok\":bool,\"problems\":[\"short, specific\"],\"cause\":\"input_photo|brief|product_facts|model|none\","
            "\"why\":\"one or two sentences\",\"todo\":[\"concrete steps for the reviewer BEFORE regenerating, max 4\"],"
            "\"better_photo_ids\":[ids of the input photos that should be sent for this shot, best first, or [] to keep],"
            "\"note\":\"a short change request (max 40 words) to give the image model, or '' if no change is needed\"}")
        parts = [types.Part.from_bytes(data=gen, mime_type=_mime(gen))]
        for _, b, _t in photos[:6]:
            parts.append(types.Part.from_bytes(data=b, mime_type=_mime(b)))
        r = self._vision(parts + [prompt + "\nReply with JSON only."], temperature=0)
        d = _json(r.text)
        return {"ok": bool(d.get("ok")), "problems": [str(x) for x in (d.get("problems") or [])][:6],
                "cause": str(d.get("cause") or "model"), "why": str(d.get("why") or ""),
                "todo": [str(x) for x in (d.get("todo") or [])][:4],
                "better_photo_ids": [int(x) for x in (d.get("better_photo_ids") or []) if str(x).isdigit()][:3],
                "note": str(d.get("note") or "")[:400]}

    def qc(self, raw: bytes, gen: bytes, shot: dict, rules: dict) -> dict:
        prompt = (
            "You are a strict QC reviewer for e-commerce product photos. Image 1 is the real product, image 2 is the generated "
            f"shot ({shot['kind']}). Check each item and return ONLY JSON: "
            '{"checks":{"shape_match":bool,"colour_match":bool,"label_text":bool,"soft_light":bool,"attention_70_30":bool,'
            '"props_ok":bool,"no_artifacts":bool,"margin_ok":bool,"true_size":bool},"reasons":{"<failed check>":"short reason"}}. '
            "shape_match: same shape, proportions and item count. colour_match: same product colours. label_text: logo and "
            "printed text identical, nothing invented. soft_light: no hard shadows, hot spots or direct-sun look. "
            "attention_70_30: product is the clear focal point. props_ok: at most 5 props, none branded, realistic scale. "
            "no_artifacts: no extra text, watermark, warped hands or geometry. margin_ok: product not cropped, clear margin. "
            "true_size: the product looks its REAL size next to everything around it - hands, pencils, notebooks, "
            "table texture and other props are at their real-world size and the product is not enlarged or shrunk "
            "against them (a 5 cm eraser must look small in a hand, never as big as a bottle). Use the real size given "
            "in the product facts when present; otherwise judge from everyday objects in the scene."
        )
        if shot.get("kind") == "detail":
            prompt += (" This is a DETAIL FEATURE PANEL: round magnified close-ups joined by thin lines, short feature "
                       "labels and one dimension line are EXPECTED and are not artifacts; fail no_artifacts only for "
                       "misspelt, garbled or invented text, or close-ups showing parts the real product does not have. "
                       "margin_ok and attention_70_30 apply to the product in the panel.")
        if shot.get("sheet"):
            prompt += ("\nNOTE: image 1 is a SHEET of reference photos of the real product placed side by side (several views); "
                       "the product in image 2 must match the product shown in that sheet.")
        if shot.get("vs_hero"):
            prompt += ("\nIMPORTANT: image 1 is our APPROVED HERO shot of this exact product. The product in image 2 must be "
                       "the identical product: same design, pattern and print placement, colours, logo and text. Any "
                       "redesign, re-drawn pattern, different colourway or different product shape fails shape_match "
                       "and label_text. props_ok also fails if any prop shows a logo, a brand name or another product. "
                       "soft_light also fails when the lighting or colour does not match the hero: a different light direction, "
                       "colour temperature or contrast, direct sunlight, hard shadows or a colour cast.")
        if shot.get("facts"):
            prompt += ("\nVerify against these known PRODUCT FACTS (from the real product): " + shot["facts"] +
                       "\nlabel_text fails if any listed text is misspelt, missing or extra text was invented. "
                       "shape_match fails if any listed part or count is wrong. colour_match fails on a different colour.")
        r = self._vision([types.Part.from_bytes(data=raw, mime_type=_mime(raw)),
                          types.Part.from_bytes(data=gen, mime_type=_mime(gen)), prompt + "\nReply with JSON only."],
                         temperature=0)
        data = _json(r.text)
        checks = {k: bool(data.get("checks", {}).get(k, False)) for k in QC_CHECKS}
        return {"checks": checks, "reasons": data.get("reasons", {})}


def _scene(self, prompt: str, model: str, size: str = IMAGE_SIZE) -> bytes:
    """v2: an empty background scene, no product reference image."""
    r = self._call(model_name(model), "image", contents=[prompt],
                   config=types.GenerateContentConfig(response_modalities=["IMAGE"],
                                                      image_config=types.ImageConfig(aspect_ratio="4:5", image_size=size)))
    for cand in r.candidates or []:
        for part in (cand.content.parts if cand.content else []) or []:
            if part.inline_data and part.inline_data.data:
                return part.inline_data.data
    raise RuntimeError("Model returned no scene image")


GeminiProvider.generate_scene = _scene


def _edit(self, image: bytes, instruction: str, model: str, size: str = IMAGE_SIZE, refs: list | None = None,
          style: bytes | None = None) -> bytes:
    """Edit the given image (the real product on a 4:5 canvas). Extra product angles may follow as references,
    a style image last. The instruction says what must stay and what to change."""
    parts = [types.Part.from_bytes(data=image, mime_type=_mime(image))]
    lead = "The FIRST image is the photo to edit. "
    for extra in (refs or [])[:3]:
        parts.append(types.Part.from_bytes(data=extra, mime_type=_mime(extra)))
    if refs:
        lead += "The next images show the SAME real product from other angles, for reference only. "
    if style:
        parts.append(types.Part.from_bytes(data=style, mime_type=_mime(style)))
        lead += "The LAST image is a style reference only (light, mood, colours); copy nothing from it. "
    r = self._call(model_name(model), "image", contents=parts + [lead + instruction],
                   config=types.GenerateContentConfig(response_modalities=["IMAGE"],
                                                      image_config=types.ImageConfig(aspect_ratio="4:5", image_size=size)))
    for cand in r.candidates or []:
        for part in (cand.content.parts if cand.content else []) or []:
            if part.inline_data and part.inline_data.data:
                return part.inline_data.data
    raise RuntimeError("Model returned no edited image")


GeminiProvider.edit = _edit
