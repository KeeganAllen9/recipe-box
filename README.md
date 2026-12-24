# Recipe Box

A recipe book at https://keeganallen9.github.io/recipe-box/. Every recipe is a standard card
(ingredients, instructions, notes) tagged with cuisine, type, who added it and whatever else
is on the original. The original photo stays attached.

## Adding recipes

1. Put photos, scans, PDFs or text files in `drop/`. One file is one recipe. For a recipe on
   several pages (front and back of a card), put the pages together in a subfolder.
2. Double-click `Add Recipes.bat` (or `python tools/ingest.py`).
3. Each one gets read by qwen3.5:9b on the desktop, shown for a quick check, then published.
   Keys at the prompt are Enter to keep, e to edit the JSON in Notepad, b to set who added it,
   r to re-read, s to skip.

Keys at review also include t to change tags (a new list like `pie, holiday`, or changes like
`+holiday -easy`).

Options
- `-y` / `--yes` skips review and keeps everything
- `--tags "holiday, family"` adds tags to every new recipe in the run
- `--by NAME` sets who added local files
- `--list` lists recipe ids, and `--edit ID` opens a published recipe in Notepad and publishes the change
- `--no-ai` skips the photo touch-up, `--touch-up [IDS]` runs it on existing recipes
- `--no-push`, `--reindex` The model lives at
`RECIPE_OLLAMA` (default `http://ihatewindows:11434`) and is set by `RECIPE_MODEL`.

Each recipe gets a dish photo for its card. A photo of the finished food can go in the
recipe's subfolder as `dish.jpg` (or the Add page's dish photo box). Without one, the model
looks for a food photo on the recipe itself, like a magazine page, and crops it out. Later you can
run `--photo RECIPE_ID FILE` to set one, or `--find-photos` to look again for any recipe without one.

The untouched source files are moved to `originals/`, named after the recipe
(`apple-crisp.jpg`, or `apple-crisp-page1.jpg`, `-page2`, and `-dish` for a dish photo).
Skipped ones go to `drop/_skipped/`.

## AI photo touch-up

Dish photos get cleaned up by SDXL-Turbo on the desktop, through the GPU gate in `desktop/`
(setup in `desktop/SETUP_DESKTOP.md`). All of a run's photos go in one batch at the end. The
untouched crop stays as `images/<id>-dish-raw.jpg` and shows under "See the originals".
Until the gate is set up, this step is skipped. `RECIPE_AI_STRENGTH` (default 0.25) sets how much it may change\na photo. Around 0.4 it starts changing the food itself.

## Cloud run

A scheduled Claude session can run the job without the desktop or laptop. See `CLOUD_RUN.md`.

## Hourly run on the desktop

The desktop (`~/recipe-box`) runs `tools/ingest.py --quiet` at 23 minutes past every hour from cron,
using its own deploy key to push. Each run pulls the latest code first, then handles anything in the
website inbox or the desktop's `drop/` folder. Nothing is printed or logged when there's nothing to do;
otherwise it goes to `~/recipe-box/logs/ingest.log`. Running `Add Recipes.bat` on the laptop still works
for things dropped there.

Nothing waits for a manual OK, and nothing is published unless it's been backed up independently:

1. The model reads the recipe into a card.
2. A separate proofreading prompt compares the card with the original.
3. An OCR engine (RapidOCR, not the language model) reads the original on its own. Every ingredient amount
   and unit, oven temperature, time and number in the steps has to match what OCR reads; lines OCR misreads get
   re-read enlarged. Times only stay if the recipe labels them, diet tags only if it states them, notes only if
   they're on the page, and every tip or note box on the page has to be on the card.
4. If anything fails, it's read once more with the problems pointed out and checked again. Anything that still
   can't be verified is held in `drop/_review` with notes (`--review` goes through those by hand).

On a benchmark of 20 recipes (handwriting, magazine pages, websites, text, two real photos) this published
nothing wrong; about 1 in 5 correct recipes get held, mostly handwriting OCR can't read.

## Uploads from other people

`add.html` lets anyone send files without logging in. They go through a small Cloudflare Worker
(`worker/`) that commits them to the `inbox` branch, and the next ingest run pulls them into
`drop/` with the sender's name and note. Nothing goes on the site until it's been reviewed.

Setup, once

1. Make a fine-grained GitHub token for KeeganAllen9 with access to only `recipe-box`,
   permission Contents set to Read and write.
2. In `worker/`, run `npx wrangler login`, then `npx wrangler secret put GITHUB_TOKEN`
   (paste the token), then `npx wrangler deploy`.
3. Put the `https://recipe-box-upload.<you>.workers.dev` URL it prints into `config.js`
   as `uploadUrl`, then commit and push.

If spam ever shows up, `npx wrangler secret put UPLOAD_CODE`, set `needsCode: true` in
`config.js`, and give the code to the people who send recipes.