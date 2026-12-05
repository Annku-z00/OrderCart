# OrderCart — WhatsApp Order Extractor

OrderCart is a small Windows desktop app for a picture-frame seller. It reads a
range of WhatsApp chats, pulls the **Order ID** out of the customer's
Meesho/Flipkart/Amazon screenshot with OCR, falls back to the **Customer Name**
and then the **Address**, and writes one tidy row per chat to a Notepad file or
a CSV — in a single click.

It talks to WhatsApp through the **built-in neonize transport** — no paid API,
no Meta approval, no browser automation (no Playwright / Selenium), and no
Docker. An old `config.yaml` can still select the legacy WAHA / Evolution REST
fallback.

---

## 1. What it does

For every internal id from **Start ID** to **End ID** (e.g. `12988` → `13010`):

1. Skips it if it was already processed (unless *Reprocess* is ticked).
2. Finds the chat whose contact name matches the internal id.
3. Reads every incoming text message (customers often type a labelled id such
   as `Order Id: 342216136358560832`) — text is parsed directly, never OCR'd.
4. Downloads **all** image messages, runs OCR on each and merges every id.
5. Writes one output row **immediately**, then marks the id as done.

Field priority is always (one row per distinct id when ids are found):

```
Order ID(s)  →  Customer Name  →  Address
```

### Output formats

**Notepad mode** (`orders.txt`) — one line per chat:

```
12988,342022570640639296        ← full 16-digit Meesho Order ID
12989,TRUNC:34187320244         ← the screenshot cut the ID off
12990,NAME:Priya Sharma         ← no ID found, name used instead
12991,ADDR:12 MG Road, Pune     ← only the address was readable
12992,FAILED                    ← nothing could be extracted
```

**CSV mode** (`orders.csv`):

```
internal_id,order_id,name,address,status,source,confidence,timestamp
12988,342022570640639296,,,OK,image,0.95,2026-10-16 18:20:04
12989,TRUNC:34187320244,,,TRUNC,image,0.70,2026-10-16 18:20:05
12990,,Priya Sharma,,FALLBACK_NAME,text,0.82,2026-10-16 18:20:06
```

Addresses keep their line breaks in the Notepad format (`\n`) and are joined
with `|` in CSV so a row always stays on one line.

---

## 2. Connect WhatsApp (built in)

The shipped app uses **neonize**, an in-process WhatsApp client. There is no
server to install and no API key to type: it connects from inside OrderCart and
keeps each paired device in `state/neonize/`.

1. Open **Settings → WhatsApp**.
2. Type a session name under **Accounts** and press **Add account**.
3. Scan the QR code with the phone that owns the WhatsApp chats.
4. Tick the accounts a run should collect from and press **Save accounts**.

The account card is on demand: it reads when the pane opens, and **Refresh
status** reloads it with a two-second spinner plus a green `✓ Updated`
confirmation. A newly linked phone, a status change, or a removed account
appears on that read (or right after the Add / Remove flow). Every account
keeps its own database under `state/neonize/`, so two sessions never lock each
other. **Remove** logs the device out and deletes its local session. The
default `config.yaml` already selects the built-in transport:

```yaml
whatsapp_api:
  provider: neonize
  accounts:
    - name: default
      label: Personal
      enabled: true
```

### Legacy option A — WAHA

Only needed if an old `config.yaml` still says `provider: waha`.

- Project: <https://github.com/devlikeapro/waha>
- Docs: <https://waha.devlike.pro/>

Quick start with Docker:

```bash
docker run -d --name waha -p 3000:3000 \
  -e WHATSAPP_DEFAULT_ENGINE=WEBJS \
  -e WAHA_API_KEY=YOUR_KEY \
  -e WHATSAPP_FILES_LIFETIME=0 \
  -e WHATSAPP_DOWNLOAD_MEDIA=true \
  -v "$(pwd)/waha-data/sessions:/app/.sessions" \
  -v "$(pwd)/waha-data/files:/tmp/whatsapp-files" \
  devlikeapro/waha
```

Open <http://localhost:3000/dashboard>, start a session, scan the QR code with
your phone. Set `whatsapp_api.provider: "waha"` and `whatsapp_api.api_key` in
[`config.yaml`](config.yaml:6) if your instance uses a key.

**Media / images — how it works and why these flags matter**

WAHA has **no per-message media endpoint** (`…/messages/{id}/media` does not
exist and always answers `404`). Media is only available two ways:

1. `GET /api/{session}/chats/{chatId}/messages/{messageId}?downloadMedia=true`
   — WAHA fetches the attachment from WhatsApp and stores it server-side;
2. the stored file is then published as a **static** url in `message.media.url`
   (`…/api/files/{session}/{messageId}.{ext}`).

Two defaults get in the way, so the flags above override them:

| Variable                    | Default | Why it matters here                                   |
| --------------------------- | ------- | ----------------------------------------------------- |
| `WHATSAPP_FILES_LIFETIME`   | `180`   | Files are **deleted after 3 min**; `0` keeps them.     |
| `WHATSAPP_DOWNLOAD_MEDIA`   | `true`  | Ensures the message list already carries `media.url`.  |

The client in [`whatsapp/api_client.py`](whatsapp/api_client.py:403) asks for
`downloadMedia=true` on demand, so it works even with the default lifetime — but
keeping files around (`WHATSAPP_FILES_LIFETIME=0`) makes re-runs far faster and
more reliable. If you publish WAHA on a host port other than `3000`, no extra
configuration is needed: the client rewrites the hard-coded
`http://localhost:3000/...` inside `media.url` onto your configured
`whatsapp_api.base_url`. Note that voice notes / video cannot be read by OCR and
are skipped automatically.

### Legacy option B — Evolution API

- Project: <https://github.com/EvolutionAPI/evolution-api>
- Docs: <https://doc.evolution-api.com/>

Quick start with Docker:

```bash
docker run -d --name evolution-api -p 8080:8080 \
  -e AUTHENTICATION_API_KEY=YOUR_KEY \
  atendai/evolution-api:latest
```

Then create an instance, scan the QR code, and set:

```yaml
whatsapp_api:
  provider: "evolution"
  base_url: "http://localhost:8080"
  api_key: "YOUR_KEY"
  session_name: "my-instance"
```

> **Cloud hosting:** both projects also run on Railway / Render / Fly.io if you
> don't want a machine running at home. Point `base_url` at the public URL.

⚠️ **Legal / ethical note.** Only read chats that belong to *your own* WhatsApp
account, i.e. orders your customers actually sent you. OrderCart never sends
messages; it only reads chats and downloads the images in them.

---

## 3. Run from source

Requires **Python 3.10+** (developed and tested on Windows 11 / 3.10.11).

```bash
python -m pip install -r requirements.txt
python main.py
```

OCR runs on **Google Lens** (the upload protocol is implemented in-tree —
`ocr/proto.py` + `ocr/lens.py` — so there is no OCR dependency to install),
so it needs an internet connection. There is nothing heavy to download and no
local model to warm up.

### Google Lens only

Google Lens is the **only** OCR engine. OrderCart never falls back to
PaddleOCR, Tesseract or any other local engine — those are not installed and
not referenced anywhere in the code. If a Lens request fails (network error,
timeout, bad response) it is retried per the retry policy in
[`config.yaml`](config.yaml):

```yaml
ocr:
  lens_timeout: 15        # seconds per request
  lens_retries: 2         # extra attempts after the first failure
  lens_retry_backoff: 0.5 # seconds between attempts
```

When every attempt fails, the image is recorded as an **OCR failure** and the
chat is left as `PARTIAL` (written but not marked processed) so the next run
retries it — failed OCR is never silently treated as success.

The OCR step is deliberately **simple**: the screenshot is handed straight to
Lens (the file path, no local decode) with no grayscale / denoise /
thresholding, because these are crisp digital images and binarisation only
hurts accuracy. The only optional tweak is `ocr.upscale_factor`, which is kept
for compatibility but is a no-op on the Lens path.

---

## 4. Using the app

| Field | Meaning |
|-------|---------|
| **Start ID / End ID** | The internal contact names to walk, inclusive. |
| **Format** | Notepad (`id,value`) or CSV. |
| **Output file** | Where rows are appended. Existing rows are never touched. |
| **Reprocess IDs already marked done** | Ignore the saved state and re-run. |
| **Dry run** | Process the range but write nothing and mark no state (a safe rehearsal). |
| **API URL / key / session** | Pre-filled from `config.yaml`, saved back on RUN. |

Buttons:

- **▶ RUN** — start the run in the background (the window stays responsive).
- **⏸ Pause / ▶ Resume** — pause between chats without losing your place.
- **■ Stop** — finish the current chat and stop; re-running resumes safely.
- **↺ Reset state** — forget processed ids so the next run does them again.
- **🔎 Review fixes…** — open the TRUNC/FAILED review window (see §4.1).
- **📁 Open output / review folder** — jump straight to the files.

The app writes a log to `logs/ordercart.log` and to the on-screen **Live log**.

### 4.1 Production-ready helpers

These make the tool safe to hand to a non-technical user:

**Dry run.** Tick the *Dry run* box (or call `run(..., dry_run=True)`) and the app
walks the whole range, runs OCR and builds the summary — but **writes no output
rows and records nothing in the state DB**. Use it to rehearse a big batch, or to
check that the API/keys work, before touching real files.

**Review workflow for TRUNC / FAILED ids.** After any run, the ids that need a
human decision (truncated or unreadable ids) are collected — `summary.review_ids()`
— and the review window pops up. Type or paste the correct Order ID next to each
id and press **💾 Save corrections**. Each row in the output file is rewritten in
place (`apply_corrections`) and the id is marked done so it won't be retried.

```
12988,342022570640639296
12989,341873202440000001        ← corrected from TRUNC:34187320244
```

**Raw OCR logs.** For every TRUNC or FAILED id the exact text OCR produced is
saved to `logs/<id>_raw.txt` (with a small header), so you can see *why* a row
failed without re-running anything.

**Saved images for review.** For every TRUNC id the source screenshot is copied
to `review/<id>.jpg`, so you can open the picture next to `logs/<id>_raw.txt`
and read the missing digits by eye.

### Folders it uses

```
logs/     ordercart.log  +  <id>_raw.txt (raw OCR for TRUNC/FAILED ids)
assets/   downloaded screenshots, one subfolder per internal id
state/    state.db  (SQLite resume state)
review/   <id>.jpg — screenshots for TRUNC ids, kept for manual checking
failed/   spare folder for manual follow-up
```

---

## 5. Build a standalone .exe

```bash
build.bat
```

That runs (see [`build.bat`](build.bat)):

```bat
pyinstaller --onedir --windowed --name OrderCart main_web.py ^
  --add-data "ui;ui" --add-data "config.yaml;." ...
```

The result is `dist\OrderCart\OrderCart.exe` (ship the whole `dist\OrderCart\`
folder). There are no OCR models to bundle — OCR runs on Google Lens, so the
target machine just needs an internet connection.

`build.bat` also runs `make_build_info.py`, which stamps `build_info.json`
with the commit the build came from and copies it next to the `.exe` — that is
what the update check compares against. `config.yaml` is optional: the app
starts on the built-in defaults and writes one when Settings is saved (copy
`config.example.yaml` next to the exe if you want to start from the template).

### 5.1 Portable protected release

The customer release is built by a second, stricter pipeline:

```powershell
.\build_portable.ps1          # or: py -3.12 tools\build_portable.py
```

If PowerShell refuses to run the script, use
`powershell -ExecutionPolicy Bypass -File .\build_portable.ps1`.

It produces `dist\OrderCart_Portable\`,
`dist\OrderCart_Portable_v<APP_VERSION>.zip` and `dist\SHA256SUMS.txt`
(~97 MB, one top-level folder) in about seven minutes, and it does not reuse
the `build.bat` output:

1. **Obfuscation** — docstrings, comments and `logger.debug()` calls are
   removed, sensitive literals (Lens endpoint, regexes, ledger URLs) are
   encrypted with a per-build keystream, `ui/app.js` is minified.
2. **Native compilation** — every first-party module is compiled to an
   x86-64 `.pyd` with Nuitka. The ten packages become one `.pyd` each (with
   their submodules inside) and the five top-level modules become five more.
   **No application `.py` or `.pyc` exists in the shipped folder.** (Twelve
   `cv2\*.py` loader files remain: OpenCV ships its loader as source and its
   PyInstaller hook sets `module_collection_mode = 'py'`, so they are
   dependency code, required for `import cv2`.)
3. **PyInstaller** — packages the native tree with a generated hidden-import
   manifest, `certifi`'s CA bundle and `OrderCart.exe.config`.
4. **Assembly** — copies the bundle to `dist\OrderCart_Portable\` with
   `config.example.yaml`, `README-PORTABLE.txt`, `VERSION` and
   `build_info.json`, then **fails the build** if it finds a first-party
   source file, bytecode, `config.yaml`, `.git`, `tests` or `__pycache__`.
5. **Archive** — writes the ZIP only when the audit is clean, names it from
   `updater.APP_VERSION`, and writes `dist\SHA256SUMS.txt` in the standard
   `<sha256>  <filename>` form for the in-app updater.

Every writable path (`config.yaml`, `state\`, `assets\`, `exports\`, `logs\`,
`review\`, `failed\`) resolves against `Path(sys.executable).parent`, so the
folder can be moved to another disk or a USB stick; the read-only runtime and
UI stay in `_internal\`.

The script requires Python 3.12 x64 with `pyinstaller`, `nuitka` and
`pywebview`; it installs them from `requirements.txt` when missing. Never run
it with `PYTHONOPTIMIZE` set (`-OO` breaks pycparser/pythonnet).

### 5.2 Updates (GitHub Releases)

The shipped portable build updates itself from the public, **binary-only**
release repository `Annku-z00/OrderCart-Updates`. `APP_VERSION` in
`updater.py` is the single source of truth for the version: the build driver
mirrors it into `VERSION`, names the ZIP from it and writes
`dist\SHA256SUMS.txt`.

On launch (and from **Settings → App updates → Check for Updates**) OrderCart
asks GitHub for `releases/latest` (5-second timeout, `User-Agent:
OrderCart-Updater`). When `tag_name` is newer than `APP_VERSION`, the update
dialog shows the version, release notes and download size:

* **Update Now** downloads `OrderCart_Portable_v<version>.zip` and
  `SHA256SUMS.txt` into `_update_tmp\`, verifies the ZIP's SHA-256 and only
  then extracts it (a mismatch deletes `_update_tmp\` and leaves the install
  untouched). It then starts a hidden, detached PowerShell script and exits.
* The script waits for OrderCart to release the exe and `_internal\`, replaces
  the application files, relaunches the app and deletes `_update_tmp\`.
  `config.yaml`, `state\`, `assets\` (including `.ocr_cache`), `exports\`,
  `logs\`, `review\`, `failed\`, `*.db` / `*.sqlite*`, licence files and other
  customer files such as `orders.csv` are **never** touched.
* Only HTTPS URLs on GitHub hosts are accepted, archive paths are validated
  (no absolute paths, `..` or symlinks) and the ZIP must contain one
  `OrderCart_Portable\` root. No token is embedded anywhere.

A source checkout (a folder with `.git`) is never patched over: the release
check still shows what is new, but **Update Now** is disabled and the legacy
`git pull --ff-only` path remains available for developers. Configure the
automatic check in `config.yaml`:

```yaml
update:
  enabled: true
  check_on_start: true
```

**Publishing a release:** bump `APP_VERSION`, run `.\build_portable.ps1`, then
run `.\tools\publish_release.ps1`. The publisher reads `APP_VERSION` from
`updater.py`, verifies the ZIP and its SHA-256, checks the payload contains no
source / `config.yaml` / tests / `.git`, and uploads **only** the ZIP and
`SHA256SUMS.txt` to `Annku-z00/OrderCart-Updates`. It creates that public
binary-only repository on first use (or adds a README when it is empty),
publishes `v<APP_VERSION>`, and verifies the live GitHub Releases API. It
requires `gh auth login` first; use `-Force` to replace an existing version
and `-Notes "..."` for release notes. Do not upload `config.yaml` or anything
from `_internal\` by itself, and never commit the ZIP into git.

---

## 6. Known limitations

- **Truncated IDs.** When a screenshot cuts the Order ID off (e.g.
  `Order #34187320244...`), OrderCart cannot invent the missing digits. It emits
  `TRUNC:34187320244` so you can look it up manually. Digit runs of 5–14 next to
  an "Order …" label are treated the same way.
- **Minimum length.** A complete Order ID must have **6 or more digits** — there
  is no fixed 16- or 18-digit minimum. A shorter run is never accepted as a
  complete id; the customer-name then address fallback is used instead.
- **Unrelated numbers.** Length alone never proves an id: phone numbers, PIN
  codes, prices, **dates** (`20261015` / `15/10/2026`), product numbers
  (`SKU` / `Model` / `Size` / `Qty` / tracking / invoice) and other unrelated
  numbers are rejected. Adjacent digit groups are never fused into one id.
- **Multiple Order IDs.** A chat may hold several orders across several
  screenshots and typed messages; every distinct id is extracted and written as
  its own row.
- **No AI fallback (yet).** An AI-agent pass for the messy leftovers is
  intentionally **not** included in this version; it is planned for v2.
- OCR occasionally misreads a digit. Low-confidence rows still get written so
  you can eyeball them; check `confidence` in the CSV.

---

## 7. Tests

```bash
python -m pytest tests/ -q
```

The suite covers the extractor (34 tests), the OCR/writer/state layer (29), the
orchestrator loop (29) and the Phase 4 production features (17): dry run,
raw-OCR logs, saved review images, `apply_corrections` for both formats and
`RunSummary.review_ids()`. Everything uses a fake WhatsApp client and a fake OCR
engine, so the whole suite runs in well under a second and never touches the
network.

---

## 8. Design decisions worth knowing

1. **Write output *before* updating state.** If the app is killed between the
   two, the worst case is that a chat is processed twice — never that a row is
   lost.
2. **Append + `flush` + `fsync` on every row**, with a `.tmp` + rename fallback,
   so a crash or a locked Notepad window can't corrupt the file.
3. **Truncated detection runs before the generic number rule**, because a
   10–14 digit run near an Order label is far more likely a cut-off id than a
   complete one.
4. **No image preprocessing beyond an optional upscale** (see §3).
5. **The GUI never blocks.** The loop runs in a worker thread and reports back
   through a `queue.Queue` polled with `after()`.
6. **Dry run short-circuits *after* the artefacts but *before* the write.**
   Side files (raw OCR, review image) are still produced so a rehearsal is just
   as diagnostic as a real run, while the output file and state DB stay pristine.
7. **Corrections go through one dispatcher** (`output/corrections.py`) so the GUI
   only needs the output path + format — it never has to know which writer class
   is in play.
8. **One key, one PC, one Gist.** Activation is a single `MSH-…` key typed
   once. The seller mints it with `admin_keymaker/KeyMaker.exe`, which asks for
   the customer's short **PC ID** (`OC-XXXX-XXXX-XXXX`, one click to copy in the
   activation window) and signs the row into `licenses.json`; **Publish** writes
   that file into the seller's secret GitHub Gist, which is the online licence
   database. The app reads the same Gist (no token ships — a secret Gist needs
   only its id), verifies the document and row signatures, and checks that the
   row's PC ID prefixes this machine's own 64-hex hardware hash. The check is
   local (no waiting on GitHub when you press RUN), a cached revoke still wins
   offline, and expiry is also compared against the network's `Date` header so
   setting the PC clock back cannot revive an expired key. Moving to a new PC is
   therefore a seller-side action (paste the new PC ID and press Generate),
   not a reinstall.

---

## 9. Project layout

```
main_web.py               PyWebview shell + JSON API (+ worker thread)
main_tk.py                the original tkinter GUI (kept as reference)
frameflow_config.py      config.yaml loader + folder helpers
config.yaml              all tunables (API, OCR, regexes, output)
whatsapp/neonize_client.py  built-in WhatsApp transport (sessions, QR, media)
whatsapp/neonize_store.py   local neonize chat/contact/message store
whatsapp/api_client.py   legacy WAHA + Evolution REST client
ocr/preprocess.py        minimal OpenCV load/upscale
ocr/engine.py            Google Lens OCR — the client is in-tree
ocr/lens.py              the Lens upload + the protobuf answer
ocr/proto.py             a tiny protobuf wire codec (no protobuf runtime)
extractor/rules.py       labels, regexes, validation rules
extractor/parser.py      Order ID / Name / Address extraction + TRUNC
output/writer.py         Notepad writer (+ apply_corrections)
output/csv_writer.py     CSV writer (+ apply_corrections)
output/corrections.py    format-agnostic correction dispatcher
state/state.py           SQLite resume state
core/orchestrator.py     the per-id batch loop (dry run + artefacts)
licence/                 legacy activation (Ed25519, old installs only)
keymaker/                the old seller tool (reference only, never shipped)
msguard/                 licence core: RSA-2048 + ledger + keys + PC-ID + Gist
client_guard/            what the shipped app gates on (verify half + re-check)
admin_keymaker/          the seller's key maker (never shipped, never in dist/)
tests/                   pytest suite (1320 tests)
build.bat                one-click PyInstaller build
```
