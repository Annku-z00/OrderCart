# auto_reply/ — the WhatsApp auto-reply brain

> **Read this file before changing anything in this package.**  It exists so a
> future AI agent does not "helpfully" rewrite the business rules and start
> messaging the wrong people.

## 1. What it is

The linked WhatsApp number is **dedicated to this business**.  When a customer
messages it, the bot replies with one of two fixed templates:

| Situation | Reply |
|---|---|
| Customer sends photos but **no order-ID screenshot** | "Please send the Meesho Order ID screenshot — like this 👇" (+ example image) |
| Customer **does** send an order-ID screenshot | the id the OCR read, as its own message, then "Order confirmed ✅ Thank you!" — **only once the frame photo is in** |

A confirmation needs **both halves of the order**: the id the screenshot shows
**and** the product / frame photo the customer sends.  An id on its own is held
silently until that photo arrives; a photo with no id gets the ask.  The bot
also reads the chat's stored history before asking, so a screenshot the
customer sent earlier (even while the bot was off) is never asked for again.

It is deliberately **not** a general chatbot.  There is no LLM, no free-form
generation, and no intent matching yet.  A future rule may be added for
internal-ID chats; until then those chats are silent.

## 2. Scope — the highest-risk rule (do not change casually)

`auto_reply/scope.py` classifies every chat before anything else happens:

| Chat | Scope | Bot behaviour |
|---|---|---|
| Plain phone number, no saved name (e.g. `919876543210@s.whatsapp.net`) | `phone` | **may reply** |
| Saved contact with a name ("Ravi", "Mom") | `named` | **silently ignored** |
| Chat named after an internal id, 4–6 digits (`12988`) | `internal_id` | **silently ignored** — rule comes later |
| Group (`@g.us`) | `group` | ignored |
| Own messages / self-chat | `self` | ignored |

The two opt-in switches `reply_to_named_contacts` / `reply_to_internal_ids`
exist for future rules; keep them **off** in the shipped config.  A phone
number is detected from the JID user part (≥ 9 digits).  LIDs with no saved
name fall to `unknown` and are ignored rather than guessed at.

## 3. Architecture — what each file does

```
auto_reply/
├── __init__.py     public exports (AutoReplySettings, AutoReplyService)
├── README.md       this file
├── settings.py     AutoReplySettings dataclass + config load/validate
├── scope.py        classify_chat() / is_allowed() — pure, no I/O
├── templates.py    {name}/{customer}/{order_id} substitution
├── store.py        state/auto_reply.db — per-chat counters + cooldown
├── detector.py     text_has_id() + image_has_id() via the FROZEN backend
├── intent.py       OPTIONAL MiniLM intent matcher (keyword fallback if no backend)
├── brain.py        decide() — pure zero-or-one reply decision
└── service.py      AutoReplyService — neonize glue, delay, sending
```

**Dependencies point inwards:** `service.py` calls `scope`, `brain`, `store`,
`detector`, `settings`.  Those leaf modules never import `service`, neonize,
or `main_web`.  Keep it that way — it is what makes unit tests fast.

## 4. Data flow

```
neonize MessageEv
   │
   ├─ NeonizeSession._on_message()      stores the message (frozen behaviour)
   │       └─ notifies message listeners  ← our hook, added additively
   │
   └─ AutoReplyService.handle_message() [event thread — returns immediately]
          ├─ classify scope → ignore if not allowed
          ├─ read text / has-media, read per-chat state
          └─ spawn worker thread
                 ├─ detector.text_has_id(text)
                 └─ if no id + media: download images → detector.image_has_id()
                        └─ brain.decide(...) → ask | confirm | none
                              └─ _schedule(): thread → random delay → send
                                     → store.record_reply()  (AFTER send)
```

### Hard rules (mirroring AGENTS.md §2)

1. **The event callback never blocks.**  OCR, media download and network sends
   run on worker threads.  Adding/removing a listener must never replace the
   message-storage handler (`whatsapp/neonize_client.py` uses a listener list).
2. **Never mark extraction state.**  Auto-reply touches only
   `state/auto_reply.db`.  It must never call `state.mark_processed`, write an
   output file, or change `orders.csv`.
3. **Record state after a successful send**, never before (a crash must lead to
   a possible duplicate reply, never a permanently silent customer).
4. **Reuse the frozen backend.**  OCR = `ocr.engine.build_engine`; id detection
   = `extractor.parser.extract_fields` with `extractor.rules.Rules.from_config`.
   Do not write another regex for order IDs.
5. **Lazy imports.**  `main_web` must not import `auto_reply` (and therefore
   `cv2` / `requests`) at module level.  All imports are inside API methods.
6. **Guardrails:** one ask per chat, `max_replies_per_chat`, and a cooldown.  A
   bot that nags is worse than no bot.

## 4a. The 30-second settle window (ask_wait_seconds)

A customer who sends photos but no id does **not** get asked immediately.  The
service starts a per-chat timer (`ask_wait_seconds`, default 30) and says
nothing.  Every new message in that chat **cancels** the pending ask while the
message is inspected:

* id found → confirm, and the ask never fires (even if the screenshot arrived
  one second before the timer);
* no id → a fresh window is armed (max two refreshes, then the ask is sent
  anyway so a chatty customer is not left waiting forever);
* timer expires → the ask template is sent (no extra random delay — the wait
  *is* the delay).

This is why a customer sending two product photos with no id eventually gets
the ask: both photos are OCR'd, neither yields an id, and after the final
window the template goes out.  See `service.py:_arm_ask` / `_cancel_ask`.

Two guarantees on top of the timer:

* **One chat, one worker at a time.**  `service.py` serialises the workers of a
  chat with a per-chat lock, and re-reads the stored state inside the lock, so
  three photos arriving together can never each decide "ask".
* **No second ask.**  The ask is timestamped (`_last_ask_at`) and refused while
  `cooldown_seconds` has not elapsed or the stored `last_action` is already
  `ask`.  A customer who keeps sending photos after the ask is not nagged.
* **A confirmed chat is never asked.**  Once `store.chats.order_id` is set and
  the chat was confirmed, `brain.decide` answers `already_confirmed` for any
  later message that carries no new id — a text ("how many days?") or a cropped
  photo can never bring the template back.
* **The stored history is checked before asking.**  A customer who sent the
  order screenshot earlier (the bot was off, the app was restarted) must not be
  asked for it again: `service._history_has_order()` walks the last 40 stored
  messages of the chat and skips the ask when it finds an id in a **seller's**
  typed message (the strict extractor or a 13+ digit run — a phone number with
  its country code stays below that) or in a stored **customer screenshot**
  (OCR, bounded to four pictures).  The answer is cached for the run.  Log line:
  `no ask for <chat> - the chat already carries an order id`.
* **An OCR outage is not "no id".**  `detector.image_id()` reports
  `(id, ocr_ok)`; when Lens fails the service stays silent instead of asking a
  customer who may already have sent the screenshot.  The same applies to a
  picture that could not be downloaded at all: no bytes means no verdict, and
  "we could not read it" must never become "you did not send it".
* **A text message is not a photo.**  `service._message_has_media` asks the
  protobuf `HasField("imageMessage" / "videoMessage" / "documentMessage")`.
  Reading `message.imageMessage` directly hands back an empty sub-message even
  when the field is unset, which made every text / reaction / album / revoke
  event look like an image: the download then failed with *"didn't find any
  attachments in message"* and the bot asked for an id the customer had already
  sent.  `tests/test_auto_reply.py` builds real protobuf messages for this.

## 4a-2. Only a screenshot counts (typed ids are rejected)

The bot never confirms a typed order id.  `service.py` keeps two separate
signals: `typed_id` (from `detector.text_has_id`) and `has_id` (from **image
OCR** only).  `brain.py` orders them like this:

1. image id **and** the frame photo already in the chat → **confirm** (wins even
   if the customer also typed digits);
2. image id, no frame photo yet → **hold**: the id is stored
   (`chats.order_id` + `pending_confirm = 1`) and **nothing is sent**; the next
   picture without an id confirms that stored id;
3. typed id, no image id → immediate **reject**: send
   `example_reject_image` (`c:\Users\rames\Downloads\example pic.jpg`) with
   `reject_caption` ("Please send order id number screenshot"), no wait,
   no separate text message;
4. neither → the normal 30-second window and the bilingual ask template
   (skipped when the stored history already carries the id).

A **frame photo** is any downloaded picture whose OCR yields no order id, in
either order (photo first, then screenshot — or screenshot first, then photo).
`chats.has_frame` is cleared again after each confirmation, so the next order
needs its own photo.  `require_frame_photo: false` restores the old
"id alone is enough" confirmation.

A crop from a screenshot counts at 6–18 digits.  Product photos alongside it
do not matter (1 photo + 1 screenshot, or 3 photos + 1 screenshot, both
confirm).  Multiple screenshots (2, 5, …) still confirm — the bot does not
collapse them.  The **scanner** decides later what to write: 2+ distinct ids →
name else address, a single id → the id.  See `output/writer.py`.

## 4b. Optional MiniLM intent layer (`intent.py`)

When `intent_enabled: true`, a small allowlist of questions gets a fixed reply:

| Intent | Example | Reply template |
|---|---|---|
| `ask_order_id` | "order id kahan hai", "screenshot bhejun?" | the seller's first-message template |
| `sent_it` | "bhej diya", "check karo", "done" | `ack_sent` |
| `price` | "price kya hai", "kitna hoga" | `price_reply` |
| `delivery` | "delivery kab?", "kab aayega" | `delivery_reply` |
| `thanks` | "thanks", "dhanyavaad" | `thanks_reply` |

**An unrecognised text is deliberately left unanswered** — "reply to a few
things, not all". A photo with no text still triggers the ask template.

The runtime is pluggable because the seller has not chosen a backend yet:

* default `embedder=None` → built-in **keyword fallback** (no download);
* `SentenceTransformerEmbedder("paraphrase-multilingual-MiniLM-L12-v2")` →
  cosine similarity over example Hinglish/Hindi utterances;
* any future ONNX / fastembed backend only needs `encode(texts)`.

`sentence_transformers` is imported **inside** that class, never at module
level. An order id found by the detector always wins over any intent.

## 5. Configuration (`config.yaml` → `auto_reply:`)

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `false` | Master switch.  Checked on every message, so toggling takes effect without restart. |
| `ask_order_id` | Namaste… template | Sent when photos arrive with no id screenshot. |
| `order_confirmed` | "Order confirmed ✅ Thank you!" | Sent when an id is found. |
| `send_order_id_first` | `true` | Send the OCR-read id as its own message before the confirmation. |
| `require_frame_photo` | `true` | Confirm only when the id screenshot **and** the frame photo are both in. |
| `example_image` | `""` | Path shown with the ask template. When empty the ask falls back to `example_reject_image` — the same picture — so the seller's example screenshot always rides along. |
| `min_delay_seconds` / `max_delay_seconds` | 4 / 20 | Normal reply window. |
| `long_delay_chance` | 0.25 | Chance of a longer pause. |
| `long_delay_max_seconds` | 30 | Upper bound of the long pause. |
| `max_replies_per_chat` | 3 | Hard cap. |
| `cooldown_seconds` | 300 | Minimum time between replies to one chat. |
| `ask_on_text_only` | `true` | Ask even when the customer sent no photo. |
| `reply_to_named_contacts` / `reply_to_internal_ids` | `false` | Future-rule switches — leave off. |

## 5b. Self-test and per-account marks

- **Self-test:** with `enabled: true` and the listener started, sending the exact
  text `test auto reply` to your *own* number makes the bot send the configured
  ask template (and the example image) back to that self-chat.  It is a preview
  only — nothing is written to `AutoReplyStore`.  Live in
  `service.py:_schedule_test`; trigger constant `SELF_TEST_TRIGGER`.
- **Per-account marks:** Settings → WhatsApp shows a small mark button on every
  account row.  `Api.set_auto_reply_account(name, bool)` stores the enabled
  names in `auto_reply.accounts` and starts/stops that account's service
  immediately.  Marking an account also turns the master `enabled` switch on
  (otherwise the mark looks active while nothing replies).  `start_auto_reply()`
  calls `session.start()` — a listener on an unconnected socket gets no
  messages.  An empty `accounts` list means all configured accounts are
  allowed (backwards-compatible default).  On launch, a saved `enabled: true`
  resumes the listeners automatically.

## 6. UI / API

- **Settings → Extraction → Auto reply** (`ui/index.html` pane
  `acct-pane-autoreply`, tab `acct-tab-autoreply`): enable toggle, templates,
  timing, guardrails, and Start / Stop / Refresh status.
- `Api` bridge methods in `main_web.py`: `get_auto_reply_settings`,
  `save_auto_reply_settings`, `get_auto_reply_status`, `start_auto_reply`,
  `stop_auto_reply`.  All are lazy-importing.

## 7. Testing

```
py -3.12 -m pytest tests/test_auto_reply.py -q
```

Every slow/external dependency is injectable in `AutoReplyService`:
`image_fetcher`, `detector`, `sender`, `delay_func`, `sleep_func`, and `store`.
Use fakes — never a real phone, Lens call or `time.sleep`.  The pure modules
(`scope`, `brain`, `templates`, `settings`) need no fixtures at all.

## 8. Decisions already made (don't re-litigate without evidence)

- **OCR every incoming image** rather than trusting captions — customers send
  screenshots with no caption; the Lens cache makes repeat bytes cheap.
- **No LLM** — both replies are fixed templates; a model adds latency and
  unpredictable wording for no benefit.
- **Random delay** — instant replies look robotic; 4–20 s with an occasional
  20–30 s pause was tested live on the `tg`/Andro account.
- **Named contacts and internal-id chats stay silent** until a separate,
  explicitly designed rule exists.  Guessing "who is this?" is worse than
  doing nothing.

## 9. Deferred ideas — do NOT build without an explicit request

These were discussed and deliberately postponed.  A future agent should treat
them as *requirements notes*, not as missing features.

### 9a. Save the customer contact as a numeric name after confirmation
`neonize.client.put_contact_name()` can rename a contact in the **local** store
(it does not touch the phone's address book), and the change can be mirrored
into OrderCart's contact DB.  Blocked on two open questions:

1. **Which number?** After confirmation the bot only knows the 18-digit Meesho
   order id.  The internal chat ids are short (4–6 digits).  Saving the long
   order id would be classified as a *named* contact by `scope.py`, not an
   internal-id chat.
2. **Do we want the chat to become silent?** A numeric 4–6 digit name flips the
   scope to `internal_id`, which currently means "no reply — rule later".

If this is ever built, put it behind an explicit config switch.

### 9b. Daily starting number
The seller wants to supply a **starting number each day**; the bot would run
from that number onward until the seller sets it up again.  Not designed yet.
Open questions to settle before writing code:

* what exactly increments — the internal chat id, or a counter of customers?
* where the current value is persisted (must survive a restart);
* what happens when the seller supplies a new start (reset vs continue);
* how collisions with already-processed chats are handled;
* what "keep going" means for the existing scope rule once the renamed chats
  become internal-id chats.

Do not guess these rules — ask the seller.

## 10. Live smoke test (with a real phone, only when asked)

1. Close OrderCart (two clients on one paired device cause a 401).
2. Set `enabled: true`, run `start_auto_reply()`, and keep the process alive.
3. Message the dedicated number from a phone that is **not** a saved contact:
   - send a product photo → expect the ask template;
   - send a Meesho order screenshot → expect the confirmation.
4. Stop the service and reopen OrderCart.
