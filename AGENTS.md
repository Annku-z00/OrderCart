# AGENTS.md — OrderCart Project Context for AI Agents

> Hand this file to any AI agent before asking it to modify OrderCart.
> It describes what the project is, how it is structured, the hard rules,
> and where the open improvement opportunities are.

## 1. What OrderCart Is

**OrderCart** is a Windows desktop tool that bulk-extracts Meesho-style order
data out of self-hosted WhatsApp groups, without the official WhatsApp
Business API.

The seller maintains chats named after **internal order IDs** (e.g. `12988`).
For every ID in a range the app:

1. Finds the WhatsApp chat named `<internal_id>`.
2. Pulls recent messages: plain text first, then images (screenshots of
   Meesho order screens).
3. Runs **OCR** on the images (Google Lens — the upload protocol is
   implemented in-tree, `ocr/proto.py` + `ocr/lens.py`; there is **no OCR
   dependency** to install, but every screenshot needs internet).
4. Extracts **Order ID / Customer Name / Address** from OCR text + chat text.
5. Appends the result to an output file (Notepad `id,value` lines or CSV).
6. Marks the ID as processed in SQLite so a re-run resumes, never repeats.

There are **two GUIs**: the original tkinter one (`main_tk.py`, backup) and
the current **PyWebview cosmic dashboard** (`main_web.py` + `ui/`).

- Python: 3.11+ (developer machine uses `py -3.12`, Anaconda).
- Platform: Windows first (os.startfile, WebView2, .ico, PowerShell).

## 2. Architecture / Data Flow

```
main_web.py (PyWebview shell)
  └─ Api class (JSON API exposed to JS as window.pywebview.api)
       └─ background thread
            └─ core/orchestrator.py   ← the batch brain
                 ├─ whatsapp/api_client.py    (WAHA/Evolution REST client)
                 ├─ ocr/engine.py             (Google Lens, implemented in-tree)
                 │    ├─ ocr/lens.py           (the Lens upload + protobuf answer)
                 │    └─ ocr/proto.py          (a tiny protobuf wire codec)
                 ├─ extractor/parser.py       (regex/label field extraction)
                 ├─ extractor/rules.py        (Rules config, normalize())
                 ├─ state/state.py            (SQLite resume-state store, scoped per account)
                 └─ output/writer.py + csv_writer.py (append-only writers)
                 └─ output/corrections.py     (rewrite rows after review)
```

Every step is dependency-injected into `Orchestrator` so tests can replace
API + OCR with fakes and run in milliseconds.

### Data flow contract (do not break)
* `mark_processed()` happens **only after** the output row was written.
  A crash between write and state-update always leads to a *safe re-process*,
  never a lost/skipped row.
* `TRANSIENT_ERROR` statuses are **never persisted** to the state DB
  (an API blip should be retried next run, not skipped forever).
* Output format per internal id: `f"{internal_id},{value}"` where value may
  carry prefixes `TRUNC:<digits>`, `NAME:<name>`, `ADDR:<address>`, or `FAILED`.
  This encoding is load-bearing: `main_tk.py`, `main_web.get_orders()`,
  `output/corrections.py`, and the tests all decode it.
* **Two Notepad layouts.** `output.notepad_mode: append` keeps the original
  `internal_id,value` lines. `fill` updates an existing Notepad++ master list
  **in place**: a line `12328` becomes `12328<TAB>3420026566347011`.
  **A line never carries more than one value** — several orders are never
  written as several tab-separated ids. `TRUNC:` placeholders are never
  written. When a chat yields **no** order id the fallback chain applies to
  the list too — **name**, else **address** — written plain, with no
  `NAME:`/`ADDR:` marker: `12329<TAB>Priya Sharma`, `12330<TAB>12 MG Road,
  Pune`. When a chat carries **several** orders that all belong to the **same
  customer** (same name, compared case- and whitespace-insensitively) the name
  is written instead — `12331<TAB>Priya Sharma`. A **mixed** set never blanks
  the line either: when the names differ or some orders carry none, the most
  common name actually received is used (the first one on a tie) and the row
  is **flagged in the app**, not in the file — the terminal prints `<id>: WARN
  MULTI: names differ - 4 orders in this chat (the names differ); the list
  used the name 'X'` (`event=multi_order_flagged kind=MULTI: names differ` in
  the log) and the result carries `ambiguous = True` plus `review_reason`, so
  the Orders table shows the row under "Needs review" **with a small amber
  chip naming the check**: `MULTI: names differ`, `MULTI: name missing`
  (some orders had no name — the usual cropped screenshot) or
  `MULTI: no name`. **A chat with two or more orders never gets an order
  id** — one of several ids would read like a single-order chat — so the line
  gets a name, else the address, else it stays blank and the app flags it.
  The address is likewise the last resort for a chat whose rows carry no
  usable id.
  **The same order sent twice is one order**: the customers often post the
  whole Meesho screen and then a crop of it, so a short id whose digits are
  the **prefix** of a full id in the same chat (`34886439691` ⊂
  `348864396913126080`) is that same order — the crop is dropped, its name /
  address fill the full row's gaps, and the line gets the **order id**
  instead of the customer's name (chat 16799).  A crop matching **no** full
  id stays a row of its own, and two genuinely different full ids still make
  a multi-order chat.  When **no** row in the chat reaches the band the
  **longest** id owns instead, so a short-but-whole id (`34886439691312`,
  accepted as complete because `cropped_id_is_complete` is on) plus its crop
  is still one order — the same bug would otherwise come back for every id
  shorter than 16 digits.  Only digits / spaces / hyphens can be an owner, so
  a fallback name or address row (they carry phone numbers and PINs) never
  anchors a collapse.  The rule lives in `output/writer.py`
  (`collapse_duplicate_crops()`, threshold `extraction.full_id_min_digits`,
  16 by default) and the orchestrator calls it before building the result,
  so the output rows, the Orders table, the in-place fill and the Export
  Notepad all agree.
  A **cropped** id counts as an order from
  `extraction.truncated_id_min_digits` digits on (6 by default, and the
  customers crop the back of the Meesho screen), so a cut-off screenshot still
  fills its line with the digits that survived; a five-digit or shorter crop
  is **not** an id and falls through to the name / address instead.
  A fallback only ever fills a **blank** line:
  a real id (or a `TRUNC:` crop) already there is never overwritten by a name,
  and a later real id replaces a name. A `FAILED` chat stays blank **and
  raises a visible error**: `12988: ERROR nothing extracted - no order id, no
  name and no address` (red in the terminal, `event=nothing_extracted` at
  ERROR level in the log). The master list has three layouts
  (`output.notepad_mode`):

  * **`index` (the shipped config)** — positional: **line N *is* internal chat
    N**. The file is blank-padded up to the highest id and each line carries
    the value **only** (never the id), so line 16766 holds chat 16766's order
    id and a chat that yielded nothing keeps its line **empty**
    (`16774` exists but is blank). The seller reads the list next to
    Notepad++'s own line numbers.
  * **`fill`** — `12328<TAB>3420026566347011` in place; with
    `notepad_add_missing_lines: true` a list short of ids grows (a missing id
    is inserted at its numeric place, `event=notepad_line_added`), otherwise a
    missing id is only logged (`event=notepad_line_missing`) and the terminal
    shows `<id>: WARN not in the Notepad list - not filled`.
  * **`append`** — `internal_id,value` rows at the end.

  Either way a missing or still-empty file always receives new rows, and a
  real id is never overwritten by a name. This writer is separate from
  `output.default_file`, which the Orders table reads. The **Export Notepad**
  button is **always positional**, whatever `notepad_mode` says: one `.txt`
  per selected date (`D-M-YYYY.txt`), each value written on **the line of its
  internal id** and every other line left completely blank — no id, no tab,
  no padding characters — so Notepad++'s left-margin number matches the chat
  id 1-to-1. Rows from unselected dates are never read, so their lines stay
  blank.
* **The output file is append-only; the Orders table is not.**  A chat that
  failed keeps its `FAILED` line in `orders.csv` even after a later
  **Reprocess** extracts the order (chat 1935: `FAILED` at 15:15 — its
  pictures are photos to be framed, not order screens), and every reprocess
  that changes nothing appends the same row again.  `Api.get_orders()` therefore
  **collapses byte-identical rows** (internal id + status + order id + name +
  address; the newest survives) and **hides a `FAILED` row once the same
  internal id has any other row** — a chat whose only row is `FAILED` keeps
  it, because that is the failure to fix.  Nothing is rewritten on disk: the
  file still holds every line, while the table, the Excel / CSV / TXT export
  and the Dashboard's "Latest orders" card read the filtered list, and Delete
  is still how the seller prunes the file.  A multi-order chat keeps one row
  per order id, and a `TRUNC` row and its completed id both stay (the cropped
  row may be a second order).  `tests/test_stale_orders.py` pins all of it.
* **One screenshot = one order.** The orchestrator extracts every image
  *separately* and merges the results — the OCR text of a whole chat is never
  parsed as one blob (the label of screenshot #1 would swallow the digits of
  screenshot #2). A chat can carry dozens of orders; with
  `extraction.multi_order_output: true` every order id becomes its own output
  row (`order_rows` carries the per-row status, `order_ids` the complete ids,
  `truncated_ids` the cut-off ones).
* Extraction rules (business): **the label is the anchor.** Every order
  screenshot carries an order label (`Order ID` / `Order Id` / `Order #` /
  `Order No` / Hindi-regional equivalents), so a number is only an order id
  when it sits next to such a label. Phone numbers, PIN codes, prices,
  **dates** and **product numbers** are rejected; adjacent digit groups are
  never concatenated. The label-free fallback exists only as a safety net for
  a garbled label and is restricted to the **Meesho id band** (15–18 digits) —
  a bare 6-digit number (a PIN) or a 9-digit one (a product code) can never
  be written out as an order id. WhatsApp text messages are parsed directly
  (never OCR'd) and merged with image ids, first-seen order, de-duplicated.
  Fallback order: Order ID(s) → **name** → address → `FAILED`. When
  `extraction.cropped_id_is_complete` is on (the shipped config), a cut-off id
  showing at least `extraction.truncated_id_min_digits` digits (6 by default)
  is still the order id and wins before the name; five or fewer digits is not
  an id and falls through. A hash-prefixed Meesho-band
  number on an order screen (`ID: #342…`, or a label OCR mangled to
  `໙໕ #342…`) is accepted too, so a broken label does not cost the id.  A
  number the customer **typed into the chat** with a `#` (`# 3491124798`,
  chat 17117 — its pictures were plain product photos) is accepted from 6
  digits on: typed text is never OCR'd, so the band can be opened there, and
  the phone / price filters still run.  The same text inside a screenshot
  keeps the strict band + order-screen rule.  An id the **seller** types is
  **never read**: the text pass skips every `fromMe` message
  (`extract_text_messages()`).  Sellers commonly send an *example* format for
  the customer to copy (chat 1935: `353580116087865920` next to
  "2 frame 2 photo required"), so that number is not the customer's id and
  saving it would put a made-up id in the output file. The
  address fallback also works when the "Delivery Address"
  label was cropped off: a Meesho delivery block keeps its shape (a 6-digit
  PIN line with the mobile number right below it), so that shape is the
  second chance.  The same shape gives the **name** when the customer line
  reads "<name> <mobile>" (e.g. "punitha 7418622538") — a "Contact Number -"
  or "Customer:" line is a label, never a name.
* **The order id is written exactly as it appears** — 6, 7, 8, 10 or 18
  digits, never shortened. The shipped `config.yaml` sets
  `extraction.order_id_truncate_length: 0` (no window); set a number to go
  back to a short key (the end it is taken from is
  `extraction.order_id_truncate_from`).
* **A cropped order id is a complete id** when
  `extraction.cropped_id_is_complete` is on (the shipped `config.yaml` has it
  on): the customers crop the **back** of the Meesho screen, so the visible
  "Order #342187" is all there is of that id — and it is written out as it
  stands (no `TRUNC:` prefix, no review flag) instead of being queued for
  review.
* **What a row collects** is the `extraction.collect` setting:
  * `"single"` (the shipped default) — **one** value per row, taken in this
    order: the order id, else the customer name, else the address.
  * `"all"` — the order id **and** the customer name **and** the address of
    the same screenshot, together in one row.
  The Settings view has a dropdown for it.
* **A picture that yields nothing** (no id, no name, no address) goes into
  `failed/<internal id>/` — but only when it really looks like an **order
  screen** (`ORDER DETAILS`, `Order #`, `Delivery Address`, `Cancel Order`,
  `Out for Delivery`, `Sold by`, plus the regional `ऑर्डर` / `ஆர்டர்` /
  `ఆర్డర్` / `অর্ডার`). A customer often sends a plain product picture
  (a photo of the frame); that is **not** a failed order and must never
  reach the failed list. The counters are `Orchestrator.failed_images`,
  `.skipped_pictures` and `.no_id_images`.
* **A quoted picture is a picture too.**  Customers reply to the picture they
  mean ("ye wala", "1st and last ka frame") and WhatsApp keeps it quoted
  *above* the reply — even when the original message was deleted from the
  chat.  WAHA exposes it on `msg["replyTo"]` with its own `media.url` once the
  chat was fetched with `downloadMedia=true` (chat 1935 quotes
  `IMG-20260313-WA0211.jpg`, which is not in the 15-message list).  So
  `extract_image_messages()` returns quoted pictures as synthetic image
  messages keyed by the quoted hash (`AC0BB22…`), and they are downloaded,
  cached in `assets/<id>/` and OCR'd exactly like a standing picture.  A quote
  with no download url is skipped (nothing to read), a picture the seller sent
  is never read even when quoted, and the same picture quoted by several
  replies — or still standing **and** quoted (`false_<chat>_<hash>` vs the
  bare `<hash>`) — is read once.  `tests/test_quoted_images.py` pins it.
* **Two concurrency knobs, one set of invariants.** `processing.ocr_workers`
  (default 4) is both the per-chat picture pool and the **global** Google
  Lens budget: a `BoundedSemaphore(ocr_workers)` caps concurrent Lens calls
  across every chat. `processing.chat_workers` (default 4) lets that many
  chats run at once, so one chat's WAHA / download wait overlaps another's
  OCR. Chat workers only build their own `ProcessResult`; `RunSummary`,
  progress and log emission stay on the run thread. The output writer, the
  Notepad master list and `state.mark_processed` are serialised by one
  `_write_lock` (RLock), so the "write output → then mark processed" resume
  contract is atomic per chat even when two chats finish together. The
  chat-list lookup is serialised while its cache is cold. Stop / abort stops
  submitting new chats and lets in-flight chats finish. Raising `chat_workers`
  above `ocr_workers` buys little because the Lens semaphore is then the
  bottleneck; raise `ocr_workers` too only if Lens rate limits allow it. The
  Lens client already absorbs a 429 burst (the code is retryable, `Retry-After`
  is honoured up to 60 s and retries back off 0.5 → 8 s with jitter), and the
  global semaphore means 4 chats never mean more than 4 uploads. Both knobs
  are editable in Settings ("Chats scanned at once" / "Screenshots OCR'd at
  once", 1–8, validated by `Api.save_settings`).
* **A picture already in `assets/` is not downloaded again.** `_download_image`
  keys the file on the immutable WhatsApp message id, so `assets/<internal
  id>/<message id><ext>` is the same picture on every run.  Before asking WAHA,
  `_cached_media_ok()` checks the file is at least 256 bytes and starts with a
  real image magic (JPEG / PNG / GIF / WebP) — a crash-truncated file is
  fetched again instead of being OCR'd as garbage — and a reused picture bumps
  `Orchestrator.media_reused` (the run's `finally` prints `Media: N picture(s)
  reused from assets/ (no download)`).  New bytes land in `<path>.part` and are
  then `os.replace()`d, so an interrupted download can never poison the cache;
  a failed download removes the `.part`.  This is the Reprocess fast path: the
  media fetch is the slowest stage of a chat (WAHA pulls from WhatsApp's CDN),
  and the OCR result for those bytes is already in `assets/.ocr_cache`.
  `tests/test_media_reuse.py` pins the reuse, the truncation guard and the
  atomic write.
* **Several WhatsApp accounts** in one run: every account is a WhatsApp
  session (`whatsapp_api.accounts` — a list of `{name, label, enabled}`),
  backed by the built-in **neonize** transport (the legacy WAHA fallback stays
  available for old configs). A run
  visits every ticked account, one after the other. Each account gets its
  own **state scope**, so an internal id that was already done for one
  account is still scanned for the next one. An account whose session is not
  `WORKING` yet is skipped with a clear message, not a failure.
* **The account list is live WhatsApp data, not a memory of sessions.**
  `Api.get_whatsapp_accounts()` answers `server_ok` (did the transport answer?)
  plus a per-account `live` flag (`server_ok and the account is in the live
  list`), filled by the transport's `list_sessions_checked()` — a variant of
  `list_sessions()` that reports an outage instead of folding it into `[]`
  (the old method keeps its "empty list" contract). For the legacy WAHA
  fallback, a configured account the server does **not** list is confirmed
  with `GET /api/sessions/<name>` (`WhatsAppAPIClient.get_session()`) before
  anyone calls it deleted: one list answer can miss a session that is being
  **restarted**, and pruning that would delete the seller's ticked account
  while it is merely coming back. A 404 is definitive — the name then leaves
  the answer and `_prune_account_list()` drops it from `config.yaml`
  (`event=accounts_pruned`, one terminal line); a session the endpoint does
  know is merged back in with its real status. If the single-session check
  itself fails, nothing is known: the account stays listed with
  `unknown: True` ("status unknown"), and **no prune is written**. The
  Dashboard's **Collecting from** strip, the workspace nav and the Settings
  account manager all show that same live list; it is re-read when either view
  opens, after Save, and once a minute (`ACCOUNTS_POLL_MS`) for the Dashboard.
  **Settings → WhatsApp is manual**: the account card reads when the pane opens
  and when the seller presses **Refresh status**, never on a background timer.
  The button disables, spins its arrows and shows `Refreshing...` for at least
  two seconds, then shows a green `✓ Updated` for two seconds before becoming
  clickable again. It refuses to wipe unsaved tick boxes. A linked phone, a new
  account or a removed one appears after the next manual read (or the Add /
  Remove flow's own reload). **Remove** in Settings calls
  `Api.delete_whatsapp_account(name)`: it logs the neonize device out, stops the
  socket, deletes the local store rows and the paired-device database
  (`state/neonize/<name>.db` + WAL/SHM) and prunes `config.yaml`, so a later
  read cannot put the account back.
  A closed Docker Desktop is *not* "deleted": with `server_ok: false` nothing
  is known, so the configured list is shown as it is, **no prune is written**,
  and the offline badge explains why.  The single-account fallback (a config
  with no `accounts` list) is never rewritten by a status read; an **explicit**
  `accounts: []` is authoritative — it means every session was deleted in
  WAHA, and `_configured_accounts()` must not resurrect `session_name` as a
  phantom account.  The run asks `_session_statuses(required=[…])`, which
  confirms a ticked name the list missed with the same per-session endpoint
  before it is skipped — a restart must not cost the run its only account.
  **The QR button never restarts a `WORKING` session**: a linked account has no
  QR, `get_account_qr()` says so and leaves the session alone (the old code
  restarted it on the 422, which interrupted WhatsApp and briefly dropped the
  session from `/api/sessions`).  A **run never
  re-creates** a missing session (that is what made a deleted account look
  alive again): it skips it with `event=account_missing`, and **Add** in
  Settings → WhatsApp is the explicit way to create it again. No session
  status at all (WAHA down) stops the run with "the WhatsApp engine did not
  answer" instead of N create failures.
* **A duplicated contact is decided by which one has a conversation.**  The
  address book can hold two contacts under the same saved name (a customer
  with two numbers, or a duplicated entry) and only one of them has a chat;
  the dead entry answers ``[]`` and the chat would come out `NO-IMAGE` —
  17101 / 17103 / 17120 did exactly that.  `_prefer_live_contact()` in
  `whatsapp/api_client.py` prefers the candidate whose phone JID / `lid` is in
  the chat list, and when the list cannot tell (WAHA omits chats without a
  `conversationTimestamp` and lags a re-sync) it asks the messages endpoint
  once per candidate: the one holding at least one message wins, otherwise
  the first match is kept as before.  A `NO-IMAGE` row now names the chat and
  its message count — 0 messages means the lookup, not the customer, is the
  problem (`event=no_image` in the log).

* **An empty address book is a transient, not an answer.**  Right after a
  session is selected WAHA can answer `GET /api/contacts/all?session=<name>`
  with HTTP 200 and `[]` while it is still loading the address book (the
  `hello` account did, 2026-11-16: every id of a 26-chat run came out
  `MISSING`, then the same endpoint returned 15,805 contacts).  The client
  therefore trusts an empty list only for `_EMPTY_CONTACTS_TTL` (5 s) and
  asks again after that; a **non-empty** list is kept for the client's
  lifetime.  A failed request is never cached.  More importantly, the lookup
  only treats the global list as authoritative when it is **non-empty** —
  with `[]` (or a failed call) pass 3 still walks the per-chat
  `/contacts/{id}` records, which is what resolves the saved names.
  `get_all_contacts()` is serialised by `_all_contacts_lock` so four chat
  workers never fetch the address book at once.  `MISSING` rows are not
  persisted, so a rerun retries those chats; tests live in
  `tests/test_empty_contacts_fallback.py`.

* **A repeat customer keeps one chat — flag it, never guess.**  When the same
  number orders again the seller renames the chat instead of starting a new
  one: `15363 .15970`, later `16888 .16889 .17116` (dots, spaces, commas and
  dashes all occur).  The conversation then mixes the screenshots of several
  orders and nothing in the data says which ones belong to the id being
  collected now — so the app refuses to decide:
  * the lookup resolves `15970` inside `"15363 .15970"` (the relaxed
    whole-word pass in `get_chat_by_name`); a prefix such as `1597` never
    matches, and groups are skipped;
  * `internal_ids_in_name()` in `core/orchestrator.py` reads the standalone
    4–6 digit groups of the title — a phone number (10+ digits, `+`-prefixed
    or space-separated) is stripped first and never counts as an id;
  * with **2+ ids** in the title, `_flag_repeat_chat()` writes a `REVIEW` row
    and nothing else: no OCR, no order id, no name / address, and the Notepad
    master list is left **untouched** (`skip_notepad=True`);
  * the terminal prints `<id>: WARN REPEAT: chat '15363 .15970' holds 2 order
    ids - check it yourself and fill the id`, the log carries
    `event=repeat_chat`, and the Orders table shows the row under *Needs
    review* with an amber `REVIEW` badge and a `REPEAT: N ids` chip;
  * the state DB marks it processed (`REVIEW` is in `_WRITTEN_STATUSES`) so a
    re-run does not append the same row twice — the flag lives in the file
    until the seller fills the id with the pencil (or by hand in Notepad++);
  * a plain single-id chat is untouched (several orders still become several
    rows / a name), and `tests/test_repeat_customer.py` pins all of it.

  Deliberately **not** implemented: guessing "the newest order" from the title
  order or from a 12-hour time window.  Both were tried and rejected — the
  title position is not reliable (`13988 .12989` exists) and a fixed window
  cuts a slow-but-single purchase in two.  The seller decides.

## 3. Directory Map (what each folder is for)

| Path | Purpose | Notes |
|---|---|---|
| `main_web.py` | **Entry point**. PyWebview shell + `Api` bridge + worker thread | modify freely |
| `ui/` | Frontend: `index.html`, `style.css`, `app.js`, `logo.svg`, `logo.png`, `app.ico`, `app-icon-preview.png` | DARK THEME — see §5 |
| `main_tk.py` | Old tkinter GUI, kept as reference/backup | do not delete |
| `build.bat` | PyInstaller `--onedir --windowed` build via `OrderCart.spec` → `dist\OrderCart\OrderCart.exe` | bundles `ui/`, `app.ico`; `config.yaml` stays out of the bundle (API key) |
| `build_portable.ps1` / `tools/build_portable.py` | **Customer release pipeline**: read `updater.APP_VERSION` → sync `VERSION` → obfuscate → Nuitka native `.pyd` (15 units) → PyInstaller → `dist\OrderCart_Portable\` + `OrderCart_Portable_v<version>.zip` + `SHA256SUMS.txt` | audit-gated: no first-party `.py`/`.pyc`, no `config.yaml`, no `.git`/`tests`; see README §5.1 |
| `tools/` | `obfuscate_code.py` (docstring/debug/string/JS protection), `build_portable.py` (the release driver), `publish_release.ps1` (seller-side GitHub Releases upload: verifies the ZIP/checksum/payload, creates the public binary-only repo if needed, `gh release create`, live API check), `render_logo.py` | developer-only, never shipped |
| `config.yaml` | User settings: `whatsapp_api` (provider/base_url/api_key/session), `ocr`, `extraction` regexes+labels, `output`, `processing` | merged over `frameflow_config.DEFAULTS` |
| `frameflow_config.py` | `load_config()`, `ensure_dirs()`, defaults | light import |
| `core/orchestrator.py` | Batch loop, `ProcessResult`, `RunSummary`, `RunControl` (pause/stop), statuses | STABLE |
| `core/control.py` | `RunControl` only — imported by the GUIs before the orchestrator so the window opens without `requests` | tiny, no imports beyond `threading`/`time` |
| `whatsapp/` | WAHA + Evolution REST client, chat-list caching, retry/backoff, media download | STABLE; `neonize_client.py` exposes an additive message-listener list used by auto-reply |
| `auto_reply/` | **In development.** Auto-reply brain for the dedicated business WhatsApp: phone-number chats get the seller's exact first-message template, an order-ID screenshot gets "Order confirmed ✅". Optional `intent.py` adds a MiniLM/keyword allowlist (send-id, sent-it, price, delivery, thanks); unknown texts get no reply. | Read `auto_reply/README.md` FIRST — it pins the scope rule (named contacts and internal-id chats stay silent), the lazy-import rule and the injectable seams. Never write a second order-ID regex here; reuse `extractor/parser.py`. Keep the first-message template byte-for-byte as the seller supplied it. |
| `ocr/engine.py` | Google Lens OCR, `OCRResult` — the upload protocol is implemented in-tree | STABLE |
| `ocr/lens.py` | The Lens transport: request bytes, the POST, the answer | STABLE |
| `ocr/proto.py` | A ~200-line protobuf wire codec (no protobuf runtime) | STABLE |
| `extractor/` | `parser.extract_fields()` (label-anchored: OrderID→Name→Address priority) + `rules.py` label/regex config | STABLE |
| `state/state.py` | SQLite `processed` table (`INSERT OR REPLACE`), scoped per WhatsApp account | STABLE |
| `output/` | `NotepadWriter`, `CSVWriter` (schema: internal_id, order_id, name, address, status, source, confidence, timestamp), `corrections.py` | STABLE |
| `labels/` | Shipping-label PDF generator: 4×6 inch page per order/copy, Code128 barcode, Ship-To + Sold-By blocks | `reportlab`; pure PDF, no GUI imports |
| `msguard/` | The **current** licence core, shared by both halves: `rsa.py` (RSA-2048 PKCS#1 v1.5 sign/verify, pure Python), `ledger.py` (row/document shapes, canonical JSON, `verify_document`), `keyfmt.py` (`MSH-XXXX-…` keys + `key_hash`), `hwid.py` (`PC_ID`: 64-hex hash of the hardware **and** the short `OC-XXXX-XXXX-XXXX` display form), `gist.py` (the seller's secret **Gist** — the online licence database), `nettime.py` (HTTP `Date` so a clock rollback cannot revive an expired key), `secretbox.py` (DPAPI) | STABLE; verify half only — the private key lives in `admin_keymaker/private.pem` / `msguard_keys/private.pem` |
| `client_guard/` | What the shipped app actually gates on: `verifier.py` (`Guard.status()` / `.activate()`, prefix PC-ID matching, network-clock expiry), `store.py` (`state/guard.bin`), `monitor.py` (the 30-minute re-check), `pubkey.py` (the seller's **public** key + the Gist id/file) | STABLE; no token ships — a secret Gist only needs its id |
| `admin_keymaker/` | **Seller side**, never shipped: `KeyMaker.c` (+ `KeyMaker.exe`, built by `build_keymaker_c.bat`) — the native Win32 key maker that reads the ledger from the Gist, mints a key through `sign_cli.py`, rebinds/revokes/deletes and `PATCH`es the Gist back; `sign_cli.py` (the RSA signer, `generate revoke delete`), `private.pem` (never hand out), `licenses.json` (local cache of the Gist ledger), `keys.local.json` (the plain keys — never published) | `keys.local.json` must never be uploaded; the Gist only ever carries signed rows |
| `licence/` | **Legacy** activation (pre-`msguard`): `verifier.py` (`LicenceVerifier.status()` / `.activate()`, `days_left`), `store.py` (`state/licence.json`, local revoked cache), `device.py` (`d_<hex>` machine id), `crypto.py` (Ed25519 **verify only**), `remote.py` (the signed ledger fetch) | kept for old installs; `_licence_gate()` only falls back to it when the build has no `msguard` key |
| `keymaker/` | **Legacy seller side** (never shipped, absent from `dist/` and `build_protected/`): `cli.py` + `gui.py` over `store.py` (`clients.json`), `crypto.py` (signing, `ledger_entry()`), `gitops.py` (commit + push), `README.md` (the seller's manual) | superseded by `admin_keymaker/`; kept as reference |
| `updater.py` | **GitHub Releases updater** (`APP_VERSION`, `check_release_update`, `stage_update`, SHA-256 verification, safe ZIP extraction, PowerShell replacement) + the legacy commit check (`check_for_update`) and `git pull --ff-only` (`apply_update`) | stdlib only; fetch / download / launch / `terminate_process` injectable for tests; native `updater*.pyd` is required by the release audit |
| `setup_check.py` | First-run environment probes (WebView2 / Docker / engine / WAHA / internet), `state/setup_complete.json` marker, runtime health + `start_engine()`, WebView2 bootstrapper, `launch_engine_setup()` | stdlib only; every probe injectable; `installer/waha-setup.ps1` does the actual Docker/WAHA work |
| `installer/` | `OrderCart.iss` (Inno Setup) + `waha-setup.ps1` (Docker + WAHA setup, also launched by the in-app first-run wizard) | PS script is bundled by both specs |
| `tests/` | pytest, 1562 tests, fakes for everything | run after any change |
| `logs/`, `state/`, `assets/`, `review/`, `failed/` | runtime data dirs (created by `ensure_dirs`) | `logs/ordercart.log` is the file log |
| `review/` | Screenshots of chats that came out `TRUNC`/`FAILED` for manual fixing | "manual" source rows |
| `requirements.txt` | Pinned deps (openpyxl, reportlab 5.1.0, opencv, pywebview 6.2.1, pyinstaller 6.11.0, pytest 8.3.3) | **No OCR dependency** — the Lens client is in-tree; **no pandas** (openpyxl writes the Excel export) |
| `VERSION`, `make_build_info.py`, `build_info.json` | Installed version + the commit a build came from | `VERSION` mirrors `updater.APP_VERSION` (the single source of truth, synced by the build); `build_info.json` is generated, git-ignored |
| `make_icon.py`, `app.ico`, `ui/app.ico` | Generated multi-size Windows icons from `ui/logo.png` | `build.bat` regenerates them when missing; the PNG itself is rendered from `ui/logo.svg` by `tools/render_logo.py` |
| `.gitignore` | Keeps `config.yaml` (API key), runtime folders and WAHA sessions out of git | never commit `config.yaml` |

## 4. Hard Rules for the Agent

1. **Never break the resume contract** (§2). If you touch orchestrator/state
   interaction, re-check: write output → then mark processed.
2. **Stable modules**: `whatsapp/`, `extractor/`, `ocr/`, `output/`, `core/`
   are considered frozen backend. Only change them when the task is a genuine
   backend feature, and keep the full test suite green afterwards.
3. **Orchestrator drives everything through callbacks**:
   `log_callback(msg) -> None`, `progress_callback(ProcessResult, index, total)`,
   `control: RunControl` for pause/stop. The GUIs only *consume* these.
4. **Never call `evaluate_js` with unsanitised text** — always
   `json.dumps()` the message (see `_emit_log` in main_web.py) so quotes/
   newlines can't break the JS string literal. In JS, log text is inserted
   via `textContent`, never `innerHTML`.
5. **Style follows surrounding code**: full module docstrings, type hints,
   dataclass-ish result objects, defensive try/except with log fallbacks.
6. **Tests run with**: `py -3.12 -m pytest tests/ -q` (~3 min, fakes only).
7. **The device binding must stay in the published ledger, and the published
   ledger is the seller's secret Gist.** A licence is one key for **one PC**.
   `admin_keymaker/sign_cli.py` mints an `MSH-…` key with the short
   `OC-XXXX-XXXX-XXXX` PC-ID (or a full 64-hex hash), signs every row **and**
   the document with RSA-2048 (`msguard/rsa.py`, `msguard/ledger.py`), writes
   `licenses.json` beside `KeyMaker.exe` and `KeyMaker.c` `PATCH`es that file
   into the Gist (`msguard/gist.py`, file `gistfile1.txt`) as
   `{"files":{"gistfile1.txt":{"content":…}}}`.
   * `client_guard/verifier.py` verifies the **document** signature, then the
     **row**, then that the row's `pc_id` is a **prefix** of this machine's
     `PC_ID` (`msguard/hwid.py`, `expand_pc_id`) — the customer never sends the
     full 64-character hash, only the 12-hex display form.
   * The client carries **no token**: a secret Gist is read with its id alone.
     Never add a PAT to `client_guard/` or to a shipped build.
   * A `ledger_entry()`-style builder dropping `pc_id` silently re-opens "one
     key, every PC"; `sign_cli.py` and `ledger.LedgerRow.to_dict()` must keep
     the field in the **signed** payload.  Any change here keeps the lenient
     half too: an empty id, an old ledger without the field, a legacy 16-hex
     display id and a value the app could not have produced (`PC-1`) must never
     lock a paying customer out.
   * Expiry is also checked against the Gist answer's HTTP `Date`
     (`msguard/nettime.py`), because the customer controls the PC clock.
   * `keys.local.json` (the plain keys) stays beside the seller's exe and is
     **never** published; the Gist only ever carries `key_hash` + `key_hint`.
     `sign_cli.py` writes it next to `licenses.json` for the same reason.
   * A Gist the seller never published to carries GitHub's **seed document**
     (`{"updated_at": …, "licenses": []}`).  That is "nothing published yet",
     not a corrupt ledger: `client_guard.verifier._is_seed_document()` answers
     `not_listed` / "Key not published or not active on server", and
     `sign_cli._load_existing()` treats it as an empty ledger so the first
     **Git Push / Publish** can replace it.  A real ledger whose signature does
     not verify is still refused (`bad_ledger`) - only the seed shape is
     forgiven.  `tests/test_msguard_licensing.py` pins both halves.
   * **A revocation must bite, or the licence is worthless.**  `main_web`
     builds the strict verifier (`Guard(purge_on_refusal=True)`): a *final*
     refusal (`PURGE_CODES` = `revoked` / `expired` / `not_listed` /
     `not_active` / `wrong_device`) deletes `state/guard.bin` in
     `Guard._purge_record()` and answers `purged: True`, so neither a restart
     nor a later offline start can fall back to the cached row.  The
     recoverable answers (`offline`, `bad_document`, `bad_signature`, `stale`,
     `clock_rollback`, `tampered`) **never** purge — an outage or a forged list
     must not wipe a paying customer's activation.
   * Both gates are **live**: `Api.guard_startup_check()` (called from
     `main()`) and `Api.check_guard()` (the licence card's **Check again**)
     ask the seller's list now (`Guard.status(check_online=True)` /
     `Guard.refresh_online()`), never a cache, so a Revoke / Delete in
     `KeyMaker.exe` lands on the next start or the next click.
     `Api._guard_state()` adds `lock_reason` (`main_web._LOCK_REASON`) to a
     final refusal and the activation overlay prints it instead of a generic
     "not licensed"; a run that dies mid-flight is stopped by
     `Api._on_guard_change()`.
   * `KeyMaker.exe` **publishes by itself**: `on_revoke()` / `on_delete()`
     call `auto_publish()` after the local `licenses.json` write, which
     `read_local_ledger()`s and `gist_write_text()`es the ledger, so the
     customer's next check refuses without the seller pressing
     **Git Push / Publish**.  A missing token only turns the status line amber
     (press Git Push); any other HTTP failure is red, and the local file is
     still correct.

## 5. The UI (PyWebview — one dark theme, one blue accent)

> The look is **all dark**: near-black page, slightly lifted panels, soft
> off-white text (`#E7EAF0`, never pure white) and a single blue accent that
> carries the actions (Run, progress, active nav, links). Bright fills are
> reserved for status only (green / amber / red at ~14% tint). Do not
> "restore" the cream page, the white cards or the old pastel KPI blocks —
> large white areas were removed on purpose because they were hard on the eyes.

- One native window, one page: `ui/index.html` + app.js + style.css.
  The shell is a rounded card on a near-black page with **one left column**:
  a 240 px **workspace nav column** (`.nav-panel`) — quick filters, the
  accounts a run will visit and the diagnostics, drawn like the
  CRM reference sidebar in dark: an **identity card** on top that carries the
  full animated mark (the 240 × 262 scene — floor shadow, float, drifting
  swells, cloud squish, blink, brow raise, pupils following the cursor) and
  "OrderCart / WhatsApp orders · v<N>", small
  **uppercase section headers** (Orders / Collecting from / Reports) with one
  **flat icon row** per destination (no expandable tree, no icon rail —
  that was removed), count chips on the rows that carry one, and the
  blue-tint row marking the current view (`.wp-*` in style.css, wired in
  app.js by `wpInitTrees()` / `renderNavAccounts()`; account rows click
  through to Settings). The panel
  is navigation only: every leaf opens a
  view or an action that already exists — the workspace nav is the sole
  navigation at every window width. A header carries the page title plus the
  **Collecting from** account pill; every view shares it
  (`switchView` → `setPageHeading`).
- **WhatsApp manager (header pill).** The pill (`#accounts-strip` →
  `#btn-accounts-strip`) is a button, not a label: it opens `#wa-panel`, a
  fixed popover (placed from the pill's rect, so no card can clip it) that is
  the dashboard's live account manager. Each row shows the real status
  (`WORKING` / `SCAN_QR_CODE` / …), the WhatsApp name/phone, the address-book
  sync (`contacts_syncing` → amber "Contacts syncing…", else
  "N contacts synced"), a QR button while the phone is not linked, and
  **Use** — which ticks that account, unticks every other one and saves
  through `save_whatsapp_accounts` (the same bridge Settings uses), then
  reloads the summary. The panel is the **only** auto-refreshing account view:
  `WA_PANEL_POLL_MS` (8 s) runs only while it is open, so Settings → WhatsApp
  stays manual. It closes on outside click, Escape, a nav click, and after a
  switch / QR open; **Manage all →** opens the Settings pane. `Change` still
  jumps straight to Settings. All rows come from `renderWaPanel()` inside
  `renderAccountSummary()`, so the pill, the nav leaves, the panel and
  Settings can never disagree. `tests/test_multi_account.py` pins the strip
  ids and the shared painters.
- **WhatsApp card (Dashboard, right column).** The same live data also sits in
  a card **above Latest orders** (`#wa-dash-list` / `#wa-dash-state` /
  `#wa-dash-hint`): one compact row per account (status dot, label, address-book
  sync, status pill, QR while unlinked, **Use**), a `N/M linked` chip, a
  refresh button, and **Manage accounts →**. Its quiet line is normally the
  "Collecting from …" summary and briefly becomes the switch result
  (`showWaHint` restores it). `renderWaDashCard()` is called from
  `renderAccountSummary()` next to `renderWaPanel()`, so both surfaces agree.
  Because the right column used to be sized for exactly **Now scanning +
  Latest orders**, `.dash-side` now scrolls and the card's chevron
  (`#btn-wa-dash-toggle`, remembered in `ordercart.wa.card.collapsed`) folds
  the list away on a short window — nothing was removed. `setWaDashCollapsed`
  runs once in `wireEvents` to restore the saved state.
- **Window, DPI and type scale.** `main_web._enable_dpi_awareness()` runs
  *before* `create_window` (otherwise WinForms builds the window at 96-dpi
  coordinates while WebView2 renders at the monitor scale — on a 125 % display
  the page then looks 25 % too wide and every label too small).
  `_default_window_size()` asks for up to **1440 × 900** logical px and shrinks
  to ~90 % of the work area on a smaller desktop; `min_size` is 1060 × 640.
  When the native window is shown, `_style_native_window()` asks DWM for rounded
  corners and sets the title bar, border and caption text to the app's dark
  palette (unsupported DWM attributes are ignored on older Windows).
  The CSS is written for ~1080 CSS px of content next to the two columns and
  its type scale is **15 px base / 13.5 px rows / 11–12 px labels** with 40 px
  controls — do not drop it back to 13 px, it was too small to read on a
  125 % screen.
- Dashboard = bento row (Total processed · Order IDs · Needs review, the last
  one a black card) → the run card (range, Dry run, Reprocess, Run/Pause/Stop,
  with the progress bar *inside* it) → a two-column grid: the live terminal on
  the left, "Now scanning" and "Latest orders" on the right.
  `noteCurrentChat()` parses the `<internal id>: …` log prefix to fill the
  Now-scanning card; `renderRecentOrders()` mirrors the last rows of the order
  file and opens the Orders view filtered to that chat.
- **Boot splash**: the **animated mark** (`.boot-logo`, the full artwork from
  `ui/logo.svg` inlined in `ui/index.html`) floats over the whole window until
  the bridge connects — the swells drift (`logo-drift`), the cloud squishes
  (`logo-squish`), the sparkles twinkle (`logo-twinkle`), the brows lift
  (`logo-brow`), the cloud eyelids blink (`logo-blink`, a `scaleY` flap that is
  closed away at rest), the floor shadow breathes (`logo-shadow`) and the whole
  mark floats (`logo-float`). The pupils are the one thing CSS does not drive:
  `initBrandEyes()` in `app.js` leans them towards the cursor for **both**
  copies of the mark (the nav mark and the splash), bounded by the white of the
  eye. There is no clip to decode and no autoplay to be refused, so a broken
  media stack can never hold the UI back. `pywebviewReady()` →
  `hideBootSplash()`: it waits `BOOT_SPLASH_MIN_MS` (1.1 s) so a fast start does
  not flash it, fades out (`.boot-done`) and then removes itself from the DOM; a
  `BOOT_SPLASH_MAX_MS` (6 s) cap reveals the UI even when the bridge never
  connects. The mark deliberately **ignores** `prefers-reduced-motion` on
  Windows, because Windows ships with animation effects off on many PCs and
  Chromium then reports `reduce` — that used to freeze the logo and the pupils
  (`initBrandEyes()` is pointer-driven and stays on regardless). Only the quiet
  splash text pulse stands down. Everything lives inside `ui/`, which
  `OrderCart.spec` bundles with `datas=[('ui', 'ui')]`.
- **First-run setup wizard** (`setup_check.py`): a portable ZIP has to be
  usable on a fresh PC, so the app checks the pieces it needs and offers to
  install them **once**. Three layers, in order:
  1. **Before the window exists** `main()` calls
     `setup_check.webview2_installed()`; when the runtime is absent a native
     `MessageBoxW` (the HTML UI cannot be drawn yet) asks to install it,
     `install_webview2()` downloads Microsoft's Evergreen bootstrapper and
     runs it silently. Still missing → `show_webview2_error()` and exit.
  2. **First start only** — two persistent records say "the wizard was
     handled": `state/setup_complete.json` (written by `mark_setup_done`) and
     `setup.first_time_setup_completed` in `config.yaml` (so a deleted
     `state/` folder cannot bring it back). `is_first_run(root, config)` reads
     both, and the UI keeps the same flag in `localStorage`
     (`ordercart.firstTimeSetupCompleted`) so a normal start answers without
     probing anything. On the first start the UI opens the global
     `#setup-overlay` (outside `.app`, so a
     hidden view can never hide it) with the checklist from
     `environment_status()`: for the shipped **neonize** transport that is
     WebView2, the bundled neonize package and internet (Google Lens OCR is a
     cloud call, nothing is installed locally). The legacy WAHA fallback keeps
     its Docker / engine / container probes. Buttons: **Install everything**
     (hidden for neonize — there is nothing to install) →
     `Api.run_setup_install()` → `installer/waha-setup.ps1 -AppDir <root>
     -InstallDocker -Interactive` for the legacy transport; **Check again**
     re-probes; **Skip for now** and the **X** both record the flag (so the
     next launch goes straight to the dashboard); once every required check is
     green the overlay closes itself and the flag is recorded. An offline
     transport is therefore *not* a reason to show the wizard again — that is
     the header's `WhatsApp not linked` badge
     (`Api.get_runtime_health` / `setup_check.runtime_health`) with
     **Start Engine** (legacy WAHA only) and **Reconnect**. Settings →
     **Run setup check** reopens the wizard on demand without touching the
     flag; the offline path never raises the red banner and never prints the
     raw `WinError 10061`.
  3. **Bundled script** — `installer/waha-setup.ps1` ships in both specs
     (`datas=[..., ('installer/waha-setup.ps1', 'installer')]`) and
     `tools/obfuscate_code.py` copies it into `build_protected/`;
     `setup_script_path()` looks in `_MEIPASS/installer/`, then
     `<root>/installer/`. Every probe is injectable and bounded by short
     timeouts (Docker 6–10 s, WAHA 3 s, internet 2.5 s) so the wizard can
     never freeze the UI. `tests/test_first_run_setup.py` pins all of it.
- Bridge: `window.pywebview.api` → `Api` in `main_web.py`
  (start_extraction, pause, stop, get_orders, apply_correction,
  apply_order_edit, delete_order, delete_orders, delete_orders_by_date,
  export_orders, export_selected_orders,
  export_orders_as, get_whatsapp_accounts, add_whatsapp_account,
  delete_whatsapp_account, save_whatsapp_accounts, get_account_qr,
  get_failed_info, open_failed_folder,
  get/save_settings, open_logs_folder, test_image, select_image,
  get_image_data_url, check_release_updates, start_release_update, open_releases,
  check_updates, apply_update, open_repo,
  get_setup_status, run_setup_install, mark_setup_done, open_download_page,
  get_runtime_health, start_engine).
- Push channel: every runtime event is pushed Python → JS via
  `window.evaluate_js(f"appendLog(...)")`, `updateStats(t,s,f)`,
  `updateProgress(index,total)`, `setRunning(running, paused)`,
  `setUpdateInfo(payload)`, `updateDownloadStarted()`,
  `updateDownloadProgress(received,total)`, `updateDownloadFailed(msg)`,
  `updateApplying()` and `loadOrders()`.
- **Online updates = GitHub Releases (the shipped portable build)**.
  `updater.APP_VERSION` is the single source of truth (mirrored into
  `VERSION`); `updater.check_release_update()` asks the public, binary-only
  `Annku-z00/OrderCart-Updates` repository for `releases/latest` with a
  5-second timeout and `User-Agent: OrderCart-Updater`, then compares
  `tag_name` as SemVer. `Api.check_release_updates(manual)` runs it in a
  background thread (one request shared by the window's `loaded` event and
  the page's startup call, cached for an hour, `check_on_start` honoured) and
  pushes `setUpdateInfo(...)`. The UI opens the global `#update-overlay`
  modal (version, notes, size, progress bar) and mirrors the same state in
  Settings → **App updates**. Text is inserted with `textContent`, never
  `innerHTML`.
  `Api.start_release_update()` refuses while a run is active, downloads the
  `OrderCart_Portable_v*.zip` + `SHA256SUMS.txt` into `_update_tmp/`,
  verifies the SHA-256 **before** touching the install, unwraps the single
  `OrderCart_Portable/` root, starts `_update_tmp/apply_update.ps1` detached
  (`DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP`) and calls
  `updater.terminate_process()` (`os._exit(0)`). The PowerShell script waits
  for the PID to exit, removes only app-owned entries (`OrderCart.exe`,
  `_internal`, `OrderCart.exe.config`, `app.ico`, `config.example.yaml`,
  `README-PORTABLE.txt`, `VERSION`, `build_info.json`) plus whatever the new
  payload ships, copies the new binaries, relaunches, and deletes
  `_update_tmp/`. `config.yaml`, `state/`, `assets/` (incl. `.ocr_cache`),
  `exports/`, `logs/`, `review/`, `failed/`, `*.db` / `*.sqlite*`, licence
  files and unknown customer files (`orders.csv`, a custom Notepad list) are
  never moved or overwritten. A hash mismatch / bad ZIP deletes the staging
  folder and reports `updateDownloadFailed(...)`; the install is untouched.
  Only HTTPS GitHub hosts are accepted, archive paths reject absolute paths,
  drive letters, `..` and symlinks, and the archive is size-capped.
  A source checkout (`.git`) gets `can_update: false` and the legacy
  `Api.check_updates()` / `Api.apply_update()` (`git pull --ff-only`) path
  stays for developers. Config: `update.enabled / check_on_start` (the
  legacy `repo` / `branch` keys remain for source runs).
- Views: Dashboard (KPI cards, the **Collecting from** strip naming every
  ticked WhatsApp account **the server still lists** with its live status, run
  progress bar, range +
  **dry-run** + **reprocess** + RUN controls, Live Terminal), Orders (matte
  table + search + "Needs review" filter + order counter + badges + inline
  Order-ID correction + live refresh + **Excel / Notepad format picker +
  Export** + Labels shortcut + Failed folder + Delete),
  **Labels** (a dedicated view: printable-order picker + search + select all +
  seller details + Generate PDF), Logs (full terminal), Settings
  (a **sectioned sub-nav** — WhatsApp, Processing, App updates, Setup and
  Licence — over one content column; the WhatsApp pane carries the live account
  manager, built-in transport card and QR help, Processing carries collect mode +
  chats / screenshots at once, and the rest mirror the update cards, setup
  check and licence activation),
  Test Image (single-screenshot OCR preview).  The Orders table is rendered
  **by internal id, highest first** (`sortOrdersForTable()` in `ui/app.js`):
  `Api.get_orders()` answers newest-scanned first for the Dashboard's
  "Latest orders" card, but a 4-worker run writes rows in completion order
  (`1950, 1948, 1945, 1949…`) and the table looked shuffled.  Id order is
  also chronological and a reprocessed old chat keeps its place; a
  multi-order chat's rows share the id and keep their file order (stable
  sort).  `tests/test_orders_table_order.py` pins it.
- **Settings = five sections behind one left sub-nav.** `#acct-tabs` is a
  vertical `tablist` with *WhatsApp* / *Processing* / *App updates* / *Setup* /
  *Licence*; each tab controls one sibling pane in `#view-settings`
  (`#acct-pane-accounts`, `#acct-pane-processing`, `#acct-pane-updates`,
  `#acct-pane-setup`, `#acct-pane-licence`). `switchAccountTab(name)` keeps
  `SETTINGS_SECTIONS` (`accounts`, `processing`, `updates`, `setup`,
  `licence`), flips `.is-active` + `aria-selected` + roving `tabIndex` on the
  tabs, `.hidden` + `aria-hidden` on the panes and resets `#view-settings`
  scroll. `wireAccountTabs()` binds clicks plus Arrow keys / Home / End. The
  original ids stay: `#acct-pane-accounts` and `#acct-pane-licence` are still
  **siblings** (never nest a pane), and the licence card keeps every
  `lic-set-*` / `btn-licence-*` / `licence-msg` id, so `renderLicence()` needed
  no change. The **Manage accounts** workspace row, the account leaves and the
  Dashboard account strip all switch to the WhatsApp pane. The row still
  carries `#wp-licence-chip` (`Licence` / `Activate`, amber `.is-warn` while
  this PC is not licensed, tooltip + click → the Licence pane), and
  `renderLicence()` calls `switchAccountTab("licence")` on an untrusted
  verdict. **Save accounts** (`btn-save-accounts`) persists the tick boxes;
  Processing has its own Save button (`btn-save-processing`), which shares
  `onSaveSettings(msgId)` and re-writes the loaded WhatsApp values so the
  neonize-only UI never needs API URL / key / session fields.
- **WhatsApp pane**: a hero summary (`renderWhatsAppSummary()`) plus the live
  account manager, a **Built-in WhatsApp** transport card and a "link a phone"
  help card. Every account is a neonize session; its row shows the live status
  (`WORKING` / `STARTED` / `SCAN_QR_CODE` / …), the WhatsApp name/phone and a
  status pill. `accountIsLinked()` treats `WORKING` and `STARTED` as linked: a
  linked row shows a green **Linked** badge and **no QR button**, and
  `showAccountQr()` refuses to open one. After a QR link the image is removed
  immediately, the overlay closes after 1.2 s, the account list + summary
  refresh, and `qrLinkedAccounts` keeps the name linked for
  `QR_LINKED_GRACE_MS` (5 min) so a slow status refresh cannot bring the QR
  back. While waiting, `refreshAccountQr()` polls every 2 s only for QR
  rotation; neonize's `ConnectedEv` / `PairStatus(SUCCESS)` also pushes
  `onWhatsAppLinked(name)` so the modal closes on the event. A real transport /
  backend exception is shown in the modal (`No QR code: RuntimeError: …`),
  never `unknown error`. Every account gets its own paired-device database
  (`state/neonize/<name>.db`), so `gg` and `hello` never share a SQLite lock.
  **Add** saves any dirty tick boxes first, validates the session name, creates
  the session and auto-opens its QR; **Remove** asks for confirmation and calls
  `delete_whatsapp_account`. The hero **Refresh status** button is the only
  manual refresh (two-second spinner, then `✓ Updated` for two seconds); there
  is no card pill or background account-list timer. The pane also has **Open
  logs**, plus the transport description in `#wa-provider-name` /
  `#wa-provider-note`. The old API URL / key / session fields and
  **Auto-detect** are gone: neonize is in-process.
- **Export** (Orders): one format picker (**Excel / Notepad**) and one
  **Export** button. **Excel** writes the whole list to a real `.xlsx`
  (openpyxl — pandas is not a dependency). **Notepad** writes **one positional
  list per selected date** (`<output folder>/exports/D-M-YYYY.txt`): line N
  carries internal chat N's single value (single order → the id, 2+ orders →
  the name, else the address) and every line above it or in a skipped gap is
  **completely empty** — the id itself is never written, so Notepad++'s gutter
  supplies it. Only the selected date's rows are read; a row from another date
  stays blank. With no date selected the Notepad export is refused (`select a
  date before exporting to Notepad++`) instead of dumping the whole table.
  `export_orders_as("txt")` is the same positional list, not a tab-separated
  table. The Orders toolbar is **live** while the view is open
  (`ORDERS_LIVE_MS`, 5 s): it re-reads `get_orders()` itself, skips while a row
  is being edited or ticked, and the **Live** pill's arrows spin on each read.
  There is no manual order-refresh button; the sidebar Reports group keeps only
  **Live log** and **Test image**.
- **Labels is under development** — the OCR + order-ID extraction pipeline
  must be finished first. The sidebar entry and the Orders shortcut stay
  visible but are disabled (`LABELS_UNDER_DEVELOPMENT = true` in `ui/app.js`,
  the dimmed `wp-row-dev` workspace row / the disabled `btn-labels` toolbar
  button in `ui/index.html`); the view/code is kept so
  the feature can be re-enabled without rebuilding it.
- **Labels** (its own sidebar view): a de-duplicated order picker (search,
  per-row checkboxes, **Select all ready**) on the left and the seller details
  on the right. It turns the ticked rows into a 4×6 inch PDF (one label per
  order, one page per copy) with a **Code128 barcode**, a Ship-To block (name,
  address, phone) and a Sold-By block. Seller details are saved in
  `config.yaml` under `labels` (the **Save** button, or automatically when a
  PDF is generated). A shipping label needs a **customer address**, so id-only
  rows from `extraction.collect: single` are disabled and skipped; the view's
  **Use name + address** button switches to `collect: all` (then tick
  **Reprocess** and run the chats again). PDFs land in
  `<output folder>/exports/` and open automatically; **Open exports** opens
  that folder. The Orders toolbar **Labels** button is just a shortcut to this
  view.
- The **Reprocess** toggle scans chats that were already done again — it is
  the switch that makes a new extraction rule apply to the chats that were
  processed before.  Without it the resume contract skips them.
- Settings persist on Save via `Api.save_settings` → `config.yaml`; the
  Dashboard sends `start_extraction(start_id, end_id, dry_run, reprocess)` and the
  worker replies through the push channel above.
- **Review workflow**: a row needs review when the run marked it
  `ambiguous`/`partial` (session-only flags on `Api._review_flags`, surfaced
  by `get_orders`) or when it persisted as `TRUNC:`/`FAILED`. The pencil in
  the Order-ID cell opens an inline editor; **Enter saves** →
  `Api.apply_correction(id, value)` → `output.corrections.apply_corrections`
  (frozen module — called, never modified) → INFO line
  `event=correction internal_id=%s old=%s new=%s source=ui` in
  `logs/ordercart.log` → the table re-renders from the returned rows.
  The editor is not Enter-only: it carries an always-visible green **✓** and a
  grey **✕** inside the cell (`startRowEdit` in `ui/app.js`), binds Enter /
  Escape **on the input itself** and re-focuses the input once the click that
  opened it has settled — in WebView2 that click can leave focus on the pencil
  button, and the document-level shortcut then never saw the keys the seller
  typed (the editor looked impossible to save).  A collapsed **multi-order**
  row (no order id, `MULTI:` notice) has **no pencil**: one pasted id cannot be
  pinned to one of several orders, and an unpinned correction rewrites *every*
  row of the chat (chat 2569: two orders became one id, the second row then
  vanished through `_collapse_repeated_rows`).  `Api.apply_correction` refuses
  that case too — it counts the distinct non-`TRUNC` digit ids in the **file**
  (`_read_output_rows`, because the table row no longer shows them), ignores a
  short id that is the prefix of a longer id (the crop rule), and answers
  `ok: false` / "chat 2569 holds 2 orders" when more than one remains.
  A stale `FAILED` row (the chat was extracted by a later reprocess) and
  identical rows from repeated reprocesses are filtered out of `get_orders`,
  so they never reach this filter, the "Needs review" counter or an export —
  the file itself is append-only and keeps them (see §2).
  An edit is not CSV-only: `state.db`'s `order_edits` table mirrors it
  (`pin_order_id` / `pin_status` → `new_order_id` / `new_name` /
  `new_address` / `new_status`), and `get_orders()` replays the override over
  the file row, so the value survives a restart **and** the next reprocess
  that restores the old scan (a newer scan timestamp still wins).  The row
  editor (`apply_order_edit`) writes the mirror **first** and answers
  `ok: false` when SQLite refuses it — a save that only reached the CSV would
  be undone by the next scan.  The id-only pencil (`apply_correction`) has
  already rewritten the CSV, so a mirror failure there keeps `ok: true` and
  adds `db_error` + `warning`, which the terminal prints.  Editing the same
  row twice collapses the chain to one row keeping the **original** pin
  (`A → B`, then `B → C` stores `A → C`), so an equal `updated_at` second can
  never replay the older edit.  Connections go through
  `Api._connect_order_db()` (explicit `busy_timeout=5000`, read-only URI for
  reads) because the run thread writes `processed` into the same file, and
  `_orders_lock` serialises the read-modify-write of the output file across
  concurrent bridge calls.
- **Delete order rows** (Orders toolbar, coral `btn-danger`): tick the rows
  with the checkbox in the first column (the header box ticks every *visible*
  row and a click anywhere on a row toggles its tick; J/K still move the
  cursor), then **Delete** — which asks **twice** in the same dialog (step 1
  lists what will go, step 2 is the point of no return). One ticked row goes
  through `Api.delete_order(internal_id, order_id, status)`, several through
  `Api.delete_orders([{internal_id, order_id, status}, …])` — one atomic
  rewrite for the whole selection. Either way `output.default_file` is
  rewritten without those rows (atomic `.tmp` + replace, CSV written field by
  field so a comma inside an address cannot shift a row; a plain `id,value`
  list is filtered line by line). The `order_id` pins one row of a multi-order
  chat. A row with **no** order id (`FAILED` / a name or address fallback) is
  pinned by its `status` instead — the UI sends it, so ticking the stale
  `FAILED` row of chat 1935 never removes the chat's extracted order id; only
  an empty id **and** an empty status mean "every row of that internal id".
  The delete is refused while a run is active, the master list keeps its line,
  and the resume state is left alone — tick **Reprocess** to scan the chat
  again. INFO line
  `event=order_deleted internal_id=%s order_id=%s rows=%d source=ui status=%s`
  (`event=orders_deleted rows=%d selected=%d …` for a bulk delete) in
  `logs/ordercart.log`.  The rows' `order_edits` overrides are cleared in the
  same pass (a failure is reported as `db_error` + `warning`, not hidden).
  **Delete by date** (`#btn-delete-date`, next to Delete) acts on the Orders
  **date filter** instead of the ticks: pick one or more concrete dates, press
  it, and the same two-step dialog names the days.
  `Api.delete_orders_by_date(dates, mode)` validates each `YYYY-MM-DD`,
  refuses while a run is active, matches the **day part only** exactly like
  the table (`timestamp[:10]`; `mode="last"` uses the state DB's last scan,
  `mode="order"` the row's own timestamp), and removes every matching row of
  a multi-order chat in one atomic rewrite plus their overrides.  A CSV that
  carries a UTF-8 BOM is read with `utf-8-sig` (the old plain `utf-8` read
  turned the first header into `\ufeffinternal_id`, so a delete silently
  matched nothing). INFO line
  `event=orders_deleted_by_date dates=… mode=last|order rows=%d source=ui`.
- The Orders table's tick column is one state with the amber
  `row-selected` highlight: a row ticked, clicked or reached with J/K looks
  the same, the toolbar shows an amber `N selected` pill, and a row hidden by
  a filter loses its tick so the delete can never hit what the seller cannot
  see.
- Keyboard in Orders: **J/K move rows, Enter saves, Esc cancels** — the only
  shortcuts (`tests/test_web_review.py` asserts the exact key set).
- **Dropdowns are custom widgets.** A native `<select>` popup does not open
  reliably inside the WebView2 shell (it takes focus and is dismissed at
  once), so `initCustomSelects()` in app.js wraps every `<select>` in a
  `.cs` container: a styled `.cs-trigger` button plus a `.cs-menu` of
  `.cs-item` rows. The native element stays in the DOM (hidden, `.cs-native`)
  as the **source of truth** — every `.value` read and `change` listener
  keeps working, and picking a row sets `selectedIndex` and dispatches a
  bubbling `change`. The menu is `position: fixed` (placed from the trigger's
  viewport rect, flips above near the bottom edge) so an `overflow: hidden`
  card can never clip it; it closes on outside click, Escape, scroll and
  resize, and a `MutationObserver` re-syncs the menu when the date filter is
  rebuilt. Never add a native `<select>` to a new view expecting a popup —
  the wrapper is automatic, but keep new keyboard handling on a local
  `key = e.key` variable so the Orders shortcut test (the exact `e.key ===`
  set) stays green.
- Theme palette (`ui/style.css` `:root`):
  page `#08090B`, shell `#0E1013`, rail `#14161A`, card `#191C22`,
  card-2 `#20242C`, input `#1B1E24`, text `#E7EAF0` / `#BDC4CE` / `#8A92A0`,
  hairlines `rgba(255,255,255,.095)`, the one accent blue `#3B82F6`
  (`--blue`, exposed as `--crimson*` for the old call sites), status tints
  `rgba(...)` at ~14 %, and the two recessed surfaces `#232833`
  ("Needs review" card) and `#0A0C0F` (terminal). `color-scheme: dark` is set
  so native checkboxes, selects and scrollbars render dark.
- **Cards reset their own text colour**: `.card`, `.full-list-panel`,
  `.confirm-panel` and `.qr-panel` set `color: var(--ink)` because the canvas
  outside them is light-on-dark. Anything new that is *not* inside a card and
  is meant to be readable on the canvas must use `--shell-ink` /
  `--shell-muted` (the header, the Orders toolbar and the Labels hero do).
- Status badge ↔ CSS class map lives in `ui/app.js` BADGE_CLASS
  (ok = green, trunc/partial = amber, failed/missing = red, name = violet,
  addr = blue, fallback `.badge-other`); every entry needs a `.badge-*` rule.
- If a bridge call errors, `callBridge()` in app.js logs it into the terminal
  and returns `undefined` — check the terminal first when the UI misbehaves.

## 6. Known Sharp Edges / Gotchas

* `evaluate_js` only awaits a Promise when a `callback` is passed — probes
  that call async JS directly must capture results another way (e.g.
  `pywebview.api.get_orders().then(r => window.__x = ...)` then read later).
* Anaconda Python 3.12 has a cp1252 console — printing `●` etc. from probes
  requires `PYTHONIOENCODING=utf-8`.
* `py -3.12 main_web.py` **cannot run inside the agent sandbox**: pythonnet
  opens its own process handle at start-up and gets `Access denied`. Launch it
  with an unsandboxed command. The same applies to screenshotting it, and a
  DPI-unaware screenshot tool sees a *virtualised* window (a 1440-px window
  reports 1072 and looks cropped) — call `SetProcessDPIAware()` in the capture
  script first.
* OCR is **Google Lens only**, and the client is **written in-tree**
  (`ocr/proto.py` + `ocr/lens.py`): a hand-rolled protobuf codec and one
  `POST` to `lensfrontend-pa.googleapis.com/v1/crupload`. There is no local
  model to bundle or warm up, no PaddleOCR/Tesseract code path anywhere — and
  no third-party OCR package in `requirements.txt` — but every OCR call needs
  internet. A Lens failure becomes an OCR failure (retryable `PARTIAL` state),
  never a silent fallback.
* The Lens request is a **protobuf** message; the field numbers live in
  `ocr/lens.py` next to the code that uses them. Changing the codec means
  changing `ocr/proto.py` — never reach for a generated `*_pb2.py` module.
* Long-running tests: none — don't assume a test needs the API running.
* Output file choice matters: the current `config.yaml` often points to
  `test_jeetu.txt` — the Orders table reads whatever `output.default_file`
  says, switching between `.csv` and `.txt` parsers automatically.
* **Labels need an address**: with `extraction.collect: single` the output
  rows carry only the order id, so the Labels view warns and skips every
  row. Switch to `collect: all` (the modal's **Use name + address** button
  does it), tick **Reprocess**, and rerun the chats; the label generator
  merges the old id-only row with the new complete row for the same order.
* Windows build: use `build.bat` (it runs `py -3.12`, adds Anaconda's
  `Library\bin` to PATH so libexpat/libffi/tcl DLLs resolve, and builds from
  `OrderCart.spec`).  The bundle contains `ui\` and `app.ico`; `config.yaml`
  is deliberately **not** bundled because it holds the WAHA API key.  Copy it
  next to `dist\OrderCart\OrderCart.exe` for a local test build.
* **`OrderCart.exe.config` must sit beside the exe.**  pywebview's WinForms
  backend pulls in pythonnet, which loads `Python.Runtime.dll` through the
  .NET Framework.  When the app folder is treated as an Internet/untrusted
  zone (a portable ZIP that was downloaded and extracted is), the framework
  refuses that load unless the config enables
  `<loadFromRemoteSources enabled="true"/>`, and it surfaces the refusal as a
  bare `RuntimeError: Failed to resolve Python.Runtime.Loader.Initialize` -
  the window never opens.  The file lives in the repo root;
  `build.bat` / `build_protected.bat` copy it next to the exe and
  `installer/OrderCart.iss` picks it up with the rest of `dist\OrderCart\`.
  It is only honoured from the exe's own folder, never from `_internal\`.
  `tests/test_exe_config.py` pins all of it.
* Everything on disk is append-only while a run is active: writers only
  ever add rows. The exceptions are `output/corrections.py`, which may
  rewrite rows - and only for IDs the user manually supplied - and
  `NotepadWriter(mode="fill")`, which rewrites the matching master-list line
  in place (that is the point of the fill layout).
* **A shipped build has no DevTools and no licence escape hatch.**
  `main_web._devtools_enabled()` returns False whenever `sys.frozen` is set,
  so F12 / Ctrl+Shift+I / the WebView2 right-click Inspect menu are absent
  (`ORDERCART_DEV=1` is honoured only from a source checkout).
  `_is_development_build()` likewise ignores `ORDERCART_DEV_MODE` in a frozen
  build - the old variable let a customer run unlicensed - and answers
  development only for a source run without `ORDERCART_RELEASE=1`.
* **Twelve `cv2\*.py` files in the portable bundle are required.** OpenCV's
  loader rewrites `sys.path`, which is incompatible with PyInstaller's
  FrozenImporter, so `_pyinstaller_hooks_contrib/stdhooks/hook-cv2.py` sets
  `module_collection_mode = 'py'`. They are dependency code, not application
  source; `tools/build_portable.py` audits first-party paths only and reports
  them as "dependency .py files kept". Deleting them breaks `import cv2`
  (the OCR pre-processing path) - do not "clean" them.

## 7. Open Improvement Ideas (roadmap suggestions)

UI (PyWebview side, safely modifiable):
1. **Progress bar** in the Dashboard (python already sends index/total — the
   old tkinter GUI had one; the web UI dropped it).
2. **Review/corrections window** — the old tkinter GUI could paste correct
   order IDs for TRUNC/FAILED rows and call `output.corrections.apply_corrections`;
   ports nicely to an Orders-view "Needs review" filter + inline edit.
3. **Export/Open buttons** for review folder and failed folder (Api already
   has open_logs_folder as a template).
4. **Pause/Resume buttons in the UI** already exist — wire a keyboard
   shortcut and a "stopped/done" toast.
5. Config editor for OCR knobs — **partly done**: Settings now has
   **Chats scanned at once** / **Screenshots OCR'd at once**
   (`processing.chat_workers` / `processing.ocr_workers`, 1–8).  The remaining
   OCR knobs (lens_timeout, lens_retries, upscale_factor, delay) are still
   config.yaml-only.
6. ~~A "reprocess done?" checkbox~~ — **done**: the Dashboard has a
   Reprocess toggle next to Dry Run (`start_extraction(..., reprocess)`).

Backend ideas (need care, tests mandatory):
7. **Dry-run smoke test command** (`opencode run`-style CLI without GUI).
8. Rate limiting adaptive backoff on repeated 429 (client has some already).
9. Multi-session parallel extraction (one thread per WhatsApp session) —
   big change, needs RunControl redesign.
10. Incremental CSV read for the Orders view (currently full-file parse; fine
    up to tens of thousands of rows — cap it at ~5k rows then paginate).
11. ~~Parallel extraction~~ — **done**: `processing.ocr_workers` (pictures of
    one chat) and `processing.chat_workers` (chats at once, sharing the same
    Lens budget). See §2.

## 8. Acceptance checks the agent should run after changes

```bash
py -3.12 -m pytest tests/ -q          # must be 1562 passed
py -3.12 -m py_compile main_web.py updater.py tools/build_portable.py
npx --yes pyright@latest              # 0 errors (pyrightconfig.json, needs network)
node --check ui/app.js                # if node available
py -3.12 main_web.py                  # window opens, bridge connects
                                      # ("● Python engine connected" in terminal)
.\build.bat                           # optional full packaging check
.\build_portable.ps1                  # legacy portable release (~7 min)
                                      # -> dist\OrderCart_Portable\,
                                      #    dist\OrderCart_Portable_v<version>.zip
py -3.12 main_web.py --self-test      # the shipped start-up path, headless
.\build_pipeline\build.ps1            # the customer release (~15 min)
                                      # -> dist\OrderCart\,
                                      #    dist\OrderCart_v<version>_Win64.zip,
                                      #    dist\OrderCart_Portable_v<version>.zip
                                      #    (the same payload under the legacy
                                      #     root: installs before 2.3.0 only
                                      #     accept this asset name),
                                      #    dist\SHA256SUMS.txt
                                      # non-zero exit = audit/verification failed
```

The seller's key maker is a native build and must compile warning-free.  Close
any running `KeyMaker.exe` first - Windows refuses to relink a running binary
(`Permission denied`), which looks like a compile error:

```bash
gcc -fsyntax-only -Wall -Wextra -std=gnu99 admin_keymaker/KeyMaker.c
build_keymaker_c.bat                  # relink admin_keymaker\KeyMaker.exe
```

Its first run writes the Gist id (`a80ca055e78d08bac743be575472aa5b`) into the
title bar; a Gist holding only the seed document (`{"updated_at":…,
"licenses":[]}`) is *not* an error - the seller presses **Git Push / Publish**
once to publish the first real ledger.

Start-up stays lazy: importing `main_web` must not load `requests`, `pandas`,
`cv2` or `reportlab` (see `tests/test_startup_lazy_imports.py`).  Heavy work
belongs inside the worker thread or the export handler, never at module level.

## 9. Release pipeline (`build_pipeline/`)

`.\build_pipeline\build.ps1` builds the **customer download** in one command
(preflight -> protection -> native -> PyInstaller -> assembly -> audit ->
archive -> verification):

| Path | What it is |
|---|---|
| `dist\OrderCart\` | the plug-and-play folder: `OrderCart.exe`, `OrderCart.exe.config`, `README.txt`, `asset_manifest.json`, `_internal\` |
| `dist\OrderCart_v<version>_Win64.zip` | max-deflate archive, one `OrderCart\` root folder |
| `dist\OrderCart_Portable_v<version>.zip` | the same payload under the legacy `OrderCart_Portable\` root - **installs before 2.3.0 only accept this asset name**, so it is always written (`--no-legacy-zip` skips it) and `tools\publish_release.ps1` uploads it beside the current name |
| `dist\SHA256SUMS.txt` | `<sha256>  <zip>` per archive - the format `updater.stage_update` verifies |
| `build\verify_extract\` | the ZIP, extracted and smoke-tested |
| `build\release\build_release_report.json` | version, native units, JS pass, verification verdict |

* **The driver reuses the proven stages** - `tools/build_portable.py`
  (`protection_pass`, `native_compile`, `bytecode_pass`,
  `write_import_manifest`, `pyinstaller_build`) and
  `OrderCart_protected.spec` - only the layout/name/assembly/verification are
  new.  `build_pipeline/README.md` is the operator manual.
* **`--onefile` is never used.**  A one-file exe unpacks to `%TEMP%` on every
  start (slow start, Defender false positives).  UPX stays off.
* **Front end**: `javascript-obfuscator` (control-flow flattening, string array
  with RC4, self-defending, dead-code injection, console removed) runs over
  `build_protected/ui/*.js` with `--rename-globals false`; the build then
  asserts every name Python pushes through `evaluate_js`
  (`BRIDGE_GLOBALS` in `build_release.py`) still exists and `node --check`
  passes, otherwise the minified file is kept and the report says so.  CSS/HTML
  comments are stripped.  Never add a push name to `main_web` without adding it
  to `BRIDGE_GLOBALS` - `tests/test_build_pipeline.py` parses `main_web.py` and
  fails when the two drift.
* **Native code**: every first-party unit (licence, guard, hwid, ocr,
  extractor, orchestrator ...) is a Nuitka `.pyd`; no `.py`/`.pyc` of ours
  ships.  The audit fails if a native unit is missing (a silent bytecode
  fallback is a leak).  `--skip-native` exists for debugging only.
* **`optimize=0`, never `--optimize 2`.**  This is a deliberate deviation from
  the generic "strip docstrings with -OO" advice: `-OO` also strips
  *third-party* docstrings, and `pycparser` builds its C grammar from the
  docstrings of its `p_*` methods, so pythonnet/clr_loader (pywebview's
  Windows backend) dies with `YaccError`.  The docstrings, asserts, type hints
  and debug logs of **our** code are removed by the AST obfuscator instead.
* **PyArmor is not used**: the installed 9.3 is the *trial* build, has no
  console entry point and refuses the app with `ERROR out of license`
  (`main_web.py` is 238 KB).  Nuitka's native units already satisfy the
  "no readable Python for the licence core" requirement.
* **Portable paths** (`app_paths.py`): a frozen build writes everything into
  `data\` next to `OrderCart.exe` (`config.yaml`, `orders.csv`, `logs\`,
  `state\`, `assets\`, `review\`, `failed\`, `exports\`), falls back to
  `%LOCALAPPDATA%\OrderCart\data` when that folder cannot be written, and
  honours `ORDERCART_DATA_DIR`.  A source checkout is unchanged (the project
  folder *is* the data folder).  `main()` calls
  `app_paths.migrate_legacy_layout()` once, so a copy that kept `logs\`,
  `state\`, `assets\`, `orders.csv` and `config.yaml` beside the exe keeps its
  resume history and settings.  `VERSION` / `build_info.json` stay beside the
  exe (they describe the build, not the user), and `data\` is never touched by
  the updater.
* **Runtime integrity** (`integrity.py`): the build writes
  `asset_manifest.json` (SHA-256 of `_internal/ui\*`, `README.txt`, `VERSION`,
  `build_info.json`, `config.example.yaml`, `OrderCart.exe.config`, plus the
  guard/licence `.pyd` files).  `main()` runs `integrity.preflight()`:
  `sys.gettrace()` / `IsDebuggerPresent` / `CheckRemoteDebuggerPresent` stop a
  shipped build, and a changed **critical** file (guard/licence) stops it too;
  a changed UI file is only logged, because an antivirus that rewrites a byte
  must not brick an order run.  A missing manifest (source run, legacy copy) is
  skipped.  Support escapes: `ORDERCART_ALLOW_DEBUGGER=1`,
  `ORDERCART_SKIP_INTEGRITY=1`.
* **`OrderCart.exe --self-test[=<path>]`** (`main_web.run_self_test`) exercises
  the real start-up path headlessly - data folder, subfolders, config, resume
  DB, bundled UI, licence core, manifest - writes a JSON report and answers
  0/1.  The pipeline runs it **from the extracted ZIP**; that is the
  post-build verification.  A windowed exe has no `sys.stdout`, hence the JSON
  file.
* **GUI smoke test**: after the self-test the pipeline opens the extracted exe
  and waits for `data\logs\ordercart.log` to carry `OrderCart web started`.  It
  is skipped (with a loud line) when an `OrderCart.exe` is already running -
  that copy owns the WhatsApp session - and `--no-gui-verify` disables it.
* **Updater compatibility**: `_release_asset()` accepts both
  `OrderCart_Portable_v*.zip` and `OrderCart_v*_Win64.zip`, and
  `extract_portable_zip()` unwraps whichever single root folder the archive
  carries, so a 2.3.0 install can update itself with the new ZIP.  The other
  direction is why **both archives ship**: an install older than 2.3.0 only
  looks for `OrderCart_Portable_v*.zip` and otherwise shows
  *"The release has no OrderCart_Portable_v*.zip asset."* with a dead Update
  button.  The pipeline therefore writes
  `dist\OrderCart_Portable_v<version>.zip` (same files, `OrderCart_Portable\`
  root) and `tools\publish_release.ps1` uploads it beside the current name;
  `dist\SHA256SUMS.txt` carries one line per archive because the updater looks
  the checksum up **by asset name**.
  `README.txt` / `asset_manifest.json` are in `APP_OWNED_NAMES`; `data\` never
  is.
* **Tests**: `tests/test_app_paths.py` (frozen vs source, read-only fallback,
  override, migration), `tests/test_integrity.py` (manifest round trip,
  critical vs warning, debugger, escapes), `tests/test_build_pipeline.py`
  (no `--onefile`, `upx=False`, `optimize=0`, archive name, obfuscator flags,
  bridge globals, README steps, `--self-test`).

## STRICT CONFIDENTIALITY & ZERO-LEAK POLICY (MANDATORY)

You are operating on a proprietary, closed-source commercial codebase. You MUST obey these rules at all times without exception:

### 1. Keep All Agent Instruction Files in Sync
- Whenever any rule, convention, build gate, or security requirement is added or updated, write that change into **all** main agent instruction files (`AGENTS.md`, `CLAUDE.md`, `.cursorrules`, and any other agent instruction files in the repo) so every agent remembers the exact same rules. Never leave one instruction file out of date.

### 2. Never Leak Proprietary Code, Secrets, or Architecture
- **No external exposure:** Never include proprietary source code, extraction rules, regex patterns, API endpoints, internal protocols, licensing logic, private keys, tokens, or business workflows in public outputs, commit messages, PR descriptions, issue templates, release notes, logs, or external API calls.
- **No secret printing or hardcoding:** Never read, echo, log, commit, or write private keys (`*.pem`, `*.key`), credentials (`config.yaml`, `keys.local.json`, `clients.json`, `.env`, API keys, tokens), or machine-specific secrets into source files, build artifacts, or public repositories.
- **Redact before sharing:** When generating examples, bug reports, documentation, or external queries, replace all internal names, endpoints, keys, regexes, and business logic with generic dummy placeholders (`example.com`, `<REDACTED>`, `sample_pattern`).

### 3. Repository & Build Hygiene (Zero-Trust Checks)
- **Public vs. Private boundary:** Never push source code, internal tools, configs, or debug symbols to public repositories (`OrderCart-Updates` or any public remote). Public remotes may ONLY receive sanitized, audited release binaries and signed manifests.
- **Git history protection:** Before any `git add`, `git commit`, or `git push`, verify that no secrets, `.bak` files, local state DBs, or uncompiled source files are staged or reachable in commit history. If a secret or source file is ever committed to a public branch, stop immediately and alert the user—never assume a follow-up delete commit removes it.
- **Fail-closed releases:** Never bypass build audits, obfuscation checks, or compilation gates. If obfuscation, Nuitka compilation, or security verification fails, abort the build immediately—never fall back to shipping plaintext source or raw bytecode.

### 4. Runtime & Logging Safety
- Never write sensitive user data, license keys, tokens, stack traces with internal file paths, or proprietary logic into client-visible logs, error popups, or telemetry.

## MANDATORY PROTECTION GATE (NO PUBLISH WITHOUT IT)

No agent may publish, package, zip, tag, or ship a release of this project unless ALL of the following are true. If any check fails, the release is ABORTED — never worked around, never bypassed, never "fixed later":

1. **Signed update manifest:** the release ZIP must ship with `release_manifest.json` + `release_manifest.json.sig`, signed with the seller's offline RSA key (`admin_keymaker/private.pem` via `msguard/rsa.py`). Unsigned or self-signed manifests are rejected by the client updater and must never be produced.
2. **Signed asset manifest:** `asset_manifest.json` + `asset_manifest.json.sig` must exist at the app root and inside `_internal/`, signed with the same key. The runtime (`integrity.preflight`) refuses a shipped build with a missing or unsigned manifest.
3. **Full native compilation:** every first-party unit must be a Nuitka `.pyd`. Bytecode fallback is forbidden in any release build (`--skip-native` is a debug-only escape and its output must never be published).
4. **Fail-closed audits:** the build audit must pass with zero problems. Audit failure deletes the artifacts and aborts. Never publish over a failed audit.
5. **Obfuscation gate:** the shipped `ui/app.js` must carry obfuscation markers; an obfuscator parse failure aborts the build (fail-closed), it never ships plaintext source.
6. **Zero secrets in the payload:** no `config.yaml`, `keys.local.json`, `clients.json`, `git.json`, `config.dat`, `*.pem`, `*.key`, `.git`, `tests/`, `logs/`, `state/`, or runtime DBs in any published artifact.

Any agent asked to "just publish it" with a failing gate must refuse and report which gate failed.
