"""
tools/generate_msguard_keys.py
==============================

Create the seller's **one** RSA-2048 signing key pair and wire it into the app.

What it writes
--------------
====================================  =======================================
``msguard_keys/private.pem``          the signing key - never leaves the seller
``msguard_keys/public.pem``           the public half (for a backup / docs)
``admin_keymaker/private.pem``        the copy KeyMaker loads at start-up
``client_guard/pubkey.py``            ``PUBLIC_KEY_PEM`` filled in (this is what
                                      ships inside the customer app)
====================================  =======================================

Run it **once**, before the first build::

    py -3.12 tools/generate_msguard_keys.py

Keep ``msguard_keys/private.pem`` in a password manager / offline backup.  Lose
it and every key you ever issued stops verifying (the app would have to be
rebuilt with a new public key, and every customer re-activated by hand).  Leak
it and anyone can mint a licence - which is why both copies are git-ignored and
why ``--force`` has to be asked for explicitly.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:  # allow ``py tools\\generate_msguard_keys.py``
    sys.path.insert(0, ROOT)

from msguard import keyfmt, rsa  # noqa: E402

#: Where the private key lives on the seller's machine.
PRIVATE_PATHS = (
    os.path.join("msguard_keys", "private.pem"),
    os.path.join("admin_keymaker", "private.pem"),
)
PUBLIC_PATH = os.path.join("msguard_keys", "public.pem")
PUBKEY_MODULE = os.path.join("client_guard", "pubkey.py")

#: ``PUBLIC_KEY_PEM = ...`` up to the following blank line.
_PEM_BLOCK = re.compile(r"(?ms)^PUBLIC_KEY_PEM\s*=\s*.*?\n\n")


def pubkey_assignment(pem: str) -> str:
    """The Python statement that holds ``pem`` as a readable constant."""
    body = str(pem or "").strip() + "\n"
    return 'PUBLIC_KEY_PEM = """' + body + '"""\n\n'


def write_pubkey_module(pem: str, path: str = "") -> str:
    """Fill ``PUBLIC_KEY_PEM`` inside ``client_guard/pubkey.py`` (returns path)."""
    target = path or os.path.join(ROOT, PUBKEY_MODULE)
    with open(target, "r", encoding="utf-8") as handle:
        text = handle.read()
    replacement = pubkey_assignment(pem)
    if not _PEM_BLOCK.search(text):
        raise SystemExit(f"cannot find the PUBLIC_KEY_PEM block in {target}")
    text = _PEM_BLOCK.sub(lambda _m: replacement, text, count=1)
    _atomic_write(target, text)
    return target


def _atomic_write(path: str, text: str) -> None:
    folder = os.path.dirname(path) or "."
    os.makedirs(folder, exist_ok=True)
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    os.replace(temporary, path)


def generate(*, force: bool = False, bits: int = 2048, root: str = "") -> dict:
    """Create the key pair and write every file; returns a small summary."""
    base = root or ROOT
    private_path = os.path.join(base, PRIVATE_PATHS[0])
    if os.path.exists(private_path) and not force:
        raise SystemExit(
            f"{private_path} already exists - refusing to overwrite a signing key.\n"
            "Pass --force only if you really want to invalidate every issued key."
        )

    private_key, public_key = rsa.new_keypair(bits)
    private_pem = rsa.private_to_pem(private_key)
    public_pem = rsa.public_to_pem(public_key)

    _atomic_write(private_path, private_pem)
    _atomic_write(os.path.join(base, PUBLIC_PATH), public_pem)
    copy_private = os.path.join(base, PRIVATE_PATHS[1])
    os.makedirs(os.path.dirname(copy_private) or ".", exist_ok=True)
    shutil.copyfile(private_path, copy_private)
    module = write_pubkey_module(public_pem, os.path.join(base, PUBKEY_MODULE))
    return {
        "key_id": public_key.key_id,
        "bits": bits,
        "private": private_path,
        "public": os.path.join(base, PUBLIC_PATH),
        "keymaker": copy_private,
        "module": module,
        "sample_key": keyfmt.new_key(),
    }


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create the msguard signing key.")
    parser.add_argument("--force", action="store_true", help="overwrite an existing key")
    parser.add_argument("--bits", type=int, default=2048, help="key size (2048)")
    args = parser.parse_args(argv)

    summary = generate(force=args.force, bits=args.bits)
    print(f"key id      : {summary['key_id']}")
    print(f"private key : {summary['private']}")
    print(f"public key  : {summary['public']}")
    print(f"keymaker    : {summary['keymaker']}")
    print(f"embedded in : {summary['module']}")
    print()
    print("Next:")
    print("  1. back up msguard_keys/private.pem somewhere safe (offline)")
    print("  2. build KeyMaker:  build_keymaker.bat")
    print("  3. publish the ledger once, then rebuild OrderCart")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
