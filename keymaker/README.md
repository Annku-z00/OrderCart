# OrderCart KeyMaker

The seller-side licence desk for OrderCart. It keeps the customer list, issues
`OC-XXXX-XXXX-XXXX` licence keys, signs them with an Ed25519 key that never
leaves this folder, and publishes update manifests.

It is a **separate tool**: nothing here is bundled into the customer's
`OrderCart.exe`, and only `public.key` is meant to be embedded there.

```
keymaker/
├── clients.json     # the database (committed) - hashes only, never plain keys
├── private.key      # Ed25519 signing seed (git-ignored, back it up!)
├── public.key       # the public half (committed, safe to publish)
├── version.json     # the current release manifest (committed)
├── exports/         # CSV exports (git-ignored - contains customer PII)
├── licenses/        # signed licence files (git-ignored)
└── *.py             # the tool itself
```

Python 3.11+ and **no third-party packages** - Ed25519 is implemented in
`keymaker/crypto.py`. `tkinter` (bundled with Python) is only needed for the
optional window.

---

## 1. First run

```bat
py -3.12 -m keymaker init
```

or, on Windows, from anywhere:

```bat
keymaker\keymaker.cmd init
```

`init` creates the keypair on first use (every command does, actually) and
prints:

* **`private.key`** - keep it on this machine, back it up offline. Losing it
  means the existing keys and licence signatures can no longer be regenerated.
* **`public.key`** - embed this one line in OrderCart:

  ```python
  LICENCE_PUBLIC_KEY = "Gf3k...="   # base64, 32 bytes
  ```

The key id (a short fingerprint) is printed too; quote it when you publish a
release so you can tell which keypair signed it.

> `private.key` is listed in `.gitignore`. Never force-add it, never email it,
> never put it in the customer build. If you suspect it leaked, rotate: delete
> **both** key files, run `init`, embed the new `public.key`, and reissue every
> key with `generate-key` (see §7).

---

## 2. Daily commands

```bat
keymaker add-client "Priya Sharma" --contact "+91 98765 43210" --plan monthly
keymaker add-client "Ravi Kumar" --contact ravi@example.com --plan lifetime --notes "referred by Priya"
keymaker list
keymaker list --status active
keymaker list --expiring          # 7-day window; --expiring 14 for two weeks
keymaker search priya
keymaker alerts
```

`add-client` prints the plain key **once**:

```
  ==========================================================
  Licence key for Priya Sharma

      OC-7K2Q-9XMP-4T6Z

  Shown once - send it to the customer now.
  Only its SHA-256 hash is saved in clients.json.
  ==========================================================
```

Copy it into your message now. `list` only ever shows the hint
`OC-****-****-4T6Z`.

Plans and their terms:

| Plan      | Expiry                                |
|-----------|---------------------------------------|
| `monthly` | +1 calendar month                     |
| `yearly`  | +12 calendar months                   |
| `lifetime`| no expiry (the line is never filled)  |

Status is derived, never guessed: `revoked` wins, otherwise a past expiry date
means `expired`, otherwise `active`.

---

## 3. Workflow: a new client

```bat
keymaker add-client "Priya Sharma" --contact "+91 98765 43210" --plan monthly
```

1. Copy the key from the output and send it to the customer.
2. The customer enters it in OrderCart. The app records that machine's device
   id and shows it (*Settings -> Copy device id*); the customer sends it to you
   and `keymaker bind-device` pins the key to that PC (or pass `--device-id`
   right here when adding the client).
3. `keymaker list` shows the expiry date and the days left.
4. The change is committed as `Add client: Priya Sharma`; the tool offers to
   push.

If the customer has not paid yet, create the record without a key and issue it
after payment:

```bat
keymaker add-client "Priya Sharma" --no-key
keymaker generate-key "Priya Sharma"
```

---

## 4. Workflow: renewal

```bat
keymaker extend "Priya Sharma" --days 30      # or --months 1, --until 2027-01-01
keymaker extend "Priya Sharma" --plan yearly  # switch plan + add a year
```

The new term starts from **today or the current expiry date, whichever is
later**, so renewing early never costs the customer paid time. The commit is
`Extended: Priya Sharma to 2027-01-01`.

The key does **not** change on renewal - the same key simply keeps working
longer. If the customer's OrderCart caches the licence record, ship them a
fresh one:

```bat
keymaker license "Priya Sharma" --out licenses\priya.license.json
```

---

## 5. Workflow: revoke / restore / device binding

```bat
keymaker revoke "Priya Sharma" --reason "chargeback"
keymaker restore "Priya Sharma"
keymaker bind-device "Priya Sharma" d_1a2b3c4d5e6f7a8b  # this PC only
keymaker reset-device "Priya Sharma"             # customer moved to a new PC
keymaker reset-device "Priya Sharma" --new-key   # ... and invalidate the old key
```

* `revoke` keeps the record and key hash for the audit trail; it only flips the
  status. Commit: `Revoked: Priya Sharma`.
* `restore` brings it back, but an already-passed expiry date still shows
  `expired` - follow with `extend`.
* `bind-device` pins the key to the machine whose **device id** the customer
  sent from OrderCart (*Settings -> Copy device id*). The id goes into the
  published ledger, so the same key is refused on any other PC with
  *"this licence key is bound to another PC"*. Run `publish` (or let the
  automatic re-sign do it) so the app can see it.
* `reset-device` clears the binding so the licence can activate on the next
  machine. With `--new-key` the old key stops working immediately.

---

## 6. Workflow: delete / export

```bat
keymaker delete "Priya Sharma" --yes
keymaker export-csv
keymaker export-csv --out C:\Users\rames\Desktop\clients.csv
```

Deletion asks for confirmation unless `--yes`. The old rows remain in git
history. The CSV is Excel-ready (UTF-8 BOM) and deliberately **omits key
hashes** - it is for your accountant or phone, not for verification.

---

## 7. Workflow: rotate the whole keypair (compromise / new owner)

1. Back up `clients.json` (it is committed anyway).
2. Delete `private.key` **and** `public.key`, run `keymaker init`.
3. Put the new public key into OrderCart and ship a build.
4. Reissue every client's key: `keymaker generate-key <client>` for each row,
   and send them out.

Old keys cannot be verified by the new build, which is exactly the point: a
leaked signing key stops being useful.

---

## 8. Workflow: ship an update

```bat
:: 1. build the app as usual
build.bat

:: 2. write the manifest (checksum + download URL + notes)
keymaker release --version 1.2.0 --file dist\OrderCart\OrderCart.exe ^
    --changelog "Fixes the multi-order name rule; faster OCR retries"

:: 3. publish the binary and the manifest
gh release create v1.2.0 dist\OrderCart\OrderCart.exe ^
    --title "OrderCart v1.2.0" --notes "Fixes the multi-order name rule"
git push
```

`release` writes `keymaker/version.json`:

```json
{
  "version": "1.2.0",
  "released_at": "2026-11-09T13:42:00Z",
  "download_url": "https://github.com/Annku-z00/OrderCart/releases/download/v1.2.0/OrderCart.exe",
  "file": "OrderCart.exe",
  "size": 24576000,
  "sha256": "9f2c...",
  "changelog": "Fixes the multi-order name rule; faster OCR retries"
}
```

It commits as `Release 1.2.0`. The binary is **not** committed - it belongs to
the GitHub Release (`gh release create ...`). Use `--url` if you host the file
somewhere else, and `--repo owner/name` for another repository.

The customer's app reads `version.json`, compares `version`, downloads
`download_url` and checks `sha256` before running anything.

---

## 9. Git behaviour

After every write command KeyMaker:

1. stages **only the files it owns** (`clients.json`, and `version.json` for a
   release) - never `git add -A`, so unrelated OrderCart edits stay untouched;
2. commits with a changelog-style message:

   | Change            | Message                          |
   |-------------------|----------------------------------|
   | new client        | `Add client: Priya Sharma`       |
   | new key           | `Generate key: Priya Sharma`     |
   | renewal           | `Extended: Priya Sharma to 2027-01-01` |
   | revocation        | `Revoked: Priya Sharma`          |
   | restore           | `Restored: Priya Sharma`         |
   | device reset      | `Device reset: Priya Sharma`     |
   | device binding    | `Bind device: Priya Sharma`      |

   | deletion          | `Deleted client: Priya Sharma`   |
   | release           | `Release 1.2.0`                  |

3. offers to push: `Push these commits to the remote? [y/N]`.

Flags: `--push` pushes without asking (used by scripts), `--no-push` commits
only, `--no-git` skips git entirely. Outside a repository the tool simply says
so and keeps working.

`private.key`, `exports/` and `licenses/` are git-ignored on purpose.

---

## 10. How OrderCart checks a licence

KeyMaker stores only hashes, so the customer's app never compares a key to a
stored list. It verifies a **signed record**:

```json
{
  "payload": {
    "v": 1,
    "key": "OC-7K2Q-9XMP-4T6Z",
    "client_id": "c_1a2b3c4d",
    "name": "Priya Sharma",
    "plan": "monthly",
    "device_id": "PC-7F2A",
    "issued_at": "2026-11-09 13:10:00",
    "expires_at": "2026-12-09"
  },
  "signature": "base64(64-byte Ed25519 signature)"
}
```

* `signature` is Ed25519 over `json.dumps(payload, sort_keys=True,
  separators=(",", ":"))`.
* OrderCart embeds `public.key`, verifies the signature, then checks
  `expires_at` against the local date and that `device_id` matches (first run
  stores it).
* A revocation cannot be seen offline - the app sees only a valid old record.
  That is what the **published ledger** is for: `keymaker publish` signs
  `licenses.json`, OrderCart downloads it on start, and `revoke` /
  `reset-device` / `bind-device` re-sign it automatically, so a changed status
  reaches every customer on the next start with no rebuild.

### The ledger is where the device binding lives

The record above is only read when the seller sends a `.license.json` file.
Most customers just **type the key**, and then the only document the app can
read is the ledger - so each ledger row carries `device_id` too:

```json
{ "hash": "sha256 of the key", "client_id": "c_1a2b3c4d", "name": "Priya Sharma",
  "plan": "monthly", "status": "active", "device_id": "d_1a2b3c4d5e6f7a8b",
  "issued_at": "2026-11-09 13:10:00", "expires_at": "2026-12-09" }
```

A row with a `device_id` activates on **that PC only**; any other machine is
refused with *"this licence key is bound to another PC"* and told to send you
its own device id. A row with `"device_id": ""` is a licence you have not bound
yet: the first PC to type the key claims it, exactly as before - which is why
the usual flow works (issue the key, the customer sends the id, then
`bind-device`). An older ledger without the field, and a machine whose id
cannot be read, stay lenient - a paying customer must never be locked out by a
value that is missing rather than wrong.

`keymaker verify "Priya Sharma"` re-checks the whole chain on this machine and
prints `VALID` / `INVALID`.

---

## 11. Command reference

| Command | What it does |
|---|---|
| `init` | create/print the keypair, initialise `clients.json` |
| `add-client NAME` | add a client and issue a key (`--no-key` to defer) |
| `generate-key CLIENT` | rotate the key (old one stops working) |
| `list` | table of clients (`--status active\|revoked\|expired`, `--expiring [DAYS]`) |
| `search QUERY` | search name, contact, id, notes |
| `revoke CLIENT` | status = revoked (`--reason` goes into notes) |
| `restore CLIENT` | undo a revocation |
| `extend CLIENT` | renew (`--days`, `--months`, `--until`, `--plan`) |
| `reset-device CLIENT` | clear the device binding (`--new-key` also rotates) |
| `bind-device CLIENT DEVICE_ID` | bind the key to one machine (the id OrderCart shows) |
| `delete CLIENT` | permanently remove (`--yes` to skip the prompt) |
| `export-csv` | write an Excel-ready CSV (`--out FILE`) |
| `release` | hash a build and update `version.json` |
| `alerts` | licences expiring within N days (default 7) |
| `license CLIENT` | print/export the signed licence record |
| `verify CLIENT` | verify the signature and key hash |
| `gui` | open the optional desktop window |

`CLIENT` is the id (`c_1a2b3c4d`), the exact name, or any unique part of the
name/contact. Ambiguous references are refused with the list of matches.

Global flags (usable after any command): `--home DIR`, `--no-git`, `--push`,
`--no-push`. Set `KEYMAKER_HOME` to keep the data somewhere else (useful for
tests).

---

## 12. The optional window

```bat
py -3.12 -m keymaker gui
```

A dark table of clients with Add / New key / Extend / Reset device / Bind
device / Revoke / Restore / **Publish** / Export / Delete. It calls the same
store methods, auto-commits the same way, shows the 7-day alert in the header
and reveals a new key in a copyable dialog. Double-click a row for details (no
key - only the hint).

**Publish** is the button that switches the online check on. It signs every
client into `licenses.json` and commits it, and from then on **Revoke** and
**Restore** in this window re-sign that file automatically - so the change
reaches every customer machine on its next start, with no rebuild and no new
key. Until the first Publish, a customer's key is checked offline against its
signature only.

The app reads that file through the **GitHub contents API**
(`/repos/Annku-z00/OrderCart/contents/keymaker/licenses.json?ref=main`), which
is answered by the repository itself, so a key works the second it is published
and a **revoke** takes effect on the next start. Reading it from
`raw.githubusercontent.com` was the bug: that host answers every file with
`Cache-Control: max-age=300` *and* keeps its own cache key free of the query
string, so for up to five minutes it handed out the copy from **before** the
key existed - and a revocation stayed unenforced for the same five minutes. The
raw URL is still the fallback (a mirror, or an exhausted API quota) and that
fallback carries a unique `?v=<ns>` query string for the hosts that do honour
one.

If you ever see "that licence key is not in the seller's list" for a key you
have just published, read the rest of the message: it names the list that
refused the key (`generated <time> · N key(s)`). A time older than the publish
means the download was stale - press **Check again**. A correct time with the
key missing means the publish (or the `clients.json` entry behind it) is the
problem, not the app.

The seller does **not** activate a key: activation binds the key to the
customer's PC, so it happens once in the customer's own app (the window the
customer sees on first launch). The seller's job is: **Add client** → copy the
`OC-…` key it shows → **Publish** → push. The customer pastes the key, and this
tool's ledger decides whether that key is allowed to run.

---

## 13. Notes for maintainers

* `crypto.py` is dependency-free on purpose: the same file can be copied into
  OrderCart for verification, keeping both sides identical.
* Keys are **derived**, not stored:
  `HMAC-SHA256(private_seed, "ordercart/licence-key/v1|<client_id>|<version>")`
  mapped onto the 30-character alphabet. `generate-key` bumps `version`; this
  is what allows `clients.json` to hold hashes only while `license` can still
  rebuild the signed record later.
* The Ed25519 code is textbook RFC 8032 and validated against its test vectors
  plus `cryptography` in `tests/test_keymaker.py`.
* Files are written atomically (`.tmp` + `os.replace`) so a crash cannot leave
  a truncated client database.

Test it with the rest of the project:

```bat
py -3.12 -m pytest tests/test_keymaker.py -q
```
