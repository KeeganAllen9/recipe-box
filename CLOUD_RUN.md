# Cloud run (no desktop, no laptop)

A scheduled Claude Code session in the cloud does what the desktop's hourly job did: it pulls uploads from the
website inbox, reads each recipe into a card, checks the card against the original, makes dish pictures and
publishes. The cloud machine can't run `claude -p` (it isn't signed in there) and has no GPU, so two things change:

- **Reading and checking:** `RECIPE_ASK=relay` makes `ingest.py` write each question (pictures, prompt, JSON
  schema) to `/tmp/recipe-relay/<n>/` and wait. The Claude session running the job answers it with
  `tools/relay.py`, which checks the answer against the schema before handing it over. All the pipeline's own
  rules and checks (the proofreading pass, the independent ingredient list, the amount re-reads, holding what
  doesn't pass) are unchanged.
- **Pictures:** `RECIPE_IMAGE_BACKEND=auto` uses the desktop's GPU gate when it answers, otherwise Google's Gemini
  image model when `GEMINI_API_KEY` is set (one picture per round, up to 3 rounds, each checked by Claude),
  otherwise none. If no picture passes its check (or there's no picture maker), Claude draws the dish as a
  detailed SVG illustration as a last resort, checked against the recipe the same way; the site labels it
  "Picture from recipe instructions, made with AI". Set `RECIPE_DRAWN_COVERS=0` to turn drawings off. The SDXL touch-up of real dish photos only runs on the
  desktop; in the cloud, real photos are kept as cropped.

A cloud machine starts empty every time, so with `--cloud` anything left in `drop/` (not read yet, held for
review, skipped) is kept on the **inbox branch under `drop/`** and brought back at the start of the next run.
Uploads are moved there in the same commit that takes them out of `inbox/`, so nothing is lost if a run stops.

**Batches:** the cloud session can't see the plan's 5-hour percentage the way `claude -p` reported it, so it
works in counted batches instead: `--max 8` reads at most 8 recipes per pass (each is roughly 3 to 6 questions)
and publishes them; the scheduled job runs passes until nothing is left.

**Re-reading published recipes:** `python tools/ingest.py --queue-redo [IDS]` (no ids: every recipe) puts
markers in `drop/_redo/` on the inbox branch and stops; it reads nothing. Each cloud run then spends whatever is
left of `--max` after new uploads on that queue. A re-read that doesn't pass its check keeps the old card.
Real dish photos are kept as they are (the touch-up only runs on the desktop); recipes with no photo, or with a
picture from an older maker, get a new picture.

**Version info:** every card gets a hidden `made` field (when the card and its picture were made, by what model,
and the `ingest.py` commit). The recipe page puts it in an HTML comment and a `data-made` attribute, so it's in
the page source but not shown. The cloud run sets `RECIPE_READER` to its own model so the record names it.

**Tags:** the model picks 1 to 3 tags from `TAG_VOCAB` in `ingest.py` only (plus "sea level"/"high altitude",
which people add on purpose). Add a word there to allow a new tag.

## Run it by hand

    pip install requests pillow pymupdf pillow-heif cairosvg
    RECIPE_ASK=relay python tools/ingest.py --cloud --max 4 &
    python tools/relay.py pending      # what's waiting
    python tools/relay.py show 3       # the full question; look at every picture it lists
    python tools/relay.py answer 3 answer.json

## The scheduled task's prompt

Runs every 4 hours and empties whatever is waiting (new uploads first, then the re-read queue). It works in
batches of 8 so each batch publishes as soon as it's done.

> Run the Recipe Box cloud job in keeganallen9/recipe-box (instructions in CLOUD_RUN.md).
> 1. Clone the repo (main branch), `pip install requests pillow pymupdf pillow-heif cairosvg`, and set git's user to
>    "Recipe Box cloud run".
> 2. Start `RECIPE_ASK=relay RECIPE_READER="<your model id>" python tools/ingest.py --cloud --max 8 --log logs/cloud.log`
>    in the background, with your own model id (for example claude-opus-5-5).
> 3. Until it exits: run `python tools/relay.py pending`. For each question, run `relay.py show N`, look at
>    every picture it lists with the Read tool, and answer exactly what the prompt asks with `relay.py answer N`.
>    Look at the whole page first (picture 0); if it's sideways, rotate it before reading. Transcribe only what is
>    on the original; never guess or fill gaps. For a proofreading question, read the original again yourself
>    line by line, as if you hadn't seen the transcription, and report every difference. If an answer is
>    refused, fix it and send it again.
>    For a picture prompt, name what must not appear (sides, garnishes, toppings the recipe doesn't have). For a
>    picture check, look honestly: any food the recipe doesn't have (a side of rice, an herb garnish, nuts) is
>    "wrong", with the reason.
>    For a drawing question, write the whole SVG yourself: a detailed illustration built from many shapes with
>    gradients, shading, highlights and texture, matching the recipe exactly.
> 4. When it exits, read the end of logs/cloud.log. If it says recipes are still waiting or still queued, delete
>    /tmp/recipe-relay and start step 2 again. Repeat until nothing is left.
> 5. Keep the list of questions for Corn, only for things you are really unsure about: a spot you couldn't read, or
>    where two readings are about equally likely and it would change the recipe. If you're fairly confident, go with
>    your reading and don't list it; most runs add nothing. For each real question on a recipe this run published,
>    add a line under "## Open" in the project memory file /channel_private/recipe-readings-to-check.md with the
>    memory tools (replace "(none)" if it's there): date, recipe, the question, what the card shows now. Read the
>    file first and don't ask the same thing twice.
> 6. Then, if nothing was waiting at the start, end without a message. Otherwise say in a few lines what was
>    published, held for review (with the reasons) or left for the next run, plus any question you added. If the
>    memory file couldn't be updated, say so.
> Don't change code, don't push anything yourself (the script publishes), and don't touch recipes it didn't add.
