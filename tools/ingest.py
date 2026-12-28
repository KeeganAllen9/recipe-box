#!/usr/bin/env python3
"""Recipe Box ingest.

Put photos, scans, PDFs or text files in the drop folder (one file per recipe,
or a subfolder holding every page of one recipe), then run this. It also pulls
anything people sent through the site's Add page.

    python tools/ingest.py              read, check and publish everything in drop/ and the website inbox
    python tools/ingest.py --review     look over each recipe yourself (and the ones held in drop/_review)
    python tools/ingest.py --by Mom     "added by" for local files
    python tools/ingest.py --no-push    save locally only
    python tools/ingest.py --reindex    just rebuild recipes/index.json
    python tools/ingest.py --photo apple-crisp C:/path/pie.jpg    give a recipe a dish photo
    python tools/ingest.py --find-photos    crop dish photos for recipes that don't have one
    python tools/ingest.py --tags "holiday, family"   add tags to every new recipe this run
    python tools/ingest.py --list           list recipe ids
    python tools/ingest.py --edit apple-crisp       edit a published recipe and publish the change
    python tools/ingest.py --touch-up [IDS]  AI touch-up for photos that haven't had it
    python tools/ingest.py --no-ai          skip the AI photo touch-up this run
    python tools/ingest.py --url https://...   add a recipe from a web page (several links are fine)

Links also work by dropping them into drop/: drag a link from the browser into the folder (it makes a
.url shortcut), a .txt holding just the link, or a page saved with Ctrl+S (.html) for sites that block
scripts. Pages with structured recipe data (most recipe sites) are read from that; others from the
page text. The page's own photo becomes the dish photo.

Every recipe is read once, then checked by a separate proofreading prompt against the original. If the
check finds something wrong, it's read again with those problems pointed out and checked again. If it
still doesn't pass, it's held in drop/_review with notes instead of being published.

At review (--review), t changes tags. Type a new list ("pie, holiday") or changes ("+holiday -easy").

A photo of the finished dish can go in a recipe's subfolder as dish.jpg. Without one, the
model looks for a food photo on the recipe itself (magazine pages, printouts) and crops it.
The untouched source files are moved to originals/, named after the recipe.

Reading and checking run through Claude Code in headless mode (claude -p), on the Claude plan it is signed in
with. Settings: RECIPE_MODEL (default sonnet), RECIPE_CHECK_MODEL (default: same), RECIPE_CLAUDE (path to claude),
RECIPE_IMAGES (the desktop GPU gate, for photo touch-ups and new dish pictures), RECIPE_USAGE_CAP (default 0.70:
stop using Claude once the plan's 5-hour session is 70% used; long runs wait for the reset, the hourly run tries again
next hour).

    python tools/ingest.py --redo [IDS]   read published recipes again from their originals (no ids: all of them)
    python tools/ingest.py --make-pictures [IDS]   AI dish picture, checked by Claude (no ids: recipes without a photo)
"""
import argparse, base64, datetime, hashlib, html as htmllib, io, json, os, re, shutil, subprocess, sys, tempfile, time, unicodedata
from urllib.parse import urljoin, urlparse
from pathlib import Path

import requests
from PIL import Image, ImageFilter, ImageOps

try:
    import pillow_heif
    pillow_heif.register_heif_opener()
    HEIF = True
except ImportError:
    HEIF = False

ROOT = Path(__file__).resolve().parent.parent
DROP = ROOT / "drop"
RECIPES = ROOT / "recipes"
IMAGES = ROOT / "images"
ORIGINALS = ROOT / "originals"
REPO = "KeeganAllen9/recipe-box"
GH_USER = "KeeganAllen9"
IMAGE_SERVER = os.environ.get("RECIPE_IMAGES", "http://ihatewindows:11434").rstrip("/")  # the GPU gate on the desktop
CLAUDE = os.environ.get("RECIPE_CLAUDE") or shutil.which("claude") or str(Path.home() / ".local/bin/claude")
# how much the AI touch-up may change a photo (0-1). Above ~0.35 it starts changing the food itself.
AI_STRENGTH = float(os.environ.get("RECIPE_AI_STRENGTH", "0.25"))
MODEL = os.environ.get("RECIPE_MODEL", "sonnet")  # Haiku made real amount mistakes in testing (1/2 cup read as 1 1/2)
CHECK_MODEL = os.environ.get("RECIPE_CHECK_MODEL", MODEL)
OCR_CHECK = os.environ.get("RECIPE_OCR_CHECK", "0") == "1"  # the old OCR cross-check, built for the local 9b
USAGE = {"calls": 0, "cost_usd": 0.0, "five_hour": None, "resets_at": None}  # what Claude Code reports
# Leave the rest of the Claude plan's 5-hour session for Corn: stop calling Claude once it's this full (0-1).
USAGE_CAP = float(os.environ.get("RECIPE_USAGE_CAP", "0.70"))
WAIT_AT_CAP = True  # long runs wait for the session to reset; the hourly run (--quiet) stops and tries next hour

# Cloud run (see CLOUD_RUN.md). RECIPE_ASK=relay: instead of starting claude -p, each question is written to RELAY_DIR
# (pictures, prompt, schema) and the Claude session driving the run answers it with tools/relay.py.
ASK_MODE = os.environ.get("RECIPE_ASK", "claude")
RELAY_DIR = Path(os.environ.get("RECIPE_RELAY_DIR", tempfile.gettempdir())) / "recipe-relay"
RELAY_TIMEOUT = float(os.environ.get("RECIPE_RELAY_TIMEOUT", "1800"))
# Where dish pictures come from: gate (the desktop), gemini (Google's image API, needs GEMINI_API_KEY), none,
# or auto (the desktop if it answers, else Gemini if there's a key, else none).
IMAGE_BACKEND = os.environ.get("RECIPE_IMAGE_BACKEND", "auto")
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("RECIPE_GEMINI_MODEL", "gemini-2.5-flash-image")
MAX_PER_RUN = int(os.environ.get("RECIPE_MAX_PER_RUN", "0"))
# Who reads the recipes, for the hidden version info on each card. The cloud run sets RECIPE_READER to its model.
READER = os.environ.get("RECIPE_READER") or ("Claude, cloud session (relay)" if ASK_MODE == "relay" else f"Claude Code ({MODEL})")
# The site's tag list. The model picks only from these (plus tags people add on purpose, KEEP_TAGS), so the
# tag chips stay a short, useful list. Add a word here to allow it.
TAG_VOCAB = ["beef", "berries", "brown butter", "chicken", "chocolate", "cinnamon", "copycat", "curry",
             "dairy-free", "gluten-free", "holiday", "instant pot", "lemon", "make-ahead", "no-bake", "nuts", "oats",
             "one-pan", "orange", "pasta", "peanut butter", "poppy seed", "pork", "quick", "rice", "slow cooker",
             "stir-fry", "vegetarian", "yeast", "banana"]
TAG_MAX = 4  # 0: no limit. The cloud run uses this as its usage cap.


class UsageCapped(Exception):
    pass

IMG_EXT = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".gif", ".bmp", ".tif", ".tiff"}
TXT_EXT = {".txt", ".md"}
PDF_EXT = {".pdf"}
PAGE_EXT = {".html", ".htm"}  # saved web pages: kept as originals, read through page.txt
ALL_EXT = IMG_EXT | TXT_EXT | PDF_EXT | PAGE_EXT

CUISINES = ["American", "Southern", "Cajun", "Tex-Mex", "Mexican", "Italian", "French", "Spanish", "German",
            "British", "Greek", "Mediterranean", "Middle Eastern", "Indian", "Chinese", "Japanese", "Korean",
            "Thai", "Vietnamese", "Caribbean"]
# The site's type filter nests these (TYPE_GROUPS in app.js): Dessert covers Cake, Cheesecake, Pie, Cookie, Bar,
# Pastry and Candy; Main dish covers Pasta, Casserole, Soup, Stew, Chili and Sandwich; and so on.
TYPES = ["Cake", "Cheesecake", "Pie", "Cookie", "Bar", "Bread", "Muffin", "Pastry", "Dessert", "Candy", "Casserole",
         "Soup", "Stew", "Chili", "Salad", "Side", "Main dish", "Pasta", "Sandwich", "Breakfast", "Appetizer", "Dip",
         "Sauce", "Drink", "Snack"]
TYPE_ALIASES = {"main": "Main dish", "main course": "Main dish", "entree": "Main dish", "bake": "Casserole",
                "bars": "Bar", "cookies": "Cookie", "muffins": "Muffin"}

STR = {"type": "string"}
SCHEMA = {
    "type": "object",
    "properties": {
        "is_recipe": {"type": "boolean"},
        "title": STR, "description": STR, "cuisine": STR, "type": STR,
        "author": STR, "source": STR, "yield": STR,
        "prep_time": STR, "cook_time": STR, "total_time": STR, "oven": STR,
        "tags": {"type": "array", "items": STR},
        "ingredients": {"type": "array", "items": {"type": "object", "properties": {
            "section": STR,
            "items": {"type": "array", "items": {"type": "object", "properties": {
                "amount": STR, "unit": STR, "item": STR, "note": STR, "by_altitude": {"type": "array", "items": STR}},
                "required": ["amount", "unit", "item", "note", "by_altitude"]}}},
            "required": ["section", "items"]}},
        "instructions": {"type": "array", "items": {"type": "object", "properties": {
            "section": STR, "steps": {"type": "array", "items": STR}},
            "required": ["section", "steps"]}},
        "notes": {"type": "array", "items": STR},
        "altitude": STR, "altitudes": {"type": "array", "items": STR}, "altitude_oven": {"type": "array", "items": STR},
    },
    "required": ["is_recipe", "title", "description", "cuisine", "type", "author", "source", "yield",
                 "prep_time", "cook_time", "total_time", "oven", "tags", "ingredients", "instructions", "notes",
                 "altitude", "altitudes", "altitude_oven"],
}

PROMPT = f"""Transcribe this recipe into a standard recipe card as JSON. The input is one or more photos or scans
(all pages of the SAME recipe) and/or text.

Rules:
- Transcribe faithfully. Never invent ingredients, amounts, times, steps or notes. Only write what is actually
  printed or written on the recipe. If something isn't shown, use "" (or [] for lists). If the steps aren't
  visible, instructions is [], even though every recipe normally has steps. Don't fill gaps with typical steps.
- If handwriting is unclear, give your best reading. If a word is unreadable, write [?].
- title: the recipe's name in Title Case. If none is written, a short plain name for the dish.
- description: one short plain sentence saying what the dish is. No hype.
- cuisine: one of {", ".join(CUISINES)}, or another single cuisine name if clearly none fit.
  Use American for everyday US home cooking and baking unless something says otherwise.
- type: the closest one of {", ".join(TYPES)}.
- ingredients: every line that lists a food with an amount is an ingredient, even when there's no "Ingredients"
  heading. ingredients must never be empty if the recipe lists any food.
  Use sections only if the recipe does (like "Crust" and "Filling"), otherwise one section with section "".
  amount: as written, with numerals and simple fractions ("1 1/2", "2-3").
  unit: one of cup, tbsp, tsp, oz, lb, g, kg, ml, l, qt, pt, pinch, dash, clove, can, package, stick, slice, piece,
  box, jar, carton, bag, bottle, packet, bunch, sprig, head,
  or "" when the item is just counted ("2 eggs" is amount "2", unit "", item "eggs").
  item: the ingredient name in lowercase, except proper nouns (Brussels sprouts, Dijon, Shaoxing). note: prep or extra detail ("softened", "divided", "or to taste").
- instructions: sections only if the recipe has them. Each step is one or two clear sentences in imperative voice,
  in the original order. Split long paragraphs into separate steps. Keep temperatures, times and pan sizes exactly.
  Write shorthand out in plain words ("w/" is "with", "til" is "until", a bare "Bake 350" is "Bake at 350\u00b0F").
- oven: oven temperature with units like "350\u00b0F", or "".
- yield: servings or amount, like "Serves 6", "24 cookies", "One 9x13 pan".
- prep_time, cook_time, total_time: as written, like "20 min" or "1 hr 15 min".
- author: who the recipe is credited to on the page ("From the kitchen of Aunt May" gives "Aunt May"), else "".
- source: where it came from if shown (cookbook, magazine, website), else the medium, like "Handwritten card".
- tags: 1 to 3 tags, ONLY from this list, each one clearly true from reading the recipe: {', '.join(sorted(TAG_VOCAB))}.
  A main ingredient tag only if that food is a defining part of the dish (chocolate for chocolate chip cookies,
  not for a pinch of cocoa). berries: strawberries, blueberries, raspberries and the like. orange and lemon: the
  fruit, zest or juice is a main flavor. Method tags only when the steps say so (slow cooker, instant pot, no-bake,
  stir-fry; one-pan means everything cooks in one pot, skillet or sheet pan; make-ahead means the recipe says to
  chill, rest overnight or freeze ahead). quick: the recipe says 30 minutes or less in total. Diet tags only when
  printed on the page or the ingredient list proves it. holiday: the recipe names a holiday. Fewer is better: leave
  out a tag that only repeats the type (cookie, pie, bread) or cuisine.
- notes: tips, variations, storage or substitutions actually written on the recipe (boxed tips count), each a short
  sentence. The story or intro paragraph above a recipe isn't a note, except for a concrete cooking tip inside it.
  Never add your own tips, and never comment on the recipe itself. Nutrition facts and calorie counts are not
  notes. Usually this is [].
- References to something that isn't in the input (another page, menu, recipe or photo): drop the pointer but keep
  the information around it. "Serve with Madeira wine sauce (Menu 6)" is "Serve with Madeira wine sauce", and
  "homemade pesto (page 101)" is "homemade pesto". Never add a note saying something wasn't included. Keep a
  reference to something that is in the input ("recipe follows" when it does), and the recipe's own page in source.
- Before answering, go through the original line by line and make sure every ingredient line is in ingredients,
  including repeated items (salt in both the crust and the filling is two lines), optional parts and sub-recipes.
- altitude: if the whole recipe is written for one high altitude (it says high altitude, a place like Colorado or
  Denver, or "at 5,000 feet"), a short label of that, like "High altitude (Colorado)" or "5,000 ft". Else "".
- altitudes, altitude_oven, by_altitude: only when the recipe has a chart with different amounts or baking for
  different altitudes (columns like Sea Level, 3,000 feet, 5,000 feet). altitudes: the column headings in order,
  like ["Sea level", "3,000 ft", "5,000 ft", "7,000 ft", "10,000 ft"]. altitude_oven: one entry per column with the
  rack, temperature and time exactly as the chart gives them ("Rack in center; bake at 400\u00b0F for 20 to 22 minutes").
  Each ingredient's amount and unit are the first (sea level) column; by_altitude is that ingredient's cell in every
  column in order, as printed ("1/2 cup plus 2 tablespoons", "1"). Fill every column, repeating the value when it
  doesn't change. Put ingredients from a chart in ingredients like any other, with the chart's sections. Without a
  chart, altitudes, altitude_oven and every by_altitude are [].
- is_recipe: false only if the input clearly isn't a recipe."""


def git(*args, check=True):
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=check)


def s(v):
    return re.sub(r"\s+", " ", str(v or "")).strip()


def fit(im, size):
    im = im.copy()
    im.thumbnail((size, size))
    return im


def open_image(f):
    if f.suffix.lower() in (".heic", ".heif") and not HEIF:
        print(f"  Skipping {f.name}: HEIC photos need  pip install pillow-heif")
        return None
    try:
        return ImageOps.exif_transpose(Image.open(f)).convert("RGB")
    except Exception as e:
        print(f"  Couldn't open {f.name}: {e}")
        return None


def read_pdf(f):
    try:
        try:
            import pymupdf as fitz
        except ImportError:
            import fitz
        doc = fitz.open(f)
        text = "\n".join(p.get_text() for p in doc)
        pages = []
        for page in list(doc)[:6]:
            pix = page.get_pixmap(dpi=150)
            pages.append(Image.open(io.BytesIO(pix.tobytes("png"))).convert("RGB"))
        if len(text.strip()) > 200:  # a real text PDF, the text is more reliable than a render
            return [], [text], pages
        return pages, [], pages
    except ImportError:
        pass
    try:
        from pypdf import PdfReader
        text = "\n".join((p.extract_text() or "") for p in PdfReader(f).pages[:6])
        if text.strip():
            return [], [text], []
    except ImportError:
        pass
    print(f"  Can't read {f.name}: PDFs need  pip install pymupdf")
    return [], [], []


def load_inputs(files):
    """Returns (images for the model, texts, every page image, for finding a dish photo)."""
    imgs, texts, pages = [], [], []
    for f in files:
        ext = f.suffix.lower()
        if ext in IMG_EXT:
            im = open_image(f)
            if im:
                imgs.append(im)
                pages.append(im)
        elif ext in TXT_EXT:
            texts.append(f.read_text("utf-8", errors="replace"))
        elif ext in PDF_EXT:
            i, t, p = read_pdf(f)
            imgs += i
            texts += t
            pages += p
    return imgs, texts, pages


def is_dish(f):
    """A photo of the finished food, sent alongside the recipe (dish.jpg, or dish-... from the website)."""
    return f.stem.lower().startswith("dish") and f.suffix.lower() in IMG_EXT


def b64jpeg(im):
    buf = io.BytesIO()
    fit(im, 1536).save(buf, "JPEG", quality=90)
    return base64.b64encode(buf.getvalue()).decode()


def extract(imgs, texts, note, feedback=None):
    prompt = PROMPT
    if note:
        prompt += f"\n\nThe person who sent this added: {note}"
    if feedback:
        prompt += ("\n\nA checker compared an earlier attempt with the original and found these problems. "
                   "Fix them, and still only write what is actually on the original:\n- " + "\n- ".join(feedback))
    if texts:
        prompt += "\n\nRecipe text:\n" + "\n\n".join(texts)[:20000]
    return ask(prompt, imgs, SCHEMA)


CHECK_SCHEMA = {
    "type": "object",
    "properties": {k: {"type": "array", "items": STR} for k in (
        "missing_ingredients", "invented_ingredients", "wrong_amounts", "missing_steps", "invented_steps", "other_problems")}
    | {"verdict": {"type": "string", "enum": ["correct", "minor_issues", "wrong"]},
       "original_ingredient_lines": {"type": "array", "items": STR}},
    "required": ["original_ingredient_lines", "missing_ingredients", "invented_ingredients", "wrong_amounts", "missing_steps", "invented_steps",
                 "other_problems", "verdict"],
}
CHECK_PROMPT = """You are proofreading someone else's transcription of a recipe. The ORIGINAL is attached (image or text).
Compare the transcription against the original line by line, and report only real differences.

TRANSCRIPTION:
{card}
{hint}
First, original_ingredient_lines: copy every ingredient line from the ORIGINAL yourself, exactly as written, in order,
one per entry: every section, optional parts and sub-recipes, and repeated items each time they appear. Don't look
at the transcription while doing this. Leave out headings and anything that isn't an ingredient line.
Then compare:
- missing_ingredients: ingredients on the original that the transcription left out.
- invented_ingredients: ingredients in the transcription that are not on the original.
- wrong_amounts: amounts that don't match the original, as "item: original X, transcription Y".
- missing_steps: instructions on the original that the transcription left out entirely.
- invented_steps: steps that add actions, temperatures or times that are not on the original.
- other_problems: a wrong title, oven temperature, time or yield, or notes that are not on the original.
These are NOT problems: rewording, splitting a step into several, writing out abbreviations ("c." as cup,
"w/" as with, "350" as 350\u00b0F), standardizing units (tablespoon as tbsp), lowercase ingredient names, and
moving prep words like "chopped" into a note. Neither is leaving out a pointer to a page, menu, recipe or photo that
isn't part of the original ("(Menu 6)", "see page 101"), as long as the food or advice it was attached to is kept.
verdict: "correct" if nothing is wrong, "minor_issues" for small things only, "wrong" if anything is missing or invented."""
SERIOUS = ("missing_ingredients", "invented_ingredients", "wrong_amounts", "missing_steps", "invented_steps")


def card_text(r):
    lines = [f"Title: {r['title']}"]
    for k, label in (("yield", "Makes"), ("prep_time", "Prep"), ("cook_time", "Cook"), ("total_time", "Total"),
                     ("oven", "Oven")):
        if r.get(k):
            lines.append(f"{label}: {r[k]}")
    lines.append("Ingredients:")
    for sec in r["ingredients"]:
        if sec["section"]:
            lines.append(f"[{sec['section']}]")
        for i in sec["items"]:
            lines.append("- " + " ".join(x for x in (i["amount"], i["unit"], i["item"]) if x) + (f", {i['note']}" if i["note"] else "")
                         + (" [by altitude: " + " | ".join(i["by_altitude"]) + "]" if i.get("by_altitude") else ""))
    if r.get("altitude"):
        lines.insert(1, f"Altitude: {r['altitude']}")
    if r.get("altitudes"):
        lines.append("Altitude chart columns: " + " | ".join(r["altitudes"]))
        if r.get("altitude_oven"):
            lines.append("Oven by altitude: " + " | ".join(r["altitude_oven"]))
    lines.append("Instructions:")
    n = 0
    for sec in r["instructions"]:
        if sec["section"]:
            lines.append(f"[{sec['section']}]")
        for st in sec["steps"]:
            n += 1
            lines.append(f"{n}. {st}")
    if r["notes"]:
        lines += ["Notes:"] + [f"- {x}" for x in r["notes"]]
    return "\n".join(lines)


PANTRY = ["salt", "pepper", "sugar", "brown sugar", "butter", "flour", "vanilla", "egg", "oil", "milk", "baking soda",
          "baking powder", "cinnamon", "garlic", "onion", "honey", "lemon juice", "cornstarch", "nutmeg"]


def unlisted_in_steps(r):
    """Everyday ingredients the steps use that the ingredient list doesn't have: a hint for the checker."""
    items = " ".join(i["item"] + " " + i["note"] for sec in r["ingredients"] for i in sec["items"]).lower()
    steps = " ".join(st for sec in r["instructions"] for st in sec["steps"]).lower()
    out = []
    for w in PANTRY:
        if re.search(rf"\b{w}s?\b", steps) and not re.search(rf"\b{w}", items) and not any(w in o and w != o for o in out):
            if w == "salt" and re.search(r"salted water|pinch of salt|salt to taste|salt and pepper to taste", steps):
                continue
            out.append(w)
    return out


FRACS = {"\u00bd": " 1/2", "\u00bc": " 1/4", "\u00be": " 3/4", "\u2153": " 1/3", "\u2154": " 2/3", "\u215b": " 1/8",
         "\u215c": " 3/8", "\u215d": " 5/8", "\u215e": " 7/8"}


def lead_amount(t):
    """The amount a line starts with, normalised: '1 1/2', '1/8', '2-3'. '' if it starts with a word."""
    t = str(t or "")
    for k, v in FRACS.items():
        t = t.replace(k, v)
    t = t.replace("\u2013", "-").replace("\u2044", "/")
    t = re.sub(r"^(\s*\d+)\s+and\s+(\d+\s*/\s*\d+)", r"\1 \2", t)  # "1 and 1/4 cups"
    t = re.sub(r"^(\s*\d+)-(\d+/\d+)(?!\s*(?:-|to))", r"\1 \2", t)  # "1-1/2 cups" is 1 1/2, not a range
    m = re.match(r"\s*(\d+(?:\s*/\s*\d+)?(?:\s+\d+\s*/\s*\d+)?(?:\s*(?:-|to)\s*\d+(?:\s*/\s*\d+)?(?:\s+\d+/\d+)?)?)", t)
    if not m:
        return ""
    a = re.sub(r"\s*/\s*", "/", m.group(1))
    a = re.sub(r"\s*(?:-|to)\s*", "-", a)
    return re.sub(r"\s+", " ", a).strip()


def inventory_problems(r, lines):
    """Compare the checker's own copy of the original's ingredient lines with the card. Returns (missing, wrong)."""
    card = [(i, keywords(i["item"] + " " + i["note"]) or keywords(i["item"])) for sec in r["ingredients"] for i in sec["items"]]
    used, missing, wrong = set(), [], []
    for line in lines:
        lw = keywords(line)
        if not lw:
            continue
        best, bs = None, 0.0
        for k, (i, iw) in enumerate(card):
            if k in used or not iw:
                continue
            sc = len(lw & iw) / len(keywords(i["item"]) or iw)
            if sc > bs:
                best, bs = k, sc
        if best is None or bs < 0.5:
            missing.append(s(line))
            continue
        used.add(best)
        i = card[best][0]
        want, got = lead_amount(line), lead_amount(i["amount"])
        if want and got and want != got:
            wrong.append(f"{i['item']}: original '{s(line)}', card '{i['amount']} {i['unit']}'".strip())
    return missing, wrong


def check(r, imgs, texts):
    """Second, separate pass: the model proofreads the transcription against the original, and also copies out the
    original's ingredient lines itself, which are matched against the card here. Returns (ok, problems)."""
    unl = unlisted_in_steps(r)
    hint = (f"\nNote: the steps use {', '.join(unl)}, which the transcription's ingredient list doesn't have. Look for "
            "it on the original carefully (it may be listed twice, in different sections).\n") if unl else ""
    prompt = CHECK_PROMPT.format(card=card_text(r), hint=hint)
    if texts:
        prompt += "\n\nORIGINAL (text):\n" + "\n\n".join(texts)[:20000]
    try:
        d = ask(prompt, imgs, CHECK_SCHEMA, model=CHECK_MODEL)
    except UsageCapped:
        raise
    except Exception as e:
        return False, [f"the check itself failed ({e})"]
    lines = d.get("original_ingredient_lines") or []
    inv_missing, inv_wrong = inventory_problems(r, lines) if lines else ([], [])
    d = filter_check(d, r, texts)
    if d.get("wrong_amounts"):
        d["wrong_amounts"] = confirm_amounts(d["wrong_amounts"], r, imgs, texts)
    labels = {"missing_ingredients": "missing ingredient", "invented_ingredients": "ingredient not on the original",
              "wrong_amounts": "wrong amount", "missing_steps": "missing step", "invented_steps": "step not on the original",
              "other_problems": "other"}
    problems, serious = [], False
    for k, label in labels.items():
        for x in d.get(k) or []:
            if s(x):
                problems.append(f"{label}: {s(x)}")
                serious = serious or k in SERIOUS
    for x in inv_missing:
        problems.append(f"missing ingredient (in the checker's own read of the original): {x}")
        serious = True
    for x in inv_wrong:
        problems.append(f"amount differs from the checker's own read: {x}")
        serious = True
    if not r["ingredients"] or not r["instructions"]:
        problems.insert(0, "the ingredients or the steps came back empty")
        serious = True
    return not serious, problems


NOISE = set("""a an the of and or to for with into in on at as by from is are be it its this that your you about
cup cups tbsp tablespoon tablespoons tsp teaspoon teaspoons oz ounce ounces lb lbs pound pounds gram grams kg ml
pinch dash clove cloves can cans package packages stick sticks slice slices piece pieces small medium large
chopped minced sliced diced shredded grated fresh divided optional original transcription says lists missing""".split())


def keywords(t):
    return {w.rstrip("s") for w in re.findall(r"[a-z]+", str(t).lower()) if len(w) > 2 and w not in NOISE}


def covered(claim, pool, share=0.6):
    w = keywords(claim)
    return not w or len(w & pool) / len(w) >= share  # a claim with no real words in it ("cloves") isn't evidence of anything


FRACTIONS = {"\u00bd": "1/2", "\u2153": "1/3", "\u2154": "2/3", "\u00bc": "1/4", "\u00be": "3/4", "\u215b": "1/8"}


def amount_value(t):
    """Numbers in an amount, as one comparable value: "3\u00bd" and "3 1/2" both give 3.5."""
    t = str(t or "")
    for k, v in FRACTIONS.items():
        t = re.sub(rf"(\d){k}", rf"\1 {v}", t).replace(k, v)
    total = 0.0
    for m in re.finditer(r"(\d+)\s*/\s*(\d+)|(\d+(?:\.\d+)?)", t.split("-")[0].split(" to ")[0]):
        total += int(m.group(1)) / int(m.group(2)) if m.group(1) else float(m.group(3))
    return round(total, 3)


AMOUNT_SCHEMA = {"type": "object", "properties": {"found": {"type": "boolean"}, "amount_on_original": STR},
                 "required": ["found", "amount_on_original"]}


def confirm_amounts(claims, r, imgs, texts):
    """The proofreader sometimes misreads amounts itself (3\u00bd read as 3/2). Before an amount counts as
    wrong, ask one narrow question about just that ingredient and compare with the card."""
    items = [i for sec in r["ingredients"] for i in sec["items"]]
    kept = []
    for c in claims:
        words = keywords(c.split(":")[0])
        match = max(items, key=lambda i: len(words & keywords(i["item"])), default=None)
        if not match or not (words & keywords(match["item"])):
            kept.append(c)
            continue
        q = (f'On the ORIGINAL recipe attached, what amount is listed in the ingredient list for "{match["item"]}"? '
             "Copy the amount exactly as printed, with its unit (like \"3 1/2 cups\"). If the ingredient list gives no "
             "amount for it, amount_on_original is \"\". Only look at the ingredient list, not the steps.")
        if texts:
            q += "\n\nORIGINAL (text):\n" + "\n\n".join(texts)[:20000]
        try:
            a = ask(q, imgs, AMOUNT_SCHEMA)
        except Exception:
            kept.append(c)
            continue
        if amount_value(a.get("amount_on_original")) == amount_value(match["amount"]):
            continue  # the card was right
        kept.append(f"{match['item']}: original {s(a.get('amount_on_original')) or '(no amount)'}, card {match['amount'] or '(no amount)'}")
    return kept


def filter_check(d, r, texts):
    """The proofreader sometimes reports things that aren't real (an ingredient written as "lb" instead of
    "pound" called missing, or the yield called an invented ingredient). Drop claims the card itself disproves."""
    ing = set().union(*[keywords(f"{i['item']} {i['note']}") for sec in r["ingredients"] for i in sec["items"]] or [set()])
    steps = set().union(*[keywords(x) for sec in r["instructions"] for x in sec["steps"]] + [keywords(n) for n in r["notes"]] or [set()])
    orig = keywords(" ".join(texts)) if texts else None
    d = {k: ([c for c in v if keywords(c)] if isinstance(v, list) else v) for k, v in d.items()}
    out = dict(d)
    out["missing_ingredients"] = [c for c in d.get("missing_ingredients") or [] if not covered(c, ing)]
    out["invented_ingredients"] = [c for c in d.get("invented_ingredients") or []
                                   if covered(c, ing, 0.5) and not (orig and covered(c, orig, 0.8))]
    out["missing_steps"] = [c for c in d.get("missing_steps") or [] if not covered(c, steps, 0.5)
                            and not re.search(r"[?!]", c) and len(c.split()) <= 45]  # skip the story text above recipes
    out["invented_steps"] = [c for c in d.get("invented_steps") or []
                             if covered(c, steps, 0.5) and not (orig and covered(c, orig, 0.7))]
    wrong = []
    for c in d.get("wrong_amounts") or []:
        if not covered(c, ing, 0.3) or not keywords(c) & ing:
            continue  # about a time or the yield, not an ingredient
        nums = re.findall(r"\d+(?:[./]\d+)?", c)
        half = len(nums) // 2
        if not (nums and len(nums) % 2 == 0 and nums[:half] == nums[half:]):  # same numbers, only the units' spelling differs
            wrong.append(c)
    out["wrong_amounts"] = wrong
    return out


# ---------------------------------------------------------------- independent second reader (OCR)
_OCR = None


def ocr_lines(im):
    """Lines of text with their positions, from RapidOCR (a separate OCR engine, not the language model)."""
    global _OCR
    try:
        import numpy as np
        from rapidocr_onnxruntime import RapidOCR
    except ImportError:
        return None
    if _OCR is None:
        _OCR = RapidOCR()
    big = fit(im, max(3200, max(im.size)) if max(im.size) <= 5200 else 5200)
    res, _ = _OCR(np.asarray(big))
    lines = [{"text": t, "box": b, "image": big} for b, t, c in (res or [])]
    for ln in lines:
        ln["parts"] = [id(ln)]
    # an ingredient that wraps onto a second line ("1 teaspoon grapeseed or" / "canola oil") gets a joined copy too
    joined = []
    for a in lines:
        ax, ay = min(p[0] for p in a["box"]), max(p[1] for p in a["box"])
        ah = ay - min(p[1] for p in a["box"])
        for b in lines:
            bx, by = min(p[0] for p in b["box"]), min(p[1] for p in b["box"])
            if b is not a and abs(bx - ax) < 2.5 * ah and 0 <= by - ay < 0.9 * ah and not line_amount(b["text"]):
                box = a["box"] + b["box"]
                joined.append({"text": a["text"] + " " + b["text"], "box": box, "image": big, "joined": True, "parts": [id(a), id(b)]})
    # a column layout can leave the amount ("1", "1/2") as its own fragment left of "cup jasmine rice"
    frags = [f for f in lines if re.fullmatch(rf"[\s?\-\*???]*{QTY}\s*", ocr_fix(f["text"]))]
    for a in lines:
        if line_amount(a["text"]) or a in frags:
            continue
        ax0 = min(p[0] for p in a["box"])
        ay0, ay1 = min(p[1] for p in a["box"]), max(p[1] for p in a["box"])
        ah = max(1, ay1 - ay0)
        for f in frags:
            fx1 = max(p[0] for p in f["box"])
            fy = (min(p[1] for p in f["box"]) + max(p[1] for p in f["box"])) / 2
            if abs(fy - (ay0 + ay1) / 2) < 0.45 * ah and -0.5 * ah <= ax0 - fx1 < 5 * ah:
                joined.append({"text": f["text"].strip() + " " + a["text"], "box": f["box"] + a["box"], "image": big,
                               "joined": True, "parts": [id(a), id(f)]})
                break
    return lines + joined


_ALT = {}


def ocr_text(im):
    """Plain OCR of an image, for re-reading a crop."""
    global _OCR
    try:
        import numpy as np
        from rapidocr_onnxruntime import RapidOCR
    except ImportError:
        return ""
    if _OCR is None:
        _OCR = RapidOCR()
    res, _ = _OCR(np.asarray(im.convert("RGB")))
    return " ".join(t for b, t, c in (res or []))


def crop_line(ln, scale_to=120, left=1):
    xs = [p[0] for p in ln["box"]]
    ys = [p[1] for p in ln["box"]]
    h = max(1, max(ys) - min(ys))
    im = ln["image"]
    crop = im.crop((max(0, min(xs) - left * h), max(0, min(ys) - 0.4 * h), min(im.width, max(xs) + h), min(im.height, max(ys) + 0.4 * h)))
    if crop.height < scale_to:
        crop = crop.resize((int(crop.width * scale_to / crop.height), scale_to), Image.LANCZOS)
    return crop


def alt_lines(im):
    """More OCR passes for lines the first one missed: a sharpened grayscale copy, then the page cut into
    overlapping strips and enlarged, so small print gets more pixels."""
    if id(im) not in _ALT:
        g2 = ImageOps.autocontrast(im.convert("L"), cutoff=2).filter(ImageFilter.SHARPEN).convert("RGB")
        out = ocr_lines(g2) or []
        big = fit(im, 3200)
        n = 4
        step = big.height / n
        for k in range(n):
            top, bottom = int(max(0, k * step - 0.15 * step)), int(min(big.height, (k + 1) * step + 0.15 * step))
            strip = big.crop((0, top, big.width, bottom))
            strip = strip.resize((int(strip.width * 1.6), int(strip.height * 1.6)), Image.LANCZOS)
            got = ocr_lines(strip) or []
            out += [ln for ln in got if not ln.get("joined")]
        _ALT[id(im)] = out
    return _ALT[id(im)]


def ocr_fix(t):
    """Common OCR slips in numbers: 4oo -> 400, V2 or /2 -> 1/2, a lone I or l -> 1, 11/2 -> 1 1/2."""
    t = re.sub(r"(\d)[Vv]([2348])(?!\d)", r"\1 1/\2", t)
    # "1½ teaspoons" read as "112 teaspoons": three-digit spoon or cup amounts don't happen
    t = re.sub(r"(?<!\d)(\d)(12|14|34|13|23)(?=\s*(?:t\.|T\.|tsp|tbsp|teaspoon|tablespoon|cup|c\.))",
               lambda m: f"{m.group(1)} {m.group(2)[0]}/{m.group(2)[1]}", t)
    t = re.sub(r"(?<![A-Za-z0-9])[Vv]([2348])(?!\d)", r"1/\1", t)
    t = re.sub(r"(?<![\w/])/([2348])(?!\d)", r"1/\1", t)
    t = re.sub(r"(?<=\d)[oO]{1,2}(?![A-Za-z])", lambda m: "0" * len(m.group(0)), t)
    t = re.sub(r"(^|\s)[Il](?=\s)", r"\g<1>1", t)
    t = re.sub(r"(?<!\d)(\d)(\d)/(\d)(?!\d)", lambda m: f"{m.group(1)} {m.group(2)}/{m.group(3)}" if int(m.group(2)) < int(m.group(3)) else m.group(0), t)
    for k, v in FRACTIONS.items():
        t = re.sub(rf"(\d){k}", rf"\1 {v}", t).replace(k, v)
    # improper fractions don't happen in recipes: "2/2" or "3/2" is how OCR reads 2½ or 3½
    t = re.sub(r"(?<![\d/])(\d)\s*/\s*([2348])(?![\d/])", lambda m: f"{m.group(1)} 1/{m.group(2)}" if int(m.group(1)) >= int(m.group(2)) else m.group(0), t)
    return t


def despace(t):
    return re.sub(r"[^a-z0-9]", "", t.lower())


def amount_parts(t):
    """'2 3/4' -> (2.75,), '6 to 8' -> (6.0, 8.0), '1 (28 oz)' -> (1.0,)."""
    t = re.sub(r"\(.*?\)", " ", ocr_fix(str(t or ""))).lower()
    out = []
    for p in re.split(r"\s*(?:-|–|\bto\b|(?<=\d)to(?=\d)|\bor\b)\s*", t):
        v = 0.0
        for m in re.finditer(r"(\d+)\s*/\s*(\d+)|(\d+(?:\.\d+)?)", p):
            v += int(m.group(1)) / int(m.group(2)) if m.group(1) and int(m.group(2)) else float(m.group(3) or 0)
        if v:
            out.append(round(v, 3))
    return tuple(out)


def numbers_in(text):
    t = re.sub(r"(\d+)\s+(\d+/\d+)", r"\1+\2", ocr_fix(str(text)))
    out = set()
    for tok in re.findall(r"\d+\+\d+/\d+|\d+/\d+|\d+(?:\.\d+)?", t):
        if "+" in tok:
            a, b = tok.split("+")
            n, d = b.split("/")
            out.add(round(int(a) + int(n) / max(1, int(d)), 3))
        elif "/" in tok:
            n, d = tok.split("/")
            out.add(round(int(n) / max(1, int(d)), 3))
        else:
            out.add(round(float(tok), 3))
    return out


QTY = r"(?:\d+\s+\d+\s*/\s*\d+|\d+\s*/\s*\d+|\d+(?:\.\d+)?(?:\s*(?:-|–|to)\s*\d+(?:\s*/\s*\d+)?)?)"
UNIT_WORDS = (r"c\.|cups?|tbsps?\.?|tablespoons?|tsps?\.?|teaspoons?|t\.|T\.|lbs?\.?|pounds?|oz\.?|ounces?|cans?|cloves?|"
              r"g|grams?|kg|ml|l|qts?|quarts?|pints?|pinch|dash|sticks?|packages?|slices?|pieces?")


STEP_START = re.compile(r"^\s*\d{1,2}\s*[.)]\s+[A-Za-z]|^\s*\d{1,2}\s{2,}[A-Z]")


def line_amount(text):
    if STEP_START.match(text):  # "3. Top with garlic" is a numbered step, not an amount
        return ""
    m = re.match(rf"^[\s•\-\*·□▢o]*({QTY})", ocr_fix(text))
    return m.group(1) if m else ""


def item_words(item):
    return [w for w in re.findall(r"[a-z]+", item.lower()) if len(w) > 2 and w not in NOISE] or re.findall(r"[a-z]+", item.lower())


def word_in(w, text):
    """w appears in text as a word start (so "salt" doesn't match "unsalted"), allowing small OCR typos."""
    low = text.lower()
    w = w.rstrip("s")
    if re.search(rf"(?<![a-z]){re.escape(w)}", low):
        return True
    if (" " not in low.strip() or len(w) >= 6) and w in despace(low):  # OCR ran the words together
        return True
    import difflib
    return any(difflib.SequenceMatcher(None, w, x.rstrip("s")).ratio() >= 0.84 for x in re.findall(r"[a-z]{4,}", low)) if len(w) >= 5 else False


def line_score(item, ln):
    words = item_words(item)
    t = ln["text"]
    if STEP_START.match(t) or len(t) > 110:
        return 0.0
    sc = sum(1 for w in words if word_in(w, t)) / max(1, len(words))
    if sc and line_amount(t):
        sc += 0.3
    if len(t) > 60:
        sc -= 0.2
    # a sentence from the method ("to thicken. Add sugar; beat until soft peaks") isn't the ingredient's own line
    if ";" in t or re.search(r"\b(?!(?:tsp|tbsp|oz|lb|pkg|pt|qt|tbl)\b)[a-z]{4,}[.;]\s+[A-Z]", t) or len(t.split()) > 12:
        sc -= 0.5
    return sc


def match_lines(items, lines):
    """Pair each ingredient with its own line on the original (best matches first). A physical line backs at most
    one ingredient, so two card lines can't both lean on the same printed line."""
    def sc(i, ln):
        v = line_score(i["item"], ln)
        if v <= 0:
            return v
        if agrees(i, ln["text"]):
            v += 0.5
        if ln.get("joined"):
            v -= 0.15
        return v
    pairs = sorted(((sc(i, ln), k, n) for k, i in enumerate(items) for n, ln in enumerate(lines)), reverse=True)
    got, taken, spans = {}, set(), set()
    for v, k, n in pairs:
        if v < 0.6:
            break
        if k in got:
            continue
        parts = lines[n].get("parts") or [id(lines[n])]
        own = own_reading(items[k], lines[n]["text"])  # an amount written right before this item's own name
        if own is not None and own[0] not in spans:
            got[k] = lines[n]
            spans.add(own[0])
            taken |= set(parts)
        elif not taken & set(parts):
            got[k] = lines[n]
            taken |= set(parts)
    return got


def own_reading(i, text):
    """Where in the line the card's amount sits right before this item's name ((line, position), amount), or None."""
    t = ocr_fix(text)
    w = item_words(i["item"])[:1]
    card, cu = amount_parts(i["amount"]), unit_of(i["unit"]) or i["unit"]
    if not w or not card:
        return None
    for m in re.finditer(rf"({QTY})\s*(?:\([^)]*\)\s*)?((?:{UNIT_WORDS})(?:(?<=\.)|(?![a-z])))?\s*(?:of\s+)?", t):
        u = m.group(2) or ""
        u = unit_of(u) or unit_of(u.rstrip(".")) or u.lower().rstrip(".")
        if amount_parts(m.group(1)) == card and (not u or not cu or u == cu) and names_next(w[0], t[m.end():]):
            return ((t, m.start()), card)
    return None


def names_next(w, after):
    """The item's word comes right after an amount: within its first three words, before the next number."""
    after = re.split(r"\d", after, maxsplit=1)[0]
    words = re.findall(r"[A-Za-z][A-Za-z\-]*", after)[:3]
    return any(word_in(w, x) for x in words) or (len(w) >= 6 and w in despace(after))


def readings(item, text):
    """Every (amount, unit) pair written in a line: the one at its start, and any sitting right before the
    item's name ("For rolling: 2 T. sugar + 2 t. cinnamon")."""
    t = ocr_fix(text)
    out = set()
    w = item_words(item)[0] if item_words(item) else ""
    for m in re.finditer(rf"({QTY})\s*(?:\([^)]*\)\s*)?((?:{UNIT_WORDS})(?:(?<=\.)|(?![a-z])))?\s*(?:of\s+)?", t):
        at_start = m.start() == len(t) - len(t.lstrip(" •-*·□▢")) and not STEP_START.match(t)
        if at_start or (w and names_next(w, t[m.end():])):
            u = m.group(2) or ""
            out.add((amount_parts(m.group(1)), unit_of(u) or unit_of(u.rstrip(".")) or u.lower().rstrip(".")))
    return out


def agrees(i, text):
    """The card's amount and unit match something written in this line."""
    card, cu = amount_parts(i["amount"]), unit_of(i["unit"]) or i["unit"]
    for amt, u in readings(i["item"], text):
        if amt == card and (not u or not cu or u == cu or u.rstrip("s") == cu):
            return True
    if not card:  # no amount on the card: fine as long as no amount is written right before this item
        w = item_words(i["item"])[:1]
        return not any(names_next(w[0], ocr_fix(text)[m.end():]) for m in re.finditer(QTY, ocr_fix(text))) if w else True
    return False


def amounts_before(item, text):
    return {a for a, u in readings(item, text)}


ZOOM_SCHEMA = {"type": "object", "properties": {"text": STR}, "required": ["text"]}
YESNO_SCHEMA = {"type": "object", "properties": {"answer": {"type": "boolean"}}, "required": ["answer"]}


def zoom_read(ln):
    """Have the model re-read one line, cropped out and enlarged."""
    if not ln.get("box"):
        return None
    crop = crop_line(ln, 90, left=6)
    try:
        t = s(ask("This is one line cut out of a recipe. Copy exactly what it says, every number and fraction "
                  "included (write fractions like 1/2 and 1 1/2, as plain text).", [crop], ZOOM_SCHEMA).get("text"))
        return re.sub(r"(\d)?\s*\\d?frac\{(\d+)\}\{(\d+)\}", lambda m: (m.group(1) + " " if m.group(1) else "") + f"{m.group(2)}/{m.group(3)}", t)
    except Exception:
        return None


NOTE_SCHEMA = {"type": "object", "properties": {"keep": {"type": "array", "items": {"type": "integer"}}}, "required": ["keep"]}

DIET_EVIDENCE = {"gluten-free": r"gluten[\s-]*free|\bGF\b", "dairy-free": r"dairy[\s-]*free|\bDF\b",
                 "vegan": r"\bvegan\b|\bVG\b", "vegetarian": r"\bvegetarian\b"}


def digits_of(x):
    import unicodedata
    return re.sub(r"\D", "", unicodedata.normalize("NFKD", x or ""))


def is_subseq(a, b):
    it = iter(b)
    return all(c in it for c in a)


def crosscheck(r, imgs, texts, log=print):
    """Back every number and claim on the card with an independent reading of the original (OCR for photos, the
    text itself for text). Fixes what it can prove and returns problems for anything it can't."""
    lines = []
    for im in imgs:
        got = ocr_lines(im)
        if got is None:
            return ["the OCR engine isn't installed, so nothing could be double-checked (pip install rapidocr_onnxruntime)"]
        lines += got
    for t in texts:
        lines += [{"text": x} for x in t.splitlines() if x.strip()]
    if imgs and len(lines) < 4:
        return ["the original is too hard to read to double-check it"]
    src = "\n".join(ocr_fix(ln["text"]) for ln in lines)
    src_d = despace(src)
    src_nums = numbers_in(src)
    problems = []

    # times only when the recipe labels them; oven temperature must be printed
    labels = {"prep_time": r"(?i:\b(prep|active|hands[- ]?on)\s*(time)?\s*[:|]\s*\d)|(?i:\bprep\s*time)|(PREP|ACTIVE)\s*(TIME)?\s*\d",
              "cook_time": r"(?i:\b(cook|bake|baking|roast)(ing)?\s*(time)?\s*[:|]\s*\d)|(?i:\b(cook|bake|baking)\s*time)|(COOK|BAKE)\s*(TIME)?\s*\d",
              "total_time": r"(?i:\btotal\s*(time)?\s*[:|]\s*\d)|(?i:\btotal\s*time|ready\s*in)|TOTAL\s*(TIME)?\s*\d"}
    for k, pat in labels.items():
        if r.get(k):
            if not re.search(pat, src):
                log(f"  Removed {k.replace('_', ' ')} '{r[k]}' (the recipe doesn't state it).")
                r[k] = ""
            elif not numbers_in(r[k]) <= src_nums:
                problems.append(f"{k.replace('_', ' ')} '{r[k]}' doesn't match the original")
    card_nums = numbers_in(r.get("oven", "")) | numbers_in(" ".join(x for sec in r["instructions"] for x in sec["steps"]))
    if imgs and not card_nums <= src_nums | {1.0}:
        for im in imgs:
            src += "\n" + "\n".join(ocr_fix(ln["text"]) for ln in alt_lines(im))
        src_nums = numbers_in(src)
    if r.get("oven") and not (numbers_in(r["oven"]) & src_nums):
        problems.append(f"oven temperature '{r['oven']}' isn't on the original")

    # diet tags only when the recipe says so
    for t in list(r["tags"]):
        if t in DIET_EVIDENCE and not re.search(DIET_EVIDENCE[t], src, re.I):
            yes = False
            if imgs:
                try:
                    yes = ask(f"Does this recipe page explicitly label the recipe {t}, in words or with a badge or icon "
                              f"(like {'GF' if t == 'gluten-free' else 'DF' if t == 'dairy-free' else 'V'})? Only say yes if it is printed on the page.",
                              imgs, YESNO_SCHEMA).get("answer") is True
                except Exception:
                    pass
            if not yes:
                r["tags"].remove(t)

    # every ingredient amount backed by the independent reading, or by a close-up re-read
    items = [i for sec in r["ingredients"] for i in sec["items"]]
    matched = match_lines(items, lines)
    used = {id(ln) for ln in matched.values()}
    for k, i in enumerate(items):
        ln = matched.get(k)
        if ln is None and imgs:
            for im in imgs:
                ln = match_lines([i], alt_lines(im)).get(0)
                if ln:
                    break
        card = amount_parts(i["amount"])
        if ln is None:
            if card or not all(word_in(w, src) for w in item_words(i["item"])[:2]):
                what = "couldn't find '" + " ".join(x for x in (i["amount"], i["unit"], i["item"]) if x) + "' on the original to check it"
                if imgs:  # a photo the OCR can't fully read: note it, the proofreader and close-ups still stand
                    log(f"  Not confirmed by OCR (kept): {what}")
                else:
                    problems.append(what)
            continue
        used |= set(ln.get("parts") or [id(ln)])
        if agrees(i, ln["text"]):
            continue
        rereads = [ocr_text(crop_line(ln, h)) for h in (120, 220)] if ln.get("box") else []
        if ln.get("box"):
            rereads.append(ocr_text(ImageOps.autocontrast(crop_line(ln, 160).convert("L"), cutoff=2)))
            rereads.append(ocr_text(crop_line(ln, 220).convert("L").point(lambda v: 0 if v < 140 else 255)))
            rereads.append(ocr_text(crop_line(ln, 160, left=8)))  # wider to the left, in case the amount sits apart
        if any(agrees(i, x) for x in rereads if x):
            continue  # the OCR engine reads the card's number once the line is enlarged
        z = zoom_read(ln)
        ocr_vals = {a for x in [ln["text"]] + rereads for a in amounts_before(i["item"], x) if a}
        zoom = amount_parts(line_amount(z)) if z else ()
        if zoom and zoom in ocr_vals and z and readings(i["item"], z) and all(word_in(w, z) for w in item_words(i["item"])[:1]):
            log(f"  Fixed the amount for {i['item']}: '{i['amount']}' -> '{line_amount(z)}' (OCR and a close-up agree).")
            i["amount"] = line_amount(z)
            continue
        if z and amount_parts(line_amount(z)) == card and agrees(i, z) and all(word_in(w, z) for w in item_words(i["item"])[:1]):
            # the close-up read matches the card; accept when the OCR only dropped or garbled the same digits
            zd = digits_of(line_amount(z))
            if all(is_subseq(digits_of(line_amount(x)), zd) for x in [ln["text"]] + rereads if x):
                continue
        if not ocr_vals and (not zoom or zoom == card):
            # the OCR saw no amount at all and the close-up doesn't contradict the card: not a mismatch, just unconfirmed
            log(f"  Not confirmed by OCR (kept): amount for {i['item']} '{i['amount']} {i['unit']}'")
            continue
        problems.append(f"amount for {i['item']}: card '{i['amount']} {i['unit']}', OCR '{line_amount(ln['text'])}' "
                        f"(line '{ln['text'][:50]}'), close-up '{(z or '')[:40]}'")

    # lines that look like ingredients but aren't on the card
    for ln in lines:
        if ln.get("joined") or set(ln.get("parts") or [id(ln)]) & used:
            continue
        t = ocr_fix(ln["text"]).strip()
        if re.match(rf"^[\s•\-\*·□▢]*{QTY}\s*(?:{UNIT_WORDS})\b\s*[A-Za-z]", t) and len(t) < 70 and not re.match(r"^\d+\.\s", t):
            words = [w for w in re.findall(r"[a-z]{3,}", t.lower()) if w not in NOISE]
            card_words = despace(" ".join(i["item"] + " " + i["note"] for sec in r["ingredients"] for i in sec["items"]))
            card_text_all = " ".join(i["item"] + " " + i["note"] for sec in r["ingredients"] for i in sec["items"])
            if words and sum(1 for w in words if w.rstrip("s") in card_words or word_in(w, card_text_all)) / len(words) < 0.5:
                problems.append(f"possible missing ingredient: '{t}'")

    # numbers in the steps must be on the original
    card_amounts = {n for sec in r["ingredients"] for i in sec["items"] for n in numbers_in(i["amount"])}
    step_nums = numbers_in(" ".join(x for sec in r["instructions"] for x in sec["steps"]))
    odd = step_nums - src_nums - card_amounts - {1.0}
    if odd:
        problems.append(f"numbers in the steps that aren't on the original: {sorted(odd)}")

    # practical tips hidden in the intro story: kept only if they're on the original word for word
    if imgs or texts:
        try:
            tips = ask("Look only at the introduction or story text of this recipe (not the ingredients, steps or tip boxes). "
                       "Copy, word for word, any sentence in it that gives a practical cooking tip (how to prep, cook, store "
                       "or substitute). If there are none, return an empty list.\n\n" + ("\n\n".join(texts)[:20000] if texts else ""),
                       imgs, {"type": "object", "properties": {"tips": {"type": "array", "items": STR}}, "required": ["tips"]}).get("tips") or []
        except Exception:
            tips = []
        for tip in tips:
            w = keywords(tip)
            on_page = len(w) >= 4 and sum(1 for x in w if x in src_d) >= 0.85 * len(w)
            new = len(w & keywords(" ".join(r["notes"]))) < 0.5 * max(1, len(w))
            step = any(len(w & keywords(x)) >= 0.5 * len(w) for sec in r["instructions"] for x in sec["steps"])
            if on_page and new and not step and not re.search(r"\b(i|my|we|our|you'll love|scroll|recipe card|comment)\b", tip, re.I):
                r["notes"].append(s(tip))
                log(f"  Added a tip from the intro: {s(tip)[:70]}")

    # notes: written on the recipe, and practical (not the story, a description or a photo caption)
    r["notes"] = [n for n in r["notes"] if len([w for w in keywords(n) if w in src_d]) >= 0.6 * max(1, len(keywords(n)))]
    if r["notes"]:
        try:
            keep = ask("Which of these lines from a recipe are practical cooking notes: tips, variations, substitutions "
                       "(including what not to substitute), storage or make-ahead advice? Story, opinions, descriptions of "
                       "the dish and photo captions are not. "
                       "Return the numbers to keep.\n" + "\n".join(f"{k}. {n}" for k, n in enumerate(r["notes"], 1)),
                       [], NOTE_SCHEMA).get("keep") or []
            r["notes"] = [n for k, n in enumerate(r["notes"], 1) if k in keep]
        except Exception:
            pass
    # every tip or note box on the original has to be on the card
    note_text = " ".join(r["notes"])
    real = [ln for ln in lines if not ln.get("joined")]
    plain = [ocr_fix(ln["text"]) for ln in real]

    def below(k):
        """The lines under heading k, in its own column (or simply the next lines for plain text)."""
        h = real[k]
        if not h.get("box"):
            return plain[k + 1:k + 7]
        hx, hy = min(p[0] for p in h["box"]), max(p[1] for p in h["box"])
        lh = hy - min(p[1] for p in h["box"])
        col = [(min(p[1] for p in ln["box"]), n) for n, ln in enumerate(real) if n != k and ln.get("box")
               and abs(min(p[0] for p in ln["box"]) - hx) < 3 * lh and 0 <= min(p[1] for p in ln["box"]) - hy < 12 * lh
               and ln["image"] is h["image"]]
        return [plain[n] for _, n in sorted(col)[:6]]

    for k, t in enumerate(plain):
        m = re.match(r"^\s*(tips?|notes?|hint|cook'?s\s*note|chef'?s\s*(?:tip|note)|skinny\s*scoop|make[- ]?ahead|storage|variations?)(?![a-z])\s*[:.-]?\s*(.*)$", t, re.I)
        if not m:
            continue
        body = [m.group(2)]
        for nxt in below(k):
            if re.match(r"^[A-Z][A-Z ]{3,}$", nxt.strip()) or re.match(r"^\d+\s*[.)]\s", nxt) or re.match(r"^(did you|leave a|tag me|share)", nxt.strip(), re.I):
                break
            body.append(nxt)
            if re.search(r"[.!]\s*$", nxt):
                break
        body = " ".join(body)
        w = keywords(body)
        if len(w) >= 4 and len(w & keywords(note_text)) < 0.5 * len(w):
            problems.append(f"note on the original missing from the card: '{body.strip()[:80]}'")
    return problems


FIELD_WORDS = {"prep": "prep_time", "cook": "cook_time", "bake": "cook_time", "total": "total_time", "makes": "yield",
               "yield": "yield", "serves": "yield", "servings": "yield", "oven": "oven"}


def blank_unstated_times(r, problems):
    """Times, yield and oven temperature the checker says aren't on the original get cleared rather than published."""
    for x in problems:
        if not x.lower().startswith("other:") or not re.search(
                r"\b(?:not|isn't|aren't|wasn't|doesn't|never)\b.{0,25}\b(?:in|on|stated|shown|written|given|appear|mention|listed|inferred)"
                r"|\binferred\b|\bnot on the original\b", x, re.I):
            continue
        for w in re.findall(r"[a-z]+", x.lower())[:12]:
            if w in FIELD_WORDS and r.get(FIELD_WORDS[w]):
                r[FIELD_WORDS[w]] = ""
                break


def verify(r, imgs, texts, note=None, log=print):
    """Check a first read against the original. On problems, read once more with them pointed out and check
    again. Returns (card, ok, problems); when it still fails, the card is the more complete of the two reads."""
    log("  Checking it against the original...")
    ok, problems = check(r, imgs, texts)
    blank_unstated_times(r, problems)
    hard = crosscheck(r, imgs, texts, log) if OCR_CHECK else []
    if hard:
        ok, problems = False, hard + problems
    if ok:
        log("  Check passed." + (f" (small notes: {'; '.join(problems)})" if problems else ""))
        return r, True, problems
    log("  The check found problems, reading it again with them in mind:")
    for x in problems:
        log(f"   - {x}")
    first, first_problems = r, problems
    try:
        r = clean(extract(imgs, texts, note, feedback=problems))
    except UsageCapped:
        raise
    except Exception as e:
        log(f"  Model call failed: {e}")
        return first, False, first_problems
    for k in ("uploaded_by", "source_url", "_tagged"):
        if k in first:
            r[k] = first[k]
    log("  Checking the second read...")
    ok, problems = check(r, imgs, texts)
    blank_unstated_times(r, problems)
    hard = crosscheck(r, imgs, texts, log) if OCR_CHECK else []
    if hard:
        ok, problems = False, hard + problems
    if ok:
        log("  Check passed.")
        return r, True, problems
    size = lambda x: sum(len(sec["items"]) for sec in x["ingredients"]) + sum(len(sec["steps"]) for sec in x["instructions"])
    if size(first) > size(r):  # the second read lost content, keep the first one for review
        return first, False, first_problems
    return r, False, problems


def hold(path, r, problems):
    """Couldn't be verified: park it in drop/_review with the draft and what the check found."""
    dest = DROP / "_review" / path.name
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        dest = dest.with_name(f"{dest.name}-{datetime.datetime.now():%H%M%S}")
    shutil.move(str(path), str(dest))
    folder = dest if dest.is_dir() else dest.parent
    stem = "" if dest.is_dir() else dest.stem + "."
    (folder / f"{stem}review-notes.log").write_text(
        "The automatic check found these problems:\n- " + "\n- ".join(problems) + "\n\nDraft:\n" + card_text(r) + "\n",
        encoding="utf-8")
    print(f"  Held for review in drop/_review ({len(problems)} problem{'s' if len(problems) != 1 else ''}).")


TILE = 2200  # pages bigger than this (photos of magazine pages, scans) also go in as zoomed-in tiles of about this size


def tiles(im, size=TILE, overlap=0.1):
    """Overlapping pieces of a big page, so small print survives the model's ~1568 px image limit."""
    W, H = im.size
    cols, rows = max(1, -(-W // size)), max(1, -(-H // size))
    if cols * rows == 1:
        return []
    tw, th = W / cols, H / rows
    out = []
    for y in range(rows):
        for x in range(cols):
            out.append(im.crop((int(max(0, x * tw - overlap * tw)), int(max(0, y * th - overlap * th)),
                                int(min(W, (x + 1) * tw + overlap * tw)), int(min(H, (y + 1) * th + overlap * th)))))
    return out[:12]


def wait_for_reset(msg):
    """'You've hit your 5-hour limit · resets 7:30am (UTC)': sleep until a few minutes after that time."""
    now = datetime.datetime.now(datetime.timezone.utc)
    m = re.search(r"resets\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)", msg, re.I)
    wait = 3600
    if m:
        h = int(m.group(1)) % 12 + (12 if m.group(3).lower() == "pm" else 0)
        t = now.replace(hour=h, minute=int(m.group(2) or 0), second=0, microsecond=0)
        if t <= now:
            t += datetime.timedelta(days=1)
        wait = (t - now).total_seconds() + 180
    wait = min(wait, 6 * 3600)
    print(f"  Claude usage limit reached; waiting {wait / 3600:.1f} h for it to reset ({msg.strip()[:80]})", flush=True)
    time.sleep(wait)


def respect_cap():
    """Before a call: if the 5-hour session is past USAGE_CAP, wait for it to reset (or stop, for the hourly run)."""
    u, reset = USAGE["five_hour"], USAGE["resets_at"]
    if u is None or u < USAGE_CAP:
        return
    if not WAIT_AT_CAP:
        raise UsageCapped(f"Claude session usage is at {u:.0%} (cap {USAGE_CAP:.0%})")
    wait = max(60, min(6 * 3600, (reset or time.time() + 3600) - time.time() + 180))
    print(f"  Claude session usage is at {u:.0%} (cap {USAGE_CAP:.0%}); waiting {wait / 3600:.1f} h for it to reset.", flush=True)
    time.sleep(wait)
    USAGE["five_hour"] = None


def relay_ask(prompt, pics, schema, model):
    """Cloud run: write the question to RELAY_DIR/<n>/ and wait for the driving Claude session to answer it."""
    RELAY_DIR.mkdir(parents=True, exist_ok=True)
    n = 1 + max([int(d.name) for d in RELAY_DIR.iterdir() if d.name.isdigit()], default=0)
    q = RELAY_DIR / f"{n:04d}"
    tmp = RELAY_DIR / f".{n:04d}"
    tmp.mkdir()
    names = []
    for k, im in enumerate(pics):
        name = f"pic{k:02d}.jpg"
        fit(im, 2400).save(tmp / name, "JPEG", quality=90)
        names.append(name)
    (tmp / "prompt.txt").write_text(prompt, encoding="utf-8")
    (tmp / "schema.json").write_text(json.dumps(schema, indent=1), encoding="utf-8")
    (tmp / "request.json").write_text(json.dumps({"model": model or MODEL, "pictures": names}), encoding="utf-8")
    tmp.rename(q)  # appears all at once
    print(f"  (question {q.name} waiting for an answer)", flush=True)
    ans, start = q / "answer.json", time.time()
    while not ans.exists():
        if time.time() - start > RELAY_TIMEOUT:
            raise RuntimeError(f"no answer to question {q.name} within {RELAY_TIMEOUT / 60:.0f} min")
        time.sleep(2)
    USAGE["calls"] += 1
    return json.loads(ans.read_text("utf-8"))


def ask(prompt, imgs, schema, model=None, tries=3, zoom=True):
    """One headless Claude Code call: the pictures and the prompt go in as a single message, and the
    reply comes back as JSON matching schema. No tools, no session saved, run outside the repo."""
    pics, zoomed = [], False
    for im in imgs:
        pics.append(im)
        t = tiles(im) if zoom else []
        pics += t
        zoomed = zoomed or bool(t)
    content = [{"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": b64jpeg(im)}}
               for im in pics]
    if zoomed:
        prompt = ("About the pictures: big pages are sent whole first, then as overlapping zoomed-in pieces of that "
                  "same page, left to right and top to bottom, so small print can be read. Use the pieces to read "
                  "every line, but they are the same page: never count a line twice because it appears in two "
                  "pieces. The same line can legitimately appear twice on a page (salt in two sections); keep both "
                  "when the whole page shows both.\n\n" + prompt)
    if ASK_MODE == "relay":
        return relay_ask(prompt, pics, schema, model)
    content.append({"type": "text", "text": prompt})
    msg = json.dumps({"type": "user", "message": {"role": "user", "content": content}})
    cmd = [CLAUDE, "-p", "--model", model or MODEL, "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
           "--json-schema", json.dumps(schema), "--tools", "", "--no-session-persistence",
           "--system-prompt", "You turn recipes into structured data. Answer only with the requested JSON."]
    last, waited, attempt = None, 0, -1
    while attempt < tries - 1:
        attempt += 1
        respect_cap()
        p = subprocess.run(cmd, input=msg + "\n", capture_output=True, text=True, encoding="utf-8",
                           cwd=tempfile.gettempdir(), timeout=900)
        out = {}
        for line in p.stdout.splitlines():  # one JSON event per line
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if ev.get("type") == "result":
                out = ev
            elif ev.get("type") == "rate_limit_event":
                w = ((ev.get("rate_limit_info") or {}).get("unifiedWindows") or {}).get("five_hour") or {}
                if w.get("utilization") is not None:
                    USAGE["five_hour"], USAGE["resets_at"] = float(w["utilization"]), w.get("resetsAt")
        USAGE["calls"] += 1
        USAGE["cost_usd"] += float(out.get("total_cost_usd") or 0)
        if out.get("is_error") or p.returncode != 0:
            last = (out.get("result") or p.stderr or p.stdout or f"exit {p.returncode}").strip()[-400:]
            if re.search(r"hit your .*limit", last, re.I) and not WAIT_AT_CAP:
                raise UsageCapped("the Claude plan's usage limit is reached")
            if re.search(r"hit your .*limit", last, re.I) and waited < 2:
                wait_for_reset(last)  # the Claude plan's usage limit: sleep until it resets, then carry on
                waited += 1
                continue
            if re.search(r"limit|rate|overloaded|529|429", last, re.I) and attempt < tries - 1:
                time.sleep(60 * (attempt + 1))
            continue
        d = out.get("structured_output")
        if d is None:
            t = (out.get("result") or "").strip()
            t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t)
            try:
                d = json.loads(t)
            except json.JSONDecodeError:
                last = "the reply wasn't JSON: " + t[:200]
                continue
        return d
    raise RuntimeError(f"Claude Code call failed: {last}")


PHOTO_SCHEMA = {"type": "object", "properties": {"has_photo": {"type": "boolean"},
                "box": {"type": "array", "items": {"type": "integer"}}}, "required": ["has_photo", "box"]}
PHOTO_PROMPT = ("Is there a photograph of the finished food or dish in this image? Handwriting, printed text, "
                "drawings and icons don't count. If there is, give the bounding box of the whole photograph as "
                "[x1, y1, x2, y2], normalized 0-1000 relative to the image width and height. "
                "If there isn't, has_photo is false and box is [].")


def find_photo(pages):
    """Crop a photo of the finished dish out of the recipe pages, if there is one."""
    for im in pages[:4]:
        try:
            r = ask(PHOTO_PROMPT, [im], PHOTO_SCHEMA, zoom=False)
        except Exception as e:
            print(f"  Couldn't look for a dish photo: {e}")
            return None
        b = r.get("box") or []
        if not r.get("has_photo") or len(b) != 4:
            continue
        x1, y1, x2, y2 = (max(0, min(1000, int(v))) for v in b)
        if x2 - x1 < 150 or y2 - y1 < 100:
            continue  # too small to be the dish photo
        if (x2 - x1) * (y2 - y1) > 950000:
            return im  # the whole image is the food
        W, H = im.size
        px, py = 0.04 * (x2 - x1) * W / 1000, 0.04 * (y2 - y1) * H / 1000  # the model's boxes run a little tight
        return im.crop((int(max(0, x1 * W / 1000 - px)), int(max(0, y1 * H / 1000 - py)),
                        int(min(W, x2 * W / 1000 + px)), int(min(H, y2 * H / 1000 + py))))
    return None


UNITS = {
    "cup": "cup", "cups": "cup", "c": "cup", "c.": "cup",
    "tbsp": "tbsp", "tbsp.": "tbsp", "tbs": "tbsp", "tbs.": "tbsp", "tablespoon": "tbsp", "tablespoons": "tbsp", "T": "tbsp", "T.": "tbsp",
    "tsp": "tsp", "tsp.": "tsp", "teaspoon": "tsp", "teaspoons": "tsp", "t": "tsp", "t.": "tsp",
    "oz": "oz", "oz.": "oz", "ounce": "oz", "ounces": "oz", "lb": "lb", "lb.": "lb", "lbs": "lb", "lbs.": "lb",
    "pound": "lb", "pounds": "lb", "g": "g", "gram": "g", "grams": "g", "kg": "kg", "ml": "ml", "l": "l",
    "qt": "qt", "quart": "qt", "quarts": "qt", "pt": "pt", "pint": "pt", "pints": "pt",
    "pinch": "pinch", "dash": "dash", "clove": "clove", "cloves": "clove", "can": "can", "cans": "can",
    "package": "package", "packages": "package", "pkg": "package", "pkg.": "package",
    "stick": "stick", "sticks": "stick", "slice": "slice", "slices": "slice", "piece": "piece", "pieces": "piece",
    "box": "box", "boxes": "box", "jar": "jar", "jars": "jar", "carton": "carton", "cartons": "carton", "bag": "bag",
    "bags": "bag", "bottle": "bottle", "bottles": "bottle", "packet": "packet", "packets": "packet", "bunch": "bunch",
    "bunches": "bunch", "sprig": "sprig", "sprigs": "sprig", "head": "head", "heads": "head",
}


def unit_of(word):
    w = word.strip()
    return UNITS.get(w) or UNITS.get(w.lower()) if w not in ("T", "T.", "t", "t.") else UNITS[w]


PREP = re.compile(r"^(?:finely |coarsely |thinly |roughly |very |lightly |well |freshly |cut |at |for |plus |about |to |or |if |optional|"
                  r"(?:chopped|minced|sliced|diced|peeled|thawed|softened|melted|divided|drained|trimmed|halved|quartered|"
                  r"beaten|grated|shredded|crushed|rinsed|cubed|julienned|toasted|cooled|packed|sifted|room|cooked|"
                  r"seeded|cored|zested|juiced|torn|whisked|warmed|chilled|frozen|defrosted|separated)\b)", re.I)
DESCRIBERS = {"boneless", "skinless", "fresh", "dried", "large", "small", "medium", "unsalted", "salted", "plain",
              "whole", "low-fat", "low-sodium", "reduced-sodium", "extra-virgin", "ripe", "firm", "soft"}


def is_prep(t):
    return bool(PREP.match(s(t)))


def tidy_ingredient(i):
    """Make amount/unit/item/note consistent even when the model lumps them together."""
    if not i["unit"] and i["amount"] and not re.search(r"\d", i["amount"]) and unit_of(i["amount"]):
        i["unit"], i["amount"] = unit_of(i["amount"]), ""
    if not i["unit"]:
        m = re.match(r"^(.*?[\d\u00bc-\u00be\u2150-\u215e])\s*([A-Za-z]+\.?)$", i["amount"])
        if m and unit_of(m.group(2)):
            i["amount"], i["unit"] = m.group(1).strip(), unit_of(m.group(2))
        elif not i["amount"]:
            m = re.match(r"^([\d\s/.\-\u00bc-\u00be\u2150-\u215e]+)\s+([A-Za-z]+\.?)\s+(.+)$", i["item"])
            if m and unit_of(m.group(2)):
                i["amount"], i["unit"], i["item"] = m.group(1).strip(), unit_of(m.group(2)), m.group(3)
            else:
                first, _, rest = i["item"].partition(" ")
                if unit_of(first) and rest and first.lower() in ("pinch", "dash"):
                    i["unit"], i["item"] = unit_of(first), rest
    elif unit_of(i["unit"]):
        i["unit"] = unit_of(i["unit"])
        m = re.match(r"^(.*?[\d\u00bc-\u00be\u2150-\u215e])\s*([A-Za-z]+\.?)$", i["amount"])
        if m and unit_of(m.group(2)) == i["unit"]:
            i["amount"] = m.group(1).strip()
    # "Juice of 1" / "lime" -> 1 lime, juiced
    m = re.match(rf"^([A-Za-z][A-Za-z ]*?)\s+of\s+(\d.*)$", i["amount"])
    if m:
        word = m.group(1).strip().lower()
        i["amount"] = m.group(2).strip()
        i["note"] = ", ".join(x for x in ({"juice": "juiced", "zest": "zested"}.get(word, f"{word} of"), i["note"]) if x)
    # can/package sizes: "1 (28 oz) can" -> amount 1, unit can, note 28 oz
    for field in ("unit", "amount"):
        m = re.search(r"\(([^)]*\d[^)]*)\)", i[field])
        if m:
            size = m.group(1).strip()
            i[field] = (i[field][:m.start()] + i[field][m.end():]).strip()
            i["note"] = ", ".join(x for x in (size, i["note"]) if x)
    if unit_of(i["unit"]):
        i["unit"] = unit_of(i["unit"])
    if not i["unit"]:
        first, _, rest = i["item"].partition(" ")
        if rest and first.lower() in ("can", "cans", "package", "packages", "jar", "jars", "box", "boxes", "stick", "sticks"):
            i["unit"], i["item"] = unit_of(first) or first.lower().rstrip("s"), rest
    # an ingredient name that ended up in the amount ("1 onion" / "chopped fine")
    m = re.match(r"^([\d\s/.\-\u00bc-\u00be\u2150-\u215e]+?)\s+([A-Za-z][A-Za-z \-]*)$", i["amount"])
    if m and not unit_of(m.group(2).split()[0]):
        i["amount"], name = m.group(1).strip(), m.group(2).strip()
        if is_prep(i["item"]):
            i["note"] = ", ".join(x for x in (i["item"], i["note"]) if x)
            i["item"] = name
        else:
            i["item"] = f"{name} {i['item']}".strip()
    # a name that got split at a comma ("boneless" / "skinless chicken breasts, trimmed")
    if i["note"] and not is_prep(i["note"]) and len(i["item"].split()) == 1 and i["item"].lower() in DESCRIBERS:
        rest, _, prep = i["note"].partition(", ")
        i["item"], i["note"] = f"{i['item']}, {rest}", prep
    # "onion, chopped fine" -> item + note, but only when what follows the comma is prep
    if not i["note"] and ", " in i["item"]:
        head, tail = i["item"].split(", ", 1)
        if is_prep(tail):
            i["item"], i["note"] = head.strip(), tail.strip()
    if i["item"] and not i["item"].isupper():
        i["item"] = i["item"][0].lower() + i["item"][1:]
    return i


DIET_CONFLICTS = {
    "dairy-free": r"butter|milk|cream|cheese|parmesan|yogurt|ghee|whey",
    "gluten-free": r"(?<!almond )(?<!rice )(?<!coconut )flour|noodle|pasta|bread|cracker|barley|wheat|couscous|biscuit",
    "vegetarian": r"pork|beef|chicken|bacon|sausage|ham\b|turkey|lamb|fish|salmon|tuna|shrimp|anchov|gelatin|broth|stock",
    "vegan": r"butter|milk|cream|cheese|parmesan|yogurt|egg|honey|pork|beef|chicken|bacon|sausage|ham\b|turkey|lamb|fish|shrimp|gelatin",
}


def drop_wrong_diet_tags(r):
    words = " ".join(i["item"] for sec in r["ingredients"] for i in sec["items"]).lower()
    r["tags"] = [t for t in r["tags"] if not (t in DIET_CONFLICTS and re.search(DIET_CONFLICTS[t], words))]


SHORTHAND = [
    (r"\bw/o\b", "without"), (r"\bw/\s*", "with "), (r"\btil\b", "until"), (r"(?<![\d/.])\b1\s*min\b(?!ute)", "1 minute"), (r"\b(\d+)\s*min\b(?!ute)", r"\1 minutes"),
    (r"(?i)\b(bake|roast)\s+(?:at\s+)?(\d{3})\b(?!\s*(?:\u00b0|degrees|F\b))", r"\1 at \2" + "\u00b0F"),
    (r"(?i)\b(preheat(?:\s+(?:the\s+)?oven)?\s+to)\s+(\d{3})\b(?!\s*(?:\u00b0|degrees|F\b))", r"\1 \2" + "\u00b0F"),
]


def expand(step):
    for pat, rep_ in SHORTHAND:
        step = re.sub(pat, rep_, step)
    return step[0].upper() + step[1:] if step else step


def clean(d):
    r = {k: s(d.get(k)) for k in ("title", "description", "cuisine", "type", "author", "source", "yield",
                                  "prep_time", "cook_time", "total_time", "oven")}
    for k in ("cuisine", "type"):
        if r[k].islower():
            r[k] = r[k].title()
    t = TYPE_ALIASES.get(r["type"].lower(), r["type"])
    r["type"] = next((x for x in TYPES if x.lower() == t.lower()), t)
    r["title"] = r["title"] or "Untitled Recipe"
    r["tags"] = sorted({s(t).lower() for t in d.get("tags") or [] if s(t).lower() in TAG_VOCAB})[:TAG_MAX]
    r["ingredients"] = []
    for sec in d.get("ingredients") or []:
        items = [{**{k: s(i.get(k)) for k in ("amount", "unit", "item", "note")},
                  "by_altitude": [s(x) for x in i.get("by_altitude") or []]} for i in sec.get("items") or []]
        items = [tidy_ingredient(i) for i in items if i["item"]]
        if items:
            r["ingredients"].append({"section": s(sec.get("section")), "items": items})
    r["instructions"] = []
    for sec in d.get("instructions") or []:
        steps = [expand(s(t)) for t in sec.get("steps") or [] if s(t)]
        if steps:
            r["instructions"].append({"section": s(sec.get("section")), "steps": steps})
    r["notes"] = [s(n) for n in d.get("notes") or [] if s(n)]
    # Altitude: a one-altitude recipe gets a label; a recipe with an altitude chart gets one column per altitude.
    r["altitude"] = s(d.get("altitude"))
    levels = [s(x) for x in d.get("altitudes") or [] if s(x)]
    oven = [s(x) for x in d.get("altitude_oven") or []]
    cells = [i for sec in r["ingredients"] for i in sec["items"]]
    if len(levels) < 2 or not any(i["by_altitude"] for i in cells):
        levels, oven = [], []
    r["altitudes"], r["altitude_oven"] = levels, (oven if len(oven) == len(levels) else [])
    for i in cells:
        cols = i.pop("by_altitude", [])
        if levels and cols:
            i["by_altitude"] = (cols + [cols[-1]] * len(levels))[:len(levels)]
    drop_wrong_diet_tags(r)
    r["is_recipe"] = d.get("is_recipe", True) is not False
    return r


def show(r):
    line = "-" * 64
    print(line)
    print(r["title"].upper())
    print("  " + " \u00b7 ".join(x for x in (r["cuisine"], r["type"]) if x))
    if r.get("description"):
        print("  " + r["description"])
    for k, label in (("yield", "Makes"), ("prep_time", "Prep"), ("cook_time", "Cook"), ("total_time", "Total"),
                     ("oven", "Oven"), ("author", "Recipe by"), ("source", "Source"), ("source_url", "Link"), ("uploaded_by", "Added by")):
        if r.get(k):
            print(f"  {label}: {r[k]}")
    if r["tags"]:
        print("  Tags: " + ", ".join(r["tags"]))
    print("\n  INGREDIENTS")
    for sec in r["ingredients"]:
        if sec["section"]:
            print(f"   [{sec['section']}]")
        for i in sec["items"]:
            print("   - " + " ".join(x for x in (i["amount"], i["unit"], i["item"]) if x) + (f", {i['note']}" if i["note"] else ""))
    print("\n  INSTRUCTIONS")
    n = 1
    for sec in r["instructions"]:
        if sec["section"]:
            print(f"   [{sec['section']}]")
        for step in sec["steps"]:
            print(f"   {n}. {step}")
            n += 1
    if r["notes"]:
        print("\n  NOTES")
        for note in r["notes"]:
            print("   - " + note)
    if not r["is_recipe"]:
        print("\n  ! The model doesn't think this is a recipe.")
    print(line)


def edit(r):
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as t:
        json.dump(r, t, indent=2, ensure_ascii=False)
        path = t.name
    editor = os.environ.get("EDITOR") or ("notepad.exe" if os.name == "nt" else "nano")
    print(f"  Opened in {editor}. Save and close it to continue.")
    subprocess.run([editor, path])
    try:
        out = clean(json.loads(Path(path).read_text("utf-8")))
        out["uploaded_by"] = r.get("uploaded_by")
        return out
    except Exception as e:
        print(f"  That edit didn't parse ({e}), keeping the previous version.")
        return r
    finally:
        os.unlink(path)


def slugify(text):
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60].strip("-")


def new_slug(title):
    base = slugify(title) or "recipe"
    slug, n = base, 2
    while (RECIPES / f"{slug}.json").exists():
        slug, n = f"{base}-{n}", n + 1
    return slug


def save_photo(slug, photo):
    name = f"{slug}-dish.jpg"
    fit(photo, 1400).save(IMAGES / name, "JPEG", quality=84, optimize=True)
    return f"images/{name}"


def keep_originals(slug, sources, dishes):
    """Move the untouched source files into originals/, named after the recipe."""
    ORIGINALS.mkdir(exist_ok=True)
    kept = []
    named = [(f, "" if len(sources) == 1 else f"-page{k}") for k, f in enumerate(sources, 1)]
    named += [(f, "-dish" if len(dishes) == 1 else f"-dish{k}") for k, f in enumerate(dishes, 1)]
    for f, suffix in named:
        target = ORIGINALS / f"{slug}{suffix}{f.suffix.lower()}"
        shutil.move(str(f), str(target))
        kept.append(f"originals/{target.name}")
    return kept


def save(r, imgs, photo, sources, dishes):
    slug = new_slug(r["title"])
    paths = []
    for k, im in enumerate(imgs, 1):
        name = f"{slug}.jpg" if k == 1 else f"{slug}-{k}.jpg"
        fit(im, 1800).save(IMAGES / name, "JPEG", quality=82, optimize=True)
        paths.append(f"images/{name}")
    keys = EDITABLE
    out = {"id": slug, **{k: r.get(k) for k in keys},
           "photo": save_photo(slug, photo) if photo else None,
           "images": paths,
           "originals": keep_originals(slug, sources, dishes),
           "added": datetime.date.today().isoformat()}
    stamp_card(out)
    if photo:
        stamp_picture(out, "photo from the original")
    (RECIPES / f"{slug}.json").write_text(json.dumps(out, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return slug


_PIPELINE = None


def pipeline_version():
    """ingest.py's version: the commit it was run from (plus "+changes" if the file differs from it)."""
    global _PIPELINE
    if _PIPELINE is None:
        sha = git("rev-parse", "--short", "HEAD", check=False).stdout.strip() or "unknown"
        dirty = git("status", "--porcelain", "--", "tools/ingest.py", check=False).stdout.strip()
        _PIPELINE = f"ingest.py {sha}{'+changes' if dirty else ''}"
    return _PIPELINE


def now_utc():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


def stamp_card(r):
    """Hidden version info on the card: when it was read and with what. Not shown on the site."""
    made = dict(r.get("made") or {})
    made.update({"card_date": now_utc(), "card_by": READER, "pipeline": pipeline_version()})
    made.pop("note", None)
    r["made"] = made


def stamp_picture(r, by):
    made = dict(r.get("made") or {})
    made.update({"picture_date": now_utc(), "picture_by": by})
    r["made"] = made


def build_index():
    items = []
    for p in sorted(RECIPES.glob("*.json")):
        if p.name == "index.json":
            continue
        r = json.loads(p.read_text("utf-8"))
        words = [r.get(k) or "" for k in ("title", "description", "cuisine", "type", "uploaded_by", "author")]
        words += r.get("tags") or []
        words += [i.get("item", "") for sec in r.get("ingredients") or [] for i in sec.get("items") or []]
        items.append({k: r.get(k) for k in ("id", "title", "description", "cuisine", "type", "uploaded_by",
                                             "tags", "total_time", "photo", "added", "altitude")}
                     | {"altitude_chart": bool(r.get("altitudes"))} | {"search": " ".join(words).lower()})
    items.sort(key=lambda x: (x.get("added") or "", x["title"]), reverse=True)
    (RECIPES / "index.json").write_text(json.dumps(items, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return len(items)


def pull_inbox():
    """Bring website uploads (inbox branch) into the drop folder, then clear them from the branch."""
    if git("fetch", "-q", "origin", "inbox", check=False).returncode != 0:
        return 0
    shas, groups = {}, {}
    for row in git("ls-tree", "-r", "origin/inbox", "--", "inbox").stdout.splitlines():
        meta, _, path = row.partition("\t")
        parts = path.split("/")
        if len(parts) == 3:
            shas[path] = meta.split()[2]
            groups.setdefault(parts[1], []).append(path)
    got, done_paths = 0, []
    for gid, paths in sorted(groups.items()):
        if f"inbox/{gid}/meta.json" not in paths:
            continue  # still uploading
        dest = DROP / f"web-{gid}"
        dest.mkdir(parents=True, exist_ok=True)
        for p in paths:
            data = subprocess.run(["git", "show", f"origin/inbox:{p}"], cwd=ROOT, capture_output=True, check=True).stdout
            (dest / p.rsplit("/", 1)[1]).write_bytes(data)
        done_paths += paths
        got += 1
    msg = f"Pulled {got} upload{'s' if got > 1 else ''}"
    if done_paths and not (save_drop_state(msg, done_paths) if CLOUD else clear_inbox(done_paths, msg)):
        print("  Couldn't clear those from the website inbox, they may come through again next time.")
    return got


def clear_inbox(paths, msg):
    """Remove pulled uploads from the inbox branch with a plain git commit (works with any git login)."""
    idx = ROOT / ".git" / "inbox-index"
    env = {**os.environ, "GIT_INDEX_FILE": str(idx)}
    for _ in range(3):
        try:
            run = lambda *a: subprocess.run(["git", *a], cwd=ROOT, env=env, capture_output=True, text=True,
                                            check=True).stdout.strip()
            run("read-tree", "origin/inbox")
            run("rm", "--cached", "-q", "--ignore-unmatch", "--", *paths)
            commit = run("commit-tree", run("write-tree"), "-p", "origin/inbox", "-m", msg)
            run("push", "-q", "origin", f"{commit}:refs/heads/inbox")
            return True
        except subprocess.CalledProcessError:
            git("fetch", "-q", "origin", "inbox", check=False)  # someone uploaded meanwhile, try on top of that
        finally:
            idx.unlink(missing_ok=True)
    return False


# ---------------------------------------------------------------- cloud run: drop/ lives on the inbox branch
# A cloud machine starts empty every time, so anything still in drop/ (not read yet, held for review, skipped)
# is kept on the inbox branch under drop/ and brought back at the start of the next run.

CLOUD = False


def restore_drop_state():
    """Bring drop/ back from the inbox branch. Returns how many files came back."""
    if git("fetch", "-q", "origin", "inbox", check=False).returncode != 0:
        return 0
    n = 0
    for row in git("ls-tree", "-r", "origin/inbox", "--", "drop").stdout.splitlines():
        meta, _, path = row.partition("\t")
        dest = ROOT / path
        if dest.exists():
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(subprocess.run(["git", "cat-file", "blob", meta.split()[2]], cwd=ROOT, capture_output=True,
                                        check=True).stdout)
        n += 1
    return n


def save_drop_state(msg, remove=()):
    """Make the inbox branch's drop/ match the local drop/, and remove `remove` (pulled uploads), in one commit."""
    idx = ROOT / ".git" / "inbox-index"
    env = {**os.environ, "GIT_INDEX_FILE": str(idx)}
    files = [f for f in sorted(DROP.rglob("*")) if f.is_file()]
    for _ in range(3):
        try:
            run = lambda *a: subprocess.run(["git", *a], cwd=ROOT, env=env, capture_output=True, text=True,
                                            check=True).stdout.strip()
            run("read-tree", "origin/inbox")
            run("rm", "--cached", "-r", "-q", "--ignore-unmatch", "--", "drop", *remove)
            for f in files:
                sha = run("hash-object", "-w", "--", str(f))
                run("update-index", "--add", "--cacheinfo", f"100644,{sha},{f.relative_to(ROOT).as_posix()}")
            tree = run("write-tree")
            if tree == run("rev-parse", "origin/inbox^{tree}"):
                return True
            commit = run("commit-tree", tree, "-p", "origin/inbox", "-m", msg)
            run("push", "-q", "origin", f"{commit}:refs/heads/inbox")
            git("fetch", "-q", "origin", "inbox", check=False)
            return True
        except subprocess.CalledProcessError as e:
            print(f"  (saving drop/ to the inbox branch failed, retrying: {(e.stderr or '').strip()[:200]})")
            git("fetch", "-q", "origin", "inbox", check=False)
        finally:
            idx.unlink(missing_ok=True)
    return False


# ---------------------------------------------------------------- web pages

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0 Safari/537.36")


def fetch(url):
    r = requests.get(url, headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}, timeout=25)
    r.raise_for_status()
    if "html" not in r.headers.get("Content-Type", "text/html"):
        raise ValueError("that link isn't a web page")
    return r.text, r.url


def strip_tags(t):
    return s(htmllib.unescape(re.sub(r"<[^>]+>", " ", str(t or ""))))


def iso_duration(v):
    m = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:[\d.]+S)?", s(v).upper())
    if not m or not any(m.groups()):
        return s(v)
    d, h, mins = (int(x or 0) for x in m.groups())
    h += 24 * d
    return " ".join(([f"{h} hr"] if h else []) + ([f"{mins} min"] if mins else []))


def find_recipe_data(page):
    """The schema.org Recipe most recipe sites embed for search engines, if there is one."""
    for block in re.findall(r"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", page, re.S | re.I):
        try:
            data = json.loads(block.strip())
        except ValueError:
            try:
                data = json.loads(re.sub(r"[\x00-\x1f]", " ", block))
            except ValueError:
                continue
        stack = [data]
        while stack:
            x = stack.pop()
            if isinstance(x, list):
                stack.extend(x)
            elif isinstance(x, dict):
                kind = x.get("@type")
                if "Recipe" in (kind if isinstance(kind, list) else [kind]):
                    return x
                stack.extend(v for v in x.values() if isinstance(v, (list, dict)))
    return None


def _names(v):
    if isinstance(v, str):
        return [strip_tags(v)]
    if isinstance(v, dict):
        return [strip_tags(v.get("name") or v.get("text") or "")]
    if isinstance(v, list):
        return [n for i in v for n in _names(i)]
    return []


def _steps(v, out, section=""):
    if isinstance(v, str):
        for line in re.split(r"\n+|<br\s*/?>|</p>|</li>", v):
            if strip_tags(line):
                out.append(strip_tags(line))
    elif isinstance(v, list):
        for i in v:
            _steps(i, out, section)
    elif isinstance(v, dict):
        if "itemListElement" in v:
            out.append(f"[{strip_tags(v.get('name'))}]" if v.get("name") else "")
            _steps(v["itemListElement"], out)
        else:
            _steps(v.get("text") or v.get("name") or "", out)


def recipe_data_text(x):
    lines = [f"Title: {strip_tags(x.get('name'))}"]
    for label, key in (("Description", "description"), ("By", "author"), ("Cuisine", "recipeCuisine"),
                       ("Category", "recipeCategory"), ("Yield", "recipeYield")):
        vals = [n for n in _names(x.get(key)) if n]
        if vals:
            lines.append(f"{label}: {', '.join(dict.fromkeys(vals))}")
    for label, key in (("Prep time", "prepTime"), ("Cook time", "cookTime"), ("Total time", "totalTime")):
        if x.get(key):
            lines.append(f"{label}: {iso_duration(x[key])}")
    lines.append("\nIngredients:")
    lines += [f"- {strip_tags(i)}" for i in x.get("recipeIngredient") or x.get("ingredients") or [] if strip_tags(i)]
    steps = []
    _steps(x.get("recipeInstructions") or [], steps)
    lines.append("\nInstructions:")
    n = 0
    for st in steps:
        if not st:
            continue
        if st.startswith("["):
            lines.append(st)
        else:
            n += 1
            lines.append(f"{n}. {st}")
    return "\n".join(lines)


def recipe_data_image(x):
    v = x.get("image")
    while isinstance(v, list) and v:
        v = v[0]
    if isinstance(v, dict):
        v = v.get("url") or v.get("contentUrl")
    return v if isinstance(v, str) else None


def meta_tag(page, prop):
    for pat in (rf'<meta[^>]+(?:property|name)=["\']{prop}["\'][^>]*content=["\']([^"\']+)',
                rf'<meta[^>]+content=["\']([^"\']+)["\'][^>]*(?:property|name)=["\']{prop}["\']'):
        m = re.search(pat, page, re.I)
        if m:
            return htmllib.unescape(m.group(1))
    return None


def page_text(page):
    """Readable text of a page without structured recipe data, trimmed to around the recipe."""
    h = re.sub(r"(?is)<(script|style|noscript|svg|nav|header|footer|form|aside|iframe)\b.*?</\1>", " ", page)
    h = re.sub(r"(?i)<br\s*/?>|</(p|div|li|h\d|tr|section)>", "\n", h)
    t = htmllib.unescape(re.sub(r"<[^>]+>", " ", h))
    t = "\n".join(l for l in (re.sub(r"[ \t\xa0]+", " ", l).strip() for l in t.splitlines()) if l)
    title = re.search(r"(?is)<title[^>]*>(.*?)</title>", page)
    i = t.lower().find("ingredient")
    if i > 3000:
        t = t[i - 3000:]
    return (f"Page title: {strip_tags(title.group(1))}\n\n" if title else "") + t[:18000]


def link_folder(url):
    u = urlparse(url)
    name = slugify((u.netloc.replace("www.", "") + " " + u.path.strip("/").split("/")[-1])[:50]) or "link"
    return DROP / f"link-{name}-{hashlib.sha1(url.encode()).hexdigest()[:6]}"


def materialize(folder, url, page=None):
    """Turn a link or saved page into a normal recipe folder. page.txt is what the model reads,
    dish.jpg is the page's own photo. Returns False if the page couldn't be loaded."""
    try:
        if page is None:
            page, url = fetch(url)
    except Exception as e:
        print(f"  Couldn't load {url} ({e}).")
        print("  Some sites block scripts. Open it in your browser, save it (Ctrl+S, \"Webpage, HTML only\")")
        print(f"  into {DROP}, and run this again.")
        return False
    data = find_recipe_data(page)
    text = recipe_data_text(data) if data else page_text(page)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "page.txt").write_text(f"Source: {url}\n\n{text}\n", encoding="utf-8")
    img = (recipe_data_image(data) if data else None) or meta_tag(page, "og:image")
    if img and not list(folder.glob("dish*")):
        try:
            r = requests.get(urljoin(url or "", img), headers={"User-Agent": UA}, timeout=25)
            r.raise_for_status()
            Image.open(io.BytesIO(r.content)).verify()
            (folder / ("dish" + (Path(urlparse(r.url).path).suffix.lower() if Path(urlparse(r.url).path).suffix.lower() in IMG_EXT else ".jpg"))).write_bytes(r.content)
        except Exception as e:
            print(f"  Couldn't get the page's photo ({e}), carrying on without it.")
    meta_file = folder / "meta.json"
    meta = json.loads(meta_file.read_text("utf-8")) if meta_file.exists() else {}
    meta.update({"link": url, "recipe_data": bool(data)})
    meta_file.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    print(f"  Loaded {url or 'saved page'}" + (" (it has structured recipe data)" if data else " (no structured data, using the page text)"))
    return True


def url_in(f):
    """The link in a .url shortcut, or in a .txt that holds nothing but a link."""
    try:
        t = f.read_text("utf-8", errors="replace").strip()
    except OSError:
        return None
    if f.suffix.lower() == ".url":
        m = re.search(r"(?im)^URL=(\S+)", t)
        return m.group(1) if m else None
    return t if re.fullmatch(r"https?://\S+", t) else None


def prepare_links(urls=()):
    """Turn links (--url, .url shortcuts, link-only .txt files, saved .html pages, links sent from the
    website) into ordinary folders in drop/ before the normal run."""
    for url in urls:
        print(f"Loading {url}")
        materialize(link_folder(url), url)
    for p in sorted(DROP.iterdir()):
        if p.name[0] in "_.":
            continue
        if p.is_file() and p.suffix.lower() in (".url", ".txt") and url_in(p):
            url = url_in(p)
            print(f"Loading {url}")
            folder = link_folder(url)
            if materialize(folder, url):
                shutil.move(str(p), str(folder / (p.stem + p.suffix + ".link")))
        elif p.is_file() and p.suffix.lower() in PAGE_EXT:
            page = p.read_text("utf-8", errors="replace")
            url = meta_tag(page, "og:url") or (re.search(r'<link[^>]+rel=["\']canonical["\'][^>]*href=["\']([^"\']+)', page, re.I) or [None, ""])[1]
            folder = DROP / f"page-{slugify(p.stem)[:40] or 'saved'}"
            print(f"Reading saved page {p.name}")
            if materialize(folder, url, page):
                shutil.move(str(p), str(folder / ("saved-page" + p.suffix.lower())))
        elif p.is_dir() and (p / "meta.json").exists() and not (p / "page.txt").exists():
            meta = json.loads((p / "meta.json").read_text("utf-8"))
            saved = next((f for f in p.iterdir() if f.suffix.lower() in PAGE_EXT), None)
            if meta.get("link") or saved:
                print(f"Loading {meta.get('link') or saved.name}")
                materialize(p, meta.get("link") or "", saved.read_text("utf-8", errors="replace") if saved else None)


def gather(include_review=False):
    jobs = []
    held = sorted((DROP / "_review").iterdir()) if include_review and (DROP / "_review").exists() else []
    for p in sorted(DROP.iterdir()) + held:
        if p.name[0] in "_." or p.name.endswith("review-notes.log"):
            continue
        if p.is_dir():
            files = sorted(f for f in p.iterdir() if f.is_file() and f.suffix.lower() in ALL_EXT)
            meta_file = p / "meta.json"
            meta = json.loads(meta_file.read_text("utf-8")) if meta_file.exists() else {}
            if files:
                jobs.append((p, files, meta))
        elif p.suffix.lower() in ALL_EXT:
            jobs.append((p, [p], {}))
    return jobs


# Duplicate protection (Corn, 2026-12-26). A new upload is a duplicate when its files are byte-for-byte the same as a
# published recipe's originals, its link was already added, or the recipe read from it has (nearly) the same
# ingredients and amounts as a published one. Different recipes for the same dish (several chocolate chip cookies)
# score well under the bar: the best pair of distinct recipes on the site scored 0.61, re-reads of one recipe 0.9+.
DUP_STOP = set("a an and or of the to for fresh chopped minced sliced diced large small medium cup cups tbsp tsp oz lb "
               "about plus more divided optional room temperature softened melted ground".split())


def file_hash(f):
    h = hashlib.sha256()
    with open(f, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def published():
    return {p.stem: json.loads(p.read_text("utf-8")) for p in sorted(RECIPES.glob("*.json")) if p.name != "index.json"}


def same_files(files):
    """Slug of a published recipe whose originals include one of these exact files, or None."""
    want = {file_hash(f) for f in files if f.is_file()}
    if not want or not ORIGINALS.exists():
        return None
    for slug, r in published().items():
        for o in r.get("originals") or []:
            if (ROOT / o).is_file() and file_hash(ROOT / o) in want:
                return slug
    return None


def amount_value(a):
    a = lead_amount(a).replace("-", " ")
    total, ok = 0.0, False
    for part in a.split():
        try:
            n, _, d = part.partition("/")
            total += float(n) / float(d or 1)
            ok = True
        except (ValueError, ZeroDivisionError):
            break
    return round(total, 3) if ok else None


def ingredient_keys(r):
    out = []
    for sec in r.get("ingredients") or []:
        for it in sec.get("items") or []:
            w = {x.rstrip("s") for x in re.findall(r"[a-z]+", s(it.get("item")).lower()) if x not in DUP_STOP and len(x) > 2}
            if w:
                out.append((w, amount_value(it.get("amount"))))
    return out


def recipe_likeness(a, b):
    """0-1: how alike two recipes' ingredient lists are. Each ingredient counts half for the same food, half more for
    the same amount."""
    A, B = ingredient_keys(a), ingredient_keys(b)
    if not A or not B:
        return 0.0
    total, used = 0.0, set()
    for wa, na in A:
        best, j = 0.0, None
        for k, (wb, _) in enumerate(B):
            if k not in used:
                jac = len(wa & wb) / len(wa | wb)
                if jac > best:
                    best, j = jac, k
        if best >= 0.5:
            used.add(j)
            total += 0.5 + (0.5 if B[j][1] == na else 0)
    return total / max(len(A), len(B))


def title_likeness(a, b):
    wa, wb = (set(re.findall(r"[a-z]+", s(x).lower())) - DUP_STOP for x in (a, b))
    return len(wa & wb) / len(wa | wb) if wa and wb else 0.0


def find_duplicate(r):
    """(slug, why) of a published recipe this one repeats, or None."""
    url = s(r.get("source_url"))
    for slug, old in published().items():
        if url and s(old.get("source_url")) == url:
            return slug, "same link"
        like = recipe_likeness(r, old)
        if like >= 0.8 or (like >= 0.55 and title_likeness(r.get("title"), old.get("title")) >= 0.5):
            return slug, f"same ingredients and amounts ({like:.0%} alike)"
    return None


def file_duplicate(path, slug, why):
    """Park a duplicate upload in drop/_duplicates with a note saying which recipe it repeats."""
    dest = DROP / "_duplicates" / path.name
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        dest = dest.with_name(f"{dest.stem}-{datetime.datetime.now():%H%M%S}{dest.suffix}")
    shutil.move(str(path), str(dest))
    folder = dest if dest.is_dir() else dest.parent
    stem = "" if dest.is_dir() else dest.stem + "."
    (folder / f"{stem}duplicate-of.txt").write_text(
        f"Not published: this repeats recipes/{slug}.json ({why}).\n"
        "If it really is a different recipe, move it back to drop/ and run with --allow-duplicates.\n", encoding="utf-8")
    print(f"  Already on the site as {slug} ({why}), not published again. Moved to drop/_duplicates.")


def file_away(path, where):
    dest = DROP / where
    dest.mkdir(exist_ok=True)
    target = dest / path.name
    if target.exists():
        target = dest / f"{path.stem}-{datetime.datetime.now():%H%M%S}{path.suffix}"
    shutil.move(str(path), str(target))


def change_tags(tags, text):
    """'a, b' replaces the tags; '+a -b' adds and removes."""
    tags = list(tags)
    parts = [t.strip() for t in re.split(r"[,\n]|\s+(?=[+-])", text) if t.strip()]
    if parts and all(p[0] in "+-" for p in parts):
        for p in parts:
            t = p[1:].strip().lower()
            if p[0] == "+" and t and t not in tags:
                tags.append(t)
            elif p[0] == "-" and t in tags:
                tags.remove(t)
    else:
        tags = [p.lower() for p in parts]
    return sorted(dict.fromkeys(tags))


def ask_tags(r):
    print(f"  Tags now: {', '.join(r['tags']) or '(none)'}")
    text = input("  New tags, comma separated (or +add -remove, blank keeps them): ").strip()
    if text:
        r["tags"] = change_tags(r["tags"], text)


def photo_prompt(r):
    desc = (r.get("description") or "").rstrip(".")
    return (f"professional food photograph of {r['title']}" + (f", {desc}" if desc else "")
            + ", appetizing, natural window light, sharp focus, high detail")


def compare(a, b):
    """Show two photos side by side (original left, AI right)."""
    h = 600
    a, b = (im.resize((max(1, im.width * h // im.height), h)) for im in (a, b))
    sheet = Image.new("RGB", (a.width + b.width + 20, h), (255, 255, 255))
    sheet.paste(a, (0, 0))
    sheet.paste(b, (a.width + 20, 0))
    view(sheet, size=2000)


def touch_up(slugs, args):
    """Send dish photos to the desktop's image model in one batch. Keeps the untouched crop as
    images/<id>-dish-raw.jpg and makes the AI version the card photo. Returns how many changed."""
    slugs = [x for x in slugs if x]
    if args.no_ai or not slugs:
        return 0
    if GEMINI_KEY and IMAGE_BACKEND.lower() != "gate":
        return generate_pictures(slugs, args)  # Corn, 2026-12-26: AI pictures recreated from the real photo
    try:
        requests.get(f"{IMAGE_SERVER}/gate/status", timeout=5).raise_for_status()
    except Exception:
        print("\nThe desktop image server isn't reachable, keeping the photos as they are.")
        return 0
    recs, jobs = {}, []
    for slug in slugs:
        r = json.loads((RECIPES / f"{slug}.json").read_text("utf-8"))
        src = r.get("photo_raw") or r.get("photo")
        im = open_image(ROOT / src) if src else None
        if im:
            recs[slug] = (r, im)
            jobs.append({"image": b64jpeg(im), "prompt": photo_prompt(r), "strength": AI_STRENGTH})
    if not jobs:
        return 0
    print(f"\nTouching up {len(jobs)} dish photo{'s' if len(jobs) > 1 else ''} on the desktop "
          f"(checked by Claude afterwards)...")
    try:
        res = requests.post(f"{IMAGE_SERVER}/image/render", json={"images": jobs}, timeout=3600)
        res.raise_for_status()
        res = res.json()["images"]
    except Exception as e:
        print(f"  Touch-up failed ({e}), keeping the photos as they are.")
        return 0
    changed = 0
    for (slug, (r, raw)), out in zip(recs.items(), res):
        if "image" not in out:
            print(f"  {r['title']}: {out.get('error')}")
            continue
        ai = Image.open(io.BytesIO(base64.b64decode(out["image"]))).convert("RGB")
        try:
            v = ask(TOUCH_CHECK_PROMPT, [raw, ai], PIC_CHECK_SCHEMA, model=CHECK_MODEL, zoom=False)
        except Exception as e:
            v = {"verdict": "wrong", "problems": [f"couldn't check it ({e})"]}
        if v["verdict"] != "matches":
            print(f"  {r['title']}: kept the original photo, the touch-up changed the food ({'; '.join(v['problems'][:3])})")
            continue
        if not args.auto:
            compare(raw, ai)
            if input(f"  {r['title']} (original left, AI right): [Enter] use the AI one  [o]riginal > ").strip().lower() == "o":
                continue
        raw_rel = f"images/{slug}-dish-raw.jpg"
        if not r.get("photo_raw"):
            fit(raw, 1400).save(ROOT / raw_rel, "JPEG", quality=84, optimize=True)
        fit(ai, 1400).save(IMAGES / f"{slug}-dish.jpg", "JPEG", quality=86, optimize=True)
        r["photo"], r["photo_raw"] = f"images/{slug}-dish.jpg", raw_rel
        r.pop("photo_generated", None)
        stamp_picture(r, f"photo from the original, touched up by SDXL-Turbo (strength {AI_STRENGTH}), checked by {READER}")
        (RECIPES / f"{slug}.json").write_text(json.dumps(r, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        changed += 1
    print(f"  {changed} photo{'s' if changed != 1 else ''} updated.")
    return changed


KEEP_TAGS = {"sea level", "high altitude"}  # tags people add on purpose that a re-read wouldn't come up with

GEN_SCHEMA = {"type": "object", "properties": {"prompt": STR, "must_show": {"type": "array", "items": STR},
              "must_not_show": {"type": "array", "items": STR}}, "required": ["prompt", "must_show", "must_not_show"]}
GEN_PROMPT = """Write a prompt for an image model that will make a photo of this finished dish, the way this
recipe leaves it when it's served. The picture goes on the recipe card, so it must match the recipe exactly:
- Show only foods that are in the ingredient list, in the form the steps leave them (baked, sliced, mixed in, melted).
- No garnishes, sides, sauces, drinks or toppings unless the recipe has them. Plain dishware is fine.
- If the recipe makes a component (a dough, a sauce, a spice mix), show that component as the steps leave it.
- Give the dish the shape of the pan or dish the recipe bakes or serves it in: a loaf pan makes a long rectangular
  loaf (show it from the long side so the length reads), a round springform makes a round cake, a 9x13 pan makes a
  rectangle. Say that shape in the prompt.
prompt: 40-80 words of concrete visual description: the food, its colors and textures, how it's cut or plated, in what
pan or dish, then "food photography, natural light, shallow depth of field, plain neutral background". Describe the
food literally; no brand names, no text or labels, no people or hands.
must_show: the few things a viewer must be able to recognise in the picture.
must_not_show: foods people often put with this dish that this recipe does not have.{extra}

RECIPE:
{card}"""
GEN_REF_NOTE = """

A real photo of this dish is attached, and the image model gets it too. Write the prompt as instructions to recreate
this same dish from the photo: the same food, cut, plated and topped the same way, in similar dishware, but as a
better photo (better framing, light and focus). Leave out anything in the photo that isn't the dish: hands, packaging,
text, app buttons, clutter. Where the photo and the recipe disagree, follow the recipe."""
PIC_CHECK_REF_NOTE = """The first picture is a real photo of this dish; the second was generated from it and is the one
to check. It must show the same dish as the photo (same food, shape, toppings, way it's served), only better framed
and lit, and it must match the recipe. Do not count the photo's own clutter, hands or text against it.
"""
PIC_CHECK_SCHEMA = {"type": "object", "properties": {"verdict": {"type": "string", "enum": ["matches", "wrong"]},
                    "problems": {"type": "array", "items": STR}}, "required": ["verdict", "problems"]}
PIC_CHECK_PROMPT = """This picture was generated to show the dish on the recipe card below. Check it strictly.
- Does it look like this dish, the way this recipe makes it?
- Is any food visible that is NOT in the recipe (garnish, side, topping, filling, sauce)?
- Is a defining part missing or clearly wrong (chips missing from chocolate chip cookies, the wrong pasta shape,
  a frosted cake when the recipe has no frosting)?
- Any text, logos, hands, melted-looking or malformed food, or other obvious AI artifacts?
- Does the dish have the shape of the pan the recipe uses (a long loaf from a loaf pan, not a square or round one)?
verdict is "matches" only if nothing is wrong; otherwise list each problem in a few words.
Must show: {must}
Must not show: {must_not}

RECIPE:
{card}"""
TOUCH_CHECK_PROMPT = """The first picture is a real photo of a dish. The second is a retouched version meant to only
improve lighting, color and sharpness. Compare the food in them. verdict is "matches" if the second shows exactly the
same food: nothing added, removed or turned into something else, and no text or AI artifacts. Otherwise "wrong", with
the problems."""
GEN_ROUNDS = int(os.environ.get("RECIPE_GEN_ROUNDS", "3"))
GEN_PER_ROUND = int(os.environ.get("RECIPE_GEN_PER_ROUND", "2"))
GEN_PER_ROUND_PAID = int(os.environ.get("RECIPE_GEN_PER_ROUND_PAID", "1"))  # Gemini charges per picture


def gate_ok():
    try:
        requests.get(f"{IMAGE_SERVER}/gate/status", timeout=5).raise_for_status()
        return True
    except Exception:
        return False


def image_backend():
    """Which picture maker this run uses: 'gate', 'gemini' or None."""
    b = IMAGE_BACKEND.lower()
    if b == "none":
        return None
    if b in ("gate", "auto") and gate_ok():
        return "gate"
    if b in ("gemini", "auto") and GEMINI_KEY:
        return "gemini"
    return None


def gemini_picture(prompt, width, height, ref=None):
    """One picture from Google's Gemini image model, recreating the dish in ref (base64 jpeg) when given.
    Returns {"image": base64 jpeg} or {"error": ...}."""
    ratio = "4:3" if width > height else ("3:4" if height > width else "1:1")
    parts = [{"text": prompt}]
    if ref:
        parts = [{"inline_data": {"mime_type": "image/jpeg", "data": ref}},
                 {"text": "Recreate the dish in this photo as a new, better food photo: " + prompt}]
    body = {"contents": [{"parts": parts}],
            "generationConfig": {"responseModalities": ["IMAGE"], "imageConfig": {"aspectRatio": ratio}}}
    for attempt in range(3):
        try:
            res = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent",
                                headers={"x-goog-api-key": GEMINI_KEY}, json=body, timeout=180)
            if res.status_code in (429, 500, 503) and attempt < 2:
                time.sleep(20 * (attempt + 1))
                continue
            if res.status_code >= 400:
                return {"error": f"Gemini said {res.status_code}: {res.text[:200]}"}
            for part in (res.json().get("candidates") or [{}])[0].get("content", {}).get("parts", []):
                data = (part.get("inlineData") or part.get("inline_data") or {}).get("data")
                if data:
                    im = Image.open(io.BytesIO(base64.b64decode(data))).convert("RGB")
                    return {"image": b64jpeg(im)}
            return {"error": "Gemini sent no picture (" + json.dumps(res.json())[:200] + ")"}
        except Exception as e:
            err = str(e).replace(GEMINI_KEY, "***") if GEMINI_KEY else str(e)
            if attempt == 2:
                return {"error": f"Gemini failed: {err[:200]}"}
            time.sleep(10)
    return {"error": "Gemini failed"}


def render_pictures(backend, items):
    """Draw every item ({prompt, seed, width, height}); returns one {"image"} or {"error"} per item, in order."""
    if backend == "gemini":
        return [gemini_picture(i["prompt"], i["width"], i["height"], i.get("ref")) for i in items]
    res = requests.post(f"{IMAGE_SERVER}/image/render", json={"images": [{"mode": "generate", "items": items}]},
                        timeout=7200)
    res.raise_for_status()
    outs = res.json()["images"][0]
    if "images" not in outs:
        raise RuntimeError(outs.get("error") or outs)
    return outs["images"]


DRAW_SCHEMA = {"type": "object", "properties": {"svg": STR}, "required": ["svg"]}
DRAW_PROMPT = """Draw this finished dish as an illustration for its recipe card: one complete SVG document, viewBox
"0 0 1200 900" (4:3), seen from about 45 degrees above, on a warm plain background (#efe6d4) with a soft shadow under
the dish. Detailed flat-vector food illustration: build each food from many shapes, with gradients for volume, darker
shading and lighter highlights, and texture (crumbs, sugar, grill marks, sauce gloss, herb flecks) so it reads as
appetizing food, not icons. It must match the recipe exactly:
- Show only foods in the ingredient list, in the form the steps leave them (baked, sliced, glazed, mixed in), in the
  dish or pan the recipe uses, plated the way the steps end.
- No garnishes, sides, sauces or toppings the recipe doesn't have. No text, labels, logos, people or hands.
- Everything inside the SVG: no external images, fonts or links.{extra}

RECIPE:
{card}"""
DRAW_ROUNDS = int(os.environ.get("RECIPE_DRAW_ROUNDS", "2"))


def svg_to_image(svg):
    import cairosvg  # only needed for drawn covers
    if re.search(r"<(script|foreignObject)|(?:xlink:)?href\s*=\s*[\"'](?!#)", svg, re.I):
        raise ValueError("the drawing has scripts or outside links")
    png = cairosvg.svg2png(bytestring=svg.encode("utf-8"), output_width=1400, output_height=1050)
    return Image.open(io.BytesIO(png)).convert("RGB")


def draw_covers(slugs, args):
    """Last resort for recipes with no photo and no passing generated picture: Claude draws the dish as an SVG
    illustration, which is checked against the recipe like a generated picture. Saved with photo_generated='drawn'."""
    slugs = [x for x in slugs if x]
    if args.no_ai or not slugs or os.environ.get("RECIPE_DRAWN_COVERS", "1") != "1":
        return 0
    done = 0
    print(f"\nDrawing covers for {len(slugs)} recipe{'s' if len(slugs) > 1 else ''} (last resort, checked by Claude)...")
    for slug in slugs:
        r = json.loads((RECIPES / f"{slug}.json").read_text("utf-8"))
        if r.get("photo"):
            continue
        problems = []
        for rnd in range(DRAW_ROUNDS):
            extra = ("\n\nAn earlier drawing had these problems, fix them:\n- " + "\n- ".join(problems)) if problems else ""
            try:
                im = svg_to_image(ask(DRAW_PROMPT.format(card=card_text(r), extra=extra), [], DRAW_SCHEMA)["svg"])
                v = ask(PIC_CHECK_PROMPT.format(card=card_text(r), must="the dish as this recipe makes it", must_not="-")
                        + "\nThis is a drawn illustration, so a flat drawn style is fine; judge only what food it shows.",
                        [im], PIC_CHECK_SCHEMA, model=CHECK_MODEL, zoom=False)
            except UsageCapped:
                raise
            except Exception as e:
                problems = [f"couldn't use the drawing ({str(e)[:150]})"]
                continue
            if v["verdict"] == "matches":
                fit(im, 1400).save(IMAGES / f"{slug}-dish.jpg", "JPEG", quality=88, optimize=True)
                r["photo"], r["photo_generated"] = f"images/{slug}-dish.jpg", "drawn"
                stamp_picture(r, f"drawn as SVG by {READER}, checked by {READER}")
                (RECIPES / f"{slug}.json").write_text(json.dumps(r, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                done += 1
                print(f"  {r['title']}: drawn cover made (round {rnd + 1})")
                break
            problems = [s(x) for x in v["problems"] if s(x)] or ["the check didn't pass it"]
        else:
            print(f"  {r['title']}: no drawing passed the check ({'; '.join(problems[:3])}), keeping the plain cover")
    return done


def generate_pictures(slugs, args):
    """Make a dish picture for recipes that have no photo: Claude writes the image prompt from the card, FLUX on
    the desktop draws a few, and Claude checks each against the recipe. A picture is only used if it passes;
    failures feed the next round's prompt. After GEN_ROUNDS rounds the recipe keeps its plain cover.
    A recipe with a real dish photo gets it recreated by Gemini instead (the photo is the reference and is kept as
    photo_raw); if nothing passes, it keeps the real photo."""
    slugs = [x for x in slugs if x]
    if args.no_ai or not slugs:
        return 0
    recs = {slug: json.loads((RECIPES / f"{slug}.json").read_text("utf-8")) for slug in slugs}
    refs = {}
    for slug, r in recs.items():
        src = r.get("photo_raw") or (r.get("photo") if not r.get("photo_generated") else None)
        im = open_image(ROOT / src) if src and (ROOT / src).exists() else None
        if im:
            refs[slug] = im
    backend = "gemini" if refs and GEMINI_KEY else image_backend()
    if refs and backend != "gemini":
        slugs = [x for x in slugs if x not in refs]  # only Gemini can work from the photo; keep the real ones
        if not slugs:
            return 0
    if not backend:
        print("\nNo picture maker is available (the desktop isn't reachable and there's no GEMINI_API_KEY).")
        return draw_covers(slugs, args)
    todo, feedback, specs, done = list(slugs), {}, {}, 0
    maker = "FLUX on the desktop" if backend == "gate" else f"Gemini ({GEMINI_MODEL})"
    print(f"\nMaking dish pictures for {len(todo)} recipe{'s' if len(todo) > 1 else ''} ({maker}, checked by Claude)...")
    for rnd in range(GEN_ROUNDS):
        if not todo:
            break
        items, owners = [], []
        for slug in todo:
            r = recs[slug]
            extra = ""
            if feedback.get(slug):
                extra = ("\n\nEarlier pictures from your prompt had these problems, write the prompt so they can't happen:\n- "
                         + "\n- ".join(feedback[slug]) + f"\nEarlier prompt: {specs[slug]['prompt']}")
            try:
                ref = refs.get(slug)
                specs[slug] = ask(GEN_PROMPT.format(card=card_text(r), extra=(GEN_REF_NOTE if ref else "") + extra),
                                  [ref] if ref else [], GEN_SCHEMA)
            except Exception as e:
                print(f"  {r['title']}: couldn't write an image prompt ({e})")
                continue
            for k in range(GEN_PER_ROUND if backend == "gate" else GEN_PER_ROUND_PAID):
                items.append({"prompt": specs[slug]["prompt"], "seed": int(hashlib.md5(f"{slug}{rnd}{k}".encode()).hexdigest()[:8], 16),
                              "width": 1024, "height": 768, "ref": b64jpeg(refs[slug]) if slug in refs else None})
                owners.append(slug)
        if not items:
            break
        try:
            outs = render_pictures(backend, items)
        except Exception as e:
            print(f"  Picture generation failed ({e}).")
            break
        passed = set()
        for slug, out in zip(owners, outs):
            if slug in passed:
                continue
            r = recs[slug]
            if "image" not in out:
                print(f"  {r['title']}: {out.get('error')}")
                continue
            im = Image.open(io.BytesIO(base64.b64decode(out["image"]))).convert("RGB")
            sp = specs[slug]
            try:
                ref = refs.get(slug)
                v = ask((PIC_CHECK_REF_NOTE if ref else "")
                        + PIC_CHECK_PROMPT.format(card=card_text(r), must=", ".join(sp["must_show"]) or "-",
                                                  must_not=", ".join(sp["must_not_show"]) or "-"),
                        [ref, im] if ref else [im], PIC_CHECK_SCHEMA,
                        model=CHECK_MODEL, zoom=False)
            except Exception as e:
                print(f"  {r['title']}: couldn't check the picture ({e})")
                continue
            if v["verdict"] != "matches":
                feedback.setdefault(slug, [])
                feedback[slug] += [s(x) for x in v["problems"] if s(x) and s(x) not in feedback[slug]]
                continue
            passed.add(slug)
            ref = refs.get(slug)
            if ref and not r.get("photo_raw"):
                fit(ref, 1400).save(IMAGES / f"{slug}-dish-raw.jpg", "JPEG", quality=84, optimize=True)
                r["photo_raw"] = f"images/{slug}-dish-raw.jpg"
            fit(im, 1400).save(IMAGES / f"{slug}-dish.jpg", "JPEG", quality=86, optimize=True)
            r["photo"], r["photo_generated"] = f"images/{slug}-dish.jpg", "photo" if ref else True
            stamp_picture(r, (f"Gemini ({GEMINI_MODEL})" if backend == "gemini" else "FLUX.1-schnell on the desktop")
                          + (", recreated from the original photo" if ref else "") + f", checked by {READER}")
            (RECIPES / f"{slug}.json").write_text(json.dumps(r, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            done += 1
            print(f"  {r['title']}: picture made (round {rnd + 1})")
        todo = [x for x in todo if x not in passed]
    for slug in todo:
        print(f"  {recs[slug]['title']}: no picture passed the check ({'; '.join(feedback.get(slug, [])[:4]) or 'none made'})"
              + (", keeping the real photo" if slug in refs else ""))
    return done + draw_covers([x for x in todo if x not in refs], args)


EDITABLE = ["title", "description", "cuisine", "type", "uploaded_by", "author", "source", "source_url", "yield", "prep_time",
            "cook_time", "total_time", "oven", "tags", "ingredients", "instructions", "notes", "altitude", "altitudes",
            "altitude_oven"]


def edit_existing(slug):
    """Open a published recipe in the editor, then save it back. Its id (and URL) stays the same."""
    p = RECIPES / f"{slug}.json"
    if not p.exists():
        print(f"No recipe called {slug}. Run with --list to see them.")
        return False
    r = json.loads(p.read_text("utf-8"))
    part = {k: r.get(k) for k in EDITABLE}
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as t:
        json.dump(part, t, indent=2, ensure_ascii=False)
        path = t.name
    editor = os.environ.get("EDITOR") or ("notepad.exe" if os.name == "nt" else "nano")
    print(f"Opened {slug} in {editor}. Save and close it to continue.")
    subprocess.run([editor, path])
    try:
        new = json.loads(Path(path).read_text("utf-8"))
    except Exception as e:
        print(f"That edit didn't parse ({e}), nothing changed.")
        return False
    finally:
        os.unlink(path)
    if new == part:
        print("No changes.")
        return False
    by, url = s(new.get("uploaded_by")) or None, s(new.get("source_url")) or None
    new = clean(new)
    new.pop("is_recipe", None)
    new["uploaded_by"], new["source_url"] = by, url
    for k in EDITABLE:
        r[k] = new.get(k)
    p.write_text(json.dumps(r, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    show(r | {"is_recipe": True})
    return True


def view(photo, size=1400):
    path = Path(tempfile.gettempdir()) / "recipe-box-dish.jpg"
    fit(photo, size).save(path, "JPEG", quality=88)
    if os.name == "nt":
        os.startfile(path)
    else:
        subprocess.run(["xdg-open", str(path)])


def handle(job, args):
    path, files, meta = job
    dishes = [f for f in files if is_dish(f)] if path.is_dir() else []
    sources = [f for f in files if f not in dishes]
    if not args.allow_duplicates:
        same = same_files(sources + dishes)
        if same:
            file_duplicate(path, same, "the same file")
            return None
    imgs, texts, pages = load_inputs(sources)
    if not imgs and not texts:
        print("  Nothing readable here, leaving it.")
        return None
    note = s(meta.get("note"))
    # The upload form puts the uploader's altitude choice at the front of the note: "[Altitude: 5,000 ft (Denver)]".
    m = re.match(r"\[Altitude: ([^\]]+)\]\s*", note)
    chosen_alt = s(m.group(1)) if m else ""
    note = note[m.end():] if m else note
    if chosen_alt:
        print(f"  Uploader's altitude: {chosen_alt}")
    if note:
        print(f"  Sender's note: {note}")
    for notes in ([*path.glob("*review-notes.log")] if path.is_dir() else [path.with_name(path.stem + ".review-notes.log")]):
        if notes.exists():
            print("  " + notes.read_text("utf-8").split("\n\nDraft:")[0].replace("\n", "\n  "))
            notes.unlink()
    by = args.by or s(meta.get("uploaded_by"))
    tag_spec = ", ".join(x for x in (args.tags, ", ".join(s(t) for t in meta.get("tags") or [] if s(t))) if x)  # meta.json can carry tags

    link = s(meta.get("link"))
    photo = open_image(dishes[0]) if dishes else None
    where = ("from the web page" if link else "sent with it") if photo else ""
    if not photo and pages:
        photo = find_photo(pages)
        where = "cropped from the recipe" if photo else ""

    r = None
    trusted = path.is_dir() and (path / "reviewed.json").exists()
    while True:
        if r is None and trusted:
            r = clean(json.loads((path / "reviewed.json").read_text("utf-8")))
        if r is None:
            try:
                r = clean(extract(imgs, texts, note))
                if r["is_recipe"] and not (r["ingredients"] and r["instructions"]):
                    print("  Came back missing ingredients or steps, reading it again...")
                    r = clean(extract(imgs, texts, note))
            except UsageCapped:
                raise
            except Exception as e:
                print(f"  Model call failed: {e}")
                if args.auto or input("  [r]etry or [s]kip > ").strip().lower() != "r":
                    return None
                continue
        r["uploaded_by"] = by or None
        r["source_url"] = link or None
        if link and (not r["source"] or r["source"].lower() in ("handwritten card", "web page", "website")):
            r["source"] = urlparse(link).netloc.replace("www.", "")
        if tag_spec and not r.get("_tagged"):
            r["tags"] = change_tags(r["tags"], tag_spec if tag_spec.lstrip()[:1] in "+-" else
                                    ", ".join("+" + t.strip() for t in tag_spec.split(",") if t.strip()))
            r["_tagged"] = True
        show(r)
        print(f"  Dish photo: {where}" if photo else "  Dish photo: none (the card gets a plain cover)")
        if trusted:
            break
        if args.auto:
            if not r["is_recipe"]:
                print("  Doesn't look like a recipe, moved to drop/_skipped.")
                file_away(path, "_skipped")
                return None
            r, ok, problems = verify(r, imgs, texts, note)
            r["uploaded_by"], r["source_url"] = by or None, link or None
            if link and (not r["source"] or r["source"].lower() in ("handwritten card", "web page", "website")):
                r["source"] = urlparse(link).netloc.replace("www.", "")
            if tag_spec:
                r["tags"] = change_tags(r["tags"], tag_spec if tag_spec.lstrip()[:1] in "+-" else
                                        ", ".join("+" + t.strip() for t in tag_spec.split(",") if t.strip()))
            if not ok:
                hold(path, r, problems)
                return None
            break
        keys = "  [Enter] keep it  [t]ags  [e]dit  [b]y who  [r]etry  [s]kip"
        keys += "  [v]iew photo  [x] no photo" if photo else ""
        a = input(keys + " > ").strip().lower()
        if a in ("", "a", "y"):
            break
        if a == "s":
            file_away(path, "_skipped")
            return None
        if a == "b":
            by = input("  Added by (blank for none): ").strip()
        elif a == "t":
            ask_tags(r)
        elif a == "e":
            r = edit(r)
        elif a == "r":
            r = None
        elif a == "v" and photo:
            view(photo)
        elif a == "x":
            photo, where = None, ""
    if chosen_alt and not r.get("altitude") and not r.get("altitudes") and not chosen_alt.lower().startswith("sea level"):
        r["altitude"] = chosen_alt  # sea level is what the site shows when no altitude is set
    dup = None if args.allow_duplicates else find_duplicate(r)
    if dup:
        if args.auto:
            file_duplicate(path, *dup)
            return None
        if input(f"  This looks like {dup[0]} ({dup[1]}). Publish it anyway? [y/N] > ").strip().lower() != "y":
            file_duplicate(path, *dup)
            return None
    slug = save(r, imgs, photo, sources, dishes)
    if path.is_dir():
        shutil.rmtree(path, ignore_errors=True)  # only meta.json is left
    print(f"  Saved as recipes/{slug}.json, originals kept in originals/")
    return r["title"], (slug if photo else None), (None if photo else slug)


def set_photo(slug, file):
    """Give an existing recipe a photo: a file, or 'auto' to look for one in its originals."""
    p = RECIPES / f"{slug}.json"
    r = json.loads(p.read_text("utf-8"))
    if file == "auto":
        srcs = [ROOT / o for o in r.get("originals") or [] if not is_dish(ROOT / o)]
        srcs = srcs or [ROOT / i for i in r.get("images") or []]
        photo = find_photo(load_inputs(srcs)[2])
        if not photo:
            print(f"  {slug}: no dish photo found")
            return False
    else:
        src = Path(file)
        photo = open_image(src)
        if not photo:
            return False
        ORIGINALS.mkdir(exist_ok=True)
        target = ORIGINALS / f"{slug}-dish{src.suffix.lower()}"
        shutil.copy2(src, target)
        r["originals"] = sorted(set((r.get("originals") or []) + [f"originals/{target.name}"]))
    r["photo"] = save_photo(slug, photo)
    r.pop("photo_generated", None)
    old_raw = r.pop("photo_raw", None)
    if old_raw and (ROOT / old_raw).exists():
        (ROOT / old_raw).unlink()
    p.write_text(json.dumps(r, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"  {slug}: photo saved")
    return True


def redo(args):
    """Read published recipes again from their originals with the current model and check. A recipe whose new read
    doesn't pass keeps its old card (listed in logs/redo-held.log). Then photos: real photos get the touch-up
    again from the untouched original, and recipes without one get a picture made."""
    if not args.no_push:
        git("pull", "-q", "--rebase", check=False)
    slugs = args.redo or [p.stem for p in sorted(RECIPES.glob("*.json")) if p.name != "index.json"]
    redone, held, touch, gen = [], [], [], []
    hold_log = ROOT / "logs" / "redo-held.log"
    hold_log.parent.mkdir(exist_ok=True)
    for k, slug in enumerate(slugs, 1):
        p = RECIPES / f"{slug}.json"
        if not p.exists():
            print(f"[{k}/{len(slugs)}] {slug}: no such recipe")
            continue
        old = json.loads(p.read_text("utf-8"))
        print(f"\n[{k}/{len(slugs)}] {old['title']}: reading again with Claude ({MODEL})...")
        srcs = [ROOT / o for o in old.get("originals") or [] if not is_dish(ROOT / o) and (ROOT / o).exists()]
        imgs, texts, pages = load_inputs(srcs)
        if not imgs and not texts:
            held.append((slug, ["no readable originals"]))
            continue
        try:
            r = clean(extract(imgs, texts, None))
            r, ok, problems = verify(r, imgs, texts)
        except Exception as e:
            ok, problems = False, [f"model call failed: {e}"]
        if not ok:
            print("  Didn't pass the check, keeping the current card.")
            held.append((slug, problems))
            with open(hold_log, "a", encoding="utf-8") as f:
                f.write(f"=== {datetime.datetime.now():%Y-%m-%d %H:%M} {slug}\n- " + "\n- ".join(problems) + "\n\n")
            continue
        r.pop("is_recipe", None)
        r["tags"] = list(dict.fromkeys(r["tags"] + [t for t in old.get("tags") or [] if t in KEEP_TAGS]))
        if old.get("source_url") and (not r["source"] or r["source"].lower() in ("handwritten card", "web page", "website")):
            r["source"] = urlparse(old["source_url"]).netloc.replace("www.", "")
        new = dict(old)
        for key in EDITABLE:
            if key not in ("uploaded_by", "source_url"):
                new[key] = r.get(key)
        stamp_card(new)
        p.write_text(json.dumps(new, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        redone.append(slug)
        if old.get("photo") and not old.get("photo_generated"):
            touch.append(slug)
        elif old.get("photo_generated") and str((old.get("made") or {}).get("picture_by", "")).startswith("Gemini"):
            pass  # already has a picture from the current picture maker
        else:
            photo = find_photo(pages) if pages else None  # a real dish photo on the original beats a made one
            if photo:
                new["photo"] = save_photo(slug, photo)
                new.pop("photo_generated", None)
                stamp_picture(new, "photo from the original")
                p.write_text(json.dumps(new, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                touch.append(slug)
            else:
                gen.append(slug)
    touch_up(touch, args)
    generate_pictures(gen, args)
    total = build_index()
    print(f"\nRead again: {len(redone)} of {len(slugs)}. Claude usage this run: {USAGE['calls']} calls, about ${USAGE['cost_usd']:.2f} at API prices"
          + (f", session at {USAGE['five_hour']:.0%}." if USAGE["five_hour"] is not None else "."))
    for slug, probs in held:
        print(f"  kept the old card for {slug}: {'; '.join(probs[:3])}")
    if (redone or touch or gen) and not args.no_push and publish(f"Re-read {len(redone)} recipe{'s' if len(redone) != 1 else ''} ({READER}), redo photos"):
        print(f"Published ({total} in the box).")


REDO_QUEUE = "_redo"  # drop/_redo/<recipe id>: published recipes waiting to be read again (cloud run)


def queued_redos():
    q = DROP / REDO_QUEUE
    return sorted(f.name for f in q.iterdir() if f.is_file()) if q.exists() else []


def run_redo_queue(args, budget):
    """Cloud run: after new uploads, use what's left of --max on recipes queued in drop/_redo/."""
    queue = queued_redos()
    if not queue or (args.max and budget <= 0):
        return
    take = queue[:budget] if args.max else queue
    print(f"\nRe-reading {len(take)} of {len(queue)} queued recipe{'s' if len(queue) > 1 else ''}: {', '.join(take)}")
    args.redo = take
    redo(args)
    for slug in take:  # done, or kept its old card (listed above)
        (DROP / REDO_QUEUE / slug).unlink(missing_ok=True)
    left = len(queued_redos())
    print(f"{left} recipe{'s' if left != 1 else ''} still queued for re-reading.")


def publish(msg):
    try:
        git("add", "recipes", "images", "originals")
        git("commit", "-q", "-m", msg)
        if git("push", "-q", check=False).returncode != 0:  # the other machine pushed meanwhile
            git("pull", "-q", "--rebase")
            git("push", "-q")
        return True
    except subprocess.CalledProcessError as e:
        print(f"\nSaved locally, but git failed: {e.stderr.strip()}")
        return False


def waiting_note():
    held = [p for p in (DROP / "_review").iterdir() if not p.name.endswith("review-notes.log")] if (DROP / "_review").exists() else []
    if held:
        print(f"{len(held)} waiting for a look in drop/_review (python tools/ingest.py --review).")


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Add recipes to Recipe Box.")
    ap.add_argument("--allow-duplicates", action="store_true",
                    help="publish new recipes even if they look like one already on the site")
    ap.add_argument("--by", help='"added by" name for local files')
    ap.add_argument("--review", action="store_true",
                    help="review each recipe by hand instead of the automatic check (includes ones held in drop/_review)")
    ap.add_argument("-y", "--yes", action="store_true", help="with --edit, publish without asking")
    ap.add_argument("--reviewed", action="store_true",
                    help="publish held recipes whose folder has a reviewed.json (a hand-checked version), without the automatic check")
    ap.add_argument("--quiet", action="store_true", help="print nothing when there's nothing to do (for the hourly run)")
    ap.add_argument("--log", metavar="FILE", help="append output to FILE (kept under about 1 MB)")
    ap.add_argument("--tags", help='tags for every new recipe this run, e.g. "holiday, family" (or "+x -y")')
    ap.add_argument("--no-ai", action="store_true", help="don't send dish photos to the AI touch-up")
    ap.add_argument("--edit", metavar="RECIPE_ID", help="edit a published recipe, then publish the change")
    ap.add_argument("--list", action="store_true", help="list recipe ids")
    ap.add_argument("--touch-up", nargs="*", metavar="RECIPE_ID",
                    help="run the AI touch-up on these recipes (no ids: every photo that hasn't had it)")
    ap.add_argument("--no-push", action="store_true", help="don't commit or push")
    ap.add_argument("--url", nargs="+", metavar="LINK", help="add recipes from web pages")
    ap.add_argument("--reindex", action="store_true", help="only rebuild recipes/index.json")
    ap.add_argument("--photo", nargs=2, metavar=("RECIPE_ID", "FILE"),
                    help="give a recipe a dish photo; FILE can be 'auto' to crop one from its originals")
    ap.add_argument("--make-pictures", nargs="*", metavar="RECIPE_ID",
                    help="make a checked AI dish picture for these recipes (no ids: every recipe without a photo)")
    ap.add_argument("--redo", nargs="*", metavar="RECIPE_ID",
                    help="read published recipes again from their originals and redo their photos (no ids: all of them)")
    ap.add_argument("--find-photos", action="store_true", help="look for dish photos for every recipe without one")
    ap.add_argument("--cloud", action="store_true",
                    help="cloud run (CLOUD_RUN.md): keep drop/ on the inbox branch between runs, no prompts")
    ap.add_argument("--queue-redo", nargs="*", metavar="RECIPE_ID",
                    help="queue published recipes (no ids: all of them) to be read again by later cloud runs, then stop")
    ap.add_argument("--max", type=int, default=MAX_PER_RUN, metavar="N",
                    help="read at most N recipes this run; the rest wait for the next run (0: no limit)")
    args = ap.parse_args()
    global CLOUD
    CLOUD = args.cloud
    args.auto = not args.review
    if args.log:
        log = Path(args.log)
        log.parent.mkdir(parents=True, exist_ok=True)
        if log.exists() and log.stat().st_size > 1_000_000:
            log.replace(log.with_suffix(log.suffix + ".old"))
        sys.stdout = sys.stderr = open(log, "a", encoding="utf-8", buffering=1)
    for d in (DROP, RECIPES, IMAGES):
        d.mkdir(exist_ok=True)

    if args.queue_redo is not None:
        CLOUD = True
        git("pull", "-q", "--rebase", check=False)
        restore_drop_state()
        slugs = args.queue_redo or [p.stem for p in sorted(RECIPES.glob("*.json")) if p.name != "index.json"]
        (DROP / REDO_QUEUE).mkdir(parents=True, exist_ok=True)
        for slug in slugs:
            if (RECIPES / f"{slug}.json").exists():
                (DROP / REDO_QUEUE / slug).write_text(now_utc() + "\n", encoding="utf-8")
            else:
                print(f"  {slug}: no such recipe")
        if args.no_push:
            print(f"{len(queued_redos())} recipes queued locally (not saved to the inbox branch).")
        elif save_drop_state(f"Queue {len(slugs)} recipes to be read again"):
            print(f"{len(queued_redos())} recipes queued. Cloud runs (--cloud) read them after any new uploads.")
        else:
            print("Couldn't save the queue to the inbox branch.")
        return

    if args.reindex:
        print(f"Index rebuilt with {build_index()} recipes.")
        return
    if args.list:
        for p in sorted(RECIPES.glob("*.json")):
            if p.name != "index.json":
                r = json.loads(p.read_text("utf-8"))
                print(f"{p.stem:42} {r.get('title')}  [{', '.join(r.get('tags') or [])}]")
        return
    if args.edit or args.touch_up is not None:
        if not args.no_push:
            git("pull", "-q", "--rebase", check=False)
        if args.edit:
            changed = edit_existing(args.edit)
            if changed and not args.yes:
                while (a := input("  [Enter] publish it  [t]ags  [e]dit again  [q]uit without publishing > ").strip().lower()) in ("t", "e"):
                    if a == "t":
                        p = RECIPES / f"{args.edit}.json"
                        r = json.loads(p.read_text("utf-8"))
                        ask_tags(r)
                        p.write_text(json.dumps(r, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                        print(f"  Tags: {', '.join(r['tags'])}")
                    else:
                        edit_existing(args.edit)
                if a == "q":
                    git("checkout", "--", f"recipes/{args.edit}.json", check=False)
                    print("Left it as it was.")
                    return
            msg = f"Edit {args.edit}"
        else:
            slugs = args.touch_up or [p.stem for p in sorted(RECIPES.glob("*.json")) if p.name != "index.json"
                                      and (lambda r: r.get("photo") and not r.get("photo_raw"))(json.loads(p.read_text("utf-8")))]
            changed = touch_up(slugs, args)
            msg = "Touch up dish photos"
        build_index()
        if changed and not args.no_push and publish(msg):
            print("Published. The site updates in a minute or two.")
        return
    if args.make_pictures is not None:
        if not args.no_push:
            git("pull", "-q", "--rebase", check=False)
        slugs = args.make_pictures or [p.stem for p in sorted(RECIPES.glob("*.json")) if p.name != "index.json"
                                       and not json.loads(p.read_text("utf-8")).get("photo")]
        done = generate_pictures(slugs, args)
        build_index()
        if done and not args.no_push and publish(f"Add {done} dish picture{'s' if done > 1 else ''}"):
            print("Published.")
        return
    if args.redo is not None:
        redo(args)
        return
    if args.photo or args.find_photos:
        if args.photo:
            slugs = [(args.photo[0], args.photo[1])]
        else:
            slugs = [(p.stem, "auto") for p in sorted(RECIPES.glob("*.json"))
                     if p.name != "index.json" and not json.loads(p.read_text("utf-8")).get("photo")]
        got = [slug for slug, f in slugs if set_photo(slug, f)]
        done = len(got)
        touch_up(got, args)
        build_index()
        if done and not args.no_push:
            publish(f"Add dish photo{'s' if done > 1 else ''}")
            print("Published.")
        return
    if not args.no_push:
        git("pull", "-q", "--rebase", check=False)
    started = datetime.datetime.now()
    if CLOUD and not args.no_push:
        back = restore_drop_state()
        if back:
            print(f"Brought back {back} file{'s' if back != 1 else ''} waiting in drop/ from earlier runs.")
    n = pull_inbox()
    if n or args.url or (not args.quiet):
        print(f"=== {started:%Y-%m-%d %H:%M}")
    if n:
        print(f"Pulled {n} upload{'s' if n > 1 else ''} from the website.")
    prepare_links(args.url or [])
    jobs = gather(include_review=args.review or args.reviewed)
    if args.reviewed:
        jobs = [j for j in jobs if j[0].is_dir() and (j[0] / "reviewed.json").exists()]
    if not jobs:
        if CLOUD and queued_redos():
            run_redo_queue(args, args.max)
            if not args.no_push and not save_drop_state("Update recipes waiting in drop/"):
                print("  Couldn't save the re-read queue to the inbox branch; some may be read again next run.")
            return
        if not args.quiet:
            print(f"Nothing to add. Put recipe photos or files in {DROP}")
            waiting_note()
        return
    if args.quiet and not n:
        print(f"=== {started:%Y-%m-%d %H:%M}")
    if ASK_MODE != "relay" and not Path(CLAUDE).exists() and not shutil.which(CLAUDE):
        print(f"Can't find Claude Code ({CLAUDE}). Install it, sign in once with  claude , or set RECIPE_CLAUDE.")
        sys.exit(1)

    if args.max and len(jobs) > args.max:
        print(f"{len(jobs)} recipes waiting; reading {args.max} this run, the rest wait for the next one.")
        jobs = jobs[:args.max]
    added, photos, missing = [], [], []
    global WAIT_AT_CAP
    WAIT_AT_CAP = not args.quiet
    for k, job in enumerate(jobs, 1):
        print(f"\n[{k}/{len(jobs)}] {job[0].name}: reading with Claude ({MODEL})...")
        try:
            got = handle(job, args)
        except UsageCapped as e:
            print(f"  Stopping here: {e}. The rest stay in drop/ for the next run.")
            break
        if got:
            added.append(got[0])
            photos.append(got[1])
            missing.append(got[2])
    try:
        touch_up(photos, args)  # all at once at the end, so Ollama only steps off the GPU once per kind
        generate_pictures(missing, args)
    except UsageCapped as e:
        print(f"  Photos wait for the next run ({e}).")

    total = build_index()
    waiting_note()
    if not added:
        print("\nNothing new saved.")
    elif args.no_push:
        print(f"\nSaved {len(added)} locally ({total} in the box). Not pushed.")
    else:
        msg = "Add " + ", ".join(added) if len(added) <= 3 else f"Add {len(added)} recipes"
        if publish(msg):
            print(f"\nPublished {len(added)} recipe{'s' if len(added) > 1 else ''} ({total} in the box). The site updates in a minute or two.")
        elif CLOUD:
            print("  Not published, so nothing is taken out of the waiting list.")
            return
    if CLOUD:
        run_redo_queue(args, args.max - len(jobs))
    if CLOUD and not args.no_push and not save_drop_state("Update recipes waiting in drop/"):
        print("  Couldn't save what's left in drop/ to the inbox branch; it may be read again next run.")


if __name__ == "__main__":
    main()