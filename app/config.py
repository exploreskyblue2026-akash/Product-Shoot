"""All runtime configuration comes from environment variables (set them in Railway → Variables)."""
import os
from pathlib import Path

APP_VERSION = ("5.13.0 (Database on Google Drive: with DB_BACKUP_FOLDER_ID and GOOGLE_SERVICE_ACCOUNT_JSON set on Render, the "
               "SQLite database is downloaded from the shared drive on every start and uploaded back every 90s when it "
               "changed and on shutdown, so the tool runs fully on Render's free plan with no Neon and no disk. If the "
               "restore fails, uploads stay off so a good backup is never overwritten.)\n"
               "5.12.2 (Recover approved products from Drive: Admin -> Repositories -> 'Recover approved products from Drive' "
               "rebuilds every already-generated code as a Saved product with its four shots, from the Studio Backups folder "
               "or the Saved-output folder, without the old database. Database ready to run as a file on a Render disk.)\n"
               "5.12.1 (Already-generated codes are removed from the queue: rows whose code is already approved or pushed to "
               "Shopify (duplicates made before 5.12.0) are cleared automatically once a minute, and a new '↻ Refresh queue' "
               "button in Studio does it on demand and reloads the queue.)\n"
               "5.12.0 (Already generated codes never re-enter the queue: a code whose product is approved/saved or pushed to "
               "Shopify is skipped by every way into Studio (Library push, typed codes, shoot sheet) and reported as 'Already "
               "generated'; Regenerate on the product is the way to redo it. Typed codes in Studio pull ready codes from the "
               "Library's research. Explanatory text removed or shortened across all pages. Faster: the Studio refresh made one "
               "database query per shoot-sheet code (144+ per refresh) - now one; the Library page loads only the products it "
               "shows instead of the whole master sheet; responses are gzip-compressed; Studio polls every 4s and re-fetches the "
               "open product only when it changed.)\n"
               "5.11.6 (Hero rewritten: the exact real product in a setting that resonates with what it is (not an empty "
               "backdrop), the shoot's signature props reused from the other shots around it, soft diffused light only - no "
               "sharp shadows or harsh highlights - and the product itself never changed. Soft light is now also in every "
               "shot's prompt.)\n"
               "5.11.5 (OpenRouter-only mode: new Admin field 'Vision / QC model'. Set it to an OpenRouter model and every "
               "call that used the Google Gemini key directly - quality checks, product memory, titles, descriptions, style "
               "briefs - goes through OpenRouter instead.)\n"
               "5.11.4 (A model typed as 'google/gemini-3.1-flash-image' (OpenRouter style, no 'openrouter:' prefix) was sent "
               "to Google's own API, which answered 404 Not Found; slash names now go through OpenRouter automatically.)\n"
               "5.11.3 (A failed retry no longer stops the product: when the second try after a QC fail errors (e.g. the "
               "upgrade model's quota is used up - 429 RESOURCE_EXHAUSTED), the first image is kept for review and the run moves "
               "on to the next shot.)\n"
               "5.11.2 (Fixed 'IdleInTransactionSessionTimeout': the worker kept a database transaction open while waiting "
               "on slow AI calls (image generation, QC, analysis, copy), and Postgres killed the idle connection, stopping the "
               "product with an error. The transaction is now closed before every AI call, and if a connection still drops the "
               "product goes back in the queue automatically (up to 2 times) instead of erroring.)\n"
               "5.11.1 (Autopilot finishes one product at a time: hero -> QC -> shot 2 -> QC ... -> shot 4, never waiting "
               "for a hero approval; a shot that fails QC gets one second try with the QC's reasons written into the prompt, "
               "then moves on; the per-product cost floor allows that retry so all 4 always finish. Prompts tell the image "
               "model to copy the real product detail by detail. The analysis picks 2-3 signature props reused across all 4 "
               "shots (hero always has props, detail keeps one). Studio: a Regenerate 1/2/3/4 row under the images. Shopify: "
               "an explicit checkpoint - Add (fill empty fields) or Replace Shopify's info with the AI output.)\n"
               "5.11.0 (Brand props reach the hero: brand shot-card rules are now mandatory in the analysis (they override the "
               "generic 'at most 2-3 props' limit), the hero uses the brand's hero props or signature props, and saving a brand "
               "re-analyses that brand's products - before, cached plans made earlier were reused so brand edits never showed. "
               "Product copy from full research: the title and description are written during Library research from the "
               "analysis, brand website, our store and the master sheet (not just the short memory). Shopify review: the "
               "preview shows the approved images plus an editable title/description; your saved copy is what gets pushed, "
               "and 'Rewrite from research' redrafts it. 49/49 tests pass.)\n"
               "5.10.9 (No plan-approval friction: 'Shot plan needs approval in the Library' no longer blocks generation by "
               "default. Plan approval now defaults to Never (Admin can still choose Flagged/Always); the analysis's doubts "
               "are kept as notes. Existing installs are switched once, and products already parked for approval are "
               "released back into the queue automatically.)\n"
               "5.10.8 (Autopilot now always makes all requested shots: the 'stop if the hero fails QC' gate only applies "
               "to manual runs, so autopilot no longer halts after shot 1 waiting for a click. Failed-QC shots still land in "
               "review with the rest.)\n"
               "5.10.7 (The real 'No photo' cause: researched products HAD photos (the Inspector showed them) but every "
               "one was flagged 'too small (need 1500px+)' or 'blurry', and Studio's readiness check treated any flag as "
               "'no usable photo'. Quality flags are now advisory everywhere: a non-discarded, non-skipped photo is usable, "
               "the Library auto-accepts its best photo during research, its status shows 'ready' with a warning note, and "
               "rows already stuck as 'No photo' are re-queued automatically on the next worker tick. 48/48 tests pass.)\n"
               "5.10.6 (Found and closed the FOURTH door into Studio that bypassed the one research agent: "
               "'Load shoot sheet into queue' called load_items() with EVERY code in the shoot sheet unconditionally "
               "- so pressing it on a freshly-imported sheet, before the Library had fetched a single photo, filled "
               "Studio with a wall of bare 'No photo' rows for products nobody had researched yet. This was exactly "
               "the screenshot reported: MILAN codes sitting in Studio's queue with the Inspector saying 'No library "
               "photos (added directly to the queue)' - the Library never ran on them at all; Studio just displayed "
               "a placeholder, not a real analysis or a real image. Three other doors into Studio were already "
               "closed this session (the manual-push confirmation 5.10.0, the hidden auto_sync_queue 5.10.3, the "
               "'Or queue just these codes' box 5.10.4) - this was the one actually hit here. Fixed: load_shoot_sheet() "
               "now skips any code that has had literally zero photos fetched for it, leaving it in the Library's "
               "own queue to be picked up by the normal research flow; it only reaches Studio once the Library has "
               "actually looked at it. This check is deliberately narrower than full 'ready' status: a code whose "
               "research DID run - it has a photo on file, even one flagged too small/blurry and awaiting a "
               "person's 'Use anyway' - still goes to Studio as 'needs_photo', exactly as before; that judgement "
               "call belongs there, it isn't the bug. Added a regression test and fixed two existing tests that had "
               "encoded the old, buggy behaviour as expected. 48/48 tests pass.)\n"
               "5.10.5 (Found why the whole autopilot worker could go completely silent for 10+ minutes with "
               "nothing - not one product - finishing, including a fresh manual regenerate: every product is "
               "generated one at a time, serialized behind a single lock, by a single background worker thread. "
               "The Gemini SDK client was created with no timeout at all, so a single stalled network call (a "
               "dropped connection, a slow upstream reply, anything short of a clean error) could hang forever - "
               "and because that call runs inside the one worker holding the one lock, it didn't just fail one "
               "product, it silently froze every product behind it, including a product just sent to the front of "
               "the queue by Regenerate. There was nothing in the logs to say this was happening, because a hang "
               "isn't an error - it never reaches a line that prints or raises anything. Fixed: the Gemini client "
               "now has an explicit 120s timeout on every call, and OpenRouter's image/text calls were cut from a "
               "300s timeout down to 90s (still generous for a real generation, but short enough that a stuck call "
               "can no longer hold the whole queue hostage for 5 minutes before pipeline.py's own provider fallback "
               "gets a chance to run). Also added a one-line heartbeat log ('processing <code> (product <id>)') at "
               "the start of every product's run, so Render's logs now always show which product the worker is on - "
               "if it ever looks stuck again, the logs will say exactly where, instead of going quiet. 47/47 tests "
               "pass.)\n"
               "5.10.4 (A third door into Studio, closed: Studio's own 'Or queue just these codes' box pushed a "
               "typed code straight into Studio the instant it merely existed in the master sheet - no photos "
               "fetched, no analysis, zero research - landing as a bare 'No photo' row. There is meant to be ONE "
               "research agent (the Library) doing every product's photos, analysis, title and description, with "
               "Studio only ever generating from what it finished - this box skipped that agent entirely. A typed "
               "code that isn't actually ready now goes to the Library's own queue instead, to be picked up by the "
               "normal research flow, and reaches Studio only once it's genuinely ready - same as every other "
               "code. A code that's already ready still goes straight to Studio, unchanged.)\n"
               "5.10.3 (Found the real reason broken/unresearched products kept landing straight in the Studio "
               "queue as 'No photo' or 'Shot plan needs approval', despite push-to-Studio being manual (5.10.0): a "
               "second, completely separate auto-push - v2.auto_sync_queue() - was running on every worker tick, "
               "all along, with no setting anywhere in Admin to see or turn it off. It pushes a shoot-sheet code "
               "into Studio the moment it has merely A photo, which is a far looser bar than the Library's own "
               "'ready' state (full checklist/plan analysis passed, no review flag) - so a code could reach Studio "
               "before its research had even finished, well before anyone pressed 'Push ready codes to Studio'. "
               "Now off by default: the only things that reach Studio are what the Library marks 'ready' and what "
               "its manual push button actually sends - which is what 'push to Studio is manual' was always meant "
               "to mean.)\n"
               "5.10.2 (A product whose real photo file is gone AND was never mirrored to Drive - exactly the state "
               "of anything saved before 5.10.1's fix, or before a 'Saved output' Drive repository existed at all - "
               "used to crash generation outright: planner.make_plan() raises when it finds no restorable photo, "
               "and pipeline.process() let that exception go uncaught, so it fell all the way out to a bare 'error' "
               "badge with a confusing message ('No usable photos for this product') instead of the same clean "
               "'needs_photo' + Retry path every other missing-photo case already gets. Now caught and routed the "
               "same way, with a message that says what actually happened and that Retry (re-fetching from the "
               "store/website) is the fix - and, same as a plan-review block, reflected back in the Library's own "
               "queue row if it has one, not left stuck in Studio.)\n"
               "5.10.1 (The file-backup mirror to Google Drive - the thing meant to keep photos from being lost on "
               "a redeploy - had a caching bug that made it a dead letter for anyone setting it up after their "
               "first deploy: _folder() cached an EMPTY 'no backup folder configured yet' result exactly like a "
               "real one, for the life of the running process. So the very first photo saved, or the mirror-sweep "
               "thread's first tick, before a 'Saved output' Google Drive repository existed in Admin, locked the "
               "mirror 'off' in memory - adding that repository afterwards updated the database immediately, but "
               "the mirror kept answering from its stale cache (nothing backed up, nothing restorable) until the "
               "next restart, with no error and nothing anywhere saying a restart was needed. Now only a FOUND "
               "folder is cached; a not-yet-configured answer is retried on the next call, so adding the Drive "
               "repository takes effect immediately, same running process, no restart needed. Also: 'Test Google "
               "Drive' in Admin now reports the file-backup mirror's actual status (on/off, files mirrored so far, "
               "queued now) instead of only confirming the credential connects - that status was invisible before, "
               "which is exactly how the broken cache above went unnoticed.)\n"
               "5.10.0 (Studio showed the Library's internal product_id as a product's code instead of the exact "
               "code typed/pasted into the Library - so the two queues could display different text for the same "
               "product and there was no way to match a row in one to a row in the other by eye. Studio's code now "
               "always matches what was typed. Also: a shot-plan re-check that blocks generation ('Shot plan needs "
               "your approval in the Library') can fire on ANY run, including a regeneration of a product already "
               "generated once - but that code's Library-queue row, if it had already moved past 'review' (e.g. to "
               "'sent'), never changed and so never showed the Approve-plan button the error message points to, "
               "leaving the product stuck in Studio with no way to actually give that approval. The block now puts "
               "the row straight back into 'review' in the Library's own Researched table, whatever state it was "
               "last in. Push to Studio is confirmed manual by default (it already defaulted off); the button now "
               "shows which codes are ready and which are not - and why - before anything is sent, instead of only "
               "reporting a count afterwards.)\n"
               "5.9.1 (Self-healing for the one case that's a pure trade-off, not a judgement call: a product whose "
               "only photo(s) are below the minimum size. The Library now catches this itself, during research, "
               "instead of only finding out after a failed push to Studio: it forces one fresh re-check of the "
               "store and the brand website (in case a bigger version has since appeared), and if nothing bigger "
               "turns up, uses the best one anyway and carries on - no 'Use anyway' click needed for this case any "
               "more. A judgement-call flag (blurry, or anything the analysis itself raises) is deliberately left "
               "alone: it still needs you, via 'Use anyway' in the Studio Inspector (5.8.9), same as before.\n"
               "5.9.0 (Fixed the Library silently lying about a push to Studio: pressing 'Push ready codes to Studio' "
               "(or auto-send) always stamped a code 'In the Studio queue' the moment load_items() ran, even when "
               "Studio's own, stricter photo check immediately bounced that code back to 'needs_photo' or 'error' - "
               "so the Library showed a clean success badge for a code that was actually stuck, with nothing telling "
               "you where to go fix it. libqueue.send() now checks what Studio actually did with each code: a code "
               "that really made it through still shows 'In the Studio queue', but one that bounced now shows 'In "
               "Studio - stuck, needs your approval' with the real reason, and points you at the 'Use anyway' button "
               "in the Studio Inspector (5.8.9) instead of leaving you to guess.\n"
               "5.8.9 (Fixed a product showing photos in the Studio Inspector yet staying stuck as 'No photo' in the "
               "queue, with no way to fix it: every available photo for that code was below the minimum photo size "
               "(Admin's 'need 1500px+' setting), and the system was blocking it as not-ready with an error message "
               "that told you to 'press Use anyway' - but that button never existed anywhere in the app. Added it: "
               "the Studio Inspector now shows a 'Use anyway' button next to any flagged photo, and pressing it both "
               "marks that photo as approved despite the flag AND immediately re-syncs any Studio item that was "
               "stuck waiting on it, so it moves itself out of 'No photo' without you having to re-add the code.\n"
               "5.8.8 (Library queue: 'Retry' is now available on an already-sent ('In the Studio queue') code, not "
               "just on a failed one - an item queued before the previous 'no photo in Studio' fix shipped had no "
               "way to force a re-check, since every other row state had a Retry button except this one. Retrying a "
               "sent item is cheap: its photos and plan are already in hand, so it goes straight back to Studio with "
               "the now-corrected primary photo.\n"
               "5.8.7 (Fixed products reaching Studio marked 'no photo' despite the Library clearly showing photos "
               "found for them: Studio decides whether a product is ready to shoot by looking for the one Library "
               "photo flagged 'primary', but that flag can legitimately lag behind research that just finished - a "
               "product can have several real, usable photos in the Library with none of them currently flagged "
               "primary yet. v2.load_items() and auto_sync_queue() now re-derive the primary photo fresh right "
               "before checking readiness, instead of trusting whatever the flag happened to say at that moment - "
               "so a product with real photos in the Library is never pushed to Studio as photo-less again.\n"
               "5.8.6 (Brand page -> Shot cards: the Angle dropdown had no real 'let the analysis decide' option - "
               "'Same angle as the main real photo' was the default, and filling in ANY other field on a shot card "
               "(scene, background, props, extra instructions) silently pulled that 'same angle' choice along with "
               "it as a forced instruction, even for a brand page nobody had touched the Angle dropdown on. That "
               "overrode the per-product analysis's own camera-angle decision (worked out from the product's real "
               "physical form - how it naturally rests, stands or leans) with whatever angle the reference photo "
               "happened to be shot at. Added a real 'Let the per-product analysis decide (recommended)' option, "
               "now the true default - 'Same angle', 'Top-down flat lay' etc. are explicit overrides you choose "
               "only to force every product of that brand into one fixed angle regardless of shape. Existing brand "
               "pages with other shot-card fields already filled in (e.g. MILAN) are still sending the old forced "
               "'same angle' instruction until their Angle dropdown is switched to the new option and re-saved.\n"
               "5.8.5 (New Cost mode: 'GPT · Image 2.6 Sunburst/Flare, xhigh' - uses OpenAI's GPT Image 2.6 via "
               "OpenRouter instead of Gemini. As of the Artificial Analysis text-to-image arena (Nov 2026), GPT "
               "Image 2.6 Sunburst is the #1 ranked image model overall, well above our Gemini Pro tier - and at "
               "the 'xhigh' quality tier it costs about $0.094/image, noticeably LESS than Gemini Pro's "
               "~$0.134-0.20/image. Sunburst (tuned for prompt adherence/edit consistency) handles hero + detail; "
               "Flare (same price, faster/lower-latency) handles lifestyle + use-case. Needs the OpenRouter switch "
               "on in Admin - picking this Cost mode without it now falls back to Gemini Pro automatically instead "
               "of failing with a missing-key error partway through a run.\n"
               "5.8.4 (Fixed research/analysis failing with OpenRouter 402 'This request requires more credits, or "
               "fewer max_tokens' for Claude models even with a healthy balance: the request never set max_tokens "
               "at all, so OpenRouter pre-checked the balance against the model's entire max output window "
               "(65,536 tokens for Claude Sonnet 5.5) rather than what an analysis actually needs - a few hundred "
               "to a few thousand tokens. Rather than lowering the ceiling and risking a cut-off analysis, the "
               "cap is now a generous 32,000 for analysis/shot-plan calls (JSON) and 4,000 for short text replies "
               "(titles, descriptions) - both far above what a real response ever reaches, so nothing about the "
               "analysis itself is shortened, only the worst case OpenRouter has to check your balance against. "
               "If a response is ever genuinely cut off at that cap, it now fails loudly with a clear error "
               "instead of silently handing back broken JSON.\n"
               "5.8.3 (Two real root causes fixed for codes getting stuck with 'Another library job is still "
               "running' and the queue never visibly moving: (1) adding codes or pressing 'Run the agent' while "
               "any Library job was active used to be flatly refused - including the completely ordinary case of "
               "pasting one more code while a big batch was still being researched, which is exactly what the "
               "screenshot showed: codes sitting in the paste box, Input queue at 0, nothing happening. Requests "
               "are now queued instead of rejected - they run the moment the current job finishes, so nothing is "
               "ever silently dropped or bounced. (2) a single hung website fetch or AI call inside the per-code "
               "research step had no timeout at all, so it could block the entire queue - and the 'job running' "
               "flag that gates new submissions - indefinitely; credits kept burning on a call that would never "
               "come back. Each code's research now runs under a hard 2-4 minute watchdog: if it doesn't finish in "
               "time it's marked as timed-out and the queue moves on to the next code immediately instead of "
               "stalling for hours.\n"
               "5.8.2 (Library page layout: the Input queue and Researched table now sit side by side in two tall, "
               "independently-scrolling columns instead of being stacked full-width one under the other - so a "
               "batch of several dozen pasted codes is a scrollable list you can skim at a glance on the left, with "
               "the research results building up on the right as they come in, instead of a few rows showing before "
               "you have to scroll the whole page. 'Run the agent' now sits above both columns since it drives "
               "both.\n"
               "5.8.1: Found and fixed the real reason the Library queue looked stuck at the same count for hours "
               "while still burning credits: the continuous background worker was calling its own single-code-at-a-"
               "time step every few seconds REGARDLESS of whether 'Run the agent' already had a research job running "
               "in the background - so two independent processes were researching the first code in the queue at "
               "the same time, over and over, neither aware of the other. That is the 'several products researched "
               "at once' problem again, just reintroduced through a second door instead of the one closed last time. "
               "The background worker now stands down completely whenever a Library job (Run the agent, a Drive "
               "scan, a sheet sync) already owns the queue, so there is only ever one thing touching it. Library "
               "page layout: the 'Run the agent' button now only researches the Input queue - it no longer also "
               "auto-sends to Studio in the same click; a separate 'Push ready codes to Studio' button sits right "
               "on the Researched table so sending them is its own deliberate step, with the automatic-send "
               "checkbox still there for anyone who wants that done without clicking it.\n"
               "5.8.0: Library page rebuilt around one button: paste codes and press 'Run the agent' - it adds "
               "them and researches every one start to finish (find it, pull its photos, analyse it, write the shot "
               "plan, including telling each shot directly when an input photo can be used as-is or with a small "
               "edit instead of a fresh generation). The three separate buttons this used to take are gone. Codes "
               "you paste now show up at once in their own 'Input queue' list and disappear from it one by one, "
               "live, the moment the agent starts on each one - so a batch of 20 visibly counts down instead of "
               "just sitting there until the whole thing is done. Sources, presets (research/send automatically, "
               "check the store first, use brand websites) and the photo-filing stats are no longer tucked into "
               "collapsed sections - everything is visible on the page at once. A 'Clear the whole queue' button "
               "empties the list completely so it can be restarted from nothing, without touching the photos and "
               "research already filed in the Library. Generation: 'Max cost per product' is now a floor, not just "
               "a ceiling - it used to default to $0.30 regardless of Cost mode, so Premium/Max (Pro images at 2K) "
               "could hit that cap after the hero and one more shot and silently never make the rest; the agent "
               "now always raises its own working cap enough to finish the shots the Cost mode and shot count you "
               "picked actually call for, and the Admin field only matters if you want a lower cap than that. Also "
               "fixed: the 'Shots generated automatically' dropdown in Admin had its shot names wrong (labelled "
               "lifestyle as 'detail' and vice versa), and 'Hero waits for approval' - which decides whether shots "
               "2-4 start before a person approves the hero - had no setting in Admin to see or change at all.")
BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"          # dataset shipped in the repo
WEB_DIR = BASE_DIR / "web"            # approved UI


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


# --- core -------------------------------------------------------------
SECRET_KEY = env("SECRET_KEY", "dev-only-change-me")            # sessions + key encryption
DATABASE_URL = env("DATABASE_URL", f"sqlite:///{BASE_DIR / 'studio.db'}")
if DATABASE_URL.startswith("postgres://"):                         # Railway gives postgres://
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql+psycopg://", 1)
elif DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+psycopg://", 1)

STORAGE_DIR = Path(env("STORAGE_DIR", str(BASE_DIR / "storage")))  # Railway volume mount, e.g. /data
STORAGE_DIR.mkdir(parents=True, exist_ok=True)

OWNER_EMAIL = env("OWNER_EMAIL", "owner@example.com")
OWNER_PASSWORD = env("OWNER_PASSWORD", "change-me")

# --- AI ---------------------------------------------------------------
PROVIDER = env("AI_PROVIDER", "gemini")           # "gemini" or "mock" (offline testing)
GEMINI_API_KEY = env("GEMINI_API_KEY")
MODEL_VISION = env("MODEL_VISION", "gemini-3.8-flash")
MODEL_IMAGE_PRO = env("MODEL_IMAGE_PRO", "gemini-3-pro-image")
MODEL_IMAGE_FAST = env("MODEL_IMAGE_FAST", "gemini-nano-banana-2.1")
IMAGE_SIZE = env("IMAGE_SIZE", "2K")              # 1K | 2K | 4K
COST_IMAGE_PRO = float(env("COST_IMAGE_PRO", "0.134"))
COST_IMAGE_FAST = float(env("COST_IMAGE_FAST", "0.05"))
COST_VISION = float(env("COST_VISION", "0.002"))
COST_PLANNER = float(env("COST_PLANNER", "0.03"))      # analysis + 4 shot plans, best Pro model, once per product
MODEL_IMAGE_LITE = env("MODEL_IMAGE_LITE", "gemini-3.1-flash-lite-image")
COST_IMAGE_LITE = float(env("COST_IMAGE_LITE", "0.02"))
# GPT Image 2.6 (via OpenRouter): ranked the #1 text-to-image model on the Artificial Analysis arena as of Nov 2026,
# and at "high"/"xhigh" quality it costs LESS per image than our own Gemini Pro tier above - Sunburst is the variant
# tuned for prompt adherence/edit consistency (used for hero+detail, where matching the real product matters most),
# Flare is the faster/cheaper-latency sibling at the SAME per-image price (used for the two context shots).
MODEL_IMAGE_GPT_SUNBURST = env("MODEL_IMAGE_GPT_SUNBURST", "openrouter:openai/gpt-image-2.6-sunburst")
MODEL_IMAGE_GPT_FLARE = env("MODEL_IMAGE_GPT_FLARE", "openrouter:openai/gpt-image-2.6-flare")
# Estimated USD per image by model + size. Check Google's pricing page and override with COST_* variables.
SIZE_FACTOR = {"1K": 1.0, "2K": 1.5, "4K": 2.5}
COST_MODES = {
    # mode: (model for hero/detail, model for other shots, image size)
    "economy":  ("lite", "lite", "1K"),
    "standard": ("fast", "fast", "1K"),
    "premium":  ("pro", "fast", "2K"),
    "max":      ("pro", "pro", "2K"),
    # GPT Image 2.6 mode: "size" here drives the quality TIER sent to OpenRouter, not pixel resolution (OpenAI's
    # Images API has no resolution knob, it uses quality tiers instead - see QUIRKS in providers/openrouter.py) -
    # 1K->high ($0.053/image), 2K->xhigh ($0.094/image), 4K->max ($0.211/image). 2K/xhigh is the recommended
    # default: noticeably more detail than "high" without jumping to Max's price, and still cheaper than our own
    # Gemini Pro tier.
    "gpt":      ("gpt_sunburst", "gpt_flare", "2K"),
}


def mode_model(kind: str) -> str:
    return {"lite": MODEL_IMAGE_LITE, "fast": MODEL_IMAGE_FAST, "pro": MODEL_IMAGE_PRO,
             "gpt_sunburst": MODEL_IMAGE_GPT_SUNBURST, "gpt_flare": MODEL_IMAGE_GPT_FLARE}[kind]


def image_cost(model: str, size: str = "1K") -> float:
    """Pre-flight estimate only, used for the budget check before a call is made. The real per-call cost (what
    actually gets charged to the product) comes from OpenRouter's own usage figure once the image is back —
    see GeminiProvider.last_cost / pipeline.py — so this guess only needs to be in the right ballpark."""
    if str(model).startswith("openrouter:"):
        m = model.lower()
        if m.endswith(":free"):
            return 0.0
        if "gpt-image-2.5" in m or "gpt-image-2.6" in m:
            # Real per-image cost at 1024x1024 for Sunburst/Flare (both priced identically): size here is our own
            # size->quality mapping (see COST_MODES["gpt"] and QUIRKS in providers/openrouter.py), not pixel size.
            return {"1K": 0.053, "2K": 0.094, "4K": 0.211}.get(size, 0.053)
        if "gpt-image" in m:
            return {"1K": 0.04, "2K": 0.07, "4K": 0.17}.get(size, 0.04)
        return 0.075 if "max" in m else 0.02 if "klein" in m else 0.05
    m = model_name(model)
    base = COST_IMAGE_PRO if "pro" in m else COST_IMAGE_LITE if "lite" in m else COST_IMAGE_FAST
    return round(base * SIZE_FACTOR.get(size, 1.0), 4)

# --- Google Drive / Sheets (service account JSON pasted as one line) ----
GOOGLE_SERVICE_ACCOUNT_JSON = env("GOOGLE_SERVICE_ACCOUNT_JSON")
OUTPUT_DRIVE_FOLDER_ID = env("OUTPUT_DRIVE_FOLDER_ID")      # optional: copy saved shots to Drive

# --- Shopify ------------------------------------------------------------
SHOPIFY_STORE = env("SHOPIFY_STORE")              # your-store.myshopify.com
SHOPIFY_TOKEN = env("SHOPIFY_ADMIN_TOKEN")
SHOPIFY_API_VERSION = env("SHOPIFY_API_VERSION", "2025-07")

# --- worker -------------------------------------------------------------
RUN_WORKER = env("RUN_WORKER", "true").lower() == "true"   # run autopilot inside the web process
WORKER_INTERVAL = float(env("WORKER_INTERVAL", "3"))
WATCH_INTERVAL_MIN = int(env("WATCH_INTERVAL_MIN", "30"))

# Old model names that Google retired or restricted -> current replacements (applied automatically)
MODEL_ALIASES = {
    "gemini-2.5-flash": "gemini-3.8-flash", "gemini-2.0-flash": "gemini-3.8-flash",
    "gemini-3-pro-image-preview": "gemini-3-pro-image",
    "gemini-3.1-flash-image-preview": "gemini-nano-banana-2.1", "gemini-3.1-flash-image": "gemini-nano-banana-2.1",
    "gemini-2.5-flash-image": "gemini-nano-banana-2.1",
}


def model_name(name: str) -> str:
    n = (name or "").strip().removeprefix("models/")
    if n in MODEL_ALIASES:
        return MODEL_ALIASES[n]
    if n.startswith(("gemini-2.", "gemini-1.")):          # any retired 1.x / 2.x name, incl. -preview / -001 variants
        return "gemini-nano-banana-2.1" if "image" in n else "gemini-3.8-flash"
    return n


# ---- idle detection: when nobody uses the tool, background work stops touching the database, so the
# database (Neon) can go to sleep and does not burn its monthly compute quota.
import time as _time
LAST_ACTIVITY = {"t": _time.time()}
IDLE_AFTER = float(env("IDLE_AFTER", "900"))          # 15 minutes without a signed-in request = idle


def touch():
    LAST_ACTIVITY["t"] = _time.time()


def idle() -> bool:
    return _time.time() - LAST_ACTIVITY["t"] > IDLE_AFTER
