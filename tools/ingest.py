#!/usr/bin/env python3
"""Recipe Box ingest.

Put photos, scans, PDFs or text files in the drop folder (one file per recipe,
or a subfolder holding every page of one recipe), then run this. It also pulls
anything people sent through the site's Add page.

    python tools/ingest.py              review each recipe, then publish
    python tools/ingest.py --by Mom     "added by" for local files
    python tools/ingest.py --yes        accept everything without review
    python tools/ingest.py --no-push    save locally only
    python tools/ingest.py --reindex    just rebuild recipes/index.json
    python tools/ingest.py --photo apple-crisp C:/path/pie.jpg    give a recipe a dish photo
    python tools/ingest.py --find-photos    crop dish photos for recipes that don't have one
    python tools/ingest.py -y               same as --yes
    python tools/ingest.py --tags "holiday, family"   add tags to every new recipe this run
    python tools/ingest.py --list           list recipe ids
    python tools/ingest.py --edit apple-crisp       edit a published recipe and publish the change
    python tools/ingest.py --touch-up [IDS]  AI touch-up for photos that haven't had it
    python tools/ingest.py --no-ai          skip the AI photo touch-up this run

At review, t changes tags. Type a new list ("pie, holiday") or changes ("+holiday -easy").

A photo of the finished dish can go in a recipe's subfolder as dish.jpg. Without one, the
model looks for a food photo on the recipe itself (magazine pages, printouts) and crops it.
The untouched source files are moved to originals/, named after the recipe.

Model settings: RECIPE_OLLAMA (default http://ihatewindows:11434), RECIPE_MODEL (default qwen3.5:9b).
"""
import argparse, base64, datetime, io, json, os, re, shutil, subprocess, sys, tempfile, unicodedata
from pathlib import Path

import requests
from PIL import Image, ImageOps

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
OLLAMA = os.environ.get("RECIPE_OLLAMA", "http://ihatewindows:11434").rstrip("/")
IMAGE_SERVER = os.environ.get("RECIPE_IMAGES", OLLAMA).rstrip("/")  # the GPU gate on the desktop
# how much the AI touch-up may change a photo (0-1). Above ~0.35 it starts changing the food itself.
AI_STRENGTH = float(os.environ.get("RECIPE_AI_STRENGTH", "0.25"))
MODEL = os.environ.get("RECIPE_MODEL", "qwen3.5:9b")

IMG_EXT = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".gif", ".bmp", ".tif", ".tiff"}
TXT_EXT = {".txt", ".md"}
PDF_EXT = {".pdf"}
ALL_EXT = IMG_EXT | TXT_EXT | PDF_EXT

CUISINES = ["American", "Southern", "Cajun", "Tex-Mex", "Mexican", "Italian", "French", "Spanish", "German",
            "British", "Greek", "Mediterranean", "Middle Eastern", "Indian", "Chinese", "Japanese", "Korean",
            "Thai", "Vietnamese", "Caribbean"]
TYPES = ["Cake", "Pie", "Cookie", "Bar", "Bread", "Muffin", "Pastry", "Dessert", "Candy", "Casserole", "Bake",
         "Soup", "Stew", "Chili", "Salad", "Side", "Main", "Pasta", "Sandwich", "Breakfast", "Appetizer", "Dip",
         "Sauce", "Drink", "Snack"]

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
                "amount": STR, "unit": STR, "item": STR, "note": STR},
                "required": ["amount", "unit", "item", "note"]}}},
            "required": ["section", "items"]}},
        "instructions": {"type": "array", "items": {"type": "object", "properties": {
            "section": STR, "steps": {"type": "array", "items": STR}},
            "required": ["section", "steps"]}},
        "notes": {"type": "array", "items": STR},
    },
    "required": ["is_recipe", "title", "description", "cuisine", "type", "author", "source", "yield",
                 "prep_time", "cook_time", "total_time", "oven", "tags", "ingredients", "instructions", "notes"],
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
  or "" when the item is just counted ("2 eggs" is amount "2", unit "", item "eggs").
  item: the ingredient name in lowercase. note: prep or extra detail ("softened", "divided", "or to taste").
- instructions: sections only if the recipe has them. Each step is one or two clear sentences in imperative voice,
  in the original order. Split long paragraphs into separate steps. Keep temperatures, times and pan sizes exactly.
  Write shorthand out in plain words ("w/" is "with", "til" is "until", a bare "Bake 350" is "Bake at 350\u00b0F").
- oven: oven temperature with units like "350\u00b0F", or "".
- yield: servings or amount, like "Serves 6", "24 cookies", "One 9x13 pan".
- prep_time, cook_time, total_time: as written, like "20 min" or "1 hr 15 min".
- author: who the recipe is credited to on the page ("From the kitchen of Aunt May" gives "Aunt May"), else "".
- source: where it came from if shown (cookbook, magazine, website), else the medium, like "Handwritten card".
- tags: up to 5 short lowercase tags that are clearly true. Diet (vegetarian, vegan, gluten-free, dairy-free, only when the
  ingredient list proves it), occasion (holiday, thanksgiving, christmas), method (no-bake, slow cooker, one-pan, make-ahead, grill),
  or a main ingredient (chicken, chocolate, apple). Don't repeat the type or cuisine as a tag, and don't tag
  serving suggestions or optional swaps.
- notes: tips, variations, storage or substitutions actually written on the recipe, each a short sentence.
  Never add your own tips, and never comment on the recipe itself. Usually this is [].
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


def extract(imgs, texts, note):
    prompt = PROMPT
    if note:
        prompt += f"\n\nThe person who sent this added: {note}"
    if texts:
        prompt += "\n\nRecipe text:\n" + "\n\n".join(texts)[:20000]
    return ask(prompt, imgs, SCHEMA)


def ask(prompt, imgs, schema):
    msg = {"role": "user", "content": prompt}
    if imgs:
        msg["images"] = [b64jpeg(im) for im in imgs]
    body = {"model": MODEL, "messages": [msg], "stream": False, "think": False, "format": schema,
            "options": {"temperature": 0, "num_ctx": 16384}}
    r = requests.post(f"{OLLAMA}/api/chat", json=body, timeout=900)
    r.raise_for_status()
    return json.loads(r.json()["message"]["content"])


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
            r = ask(PHOTO_PROMPT, [im], PHOTO_SCHEMA)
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
}


def unit_of(word):
    w = word.strip()
    return UNITS.get(w) or UNITS.get(w.lower()) if w not in ("T", "T.", "t", "t.") else UNITS[w]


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
    if not i["note"] and ", " in i["item"]:
        i["item"], i["note"] = (x.strip() for x in i["item"].split(", ", 1))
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
    r["title"] = r["title"] or "Untitled Recipe"
    r["tags"] = sorted({s(t).lower() for t in d.get("tags") or [] if s(t)} - {r["type"].lower(), r["cuisine"].lower(), ""})[:6]
    r["ingredients"] = []
    for sec in d.get("ingredients") or []:
        items = [{k: s(i.get(k)) for k in ("amount", "unit", "item", "note")} for i in sec.get("items") or []]
        items = [tidy_ingredient(i) for i in items if i["item"]]
        if items:
            r["ingredients"].append({"section": s(sec.get("section")), "items": items})
    r["instructions"] = []
    for sec in d.get("instructions") or []:
        steps = [expand(s(t)) for t in sec.get("steps") or [] if s(t)]
        if steps:
            r["instructions"].append({"section": s(sec.get("section")), "steps": steps})
    r["notes"] = [s(n) for n in d.get("notes") or [] if s(n)]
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
                     ("oven", "Oven"), ("author", "Recipe by"), ("source", "Source"), ("uploaded_by", "Added by")):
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
    (RECIPES / f"{slug}.json").write_text(json.dumps(out, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return slug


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
                                             "tags", "total_time", "photo", "added")} | {"search": " ".join(words).lower()})
    items.sort(key=lambda x: (x.get("added") or "", x["title"]), reverse=True)
    (RECIPES / "index.json").write_text(json.dumps(items, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return len(items)


def gh_env():
    tok = subprocess.run(["gh", "auth", "token", "--user", GH_USER], capture_output=True, text=True)
    return {**os.environ, "GH_TOKEN": tok.stdout.strip()} if tok.returncode == 0 else os.environ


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
    env, got = gh_env(), 0
    for gid, paths in sorted(groups.items()):
        if f"inbox/{gid}/meta.json" not in paths:
            continue  # still uploading
        dest = DROP / f"web-{gid}"
        dest.mkdir(parents=True, exist_ok=True)
        for p in paths:
            data = subprocess.run(["git", "show", f"origin/inbox:{p}"], cwd=ROOT, capture_output=True, check=True).stdout
            (dest / p.rsplit("/", 1)[1]).write_bytes(data)
        for p in paths:
            subprocess.run(["gh", "api", "-X", "DELETE", f"repos/{REPO}/contents/{p}", "-f", f"message=Pulled {gid}",
                            "-f", f"sha={shas[p]}", "-f", "branch=inbox", "--silent"], cwd=ROOT, env=env, check=False)
        got += 1
    return got


def gather():
    jobs = []
    for p in sorted(DROP.iterdir()):
        if p.name[0] in "_.":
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
    try:
        requests.get(f"{IMAGE_SERVER}/gate/status", timeout=5).raise_for_status()
    except Exception:
        print("\nAI photo touch-up isn't set up on the desktop yet, keeping the photos as they are.")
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
          f"(the 9b steps aside meanwhile, anything asking it waits)...")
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
        if not args.yes:
            compare(raw, ai)
            if input(f"  {r['title']} (original left, AI right): [Enter] use the AI one  [o]riginal > ").strip().lower() == "o":
                continue
        raw_rel = f"images/{slug}-dish-raw.jpg"
        if not r.get("photo_raw"):
            fit(raw, 1400).save(ROOT / raw_rel, "JPEG", quality=84, optimize=True)
        fit(ai, 1400).save(IMAGES / f"{slug}-dish.jpg", "JPEG", quality=86, optimize=True)
        r["photo"], r["photo_raw"] = f"images/{slug}-dish.jpg", raw_rel
        (RECIPES / f"{slug}.json").write_text(json.dumps(r, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        changed += 1
    print(f"  {changed} photo{'s' if changed != 1 else ''} updated.")
    return changed


EDITABLE = ["title", "description", "cuisine", "type", "uploaded_by", "author", "source", "yield", "prep_time",
            "cook_time", "total_time", "oven", "tags", "ingredients", "instructions", "notes"]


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
    by = s(new.get("uploaded_by")) or None
    new = clean(new)
    new.pop("is_recipe", None)
    new["uploaded_by"] = by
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
    imgs, texts, pages = load_inputs(sources)
    if not imgs and not texts:
        print("  Nothing readable here, leaving it.")
        return None
    note = s(meta.get("note"))
    if note:
        print(f"  Sender's note: {note}")
    by = args.by or s(meta.get("uploaded_by"))

    photo = open_image(dishes[0]) if dishes else None
    where = "sent with it" if photo else ""
    if not photo and pages:
        photo = find_photo(pages)
        where = "cropped from the recipe" if photo else ""

    r = None
    while True:
        if r is None:
            try:
                r = clean(extract(imgs, texts, note))
                if r["is_recipe"] and not (r["ingredients"] and r["instructions"]):
                    print("  Came back missing ingredients or steps, reading it again...")
                    r = clean(extract(imgs, texts, note))
            except Exception as e:
                print(f"  Model call failed: {e}")
                if args.yes or input("  [r]etry or [s]kip > ").strip().lower() != "r":
                    return None
                continue
        r["uploaded_by"] = by or None
        if args.tags and not r.get("_tagged"):
            r["tags"] = change_tags(r["tags"], args.tags if args.tags.lstrip()[:1] in "+-" else
                                    ", ".join("+" + t.strip() for t in args.tags.split(",") if t.strip()))
            r["_tagged"] = True
        show(r)
        print(f"  Dish photo: {where}" if photo else "  Dish photo: none (the card gets a plain cover)")
        if args.yes:
            if not r["is_recipe"]:
                file_away(path, "_skipped")
                return None
            if not (r["ingredients"] and r["instructions"]):
                print("  Still missing ingredients or steps, leaving it in drop/ to review by hand.")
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
    slug = save(r, imgs, photo, sources, dishes)
    if path.is_dir():
        shutil.rmtree(path, ignore_errors=True)  # only meta.json is left
    print(f"  Saved as recipes/{slug}.json, originals kept in originals/")
    return r["title"], (slug if photo else None)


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
    old_raw = r.pop("photo_raw", None)
    if old_raw and (ROOT / old_raw).exists():
        (ROOT / old_raw).unlink()
    p.write_text(json.dumps(r, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"  {slug}: photo saved")
    return True


def publish(msg):
    try:
        git("add", "recipes", "images", "originals")
        git("commit", "-q", "-m", msg)
        git("push", "-q")
        return True
    except subprocess.CalledProcessError as e:
        print(f"\nSaved locally, but git failed: {e.stderr.strip()}")
        return False


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Add recipes to Recipe Box.")
    ap.add_argument("--by", help='"added by" name for local files')
    ap.add_argument("-y", "--yes", action="store_true", help="skip the review, keep everything (and AI photos)")
    ap.add_argument("--tags", help='tags for every new recipe this run, e.g. "holiday, family" (or "+x -y")')
    ap.add_argument("--no-ai", action="store_true", help="don't send dish photos to the AI touch-up")
    ap.add_argument("--edit", metavar="RECIPE_ID", help="edit a published recipe, then publish the change")
    ap.add_argument("--list", action="store_true", help="list recipe ids")
    ap.add_argument("--touch-up", nargs="*", metavar="RECIPE_ID",
                    help="run the AI touch-up on these recipes (no ids: every photo that hasn't had it)")
    ap.add_argument("--no-push", action="store_true", help="don't commit or push")
    ap.add_argument("--reindex", action="store_true", help="only rebuild recipes/index.json")
    ap.add_argument("--photo", nargs=2, metavar=("RECIPE_ID", "FILE"),
                    help="give a recipe a dish photo; FILE can be 'auto' to crop one from its originals")
    ap.add_argument("--find-photos", action="store_true", help="look for dish photos for every recipe without one")
    args = ap.parse_args()
    for d in (DROP, RECIPES, IMAGES):
        d.mkdir(exist_ok=True)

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
    n = pull_inbox()
    if n:
        print(f"Pulled {n} upload{'s' if n > 1 else ''} from the website.")
    jobs = gather()
    if not jobs:
        print(f"Nothing to add. Put recipe photos or files in {DROP}")
        return
    try:
        requests.get(f"{OLLAMA}/api/tags", timeout=5).raise_for_status()
    except Exception:
        print(f"Can't reach Ollama at {OLLAMA}. Is the desktop on and Tailscale connected?")
        sys.exit(1)

    added, photos = [], []
    for k, job in enumerate(jobs, 1):
        print(f"\n[{k}/{len(jobs)}] {job[0].name}: reading with {MODEL}...")
        got = handle(job, args)
        if got:
            added.append(got[0])
            photos.append(got[1])
    touch_up(photos, args)  # all at once at the end, so the 9b only steps aside once

    total = build_index()
    if not added:
        print("\nNothing new saved.")
        return
    if args.no_push:
        print(f"\nSaved {len(added)} locally ({total} in the box). Not pushed.")
        return
    msg = "Add " + ", ".join(added) if len(added) <= 3 else f"Add {len(added)} recipes"
    if publish(msg):
        print(f"\nPublished {len(added)} recipe{'s' if len(added) > 1 else ''} ({total} in the box). The site updates in a minute or two.")


if __name__ == "__main__":
    main()