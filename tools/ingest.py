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
REPO = "KeeganAllen9/recipe-box"
GH_USER = "KeeganAllen9"
OLLAMA = os.environ.get("RECIPE_OLLAMA", "http://ihatewindows:11434").rstrip("/")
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
- Transcribe faithfully. Never invent ingredients, amounts, times or steps. If something isn't shown, use "".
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
- tags: up to 5 short lowercase tags that are clearly true. Diet (vegetarian, vegan, gluten-free, dairy-free),
  occasion (holiday, thanksgiving, christmas), method (no-bake, slow cooker, one-pan, make-ahead, grill),
  or a main ingredient (chicken, chocolate, apple). Don't repeat the type or cuisine as a tag, and don't tag
  serving suggestions or optional swaps.
- notes: tips, variations, storage or substitutions written on the recipe, each a short sentence. Don't add your own.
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
        if len(text.strip()) > 200:  # a real text PDF, the text is more reliable than a render
            return [], [text]
        imgs = []
        for page in list(doc)[:6]:
            pix = page.get_pixmap(dpi=150)
            imgs.append(Image.open(io.BytesIO(pix.tobytes("png"))).convert("RGB"))
        return imgs, []
    except ImportError:
        pass
    try:
        from pypdf import PdfReader
        text = "\n".join((p.extract_text() or "") for p in PdfReader(f).pages[:6])
        if text.strip():
            return [], [text]
    except ImportError:
        pass
    print(f"  Can't read {f.name}: PDFs need  pip install pymupdf")
    return [], []


def load_inputs(files):
    imgs, texts = [], []
    for f in files:
        ext = f.suffix.lower()
        if ext in IMG_EXT:
            im = open_image(f)
            if im:
                imgs.append(im)
        elif ext in TXT_EXT:
            texts.append(f.read_text("utf-8", errors="replace"))
        elif ext in PDF_EXT:
            i, t = read_pdf(f)
            imgs += i
            texts += t
    return imgs, texts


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
    msg = {"role": "user", "content": prompt}
    if imgs:
        msg["images"] = [b64jpeg(im) for im in imgs]
    body = {"model": MODEL, "messages": [msg], "stream": False, "think": False, "format": SCHEMA,
            "options": {"temperature": 0, "num_ctx": 16384}}
    r = requests.post(f"{OLLAMA}/api/chat", json=body, timeout=900)
    r.raise_for_status()
    return json.loads(r.json()["message"]["content"])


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
    if not i["note"] and ", " in i["item"]:
        i["item"], i["note"] = (x.strip() for x in i["item"].split(", ", 1))
    if i["item"] and not i["item"].isupper():
        i["item"] = i["item"][0].lower() + i["item"][1:]
    return i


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
        steps = [s(t) for t in sec.get("steps") or [] if s(t)]
        if steps:
            r["instructions"].append({"section": s(sec.get("section")), "steps": steps})
    r["notes"] = [s(n) for n in d.get("notes") or [] if s(n)]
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


def save(r, imgs):
    base = slugify(r["title"]) or "recipe"
    slug, n = base, 2
    while (RECIPES / f"{slug}.json").exists():
        slug, n = f"{base}-{n}", n + 1
    paths = []
    for k, im in enumerate(imgs, 1):
        name = f"{slug}.jpg" if k == 1 else f"{slug}-{k}.jpg"
        fit(im, 1800).save(IMAGES / name, "JPEG", quality=82, optimize=True)
        paths.append(f"images/{name}")
    keys = ["title", "description", "cuisine", "type", "uploaded_by", "author", "source", "yield", "prep_time",
            "cook_time", "total_time", "oven", "tags", "ingredients", "instructions", "notes"]
    out = {"id": slug, **{k: r.get(k) for k in keys}, "images": paths, "added": datetime.date.today().isoformat()}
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
                                             "tags", "total_time", "added")} | {"search": " ".join(words).lower()})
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


def handle(job, args):
    path, files, meta = job
    imgs, texts = load_inputs(files)
    if not imgs and not texts:
        print("  Nothing readable here, leaving it.")
        return None
    note = s(meta.get("note"))
    if note:
        print(f"  Sender's note: {note}")
    by = args.by or s(meta.get("uploaded_by"))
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
        show(r)
        if args.yes:
            if not r["is_recipe"]:
                file_away(path, "_skipped")
                return None
            if not (r["ingredients"] and r["instructions"]):
                print("  Still missing ingredients or steps, leaving it in drop/ to review by hand.")
                return None
            break
        a = input("  [Enter] keep it  [e]dit  [b]y who  [r]etry  [s]kip > ").strip().lower()
        if a in ("", "a", "y"):
            break
        if a == "s":
            file_away(path, "_skipped")
            return None
        if a == "b":
            by = input("  Added by (blank for none): ").strip()
        elif a == "e":
            r = edit(r)
        elif a == "r":
            r = None
    slug = save(r, imgs)
    file_away(path, "_done")
    print(f"  Saved as recipes/{slug}.json")
    return r["title"]


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Add recipes to Recipe Box.")
    ap.add_argument("--by", help='"added by" name for local files')
    ap.add_argument("--yes", action="store_true", help="accept without review")
    ap.add_argument("--no-push", action="store_true", help="don't commit or push")
    ap.add_argument("--reindex", action="store_true", help="only rebuild recipes/index.json")
    args = ap.parse_args()
    for d in (DROP, RECIPES, IMAGES):
        d.mkdir(exist_ok=True)

    if args.reindex:
        print(f"Index rebuilt with {build_index()} recipes.")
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

    added = []
    for k, job in enumerate(jobs, 1):
        print(f"\n[{k}/{len(jobs)}] {job[0].name}: reading with {MODEL}...")
        title = handle(job, args)
        if title:
            added.append(title)

    total = build_index()
    if not added:
        print("\nNothing new saved.")
        return
    if args.no_push:
        print(f"\nSaved {len(added)} locally ({total} in the box). Not pushed.")
        return
    try:
        git("add", "recipes", "images")
        msg = "Add " + ", ".join(added) if len(added) <= 3 else f"Add {len(added)} recipes"
        git("commit", "-q", "-m", msg)
        git("push", "-q")
        print(f"\nPublished {len(added)} recipe{'s' if len(added) > 1 else ''} ({total} in the box). The site updates in a minute or two.")
    except subprocess.CalledProcessError as e:
        print(f"\nSaved locally, but git failed: {e.stderr.strip()}")


if __name__ == "__main__":
    main()