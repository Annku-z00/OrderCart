# CLAUDE.md

> Single source of truth for all coding agents in this repo is `AGENTS.md`.
> Read it first; the rules below are identical across every agent instruction file.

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

