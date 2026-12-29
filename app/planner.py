"""Product analysis + shot planning (one call to the best model), and the prompt renderer.

Flow:  verified photos of ONE product code + master-sheet row + brand rules + shot rules
       -> best vision model (one call) -> plan JSON:
            photos (keep / discard + angle), identity, appearance, size, use, category,
            hero_features, risks, must_keep, and a plan for each of the 4 shots
       -> stored on the library product (data["plan"]); wrong photos go to Discarded
       -> at generation time each shot's prompt = STATIC rules + this shot's plan, rendered as labelled sentences

Only the product's own photos are used. Nothing is searched for on the web.
"""
import json
import re
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from .connectors import storage
from .dataset import or_gate, text_gate
from .db import LibImage, LibProduct, Setting, get_setting, log

SHOTS = ("hero", "lifestyle", "use_case", "detail")            # listing order (approved 12 Nov 2026)
SHOT_TITLE = {"hero": "1 · HERO", "lifestyle": "2 · LIFESTYLE", "use_case": "3 · USE CASE", "detail": "4 · DETAIL / FEATURE"}
B_PASS = 9                                                     # scored checkpoints B1-B11: at least 9 must pass

# What each slot must do: fixed camera / framing rules (the dynamic plan fills in the rest).
SLOT_STATIC = {
    "hero": "HERO: the real product, exactly as it is, as the clear star of the frame - placed in a setting that "
            "resonates with what it is and who uses it (a desk scene for stationery, a school/study corner for a bag, "
            "a craft table for art supplies), not an empty backdrop. Camera direction from the product's form "
            "(flat/thin -> straight top-down flat lay; long & thin -> top-down or high 60-75 deg; standing -> eye level or "
            "low 3/4; boxy -> 3/4 at 30-45 deg; soft -> eye level). 85-100mm look (50-85mm for top-down), never wide angle. "
            "Product the clear star, its share of the frame set by its real size (small items about a third, larger ones up to 60%), at least 8% clean margin, nothing cropped, f/8-f/11 so the whole product is sharp; "
            "the setting softly recedes behind it. The shoot's signature props (the same ones reused in the other 3 shots) "
            "sit around the product, related to it, never overlapping, hiding or touching its logo or printed text. "
            "Soft, diffused, even light only: no hard or sharp shadows, no harsh highlights, no direct-sun look.",
    "lifestyle": "LIFESTYLE: the product in its owner's real world, inside the SKYBLUE SET. A wider view: 35-50mm look, "
                 "camera pulled back so the set's wall and its far-behind objects are clearly visible (softly out of "
                 "focus) and the room is recognisable; product 25-40% of the frame and still clearly the focus. A real "
                 "moment, 3-5 props the owner really has, part of a person allowed (never a face).",
    "use_case": "USE CASE: the main feature being used correctly. 50-100mm macro look. Hands of the right age, natural "
                "grip, five fingers. The correct part touches the correct surface and the result of the action is "
                "visible. Focus on the contact point; the product's label stays readable. When the use needs a person, "
                "part of them may show - a partial face (chin, cheek or side of the face, never the eyes) only when it "
                "makes the use clearer.",
    "detail": "DETAIL / FEATURE PANEL, like the detail image of a good e-commerce listing: the real product shown "
              "clearly and large (whole or nearly whole) on a clean, softly lit surface in the house palette, with 2-4 "
              "round magnified close-ups of its most important features (the DETAIL POINTS below - material, mechanism, "
              "tip, clip, finish, what is inside), each joined to its exact spot on the product by a thin line and "
              "named by a short label. If a real measured size is given, one thin dimension line with that size. "
              "Premium, airy and uncluttered; every close-up is a crisp photographic macro of the SAME real product, "
              "never an invented part. Which features and how many follow the product - a simple product may need "
              "only two.",
}

DEFAULT_LOOK = """One photographer, one session: the same light, colour and finish in every image.
Light: soft overcast daylight from a large window on the left (north-facing, never direct sun); clear direction with gentle falloff to the right and soft natural shading.
Never: sun patches, light streaks, window or blind shadow patterns, hard shadows, spotlights, coloured light.
Colour: neutral white balance (about 5200 K); whites stay white, no orange, peach or one-colour cast; muted, true-to-life grading.
Materials: real textured surfaces with slight imperfection (plaster or limewash, stone, linen, paper with tooth, wood with grain); mix neutral tones, never one colour everywhere.
Reflective parts: soft gradient highlights; never a reflected room, window or person."""

# FIXED SKYBLUE SETS: the same recognisable rooms in every shoot. Only these walls, surfaces and depth are used; the
# product's own colours appear only on props, papers and textiles (dynamic accents). Edited in Admin, one per line:
# "Name | used for | the set".
DEFAULT_SETS = """Studio Desk | everyday stationery, pens, erasers, pencils, notebooks, planners, desk accessories, office | a pale natural-oak desktop with fine grain in front of a warm off-white limewash wall; far behind, softly out of focus, a low oak shelf with a few plain books and a small green plant, daylight from a window on the left
Craft Table | art supplies, paints, brushes, colours, sketchbooks, canvas, craft, clay, markers for art | a worn light-wood work table partly covered with a natural unbleached canvas cloth, in front of a soft warm-grey plaster wall; far behind, softly out of focus, a glass jar of used brushes and a small easel, daylight from a window on the left
Kids Corner | kids and school products, school bags, pencil boxes, kids stationery, toys, learning | a light birch-wood kids' desk in front of a soft powder-blue painted wall; far behind, softly out of focus, a cork pinboard with a few plain drawings and a small round lamp, bright gentle daylight
Premium Desk | fine writing pens, fountain pens, luxury, gifting, leather, executive | a dark walnut desktop with a cognac leather desk pad, in front of a deep charcoal-green wall; far behind, softly out of focus, a brass desk lamp (off) and a row of cloth-bound books, soft low-key window light
Lifestyle Living | bags, wallets, travel, cameras, tech accessories, home decor, lifestyle | a pale terrazzo or light-oak side table in front of a warm sand-beige wall with a sheer linen curtain; far behind, softly out of focus, a lounge chair edge and a tall plant, soft window daylight"""


def parse_sets(text: str) -> list[dict]:
    out = []
    for line in (text or "").splitlines():
        bits = [b.strip() for b in line.split("|")]
        if len(bits) >= 3 and bits[0] and bits[2]:
            out.append({"name": bits[0], "for": bits[1], "set": " | ".join(bits[2:])})
    return out


def pick_set(sets: list[dict], wanted: str = "", hints: str = "") -> dict:
    """The set the analysis chose (by name), else the best keyword match on the product, else the first set."""
    if not sets:
        return {}
    w = (wanted or "").strip().lower()
    for st in sets:
        if w and (st["name"].lower() == w or st["name"].lower() in w):
            return st
    h = (hints or "").lower()
    best, score = sets[0], 0
    for st in sets:
        n = sum(1 for k in re.split(r"[,;/]", st["for"].lower()) if k.strip() and k.strip() in h)
        if n > score:
            best, score = st, n
    return best


DEFAULT_STATIC = """Listing image, 4:5 portrait, 1200 x 1500 px; main subject near the centre.
A real photograph from a full-frame camera with natural fine grain; never a 3D render, illustration or obvious AI look.
Perspective: verticals straight, horizon level, no wide-angle or fisheye distortion; top-down shots perfectly parallel to the surface.
The product is the sharpest element in the frame.
Real physics: every object rests, stands, leans or is held naturally with a real contact shadow; nothing floats, hovers, intersects or balances impossibly. A thin product lies flat; a standing product stands.
The product never changes: same shape, proportions, colours, materials, pattern, every printed word, logo, hardware, item count and order as in the real photos.
Show only what the photos show: never invent a side, an inside, a part or a mechanism.
Correct use: the right end / part touches the right surface, held the way it is really used.
Real-world scale between product and props.
Props: plain, unbranded, real objects the product's owner really has; never other products of any brand; never looking like part of the product; never covering its logo or print.
No text, captions, watermarks or graphics except what is printed on the product.
Hands when used: right age for the user, natural grip, five fingers, real nails; never a face.
Avoid: CGI-clean surfaces, showroom rooms, windows / door frames / table edges cutting the frame, stock AI props (trailing pothos, earbuds cases, pastel book stacks, latte cups) unless the audience calls for them.
The 4 shots look like one photoshoot."""

SCHEMA = {
    "photos": [{"index": 0, "is_this_product": True, "usable": True, "angle": "front|angle|side|back|top|detail|in_use|packaging|group",
                "confidence": "high|medium|low — how sure you are about is_this_product/usable, NOT optional",
                "reason_if_discarded": "",
                "triage": {"verdict": "use|edit|reference|reject", "slot": "lifestyle|use_case|detail|none",
                           "only_this_product": True,
                           "edits": ["only for 'edit': small fixes, e.g. remove the '95gr' icon; soften harsh light"],
                           "why": "one sentence"}}],
    "checks": {"A1_facts": {"pass": True, "note": "sources read"}, "A2_features": {"pass": True, "note": ""},
               "A3_how_used": {"pass": True, "note": ""}, "A4_views": {"pass": True, "note": "missing views, if any"},
               "A5_text": {"pass": True, "note": ""}, "A6_in_box": {"pass": True, "note": "included vs props"},
               "B1_user": True, "B2_world": True, "B3_props": True, "B4_scale": True, "B5_colours": True,
               "B6_feature_map": True, "B7_angles": True, "B8_moments": True, "B9_market": True, "B10_safety": True,
               "B11_form": True},
    "form": {"class": "flat|long|standing|boxy|soft", "dimensions_mm": "W x H x D", "placement": "how it rests",
             "hero_camera": "e.g. straight top-down 90 deg", "informative_face": "which face carries the label / print",
             "reflective": False},
    "features": [{"name": "e.g. eraser (top)", "how_used": "which part touches what, grip, visible result",
                  "slot": "hero|lifestyle|use_case|detail"}],
    "in_the_box": ["what is sold"],
    "audience": {"age": "e.g. 11-14", "life_stage": "school|college|office|home|hobby|gift", "confidence": "high|medium|low",
                 "world": "where they use it", "owned_props": [""], "banned": ["props / settings wrong for this user"]},
    "colour_plan": {"product": "", "surface": "", "background": "", "accents": "1-2 prop colours echoing the product"},
    "identity": {"type": "", "form": "", "parts": [""], "item_count": 1, "states": "e.g. closed; can open"},
    "appearance": {"colours": [{"name": "", "hex": "#", "where": ""}], "materials": [""], "finish": "",
                   "pattern": "what it is and where it sits", "printed_text": [{"text": "exact", "where": "", "style": ""}],
                   "logo": {"text": "", "form": "printed|embossed|patch|label", "where": ""}, "hardware": [""],
                   "order_of_items": "for sets: exact order, else empty"},
    "category": {"what_it_is": "in your own words, e.g. 'eraser - small hand-held school stationery' or 'trolley school bag - large luggage'",
                 "used_for": "", "used_by": "", "held_or_placed": "held in one hand / used on a desk / worn / carried"},
    "size": {"dimensions": "W x H x D in cm", "source": "measured | listed | estimated",
             "measured_from": "which photo/page the numbers came from, or ''",
             "size_class": "XS | S | M | L | XL", "estimated": True, "scale_hint": "e.g. fits in one hand",
             "vs_hand": "e.g. as long as an adult palm (about 9 cm), a pen ~14 cm is 3/4 of an adult hand's length",
             "vs_props": "true size next to its props, e.g. half the width of an A5 notebook, same length as a pencil"},
    "signature_props": [{"item": "", "material": "", "colour": "", "size_vs_product": ""}],
    "use": {"purpose": "", "user": "e.g. kids 6-12", "how_used": "", "hands": "child|adult|none", "goes_with": [""]},
    "category": {"name": "", "environment": "best setting", "prop_types": [""], "mood": ""},
    "hero_features": ["1-3 things a buyer must see, most important first"],
    "risks": ["what an image AI is likely to get wrong"],
    "must_keep": ["short list of things that must never change"],
    "shots": {k: {"goal": "", "feature": "the feature this slot shows", "moment": "the real moment", "scene": "the real place, e.g. kid's study desk by a window",
                  "surface": "material + colour + texture, e.g. pale oak desk, fine grain",
                  "backdrop": "what is behind, e.g. plain warm-white wall, softly out of focus",
                  "camera": "angle, e.g. 30 degrees above, three-quarter front", "lens": "e.g. 85 mm product lens look",
                  "depth_of_field": "e.g. product fully sharp, background softly out of focus",
                  "orientation": "how the product lies / stands and which face points to the camera",
                  "composition": "product position + % of frame + negative space",
                  "props": [{"item": "e.g. spiral sketchbook", "material": "", "colour": "", "size_vs_product": "e.g. 2x longer",
                             "position": "e.g. back-left, half out of frame, out of focus", "why": "why it belongs with this product"}],
                  "hands": "none or who/how", "product_state": "", "light": "direction, softness, how reflective parts look",
                  "notes": "",
                  "reference_photo": "index of the photo the image model should copy for this shot",
                  "reference_photos": "list of 1-3 photo indices for THIS shot, first = main; different shots get the photos that suit them"}
              for k in SHOTS},
    "look": {"house_set": "the NAME of one SKYBLUE SET from the list, the one that fits this product",
             "accents": "2-3 of the product's own main colours (name + hex) used ONLY on props, papers and textiles",
             "backdrop_family": "the chosen set's wall and surface",
             "palette": "3-4 colours (hex) that the set and props stay within, chosen from the brand palette and the product",
             "mood": "e.g. calm, bright, playful school morning", "material_rendering": "how this product's materials must look under the house light"},
    "detail_points": [{"feature": "e.g. 0.7 mm metal tip", "why": "what it does for the buyer", "label": "2-4 words, e.g. 0.7 mm POINT",
                       "priority": 1}],
    "best_reference": "index of the ONE photo that shows the whole single product most clearly (shape, colour, clip, logo)",
    "self_check": ["each studio rule you checked the plans against and what you changed"],
    "review_needed": False,
    "review_reason": "",
}

INSTRUCTIONS = """You are the art director and product analyst of an in-house e-commerce studio. Study ONLY the photos above
(they are all filed under one product code) and the facts given (master sheet, and the brand's OFFICIAL product page
when present: use its dimensions and description). Do not use any other source, do not guess from the web.

Do this in order and return ONE JSON object exactly in the schema at the end (the PRODUCT MEMORY):
0. INPUT TRIAGE - judge every photo on its own as a finished 4:5 (1200x1500) listing image for one slot (hero, lifestyle,
   use_case, detail): "use" = already right (product exact and sharp, slot purpose clear, soft light, no other brands,
   no heavy graphics, enough resolution); "edit" = right content and angle with small gaps fixable without touching the
   product (crop, colour / white balance, remove small icons, badges or dimension lines, soften harsh light, clean the
   background) - list the edits; "reference" = useful product truth but not publishable (dimension drawings, plain
   packshots, odd angles); "reject" = blurry, wrong product, watermark, low quality. At most one photo per slot, the best.
   The HERO is never taken from a photo: it is always staged by the approach, so slot is only lifestyle, use_case or
   detail. "only_this_product" is false when any other product is visible (other designs, pencil cases, sharpeners,
   toys - even of the same brand); such a photo can never be "use" or "edit". When the photos show several designs or
   models, say which one this code is in identity and mark photos of other models is_this_product false.
1. PHOTO CHECK - for every photo (index 0..n-1, in the order given): is it THIS product (same code / name / colourway)? Is it
   usable as a product reference (not a catalogue page, not a group of different products, not blurry or tiny)? Its angle.
   Mark wrong or unusable photos with a short reason. Be strict: a different colourway or design is NOT this product.
   CONFIDENCE - say how sure you are of that is_this_product/usable call: "high" only when you are certain (e.g. a
   clearly different product, or a clean, sharp, correct one); "medium" or "low" when the photo is ambiguous (poor
   lighting, an unclear angle, a colourway that might just be this one under different light, a borderline crop) -
   do not force a confident reject just to be strict; an honest "medium"/"low" is correct here and is handled safely
   downstream, a wrongly-confident "high" reject is not.
2. IDENTITY - type, form, parts, item count, states. If the photos show several identical items (e.g. 3 of the same pen)
   but the name does not say set/pack, the product is ONE item; say so. If they are different variants, only the one
   matching the code/name is this product.
3. EXACT APPEARANCE - describe colours exactly as they look in the photos (e.g. gunmetal / smoky dark chrome is NOT
   bright silver); when lighting makes a colour uncertain, say so. Colours with hex and where they are, materials, finish, pattern and its placement, EVERY printed
   word exactly as written with its position, the logo (text, form, position), hardware, and the exact order for sets.
4. SIZE - use any measurement visible in a photo or given in the facts; otherwise estimate from the product type and mark
   "estimated": true.
5. USE & USER - purpose, who uses it (age group), how it is held or used, which hands (child / adult / none), what goes with it.
   If the master sheet's facts below give an origin, material or audience, treat them as ground truth, not a guess to
   weigh against the photos: your "audience" and "appearance.materials" must be consistent with what the sheet states
   (refine with texture/finish/age detail the photos add, never contradict the sheet). Never invent an origin, material
   or audience the sheet does not give and the photos cannot show.
6. CATEGORY & ENVIRONMENT - category, the best real setting to shoot it (e.g. kid's study desk, office desk, art table),
   matching PROP TYPES (plain, generic, unbranded) and mood.
7. HERO FEATURES - the 1-3 things a buyer must see. RISKS - what an image generator would likely get wrong. MUST KEEP.
7b. CHECKPOINTS - fill "checks". A (must pass): A1 facts from photos + official page / store text, A2 every function
   named, A3 how each is used (which part touches what), A4 a real photo of every part a slot will show (else say which
   view is missing), A5 exact text, A6 what is in the box vs props. B (true/false): B1 user and age, B2 their world,
   B3 props they own, B4 real size, B5 colour plan (product colours, 1-2 prop accents, a different neutral background,
   never one colour everywhere), B6 every key feature mapped to a slot, B7 four different angles, B8 a real moment per
   slot, B9 fits SkyBlue's Indian customers, B10 safe and suitable (no blades near kids' products), B11 form and
   placement. FORM: decide from the real W x H x D, never from the reference photo's angle: flat/thin (depth < 15% of the
   longest side or < 3 cm) lies flat, hero straight top-down; long & thin lies flat, top-down or high; standing stands,
   eye level or low 3/4; boxy on its widest base, 3/4 at 30-45 deg; soft slightly slouched or worn, eye level. The face
   with the label faces the camera and its text reads upright. If the physics do not work, change the placement.
   AUDIENCE: read the age and life stage from colours, print, size, design and price; their world, the props they own
   and a banned list (e.g. laptop and coffee cup for a kids' bag).
7b2. CATEGORY - say what the product really is in your own words (category.what_it_is), what it is used for, by
   whom, and whether it is held, placed on a desk, worn or carried. Do not force it into a fixed list and do not
   describe only its design or brand: an eraser is "a small hand-held eraser for pencil marks", a trolley bag is "a
   large wheeled school bag". This decides its size class and how it is staged.
7c. SIZE AND PROPORTION - the product's REAL size decides how big it looks next to everything else. Find W x H x D in
   cm in this order and set size.source:
   (1) "measured": LOOK AT EVERY INPUT PHOTO for a size drawing, ruler, dimension lines or printed measurements
       (e.g. "6.2 cm", "30 x 40 cm", arrows with numbers, a packaging size table) - read the numbers from it and
       say which photo in size.measured_from. This beats every other source.
   (2) "listed": a size in the official page / store text / sheet.
   (3) "estimated": otherwise estimate from the category and known parts.
   Then set size.size_class from the real size, flexibly (a guide, not a rule): XS under ~7 cm (eraser, sharpener,
   glue stick, clip); S ~7-20 cm (pen, pencil, scissors, small pouch, A6 notebook); M ~20-35 cm (A5/A4 notebook,
   pencil case, file, lunch box); L ~35-60 cm (backpack, art board, desk organiser set); XL over ~60 cm (trolley
   bag, easel). Something in between takes the nearer class. Estimating helpers: (a pencil ~17.5 cm,
   an eraser ~4-6 cm, a ballpoint ~14 cm, an A4 sheet 21 x 29.7 cm, an A5 notebook 14.8 x 21 cm, an adult hand ~18-19 cm
   long with the palm ~8-9 cm wide, a child's hand ~13-15 cm). Fill size.vs_hand and size.vs_props. In every shot,
   every prop's size_vs_product and every hand must respect these true ratios: a small eraser must look small in a
   hand and next to a notebook, never giant. A close hero is framed by moving the camera closer, NEVER by enlarging
   the product relative to its props, surface texture or hands. Frame by size class: an XS/S product fills at most
   about a third of the frame next to a hand, pencil or notebook (the camera may come close, the props stay their
   real size); M fills about half; L/XL products are shown whole in their real setting.
8. SHOT PLANS - plan the 4 listing shots (order: hero, lifestyle, use_case, detail) for THIS product, following the studio rules and shot rules below and the brand
   rules. Every shot has props (hero: {hero_props}). The DETAIL shot is NOT a plain zoom: show the most important hero
   feature in a way that explains it (e.g. a fountain-pen nib writing, a multi-tool opened out, the tips of a colour set in
   order). USE CASE shows the right user using it in the right place (hands only if they fit the use and the brand allows).
   LIFESTYLE shows its world, wider, in the brand mood. Only plan angles and parts the photos actually show.
   ONE LOOK: all 4 shots of this product (and every product of this brand) must look like ONE studio session. The
   light set-up, colour temperature and finish are fixed by the HOUSE LOOK below and must never change between shots.
   SKYBLUE SETS: every shot is photographed inside ONE of the fixed SKYBLUE SETS below - pick it in look.house_set.
   Its wall, surface and far-behind objects are FIXED: use them as written in every shot's surface and backdrop, never
   invent another room, wall colour or surface. Hero and detail use a closer, calmer view of the same set; lifestyle
   shows more of it. DYNAMIC STYLING: take 2-3 of the product's own main colours into look.accents and use them ONLY on
   props, papers, cloths and small objects, so each product's styling follows the product while the set stays SKYBLUE.
   Choose in "look" a 3-4 colour palette (the set + the product accents) and a mood that every shot keeps. Only the set, props, camera angle and the product's orientation change from shot to shot.
   SET DESIGN for every shot, like a real in-house photographer: a specific surface (material, colour, texture) and
   backdrop that suit the product's category, user and the brand palette; 1-3 props for the hero (more for lifestyle),
   each a real, plain, unbranded object with its material, colour, real size compared with the product, exact position
   and why it belongs (e.g. kids' stationery -> drawing book, crayons; office pen -> notebook, desk tray; art material ->
   paper, palette). Props never touch or hide the logo or print and are never other products of any brand.
   CONSISTENT PROPS: fill signature_props with 2-3 "signature props" (exact item, material, colour, size) for this product (from the brand's props when given) and reuse them
   across ALL 4 shots so the set reads as one shoot - the hero always has props; lifestyle and use case add a few more;
   detail keeps at least one signature prop softly in the background.
   Light: soft studio light, its direction, how shiny / metallic / glossy parts should reflect.
   Keep every field concrete and short (one sentence).
   SELF-CHECK: before answering, check every shot plan against the STUDIO RULES (nothing floating, no studio lights in
   frame, no branded or logo props, real scale, product unchanged and fully visible, props make sense) and fix it; list
   what you checked in self_check.
8b. DETAIL POINTS - list the features and materials a buyer should notice (mechanism, tip, material, finish, clip,
   capacity, what is inside or included, a second function), with why each matters, then RANK them and keep the 2-4
   that matter most (priority 1 = most important). Give each a short label (2-4 words, real facts only, e.g.
   "SOFT-GRIP BODY", "0.7 mm POINT"). The detail shot highlights exactly these, so pick what really sells this product.
9. REFERENCES - best_reference: the index of the photo showing the whole product most clearly. For each shot give
   reference_photos: 1-3 indices, the first is the main one, chosen FOR THAT SHOT so the 4 shots do not all copy the
   same picture: hero -> the clearest whole-product front view; lifestyle -> an in-use, angled or lifestyle photo if
   there is one; use case -> a photo that shows the part being used or the mechanism; detail -> close-ups, feature,
   packaging or measurement photos. Every main photo must still show the real product accurately. With only one or
   two photos, shots may share them. Also set reference_photo to the first index.
10. review_needed = true when the photos are unclear, contradictory, show several products, or the product is hard to
   reproduce (fine text, complex pattern, many items); say why in review_reason.

SLOT RULES (fixed per slot):
{slots}

HOUSE LOOK (fixed for every image):
{look}

SKYBLUE SETS (fixed rooms, pick one - Name | used for | the set):
{sets}

STUDIO RULES (always):
{static}

BRAND:
{brand}

PRODUCT FACTS FROM THE MASTER SHEET:
{facts}

SCHEMA (return JSON only, no markdown):
{schema}"""


# ---------------------------------------------------------------- inputs
def house_look(s: Session) -> str:
    return (get_setting(s, "house_look", "") or "").strip() or DEFAULT_LOOK


def house_sets(s: Session) -> str:
    return (get_setting(s, "house_sets", "") or "").strip() or DEFAULT_SETS


def static_rules(s: Session) -> str:
    own = (get_setting(s, "static_rules", "") or "").strip()     # edited in Admin -> Autopilot rules
    return own or DEFAULT_STATIC


def _cards(d: dict) -> dict:
    """A brand's shot cards as {kind: card-dict}. Brand rows edited by hand / imported can hold them as JSON text or
    other junk - never let that crash a product's analysis."""
    v = (d or {}).get("shots")
    if isinstance(v, str):
        try:
            import json as _j
            v = _j.loads(v)
        except Exception:
            v = None
    if not isinstance(v, dict):
        return {}
    return {k: c for k, c in v.items() if isinstance(c, dict)}


def _brand(s: Session, lp: LibProduct) -> tuple[str, dict]:
    from .brands import brand_key_for, brand_rows
    rows = brand_rows(s)
    key = brand_key_for(lp, rows)
    d = (rows[key].data or {}) if key in rows else {}
    lines = [f"Brand: {d.get('brand_name') or lp.brand or 'unbranded'}"]
    # positioning/palette/dos/donts/golden_style were already read; hero_backdrop, signature_props, mood_override
    # and human_allowed were sitting in every brand's own row unused - researched and stored, never reaching the
    # analysis step or the prompt. Wiring them in is the direct fix for prompts defaulting to generic studio
    # choices instead of this brand's own researched identity.
    for k, lbl in (("positioning", "Positioning"), ("palette_hex", "Brand colours"), ("mood_override", "Mood"),
                   ("hero_backdrop", "Preferred backdrop"), ("signature_props", "Signature props to draw from"),
                   ("human_allowed", "Hands/people in frame"), ("brand_dos", "Do"), ("brand_donts", "Don't"),
                   ("golden_style", "Look of our approved shots")):
        if d.get(k) not in (None, "", "-"):
            lines.append(f"{lbl}: {d[k]}")
    for kind, card in _cards(d).items():
        if (card or {}).get("mode") == "custom":
            # "angle: auto" (the default) means "let the per-product analysis decide from the product's own
            # physical form" - it is deliberately never forwarded as an instruction, even when other fields on
            # this card (scene/background/props/...) made the card "custom". Only an explicit override
            # (same/flat/photo) is sent, and only then does it take precedence over the dynamic decision.
            bits = [f"{f}: {card[f]}" for f in ("angle", "scene", "background", "props", "pose", "extra")
                    if card.get(f) and not (f == "angle" and card[f] == "auto")]
            if bits:
                lines.append(f"Brand rule for {kind} (MANDATORY - overrides the generic slot limits above; every prop "
                             f"listed here must appear in this shot's props): " + "; ".join(bits))
    return "\n".join(lines), d


def photos_for(s: Session, key: str, limit: int = 8) -> list[LibImage]:
    from .connectors.mirror import restore
    imgs = [i for i in s.scalars(select(LibImage).where(LibImage.key == key, LibImage.dup_of.is_(None)))
            if not (i.meta or {}).get("discarded") and i.cut_status != "skip" and (i.meta or {}).get("kit") in (None, "approved")]
    real = [i for i in imgs if i.source not in ("catalogue", "kit")]
    imgs = real or imgs
    imgs.sort(key=lambda i: ({"store": 0, "website": 1}.get(i.source, 2), not i.primary, i.source == "kit", -(i.w * i.h)))
    return [i for i in imgs if restore(i.path)][:limit]


# ---------------------------------------------------------------- run the analysis
def make_plan(s: Session, key: str, prov, charge=None) -> dict:
    lp = s.scalar(select(LibProduct).where(LibProduct.key == key))
    if lp is None:
        raise ValueError("Unknown product")
    imgs = photos_for(s, key)
    if not imgs:
        raise ValueError("No usable photos for this product")
    brand_txt, _ = _brand(s, lp)
    ld = lp.data or {}
    facts = {"product_id": lp.product_id, "name": lp.name, "brand": lp.brand, "category": lp.category,
             "ean": lp.ean, "seo_title": (ld.get("titles") or {}).get("seo optimised title", ""),
             "photo_names": [i.src_name for i in imgs],
             # straight from the master sheet - ground truth, not a guess (see step 5 above)
             "origin": ld.get("origin", ""), "sheet_material": ld.get("sheet_material", ""),
             "sheet_audience": ld.get("sheet_audience", ""), "contents": ld.get("contents", ""),
             "key_features": ld.get("key_features", ""), "hsn": ld.get("hsn", ""),
             "official_website": {k: v for k, v in (ld.get("web") or {}).items() if k in ("url", "title", "description", "dimensions")},
             "skyblue_store": {"title": (ld.get("store") or {}).get("title", ""), "description": ld.get("store_description", "")}}
    busy = any(w in (lp.name or "").lower() for w in ("set", " x", "pack", "assorted", "colours", "colors"))
    _, bd0 = _brand(s, lp)
    hero_card = _cards(bd0).get("hero") or {}
    if hero_card.get("props"):
        hero_props = f"the brand's hero props ({hero_card['props']}) - all of them, arranged around the product"
    elif bd0.get("signature_props"):
        hero_props = f"3-5 related props drawn from the brand's signature props ({bd0['signature_props']}), around the product"
    else:
        hero_props = "0-1 small props, the set itself is busy" if busy else "2-4 related props around the product"
    prompt = INSTRUCTIONS.format(slots="\n".join(f"- {v}" for v in SLOT_STATIC.values()), hero_props=hero_props,
                                 look=house_look(s), sets=house_sets(s), static=static_rules(s), brand=brand_txt,
                                 facts=json.dumps(facts, ensure_ascii=False), schema=json.dumps(SCHEMA, ensure_ascii=False))
    model = text_gate(s, get_setting(s, "model_planner", ""))
    s.commit()  # end the DB transaction before a long AI call (Postgres kills idle-in-transaction sessions)
    plan, used = prov.plan_product([storage.read(i.path) for i in imgs], prompt, model)
    _, bd = _brand(s, lp)
    chosen = pick_set(parse_sets(house_sets(s)), ((plan.get("look") or {}).get("house_set") if isinstance(plan.get("look"), dict) else ""),
                      " ".join(str(x) for x in (lp.category, lp.name, json.dumps(plan.get("category") or {}, ensure_ascii=False))))
    if chosen:
        plan["_set"] = chosen                                   # the fixed text is sent as written, never paraphrased
    plan["_brand"] = {k: bd.get(k) for k in ("brand_name", "palette_hex", "hero_backdrop", "mood_override") if bd.get(k)}
    hc = _cards(bd).get("hero") or {}
    if hc.get("scene") or hc.get("background"):
        plan["_brand"]["hero_scene"] = "; ".join(x for x in (hc.get("scene"), hc.get("background")) if x)
    if charge:
        from . import config
        charge(used)
    # photo check -> Discarded section. Only a HIGH-confidence reject is actually discarded; a medium/low-confidence
    # one is kept in play but flagged, so an uncertain call never silently empties the queue before shot 4 (the
    # earlier binary accept/discard did exactly that whenever the model was strict but not sure).
    discarded, borderline = [], []
    checks = {int(p.get("index", -1)): p for p in plan.get("photos") or [] if isinstance(p, dict)}
    for n, img in enumerate(imgs):
        c = checks.get(n) or {}
        if c.get("angle"):
            img.meta = {**(img.meta or {}), "angle": str(c["angle"]).split("|")[0].strip().lower()}
        bad = c.get("is_this_product") is False or c.get("usable") is False
        confidence = str(c.get("confidence", "high") or "high").strip().lower()
        if bad and not (img.meta or {}).get("keep"):
            reason = c.get("reason_if_discarded") or "not this product"
            if confidence == "high":
                img.meta = {**(img.meta or {}), "discarded": {"reason": reason, "by": "ai", "at": _now(), "confidence": confidence}}
                img.primary = False
                discarded.append(img.id)
            else:
                img.meta = {**(img.meta or {}), "borderline": {"reason": reason, "by": "ai", "at": _now(), "confidence": confidence}}
                borderline.append(img.id)
    left = [i for i in imgs if i.id not in discarded]
    if left and not any(i.primary for i in left):
        left[0].primary = True
    record = {"json": plan, "model": used, "at": _now(), "photos": [i.id for i in imgs], "discarded": discarded,
              "borderline": borderline,
              "approved": False, "approved_by": "", "edited": False, "stale": False,
              "status": "ok" if left else "no_valid_photos"}
    old_mem = ld.get("memory") or {}
    if old_mem.get("approved") and old_mem.get("facts"):          # facts a person approved always win
        mem = old_mem
    else:
        mem = {**old_mem, "facts": memory_facts(plan, ld), "auto": True, "photos": len(left)}
    lp.data = {**ld, "plan": record, "memory": mem}
    storage.save(f"plans/{storage.safe(lp.product_id or key)}.json",
                 json.dumps(record, ensure_ascii=False, indent=1).encode())
    log(s, "planner", f"{lp.product_id or key}: analysed {len(imgs)} photo(s) with {used}"
                      + (f", {len(discarded)} discarded" if discarded else "")
                      + (f", {len(borderline)} borderline (kept)" if borderline else "")
                      + (" · needs review" if plan.get("review_needed") else ""))
    s.commit()
    return record


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="minutes")


def memory_facts(plan: dict, ld: dict) -> dict:
    """The analysis in the older 'product memory' shape, so QC and descriptions keep working.
    Also the single place sheet-only catalog facts (origin, contents, key features, HSN) join the rest of the
    product's known facts - plain pass-through, no model involved, since no photo can show a country of origin and
    there's nothing to analyse: shopq.py's SEO title/description already read this same dict as "facts" and will
    pick these up with no further changes."""
    ap, idn = plan.get("appearance") or {}, plan.get("identity") or {}
    text = [t.get("text", "") if isinstance(t, dict) else str(t) for t in ap.get("printed_text") or []]
    logo = (ap.get("logo") or {}).get("text")
    if logo and logo not in text:
        text.insert(0, logo)
    watch = ((ld.get("memory") or {}).get("facts") or {}).get("watch") or []
    return {"summary": f"{idn.get('type', '')}: {idn.get('form', '')}".strip(": "),
            "text": [t for t in text if t],
            "colours": [f"{c.get('name', '')} {c.get('hex', '')} ({c.get('where', '')})".strip() if isinstance(c, dict) else str(c)
                        for c in ap.get("colours") or []],
            "shape": idn.get("form", ""), "parts": idn.get("parts") or [],
            "material": ", ".join(ap.get("materials") or []) + (f"; {ap['finish']}" if ap.get("finish") else ""),
            "size": (plan.get("size") or {}).get("dimensions", ""), "must_keep": plan.get("must_keep") or [],
            "watch": list(dict.fromkeys(watch + (plan.get("risks") or [])))[:10],
            **{k: ld[k] for k in ("origin", "contents", "key_features", "hsn") if ld.get(k)}}


def gate(plan: dict) -> dict:
    """Checkpoint gate: every A must pass and at least B_PASS of the 11 B checks. Plans without 'checks' (older) pass."""
    ch = plan.get("checks") or {}
    if not ch:
        return {"ok": True, "a_failed": [], "b_score": None, "why": ""}
    a_failed = [k for k, v in ch.items() if k.startswith("A") and isinstance(v, dict) and v.get("pass") is False]
    b = [v for k, v in ch.items() if k.startswith("B")]
    b_score = sum(1 for v in b if (v.get("pass") if isinstance(v, dict) else v) is not False)
    why = []
    for k in a_failed:
        why.append(f"{k}: {(ch[k] or {}).get('note') or 'failed'}")
    if b and b_score < B_PASS:
        why.append(f"checkpoints B {b_score}/{len(b)} (need {B_PASS})")
    return {"ok": not why, "a_failed": a_failed, "b_score": b_score, "why": "; ".join(why)}


def needs_review(s: Session, rec: dict | None) -> bool:
    if not rec or rec.get("approved"):
        return False
    # No friction by default: the analysis's own doubts (checkpoint failures, review_needed) are shown as notes but
    # never stop generation. Only an explicit Admin choice ("always" / "flagged") holds a product for approval.
    pj = rec.get("json") or {}
    mode = get_setting(s, "plan_review", "never")
    if mode == "always":
        return True
    return mode == "flagged" and (not gate(pj)["ok"] or bool(pj.get("review_needed")))


def review_reason(rec: dict | None) -> str:
    pj = (rec or {}).get("json") or {}
    return gate(pj)["why"] or pj.get("review_reason") or "flagged by the analysis"


def reuse_for(rec: dict | None, kind: str) -> dict | None:
    """Input-image triage: the best input photo for this slot that can be used as-is or after a small edit.
    Returns {"image_id", "verdict": "use"|"edit", "edits": [...], "why"} or None (then the slot is generated)."""
    pj = (rec or {}).get("json") or {}
    ids = (rec or {}).get("photos") or []
    best = None
    for p in pj.get("photos") or []:
        tr = (p or {}).get("triage") or {}
        if kind == "hero" or str(tr.get("slot", "")).strip().lower() != kind or tr.get("verdict") not in ("use", "edit"):
            continue
        if tr.get("only_this_product") is not True:          # other products in frame could look included
            continue
        if p.get("is_this_product") is False or p.get("usable") is False:
            continue
        try:
            img_id = ids[int(p.get("index", -1))]
        except (ValueError, TypeError, IndexError):
            continue
        cand = {"image_id": img_id, "verdict": tr["verdict"], "edits": [e for e in tr.get("edits") or [] if e],
                "why": tr.get("why", "")}
        if best is None or (cand["verdict"] == "use" and best["verdict"] != "use"):
            best = cand
    return best


EDIT_PROMPT = """Edit this real product photograph into a finished SkyBlue listing image. Make ONLY these small changes:
{edits}
Keep everything else exactly as it is: the product (shape, colours, every printed word and logo), its position, the
props, the scene and the camera angle. Do not add anything. Light and colour: soft, even, neutral white balance (about
5200 K), no harsh sun patches, muted natural grading. Output a clean real photograph, 4:5 portrait."""


def mark_stale(s: Session, key: str):
    lp = s.scalar(select(LibProduct).where(LibProduct.key == key)) if key else None
    if lp is not None and (lp.data or {}).get("plan"):
        lp.data = {**lp.data, "plan": {**lp.data["plan"], "stale": True}}


# ---------------------------------------------------------------- render the prompt for the image model
def _j(v) -> str:
    if isinstance(v, list):
        return ", ".join(_j(x) for x in v if x)
    if isinstance(v, dict):
        return ", ".join(str(x) for x in v.values() if x)
    return str(v or "").strip()


def _prop(x) -> str:
    if not isinstance(x, dict):
        return str(x)
    bits = [x.get("item", ""), ", ".join(v for v in (x.get("material"), x.get("colour")) if v),
            f"{x['size_vs_product']} the product" if x.get("size_vs_product") else "", x.get("position", "")]
    return " - ".join(b for b in bits if b)


def _set_block(plan: dict, kind: str) -> str:
    """The fixed SKYBLUE set (same in every shoot) + the product-led accents (dynamic). Older plans without a stored
    set get the best match from the default sets."""
    st = plan.get("_set") if isinstance(plan.get("_set"), dict) else None
    if not st:
        cat = plan.get("category") if isinstance(plan.get("category"), dict) else {}
        st = pick_set(parse_sets(DEFAULT_SETS), "", json.dumps(cat, ensure_ascii=False))
    if not st:
        return ""
    view = {"hero": "a closer, calm view of this set: its surface clearly, the wall softly behind",
            "detail": "a close, clean view of this set's surface, the wall a soft blur",
            "use_case": "a medium view of this set: surface and wall clearly this room",
            "lifestyle": "a WIDER view of this set: surface, wall and the far-behind objects visible, softly out of focus"}.get(kind, "")
    lk = plan.get("look") if isinstance(plan.get("look"), dict) else {}
    acc = lk.get("accents") or ""
    if not acc:
        cols = (plan.get("appearance") or {}).get("colours") or []
        acc = ", ".join(f"{c.get('name', '')} {c.get('hex', '')}".strip() for c in cols[:3] if isinstance(c, dict))
    return (f"SKYBLUE SET - {st['name']} (FIXED, the same room in every SKYBLUE shoot; never another wall colour, "
            f"surface or room): {st['set']}. View: {view}."
            + (f" PRODUCT ACCENTS (dynamic): the product's own colours {acc} appear ONLY on props, papers, cloths and "
               f"small objects - never on the wall or the surface." if acc else ""))


def render(plan: dict, kind: str, static: str, anchored: bool, approved_facts: str = "", look: str = "") -> str:
    """Labelled plain-English sections, most important first. The image model never sees raw JSON."""
    ap, idn, sh = plan.get("appearance") or {}, plan.get("identity") or {}, (plan.get("shots") or {}).get(kind) or {}
    texts = [f'"{t["text"]}" ({t.get("where", "")})' if isinstance(t, dict) else f'"{t}"' for t in ap.get("printed_text") or []]
    logo = ap.get("logo") or {}
    product = [f"{idn.get('type', '')}, {idn.get('form', '')}".strip(", ")]
    if ap.get("colours"):
        product.append("colours " + _j([f"{c.get('name')} {c.get('hex', '')} on {c.get('where', '')}" if isinstance(c, dict) else c
                                        for c in ap["colours"]]))
    if ap.get("materials") or ap.get("finish"):
        product.append(f"{_j(ap.get('materials'))} {ap.get('finish', '')}".strip())
    if ap.get("pattern"):
        product.append(f"pattern: {ap['pattern']}")
    if logo.get("text"):
        product.append(f'logo "{logo["text"]}" ({logo.get("form", "")}, {logo.get("where", "")})')
    if texts:
        product.append("printed text exactly: " + ", ".join(texts))
    if ap.get("hardware"):
        product.append("hardware: " + _j(ap["hardware"]))
    if idn.get("item_count") not in (None, "", 1, "1"):
        product.append(f"{idn['item_count']} items" + (f" in this exact order: {ap['order_of_items']}" if ap.get("order_of_items") else ""))
    size = plan.get("size") or {}
    lines = [
        "REFERENCE IMAGES: Image 1 is the real product. " + (
            "Image 2 is our approved hero shot of the same product: the product must look identical to it (shape, "
            "size against the props, colours, print). Any further images are extra photos of the real product from "
            "other angles. " if anchored else "Any further images are extra photos of the real product from other "
            "angles - use them for sides and details image 1 does not show. ") + "Copy the product from these exactly, as if the real product was photographed in "
            "the new set: keep its exact silhouette, proportions, colours, every printed word, logo, stitching, zips, "
            "hardware and parts. Do not redesign, simplify or 'improve' anything; only the set, props, light and camera change. "
            "Light: soft and diffused everywhere - no hard/sharp shadows, harsh highlights or direct sunlight.",
        "PRODUCT - DO NOT CHANGE: " + "; ".join(p for p in product if p) + ".",
        f"MUST KEEP: {_j(plan.get('must_keep'))}." if plan.get("must_keep") else "",
        approved_facts,
        f"SHOT {SHOT_TITLE.get(kind, kind)}: {sh.get('goal', '')}",
        f"SLOT RULES: {SLOT_STATIC[kind]}" if kind in SLOT_STATIC else "",
        f"FEATURE SHOWN: {sh['feature']}." if sh.get("feature") else "",
        f"MOMENT: {sh['moment']}." if sh.get("moment") else "",
        ("PRODUCT FORM: " + "; ".join(x for x in (fm.get("class"), fm.get("dimensions_mm"), fm.get("placement"),
                                                   f"hero camera {fm['hero_camera']}" if fm.get("hero_camera") and kind == "hero" else "",
                                                   f"label face: {fm['informative_face']}" if fm.get("informative_face") else "") if x) + ".")
        if (fm := plan.get("form") or {}) else "",
        ("USER: " + "; ".join(x for x in (au.get("age"), au.get("life_stage"), au.get("world")) if x) + "."
         + (f" Never show: {_j(au['banned'])}." if au.get("banned") else ""))
        if (au := plan.get("audience") or {}) and kind != "hero" else "",
        ("COLOUR PLAN: " + "; ".join(f"{k} {v}" for k, v in (plan.get("colour_plan") or {}).items() if v)
         + ". Never one colour across background, surface and props.") if plan.get("colour_plan") else "",
        _set_block(plan, kind),
        f"SET: {sh.get('scene', '')}. Surface: {sh.get('surface', '')}."
        + (f" Backdrop: {sh['backdrop']}." if sh.get("backdrop") else "")
        + f" Product: {sh.get('product_state', 'as in the photos')}.",
        "CAMERA: " + ". ".join(x for x in (sh.get("camera"), sh.get("lens"), sh.get("depth_of_field")) if x) + ".",
        f"PRODUCT ORIENTATION: {sh['orientation']}." if sh.get("orientation") else "",
        f"COMPOSITION: {sh.get('composition', '')}.",
        "STUDIO LOOK (identical in every image of this shoot): " + " ".join(x.strip() for x in (look or DEFAULT_LOOK).splitlines() if x.strip())
        + (f" Backdrop family: {lk['backdrop_family']}." if (lk := plan.get("look") or {}).get("backdrop_family") else "")
        + (f" Palette: {lk['palette']}." if lk.get("palette") else "")
        + (f" Brand colours: {(plan.get('_brand') or {}).get('palette_hex')}." if (plan.get("_brand") or {}).get("palette_hex") else "")
        + (f" Mood: {lk['mood']}." if lk.get("mood") else ""),
        "LIGHT ON THIS PRODUCT: " + "; ".join(x for x in (lk.get("material_rendering"), sh.get("light")) if x) + "."
        if (lk.get("material_rendering") or sh.get("light")) else "",
        ("PROPS (plain, unbranded, real scale, never covering the logo or print): " + "; ".join(_prop(x) for x in sh["props"]) + ".")
        if sh.get("props") else "",
        f"HANDS / PEOPLE: {sh['hands']}." if sh.get("hands") and str(sh["hands"]).lower() not in ("none", "no", "") else "HANDS / PEOPLE: none.",
        ("TRUE SIZE (keep real proportions): " + "; ".join(x for x in (
            f"{size.get('dimensions', '')}{' (approx.)' if size.get('estimated') else ''}" if size.get("dimensions") else "",
            f"size class {size.get('size_class')}" if size.get("size_class") else "",
            f"it is {(plan.get('category') or {}).get('what_it_is')}" if isinstance(plan.get("category"), dict)
            and (plan.get("category") or {}).get("what_it_is") else "",
            size.get("scale_hint"), size.get("vs_hand"), size.get("vs_props")) if x)
         + ". Props, surface texture and any hand stay at their real size (adult hand ~18-19 cm long, palm ~8-9 cm wide);"
           " never enlarge the product relative to them - frame it closer with the camera instead.")
        if any(size.get(k) for k in ("dimensions", "scale_hint", "vs_hand", "vs_props", "size_class")) else "",
        ("BRAND HERO SCENE (MANDATORY): " + (plan.get("_brand") or {})["hero_scene"]
         + ". A real, lived-in place photographed on location, not a studio sweep.")
        if kind == "hero" and (plan.get("_brand") or {}).get("hero_scene") else "",
        _detail_block(plan) if kind == "detail" else "",
        ("FACE EXCEPTION FOR THIS SHOT: a partial face (chin, cheek or side, never the eyes) is allowed when the use "
         "needs a person; this overrides any 'never a face' rule.") if kind == "use_case" else "",
        ("SIGNATURE PROPS (the same objects, same colour, material and size in all 4 shots): "
         + "; ".join(_prop(x) for x in plan["signature_props"] if isinstance(x, dict)) + ".")
        if plan.get("signature_props") else "",
        ("CONSISTENCY WITH THE HERO: same product - identical shape, proportions, colours, print, logo, parts and item "
         "count as in the hero image; same real size relative to the signature props; same light and colour finish. "
         "Only the camera, set and moment change.") if anchored and kind != "hero" else "",
        f"NOTE: {sh['notes']}" if sh.get("notes") else "",
        "STUDIO RULES: " + " ".join(x.strip() for x in static.splitlines() if x.strip()),
        "WATCH OUT: " + _j(plan.get("risks")) + "." if plan.get("risks") else "",
        "UNBRANDED PRODUCT: this product carries no brand. Do not add any brand name, logo, label or lettering that is "
        "not clearly visible in the reference photos; never show 'Made in China' or supplier marks."
        if plan.get("_unbranded") else "",
        "NEVER: redesign or redraw the product, change the logo or any printed word, add text or logos, add other branded "
        "products, let anything float, show studio lights, show a side the photos do not show.",
    ]
    return "\n".join(x for x in lines if x)


# Gemini's own image model reads dense photographic jargon (focal length in mm, f-stop, colour temp in Kelvin)
# reliably; FLUX and gpt-image (both reached through OpenRouter) read it less reliably and can latch onto the
# numbers as stylistic text rather than a camera instruction. render() stays one shared template either way -
# duplicating it per model would be a maintenance trap - and this is applied once, after rendering, only for the
# model that will actually execute this attempt (so it still adapts correctly if escalation switches models
# mid-retry, since pipeline.py calls it fresh inside the retry loop, not once up front).
_JARGON = [(re.compile(r"\b\d{2,3}(-\d{2,3})?\s?mm\b[^.,;]*"), ""),         # "85-100mm look", "35-50mm look"
           (re.compile(r"\bf/\d+(-f/?\d+)?\b"), ""),                        # "f/8-f/11", "f/8"
           (re.compile(r"\(?about \d{3,4}\s?K\)?"), "warm, true-to-life daylight")]


def dialect(prompt: str, model: str) -> str:
    """No-op for Gemini (the template is already tuned for it). For an openrouter: model, strip the heaviest
    camera jargon to plain language and bookend the hard product-identity constraint at both the start and end of
    the prompt, since these models weight the ends of a long prompt more than the middle."""
    if not str(model).startswith("openrouter:"):
        return prompt
    out = prompt
    for pat, repl in _JARGON:
        out = pat.sub(repl, out)
    out = re.sub(r"[ \t]{2,}", " ", out)
    lock = next((ln for ln in out.splitlines() if ln.startswith("PRODUCT - DO NOT CHANGE:")), "")
    return f"{lock}\n{out}\n{lock}" if lock else out


def for_product(plan: dict, lp) -> dict:
    """The plan as used for rendering, with what is known about the product outside the analysis (is it unbranded?)."""
    from .dataset import UNBRANDED
    label = str(getattr(lp, "brand", "") or "").strip().lower()
    return {**plan, "_unbranded": True} if label in UNBRANDED and not (plan.get("_brand") or {}).get("brand_name") else plan


def colour_check(img_bytes: bytes, plan: dict, tolerance: int = 70) -> tuple[bool, str]:
    """Cheap, deterministic sanity check run BEFORE paying for a full QC vision call: does any pixel anywhere in
    the generated image fall within a generous tolerance of one of the colours the analysis locked in (hex, from
    appearance.colours)? This only catches an outright wrong colour (e.g. a logo rendered in a different hue
    entirely, like the blue-instead-of-white case that was QC'd and verified in Nov 2026) - a real vision QC call
    still runs on every shot that passes this; it only means an obviously-wrong shot skips straight to
    retry/escalate without first spending that call. True/"" when there's nothing to check against (no locked
    colours) or on any decode problem - this must never block a generation on its own trouble."""
    import io
    from PIL import Image
    colours = [c.get("hex") for c in (plan.get("appearance") or {}).get("colours") or [] if isinstance(c, dict) and c.get("hex")]
    targets = []
    for hx in colours:
        hx = str(hx).lstrip("#")
        if len(hx) == 6:
            try:
                targets.append(tuple(int(hx[i:i + 2], 16) for i in (0, 2, 4)))
            except ValueError:
                pass
    if not targets:
        return True, ""
    try:
        im = Image.open(io.BytesIO(img_bytes)).convert("RGB")
        im.thumbnail((120, 120))                 # coarse on purpose - this is a ballpark check, not QC
        pixels = im.getcolors(maxcolors=120 * 120) or []
    except Exception:
        return True, ""
    for _, rgb in pixels:
        if any(all(abs(a - b) <= tolerance for a, b in zip(rgb, t)) for t in targets):
            return True, ""
    return False, f"none of the locked colours ({', '.join(colours)}) appear anywhere in the generated image"


def _size_fact(plan: dict) -> str:
    z = plan.get("size") or {}
    bits = [z.get("dimensions"), z.get("size_class"), z.get("vs_hand"), z.get("vs_props")]
    bits = [str(b) for b in bits if b]
    return ("real size: " + "; ".join(bits) + (" (measured)" if z.get("source") == "measured" else " (estimated)")) if bits else ""


def _detail_block(plan: dict) -> str:
    """The detail shot's feature panel: the analysis's top-ranked detail points and their exact labels."""
    pts = [x for x in (plan.get("detail_points") or []) if isinstance(x, dict) and (x.get("label") or x.get("feature"))]
    if not pts:
        return ""
    pts = sorted(pts, key=lambda x: (x.get("priority") if isinstance(x.get("priority"), (int, float)) else 9))[:4]
    z = plan.get("size") or {}
    dim = z.get("dimensions") if z.get("source") in ("measured", "listed") and z.get("dimensions") else ""
    lines = "; ".join(f"{i + 1}. close-up of {x.get('feature') or x.get('label')}, labelled \"{(x.get('label') or '').strip()}\""
                      for i, x in enumerate(pts))
    return ("DETAIL POINTS (one magnified round close-up each, in this order): " + lines + "."
            + (f" Dimension line: \"{dim}\"." if dim else "")
            + " TEXT EXCEPTION FOR THIS SHOT: these labels" + (" and the dimension" if dim else "")
            + " are the ONLY text allowed besides what is printed on the product; spell them exactly as written, in a "
              "clean small sans-serif, never on top of the product. This overrides any 'no text' rule.")


def qc_facts(plan: dict) -> str:
    ap = plan.get("appearance") or {}
    t = [x.get("text", "") if isinstance(x, dict) else str(x) for x in ap.get("printed_text") or []]
    bits = [f"printed text: {', '.join(x for x in t if x)}" if t else "",
            f"logo: {(ap.get('logo') or {}).get('text', '')} at {(ap.get('logo') or {}).get('where', '')}" if (ap.get("logo") or {}).get("text") else "",
            f"item count: {(plan.get('identity') or {}).get('item_count')}",
            f"must keep: {_j(plan.get('must_keep'))}" if plan.get("must_keep") else "",
            _size_fact(plan)]
    return "; ".join(b for b in bits if b)
