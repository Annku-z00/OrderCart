"""
keymaker/cli.py
===============

The KeyMaker command line.

Every write command follows the same rhythm:

    mutate clients.json  ->  auto-commit exactly that file  ->  offer push
                         ->  show the 7-day expiry alerts

so the repository history doubles as the licence ledger.  Read-only commands
(``list``, ``search``, ``alerts``, ``verify``) never touch git.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Iterable, List, Optional, Sequence

from . import __version__, crypto
from . import gitops, releases
from .store import Client, ClientStore, KeyMakerError

#: KeyMaker lives in its own folder; all data files sit next to the code.
DEFAULT_HOME = Path(__file__).resolve().parent


# ---------------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------------


def _fit(text: Any, width: int) -> str:
    """Left-align and truncate to ``width`` (with an ellipsis) for tables."""
    value = str(text if text is not None else "")
    if len(value) <= width:
        return value.ljust(width)
    return value[: width - 1] + "~"


def _print_table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> None:
    """Plain ASCII table - no colour, no box drawing, safe on any console."""
    widths = [len(header) for header in headers]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(str(cell)))
    print("  ".join(header.ljust(widths[i]) for i, header in enumerate(headers)))
    print("  ".join("-" * width for width in widths))
    for row in rows:
        print("  ".join(str(cell).ljust(widths[i]) for i, cell in enumerate(row)))


def _expiry_text(store: ClientStore, client: Client) -> str:
    """``2027-01-01 (44d)`` / ``lifetime`` / ``2026-10-01 (8d ago)``."""
    if not client.expires_at:
        return "lifetime"
    left = store.days_left(client)
    if left is None:
        return client.expires_at
    if left < 0:
        return f"{client.expires_at} ({-left}d ago)"
    if left == 0:
        return f"{client.expires_at} (today)"
    return f"{client.expires_at} ({left}d)"


def _show_key(name: str, key: str) -> None:
    """The one and only time a plain licence key is printed."""
    print()
    print("  " + "=" * 58)
    print(f"  Licence key for {name}")
    print()
    print(f"      {key}")
    print()
    print("  Shown once - send it to the customer now.")
    print("  Only its SHA-256 hash is saved in clients.json.")
    print("  " + "=" * 58)


def _print_alerts(store: ClientStore, days: int = 7) -> None:
    """The 7-day warning + anything already past its date."""
    soon = store.expiring(days)
    expired = store.expired()
    if soon:
        print(f"\nALERT - {len(soon)} licence(s) expire within {days} days:")
        for client in soon:
            print(
                f"  {client.name} ({client.id}) - {client.expires_at} "
                f"[{store.days_left(client)}d] - {client.contact or 'no contact'}"
            )
    if expired:
        print(f"\nEXPIRED - {len(expired)} licence(s):")
        for client in expired:
            print(
                f"  {client.name} ({client.id}) - {client.expires_at} "
                f"[{-store.days_left(client)}d ago]"
            )


def _print_clients(store: ClientStore, clients: Iterable[Client], *, title: str = "") -> None:
    """Render the client table plus a one-line status summary."""
    items = list(clients)
    if title:
        print(title)
    if not items:
        print("  (no clients)")
        return
    rows = [
        [
            client.id,
            _fit(client.name, 20).rstrip(),
            client.plan,
            store.effective_status(client),
            _expiry_text(store, client),
            _fit(client.device_id or "-", 12).rstrip(),
            client.key_hint or "-",
            _fit(client.contact or "-", 20).rstrip(),
        ]
        for client in items
    ]
    _print_table(
        ["ID", "NAME", "PLAN", "STATUS", "EXPIRES", "DEVICE", "KEY", "CONTACT"],
        rows,
    )
    counts = store.summary()
    print(
        f"\n{len(items)} shown | {counts['total']} total | "
        f"active {counts['active']} | expiring 7d {counts['expiring']} | "
        f"expired {counts['expired']} | revoked {counts['revoked']}"
    )


# ---------------------------------------------------------------------------
# Persistence + git glue
# ---------------------------------------------------------------------------


def _after_change(store: ClientStore, args: argparse.Namespace, message: str) -> None:
    """Commit the data file(s) that this command changed, then alert.

    Once a ledger has been published it is the **only** thing the customer's
    app reads to learn about a revocation, so it must never be left behind by
    the command that changed a status.  ``revoke`` used to rewrite
    ``clients.json`` alone: the seller revoked, ``keymaker/licenses.json`` kept
    saying *active*, and the key went on working for every customer.  So every
    change re-signs the existing ledger and commits it in the same step - a
    push can then never carry the stale copy.
    """
    paths: List[Path] = [store.clients_path]
    if getattr(args, "commit_paths", None):
        paths.extend(Path(p) for p in args.commit_paths)

    try:
        ledger = store.refresh_ledger()
    except Exception as exc:  # never lose the change over a ledger write
        print(
            f"warning: could not refresh the licence ledger: {exc}",
            file=sys.stderr,
        )
    else:
        if ledger is not None and ledger not in paths:
            paths.append(ledger)

    if not args.no_git:
        result = gitops.commit(store.home, paths, message)
        if result.skipped:
            if result.detail not in ("nothing to commit",):
                print(f"git: {result.detail}")
        elif result.ok:
            print(f"git: committed \"{message}\"")
            pushed = gitops.offer_push(store.home, mode=args.push_mode)
            if pushed.ok and not pushed.skipped:
                print("git: pushed")
            elif not pushed.ok:
                print(f"warning: push failed: {pushed.detail}", file=sys.stderr)
            elif args.push_mode == "ask":
                print("git: local commit only - run `git push` when ready")
        else:
            print(f"warning: git commit failed: {result.detail}", file=sys.stderr)

    _warn_if_unpushed(store)
    _print_alerts(store)


def _warn_if_unpushed(store: ClientStore) -> None:
    """Say it plainly when the licence list has not reached the internet.

    A local commit is invisible to the customer's app: it downloads the ledger
    over HTTP, so until ``git push`` succeeds every freshly issued key answers
    *"that licence key is not in the seller's list"*.  That is exactly what
    happened with the first key KeyMaker ever issued, and nothing in the output
    hinted at it - the command had printed a success message.
    """
    if not store.ledger_path.exists():
        return
    pending = gitops.ahead(store.home, [store.ledger_path])
    if not pending:
        return
    print()
    print(
        f"warning: {pending} commit(s) touching {store.ledger_path.name} are "
        "still local.",
        file=sys.stderr,
    )
    print(
        "  The customer's app downloads that file from the repository, so a "
        "key issued now",
        file=sys.stderr,
    )
    print(
        "  will be refused with \"not in the seller's list\" until you push:",
        file=sys.stderr,
    )
    print("    git push", file=sys.stderr)


def _confirm(prompt: str, assume_yes: bool) -> bool:
    """Ask before a destructive action; refuse when there is no terminal."""
    if assume_yes:
        return True
    if not sys.stdin.isatty():
        raise KeyMakerError("refusing a destructive action without --yes")
    try:
        return input(prompt).strip().lower() in ("y", "yes")
    except (EOFError, KeyboardInterrupt):
        return False


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def cmd_init(args: argparse.Namespace, store: ClientStore) -> int:
    """Create the keypair (already done on first use) and explain next steps."""
    store.save()
    print(f"Home:        {store.home}")
    print(f"Private key: {store.private_key_path}  (never commit)")
    print(f"Public key:  {store.public_key_path}")
    print(f"Key id:      {store.key_id}")
    print()
    print("Embed this line in OrderCart (it only verifies, it cannot sign):")
    print(f"  {store.public_key_b64()}")
    print()
    print("Next: keymaker add-client \"Client Name\" --plan monthly")
    _after_change(store, args, "Initialize KeyMaker keypair")
    return 0


def cmd_add(args: argparse.Namespace, store: ClientStore) -> int:
    client, key = store.add_client(
        args.name,
        contact=args.contact or "",
        plan=args.plan,
        notes=args.notes or "",
        device_id=args.device_id or "",
        expires_at=args.expires,
        with_key=not args.no_key,
    )
    print(
        f"Added {client.name} ({client.id}) - {client.plan}, "
        f"expires {_expiry_text(store, client)}"
    )
    if key:
        _show_key(client.name, key)
    else:
        print("No key yet - run `keymaker generate-key` when you are ready.")
    _after_change(store, args, f"Add client: {client.name}")
    return 0


def cmd_generate_key(args: argparse.Namespace, store: ClientStore) -> int:
    client, key = store.generate_key(args.client)
    print(f"Rotated the licence key for {client.name} ({client.id}).")
    print("The previous key stopped working immediately.")
    _show_key(client.name, key)
    _after_change(store, args, f"Generate key: {client.name}")
    return 0


def cmd_list(args: argparse.Namespace, store: ClientStore) -> int:
    clients = store.list_clients(status=args.status, expiring=args.expiring)
    _print_clients(store, clients)
    _print_alerts(store)
    return 0


def cmd_search(args: argparse.Namespace, store: ClientStore) -> int:
    clients = store.search(args.query)
    if not clients:
        print(f"No client matches {args.query!r}.")
        return 1
    _print_clients(store, clients, title=f"Matches for {args.query!r}:")
    return 0


def cmd_revoke(args: argparse.Namespace, store: ClientStore) -> int:
    client = store.revoke(args.client, reason=args.reason or "")
    print(f"Revoked {client.name} ({client.id}).")
    print("The key stays in the file for the audit trail but must not activate.")
    _after_change(store, args, f"Revoked: {client.name}")
    return 0


def cmd_restore(args: argparse.Namespace, store: ClientStore) -> int:
    client = store.restore(args.client)
    if store.effective_status(client) == "expired":
        print(
            f"Restored {client.name} ({client.id}) - but the licence expired "
            f"on {client.expires_at}; extend it to activate again."
        )
    else:
        print(f"Restored {client.name} ({client.id}) - active again.")
    _after_change(store, args, f"Restored: {client.name}")
    return 0


def cmd_extend(args: argparse.Namespace, store: ClientStore) -> int:
    client, expiry = store.extend(
        args.client,
        days=args.days,
        months=args.months,
        until=args.until,
        plan=args.plan,
    )
    print(
        f"Extended {client.name} ({client.id}) - {client.plan}, "
        f"expires {expiry or 'never'}."
    )
    _after_change(store, args, f"Extended: {client.name} to {expiry or 'lifetime'}")
    return 0


def cmd_reset_device(args: argparse.Namespace, store: ClientStore) -> int:
    client, key = store.reset_device(args.client, new_key=args.new_key)
    print(f"Device binding cleared for {client.name} ({client.id}).")
    if key:
        _show_key(client.name, key)
    else:
        print("The same licence key still works on the next machine it activates on.")
    _after_change(store, args, f"Device reset: {client.name}")
    return 0


def cmd_bind_device(args: argparse.Namespace, store: ClientStore) -> int:
    client = store.bind_device(args.client, args.device_id)
    print(f"Bound {client.name} ({client.id}) to {client.device_id}.")
    print(
        "The published licence list carries that device now, so the key "
        "activates on that PC only."
    )
    _after_change(store, args, f"Bind device: {client.name}")
    return 0


def cmd_delete(args: argparse.Namespace, store: ClientStore) -> int:
    client = store.find(args.client)
    if not _confirm(
        f"Delete {client.name} ({client.id}) and its licence history? [y/N] ",
        args.yes,
    ):
        print("Cancelled.")
        return 1
    store.delete(client.id)
    print(f"Deleted {client.name} ({client.id}).")
    _after_change(store, args, f"Deleted client: {client.name}")
    return 0


def cmd_export(args: argparse.Namespace, store: ClientStore) -> int:
    if args.out:
        target = Path(args.out).expanduser()
    else:
        stamp = store.clock().strftime("%Y%m%d-%H%M%S")
        target = store.home / "exports" / f"clients-{stamp}.csv"
    path = store.export_csv(target)
    print(f"Exported {len(store.clients)} client(s) to {path}")
    print("Excel-ready (UTF-8 BOM). Key hashes are not included.")
    return 0


def cmd_release(args: argparse.Namespace, store: ClientStore) -> int:
    manifest = releases.build_manifest(
        version=args.version,
        file_path=args.file,
        url=args.url,
        repo=args.repo,
        changelog=args.changelog or "",
    )
    target = releases.write_manifest(store.home / releases.VERSION_FILE, manifest)
    print(f"Release {manifest['version']} written to {target}")
    print(f"  file:   {manifest['file']} ({manifest['size']:,} bytes)")
    print(f"  sha256: {manifest['sha256']}")
    print(f"  url:    {manifest['download_url']}")
    if manifest["changelog"]:
        print("  changelog:")
        for line in manifest["changelog"].splitlines():
            print(f"    {line}")
    print()
    print("Next: create the GitHub release and attach the binary, e.g.")
    print(
        f"  gh release create v{manifest['version']} \"{manifest['file']}\" "
        f"--title \"OrderCart v{manifest['version']}\" --notes \"{manifest['changelog'][:60]}\""
    )
    args.commit_paths = [target]
    _after_change(store, args, f"Release {manifest['version']}")
    return 0


def cmd_alerts(args: argparse.Namespace, store: ClientStore) -> int:
    _print_alerts(store, days=args.days)
    if not store.expiring(args.days) and not store.expired():
        print(f"No licences expire within {args.days} days. All clear.")
    return 0


def cmd_license(args: argparse.Namespace, store: ClientStore) -> int:
    client = store.find(args.client)
    record = store.license_record(client.id)
    text = json.dumps(record, indent=2, ensure_ascii=False) + "\n"
    if args.out:
        target = Path(args.out).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        print(f"Signed licence for {client.name} written to {target}")
    else:
        print(text, end="")
    ok, message = crypto.verify_license(store.public_key, record)
    print(f"Signature: {'OK' if ok else 'FAILED'} - {message}")
    if store.effective_status(client) != "active":
        print(
            f"Note: the client is currently {store.effective_status(client)} "
            f"(expires {client.expires_at or 'never'})."
        )
    return 0 if ok else 1


def cmd_publish(args: argparse.Namespace, store: ClientStore) -> int:
    """Sign the client list into ``licenses.json`` for the online check."""
    target = store.ledger_path if not args.out else Path(args.out).expanduser()
    path = store.publish_ledger(target)
    entries = store.ledger_entries()
    print(f"Licence ledger written to {path}")
    print(f"  {len(entries)} key(s) published")
    print(f"  key id: {store.key_id}")
    print()
    print("OrderCart fetches this file from the repository, e.g.")
    print(
        "  https://raw.githubusercontent.com/"
        f"{releases.DEFAULT_REPO}/main/keymaker/{path.name}"
    )
    print("Commit and push it, then revoking a client here takes effect on the")
    print("customer's next start - no rebuild needed.")
    args.commit_paths = [path]
    _after_change(store, args, f"Publish licence ledger ({len(entries)} clients)")
    return 0


def cmd_verify(args: argparse.Namespace, store: ClientStore) -> int:
    client, ok, notes = store.verify_client(args.client)
    print(f"{client.name} ({client.id}) - {client.key_hint or 'no key'}")
    for note in notes:
        print(f"  {note}")
    print(f"Result: {'VALID' if ok else 'INVALID'}")
    return 0 if ok else 1


def cmd_gui(args: argparse.Namespace, store: ClientStore) -> int:
    from . import gui  # imported lazily: the CLI must work without tkinter

    gui.run(store, enable_git=not args.no_git)
    return 0


# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------


def _common_flags() -> argparse.ArgumentParser:
    """Flags accepted *after* the subcommand (argparse's natural position)."""
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument(
        "--home", metavar="DIR", default=argparse.SUPPRESS,
        help=f"KeyMaker data folder (default: {DEFAULT_HOME})",
    )
    parser.add_argument(
        "--no-git", action="store_true", default=argparse.SUPPRESS,
        help="do not auto-commit this change",
    )
    parser.add_argument(
        "--push", dest="push_mode", action="store_const", const="yes",
        default=argparse.SUPPRESS, help="push after committing (no prompt)",
    )
    parser.add_argument(
        "--no-push", dest="push_mode", action="store_const", const="no",
        default=argparse.SUPPRESS, help="commit but never prompt to push",
    )
    return parser


def build_parser() -> argparse.ArgumentParser:
    """The whole CLI surface - kept flat and predictable."""
    parser = argparse.ArgumentParser(
        prog="keymaker",
        description="OrderCart KeyMaker - licence and release manager.",
        epilog="Run `keymaker <command> --help` for the options of one command.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--home", metavar="DIR", default=None,
                        help=f"KeyMaker data folder (default: {DEFAULT_HOME})")
    parser.add_argument("--no-git", action="store_true", help="never auto-commit")
    parser.add_argument("--push", dest="push_mode", action="store_const", const="yes",
                        help="push after each commit")
    parser.add_argument("--no-push", dest="push_mode", action="store_const", const="no",
                        help="never prompt to push")

    common = _common_flags()
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")

    p = sub.add_parser("init", parents=[common], help="create the keypair and database")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("add-client", parents=[common], help="add a client and issue a key")
    p.add_argument("name", help="client name")
    p.add_argument("--contact", help="phone or e-mail")
    p.add_argument("--plan", choices=("monthly", "yearly", "lifetime"), default="monthly")
    p.add_argument("--expires", metavar="YYYY-MM-DD", help="override the plan expiry")
    p.add_argument("--device-id", help="bind to a device straight away")
    p.add_argument("--notes", help="free-text note")
    p.add_argument("--no-key", action="store_true", help="create the record without a key")
    p.set_defaults(func=cmd_add)

    p = sub.add_parser("generate-key", parents=[common],
                       help="issue a new key for a client (rotates the old one)")
    p.add_argument("client", help="client name, id or unique partial name")
    p.set_defaults(func=cmd_generate_key)

    p = sub.add_parser("list", parents=[common],
                       help="list clients (filter by status / expiring soon)")
    p.add_argument("--status", choices=("all", "active", "revoked", "expired"),
                   default="all")
    p.add_argument("--expiring", nargs="?", const=7, default=None, type=int,
                   metavar="DAYS", help="only licences expiring within DAYS (default 7)")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("search", parents=[common], help="search name/contact/notes/id")
    p.add_argument("query")
    p.set_defaults(func=cmd_search)

    p = sub.add_parser("revoke", parents=[common], help="revoke a client's licence")
    p.add_argument("client")
    p.add_argument("--reason", help="recorded in the client's notes")
    p.set_defaults(func=cmd_revoke)

    p = sub.add_parser("restore", parents=[common], help="undo a revocation")
    p.add_argument("client")
    p.set_defaults(func=cmd_restore)

    p = sub.add_parser("extend", parents=[common], help="renew / extend a licence")
    p.add_argument("client")
    p.add_argument("--days", type=int, help="add N days (default 30)")
    p.add_argument("--months", type=int, help="add N calendar months")
    p.add_argument("--until", metavar="YYYY-MM-DD", help="set an explicit expiry")
    p.add_argument("--plan", choices=("monthly", "yearly", "lifetime"),
                   help="switch plan (and add that term)")
    p.set_defaults(func=cmd_extend)

    p = sub.add_parser("reset-device", parents=[common],
                       help="clear the bound device (optional new key)")
    p.add_argument("client")
    p.add_argument("--new-key", action="store_true", help="also rotate the key")
    p.set_defaults(func=cmd_reset_device)

    p = sub.add_parser("bind-device", parents=[common],
                       help="bind a client's key to one machine")
    p.add_argument("client")
    p.add_argument("device_id", metavar="DEVICE_ID",
                   help="the id OrderCart shows (Settings -> Copy device id)")
    p.set_defaults(func=cmd_bind_device)

    p = sub.add_parser("delete", parents=[common], help="delete a client permanently")
    p.add_argument("client")
    p.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    p.set_defaults(func=cmd_delete)

    p = sub.add_parser("export-csv", parents=[common], help="export all clients to CSV")
    p.add_argument("--out", metavar="FILE", help="target path (default exports/clients-*.csv)")
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("release", parents=[common],
                       help="hash a build and update version.json")
    p.add_argument("--version", required=True, help="e.g. 1.2.0")
    p.add_argument("--file", required=True, help="the built OrderCart.exe")
    p.add_argument("--url", help="download URL (default: the GitHub release asset)")
    p.add_argument("--repo", default=releases.DEFAULT_REPO, help="GitHub owner/name")
    p.add_argument("--changelog", help="release notes")
    p.set_defaults(func=cmd_release)

    p = sub.add_parser("alerts", parents=[common],
                       help="show licences expiring within N days (default 7)")
    p.add_argument("--days", type=int, default=7)
    p.set_defaults(func=cmd_alerts)

    p = sub.add_parser("license", parents=[common],
                       help="print/export the signed licence for a client")
    p.add_argument("client")
    p.add_argument("--out", metavar="FILE", help="write JSON to this file")
    p.set_defaults(func=cmd_license)

    p = sub.add_parser("publish", parents=[common],
                       help="publish the signed licence ledger for online checks")
    p.add_argument("--out", metavar="FILE", help="target path (default licenses.json)")
    p.set_defaults(func=cmd_publish)

    p = sub.add_parser("verify", parents=[common],
                       help="verify a client's signed licence")
    p.add_argument("client")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("gui", parents=[common], help="open the optional desktop window")
    p.set_defaults(func=cmd_gui)

    return parser


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Parse arguments, build the store, run one command."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 0

    # Defaults from the top-level parser survive because the subparser flags
    # use SUPPRESS as their default (argparse would otherwise overwrite them).
    if not hasattr(args, "no_git"):
        args.no_git = False
    if not hasattr(args, "push_mode"):
        args.push_mode = "ask"

    home = Path(
        args.home or os.environ.get("KEYMAKER_HOME") or DEFAULT_HOME
    ).expanduser()

    try:
        store = ClientStore(home)
        if store.created_keypair and args.command != "init":
            print(
                f"note: new keypair created in {store.home} - "
                "back up private.key somewhere safe"
            )
        return int(args.func(args, store) or 0)
    except KeyMakerError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\ncancelled", file=sys.stderr)
        return 130
