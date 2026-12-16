# ComfyUI Gallery

A self-hosted, password-protected image gallery for ComfyUI output.
Pure Python standard library (Pillow optional, for thumbnails/previews/
watermark) — no database, no build step, one `app.py` + one HTML file.

## Features

- **Automatic ingestion** from ComfyUI, three ways:
  - `puller.py` daemon polls each ComfyUI instance's `/history` and
    downloads new output images (multiple instances, content dedupe,
    manual "refresh" button in the UI triggers an immediate pull);
  - **SaveToGallery** custom node (`comfyui_custom_nodes/`) for
    no-save-to-disk workflows: pushes the image to the browser like
    SaveImageWebsocket *and* uploads it to the gallery with prompt
    metadata;
  - drag-and-drop / API upload.
- **Prompt-aware**: parses ComfyUI PNG metadata (prompt, model, LoRAs,
  seed, sampler...), auto-categorizes, prompt library with favorites,
  model/LoRA filtering, similar-image grouping.
- **Browsing**: minimalist UI with dark mode (system/light/dark) and
  comfortable/compact grid density, thumbnails + 1600px previews,
  lightbox zoom/swipe, multi-select, favorites, search, sorting,
  favorite groups/collections （收藏分组： group bar in the
  favorites view, multi-group membership, joining auto-favorites,
  unfavoriting leaves all groups),
  advanced filters (orientation / resolution / date range / rating),
  1-5 star ratings, two-image A/B compare with a draggable divider,
  detail downloads as original or metadata-stripped copy
  (`_clean` suffix, lossless), batch ZIP in both flavors,
  slideshow, batch ZIP, trash with 30-day recovery, live refresh when
  new images arrive, PWA installable. Large libraries render
  incrementally (first 120 cards, auto-expanding on scroll) while
  lightbox/select-all still cover the full filtered list; 更多 → 统计
  shows category/model/LoRA/month/orientation/resolution/storage
  breakdowns; press `/` to focus search and `?` for keyboard shortcuts.
- **Publish packages** （抖音发布包）: pick images, generate copy
  (AI via any OpenAI-compatible endpoint, or template fallback, 3
  candidate styles), download a ZIP built in the background (progress
  shown, result cached, resumable download) containing the
  original + a watermarked copy (lossless, no crop) + copy text, with
  ComfyUI/EXIF metadata stripped from exported files. ~16:9 images
  (aspect within ±2%, incl. 3840×2176) also get left/right halves of
  the watermarked copy under `分割/` — split down the middle, no black
  bars, no scaling, pixel-lossless, for swipe-through carousel posts.
- **Sharing**: per-image and per-package temporary share links
  (1/7/30 days, revocable, optional ZIP/original download, package
  page shows previews + copy with one-tap copy, no metadata leaked).
- **REST API v1** with API keys (read/write scopes, rate limited) —
  see [API.md](API.md), also served at `/api/v1/docs` with OpenAPI at
  `/api/v1/openapi.json`.
- **Optional original storage**: push originals to a private GitHub
  repo via Git LFS (AES-256-GCM encrypted before upload, decrypted
  server-side on download), and/or back up ciphertext to a
  Filebase S3 bucket. Both off by default, configured in Settings.
  Separately, hand-picked images can be copied as **plaintext**
  originals to Quark Drive through a self-hosted OpenList — manual
  multi-select only, never automatic (see below).
- **Security**: PBKDF2 password hashing, persistent 30-day sessions
  with device management, login rate limiting/lockout, CSRF
  same-origin checks, CSP and other security headers. The login
  password can be changed in Settings → 账号安全 (current password
  required; changing it signs out every other device). Password
  changes are web-session only — API keys cannot change the password.

## Quick start

Requirements: Python 3.10+. Pillow recommended
(`pip install Pillow`) for thumbnails, previews and watermarking;
without it the gallery still runs with reduced image handling.

```bash
git clone https://github.com/Ysur007/comfyui-gallery.git
cd comfyui-gallery
python3 setup.py          # set login password, generates upload token
python3 app.py            # listens on 127.0.0.1:8090
```

Open http://127.0.0.1:8090/ and log in. `setup.py` writes
`config.json` (password hash) and `upload_token.txt`, both mode 600
and gitignored — keep them private.

Environment variables: `GALLERY_HOST` / `GALLERY_PORT` (listen
address), `GALLERY_ALLOWED_HOSTS` (extra hostnames accepted as
same-origin for CSRF checks, comma-separated; normally not needed).

On Windows it runs the same way (`python setup.py`, then
`python app.py`; install the `cryptography` package if you use the
encrypted LFS storage, as the AES-GCM fallback uses it there).
Run it as a scheduled task / service for autostart, and bind
`GALLERY_HOST=0.0.0.0` only behind a firewall or reverse proxy.

For public access put it behind nginx with TLS — see
[deploy/nginx.example.conf](deploy/nginx.example.conf) — and run it
under systemd with [deploy/gallery.service.example](deploy/gallery.service.example).

## Getting images in

1. **Puller (recommended for SaveImage workflows)** — in the gallery,
   Settings → ComfyUI 地址， add each ComfyUI base URL
   (e.g. `http://127.0.0.1:8188/` or a notebook proxy URL). Then run
   the puller anywhere that can reach both ComfyUI and the gallery:

   ```bash
   cp upload_token.txt /path/to/puller/   # from setup.py
   GALLERY_UPLOAD_URL=https://gallery.example.com/api/upload \
     python3 puller.py
   ```

   It polls every 5 minutes, the UI refresh button triggers it within
   ~10 seconds, and it also listens on each instance's WebSocket for
   final images. Optionally set `GALLERY_UPLOAD_URL_2` (or
   `gallery_upload_url_2` in `puller_config.json`) to dual-upload every
   image to a second replica gallery; each target is independent and
   content dedupe makes retries safe. Example unit:
   [deploy/gallery-puller.service.example](deploy/gallery-puller.service.example).

2. **SaveToGallery node (no-save workflows)** — copy
   `comfyui_custom_nodes/SaveToGallery` into ComfyUI's `custom_nodes/`,
   put your gallery URL + upload token in its `config.json`
   (see `config.example.json`; `gallery_urls` accepts multiple
   targets for primary + replica dual upload), restart ComfyUI, and use the
   "Save to Gallery" node instead of SaveImageWebsocket.

3. **Manual** — drag images into the gallery page, or
   `POST /api/v1/images` with a write API key (see [API.md](API.md)).

## Optional: GitHub LFS original storage

Settings → GitHub LFS: create a **private** repo, generate a
fine-grained PAT scoped to that repo with Contents read/write, paste
it in. Originals are AES-256-GCM encrypted before upload; the key
lives in `encryption_key.json` on the server — **back it up, losing
it makes LFS originals undecryptable**. Set your GitHub LFS budget to
$0 if you never want paid overage. Note deleting images does not
reclaim LFS quota; the settings page tracks pending-reclaim bytes and
a repo rebuild is the reclaim path.

## Optional: Quark Drive backup via OpenList (plaintext, metadata-stripped, manual)

Settings → 夸克备份： run your own [OpenList](https://docs.oplist.org/zh/)
(or AList), add your Quark Drive as a storage there, then enter the
OpenList address + account (or token) and the target remote folder
(e.g. `/夸克/comfyui-gallery`) in the gallery. The gallery only talks
to OpenList — it never sees your Quark cookie.

This backup is **plaintext, metadata-stripped and manual-only**:
uploaded copies have ComfyUI prompt/workflow text and EXIF removed
losslessly (pixels unchanged; the stored gallery original keeps its
metadata), and nothing is uploaded automatically. Multi-select images in the gallery (or open one image's
detail view) and press 「同步到夸克」; a destination picker lets you
browse the OpenList/Quark folders, create a new folder, pick a custom
location for this sync, and toggle the per-date subfolder (on by
default, original filenames kept). The settings folder is the default
destination and only changes if you tick “设为默认位置”; the last-used
destination is remembered for the next picker. Browsing is read-only
and cancelling writes nothing. Images whose
local original was cleaned up are pulled back from GitHub LFS and
decrypted server-side first. Already-present same-size files are
skipped; nothing is ever deleted on either side. The connection test
is read-only (login + list); the remote folder is created on the
first manual sync.

⚠️ Plaintext images will live on a third-party drive: keep the Quark
account secure, don't share that folder, and don't select images you
wouldn't want there. Quark has no official API for this — OpenList's
driver relies on a browser cookie that can expire or hit risk
controls, so treat this as a convenience copy, not your only backup.
OpenList credentials live in `quark_config.json` (mode 600, gitignored).

## Optional: AI copywriting

Settings → AI 文案： any OpenAI-compatible base URL + model + key.
Without it, publish packages use template copy.

## Optional: AI tagging + semantic search

Same provider config (Settings → AI 文案）. AI tagging sends one
thumbnail to your configured vision model and merges the returned
tags (user tags are never removed); the AI note fills an empty note
or waits as a suggestion to adopt/ignore. Triggers: detail 更多 →
AI 打标， batch select, or opt-in auto-tag on ingest (default off;
batch cap 50, concurrency 2). Semantic search needs an embedding
model name + the settings toggle + one index rebuild; vectors live
in local `embeddings.json`, indexed text is prompt/tags/note/
category/model, sent only to your configured provider's
`/embeddings` endpoint. Nothing is sent anywhere until you configure
a provider and use the feature.

## Data layout

Everything lives next to `app.py`: `data/` originals, `thumbs/`,
`previews/`, `index.json`, plus small JSON config/state files.
Back up the whole directory (minus caches) and you have everything.

## License

AGPL-3.0 — see [LICENSE](LICENSE). If you run a modified version of this
software as a network service, you must offer its source code to the
users of that service (AGPL section 13).

No binary assets are shipped: PWA icons are generated on the fly, and
the watermark signature uses a system italic serif font if available
(Georgia / DejaVu Serif Italic / Liberation Serif Italic / Noto Serif
Italic), falling back to Pillow's default font. For a nicer signature,
drop a `LiberationSerif-Italic.ttf` into `static/fonts/` or point
`WM_FONT_PATH` at any italic serif TTF.
