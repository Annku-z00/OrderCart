# build_pipeline — the customer release

One command builds the protected, portable Windows release:

```powershell
.\build_pipeline\build.ps1
```

(`-KeepStage` keeps the intermediate PyInstaller folders for inspection; without
it they are removed at the end.)

Artefacts:

| Path | What it is |
|---|---|
| `dist\OrderCart\` | the plug-and-play folder (exe, `_internal\`, `README.txt`) |
| `dist\OrderCart_v<version>_Win64.zip` | max-deflate archive of that folder, one `OrderCart\` root |
| `dist\OrderCart_Portable_v<version>.zip` | the same payload under the old `OrderCart_Portable\` root — installs older than 2.3.0 only accept this asset name |
| `dist\SHA256SUMS.txt` | `<sha256>  <zip>` per archive — the format the in-app updater verifies |
| `build\verify_extract\` | the ZIP, extracted and smoke-tested |
| `build\release\build_release_report.json` | what was built, how, and the verdict |
| `build\release\build_release.log` | full build log |

## Requirements

* 64-bit **Python 3.11+** (the seller machine uses `py -3.12`, Anaconda).
* `PyInstaller`, `nuitka` and the runtime requirements (`pip install -r requirements.txt nuitka`).
* **node + npx** (full `javascript-obfuscator` front-end pass) are **required**
  for a publishable build. Without them the front-end hardening step fails;
  `--allow-js-fallback` keeps the in-tree minified JavaScript for a debug build
  only - never publish that one.
* A C compiler for Nuitka (MSVC or the MinGW Nuitka downloads itself).
* `PYTHONOPTIMIZE` **must be empty**: `-OO` strips pycparser's docstrings and
  the app then dies with `YaccError` as soon as pythonnet loads.

## What each layer does

1. **Paths** — a shipped build writes everything into `data\` next to
   `OrderCart.exe` (`app_paths.py`), falling back to
   `%LOCALAPPDATA%\OrderCart\data` when that folder is read-only. A legacy copy
   that kept `logs\`, `state\`, `assets\`, `orders.csv` and `config.yaml` beside
   the exe is migrated once, so an update never costs a rescan.
2. **Source obfuscation** (`tools/obfuscate_code.py`) — docstrings, comments,
   asserts, type hints and debug log calls removed at AST level; sensitive
   strings (regexes, endpoints) encrypted; the source tree is never modified.
3. **Front end** (`javascript-obfuscator`) — control-flow flattening, string
   array with RC4, self-defending, dead-code injection, console output removed.
   Globals are **not** renamed: Python pushes `appendLog`, `updateStats`,
   `setRunning`, … into the page by name, and the build asserts every one of
   them still exists. `node --check` guards the syntax. HTML/CSS comments are
   stripped.
4. **Native compilation** (Nuitka) — every first-party unit becomes a `.pyd`:
   licence, guard, HWID, signature checks, OCR, parser, orchestrator. No `.py`
   or `.pyc` of ours ships. `--skip-native` exists for debugging only and needs
   `ORDERCART_ALLOW_SKIP_NATIVE=1`; the audit fails without the native units and
   refuses a partial Nuitka run instead of silently falling back to bytecode.
5. **PyInstaller** — `OrderCart_protected.spec`, `--onedir --noconsole`, UPX
   off, `optimize=0` (the spec explains why `--optimize 2` breaks
   pycparser → pythonnet → pywebview), with neonize, cryptography,
   pythonnet/clr_loader, certifi and `ui\` collected explicitly.
6. **Runtime integrity** (`integrity.py`) — the build writes
   `asset_manifest.json` (SHA-256 of every `ui\` file and the guard units). On
   start the app refuses an attached debugger and a changed **critical** file;
   a changed picture or stylesheet is logged but never blocks a paying
   customer. Support escapes: `ORDERCART_ALLOW_DEBUGGER=1`,
   `ORDERCART_SKIP_INTEGRITY=1`.
7. **Audit** — no first-party `.py`/`.pyc`, no `config.yaml`/keys/tests/`.git`,
   no developer path inside any shipped text file, VC++ runtime present, no
   `data\` folder in the archive. Any hit fails the build *before* `dist\` is
   touched.
8. **Verification** — the ZIP is extracted to `build\verify_extract\` and
   `OrderCart.exe --self-test` must pass there (data folder, config, resume DB,
   bundled UI, licence core, asset manifest). When no OrderCart is already
   running, the real window is opened and must log `OrderCart web started`.

## Why not PyArmor?

`pyarmor` 9.3 on this machine is the **trial** build, has no console entry
point, and refuses the application with `ERROR out of license` (`main_web.py`
is 238 KB; the trial has a much smaller per-file limit). It therefore cannot
protect this app. The pipeline achieves the same goal more strictly: nothing of
ours ships as `.py`/`.pyc`, because Nuitka compiles every unit — including the
licence core — to native machine code.

## Compatibility

The built-in updater accepts both release names
(`OrderCart_Portable_v*.zip` from the old pipeline and
`OrderCart_v*_Win64.zip` from this one) and unwraps whichever single root
folder the archive carries, so a 2.3.0 install can update itself with this ZIP.

The opposite direction needs both assets: an install **older than 2.3.0** only
looks for `OrderCart_Portable_v*.zip`, so this pipeline writes that archive too
(same files, `OrderCart_Portable\` root) and `tools\publish_release.ps1`
uploads it next to the current name. Without it those copies see the release
and answer *"The release has no OrderCart_Portable_v*.zip asset."* — the update
button does nothing. Pass `--no-legacy-zip` to skip it (not recommended).

`README.txt` and `asset_manifest.json` are app-owned files, and `data\` is
never replaced by an update.
