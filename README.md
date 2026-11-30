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

Options are `--by NAME`, `--yes` (no review), `--no-push`, `--reindex`. The model lives at
`RECIPE_OLLAMA` (default `http://ihatewindows:11434`) and is set by `RECIPE_MODEL`.

Each recipe gets a dish photo for its card. A photo of the finished food can go in the
recipe's subfolder as `dish.jpg` (or the Add page's dish photo box). Without one, the model
looks for a food photo on the recipe itself, like a magazine page, and crops it out. Later you can
run `--photo RECIPE_ID FILE` to set one, or `--find-photos` to look again for any recipe without one.

The untouched source files are moved to `originals/`, named after the recipe
(`apple-crisp.jpg`, or `apple-crisp-page1.jpg`, `-page2`, and `-dish` for a dish photo).
Skipped ones go to `drop/_skipped/`.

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