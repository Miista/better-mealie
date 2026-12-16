## better-mealie

Upstream Mealie with these changes layered on top (`Dockerfile` copies the patched files over the upstream image):

- **Translate every URL import** — set `BETTER_MEALIE_TRANSLATE_TO` (e.g. `Danish`) to run upstream's translation step after every URL import, including recipes read from a page's structured data that never reach the AI. Unset = off. On failure the untranslated recipe is kept.
- **Metric + clean names** — the translation prompt converts cups/oz/lb/tbsp/tsp/°F/inches to metric, and keeps the recipe name in its original language but strips view counts, emoji and promo text.
- **Real yt-dlp error reason** — video import failures report yt-dlp's own message instead of "video may be unavailable".
- **Open Graph fallback** — when yt-dlp can't download (e.g. Instagram login wall), import from the page's og:title/description/image and skip Whisper.
- **Durable bulk import** — a bulk URL import (`POST /api/recipes/create/url/bulk`, or the Bulk URL importer) is written to `data/bulk-import-queue/` before its links are scraped, and each recipe and report entry is saved as soon as its link is done. On startup, imports a restart interrupted run again, skipping links already imported. Single worker only (`UVICORN_WORKERS=1`, the default). Point clients at the bulk endpoint so a link is never lost to a client timeout.
- **Queued import endpoints** — `POST /api/recipes/create/url/queue`, `/create/html-or-json/queue` and `/create/ai/queue` take the same request as their originals, but write it (and any uploaded files) to `data/recipe-import-queue/` and return `202 {"reportId": …}` at once. The recipe is then created in the background with the original endpoint's code. A restart resumes it, temporary failures are retried (3 attempts), the recipe's id is noted before it is saved so a resume never saves it twice, and every import ends as a recipe or a failed report entry with the reason. Single worker only. Meant for clients such as an iOS share-sheet shortcut that must not wait or lose a recipe.
- **Cookies as a last resort** — `YTDLP_COOKIEFILE` is only used when yt-dlp fails without it. Logged in, Facebook hides public reels' title and caption from yt-dlp, so always sending cookies emptied those imports.

Releases are tagged `v<upstream>-better.<n>`. `upstream-sync` checks upstream daily: if none of the files above changed upstream it bumps the base and releases on its own, otherwise it opens a pull request with upstream's changes merged in, and merging that releases.
