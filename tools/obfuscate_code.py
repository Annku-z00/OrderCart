"""OrderCart Code Protection & Obfuscation Engine.

This tool protects the OrderCart codebase before packaging into the installer:
1. Strips all docstrings, comments, type hints, and annotations from Python files.
2. Encrypts sensitive string literals (regex patterns, Lens API endpoints, protobuf markers).
3. Minifies and strips comments from UI JavaScript files (ui/app.js).
4. Creates a hardened, obfuscated source tree in `build_protected/` ready for PyInstaller.
"""

import ast
import hashlib
import os
import secrets
import shutil
import stat
import sys
from pathlib import Path

#: Top-level modules that ship inside the executable.  Every one of them is
#: obfuscated (docstrings stripped, sensitive strings encrypted).
APP_MODULES = [
    "main_web.py",
    "frameflow_config.py",
    "setup_check.py",
    "waha_discovery.py",
    "updater.py",
    # The permission-gated background update flow (imported by main_web.py).
    "update_flow.py",
    # Portable paths + the runtime anti-tamper check.  Both ship inside the
    # exe; obfuscating them keeps the data-folder layout and the manifest
    # rules out of a plain-text read of the bundle.
    "app_paths.py",
    "integrity.py",
]

#: App packages that ship inside the executable.  **Every** ``.py`` inside
#: these trees is obfuscated - including the ``__init__.py`` files.
#:
#: A hard-coded file list used to miss modules such as ``ocr/cache.py``,
#: ``ocr/preprocess.py`` and the whole ``labels/`` package.  PyInstaller then
#: pulled those in *unobfuscated* from the source tree (a protection leak)
#: and the protected build broke at runtime.  Walking the packages keeps the
#: protected tree complete by construction.
APP_PACKAGES = [
    "core",
    "ocr",
    "extractor",
    "output",
    "state",
    "whatsapp",
    "auto_reply",
    "labels",
    # The activation gate ships in the exe, so it has to be protected like any
    # other app package.  It was missing from this list while the licensing
    # code lived only in the source tree: PyInstaller still found `licence`
    # (the spec runs from the repo root), so the protected build quietly
    # carried the whole gate as plain, readable source.
    #
    # `keymaker/` must NEVER be listed: it holds the seller's private Ed25519
    # signing key.  `tests/test_obfuscation_manifest.py` pins both halves.
    #
    # The strict HWID licence system (`msguard/` + `client_guard/`) is the
    # customer half of the same gate: `main_web.py` imports `client_guard`
    # directly, and `admin_keymaker/` (the seller's KeyMaker, which holds the
    # **RSA private key**) must never be listed either.
    "licence",
    "msguard",
    "client_guard",
]

#: Per-build keystream seed.
#:
#: This used to be a single global XOR constant (``KEY = 0x5C``), which made
#: every protected string trivially recoverable with one byte of algebra.  The
#: mask is now a SHA-256 keystream over a random per-build seed, so a recovered
#: plaintext says nothing about the next one and there is no fixed byte to try.
#: The seed is generated once per build (``tools/build_client_release.py`` sets
#: ``ORDERCART_BUILD_SEED``) and embedded in the ``_d`` helper of every module
#: that carries encrypted literals; the cipher is deliberately self-contained so
#: a module can be imported with no shared runtime state.
SEED_ENV = "ORDERCART_BUILD_SEED"


def build_seed() -> str:
    """The seed for this build - random unless the driver supplied one."""
    seed = os.environ.get(SEED_ENV, "").strip()
    if not seed:
        seed = secrets.token_hex(16)
        os.environ[SEED_ENV] = seed
    return seed


SEED = build_seed()
KEYSTREAM = hashlib.sha256(SEED.encode("utf-8")).digest()


def xor_encrypt(s: str) -> bytes:
    """Encrypt a string with this build's keystream."""
    data = s.encode("utf-8")
    n = len(KEYSTREAM)
    return bytes([b ^ KEYSTREAM[i % n] for i, b in enumerate(data)])


class DocstringAndCommentStripper(ast.NodeTransformer):
    """AST transformer that removes docstrings from modules, classes, and functions."""

    def _strip_docstring(self, node):
        if (
            node.body
            and isinstance(node.body[0], ast.Expr)
            and isinstance(node.body[0].value, ast.Constant)
            and isinstance(node.body[0].value.value, str)
        ):
            node.body = node.body[1:]
            if not node.body:
                node.body = [ast.Pass()]
        return node

    def visit_Module(self, node):
        self.generic_visit(node)
        return self._strip_docstring(node)

    def visit_FunctionDef(self, node):
        self.generic_visit(node)
        return self._strip_docstring(node)

    def visit_AsyncFunctionDef(self, node):
        self.generic_visit(node)
        return self._strip_docstring(node)

    def visit_ClassDef(self, node):
        self.generic_visit(node)
        return self._strip_docstring(node)

class DebugLogStripper(ast.NodeTransformer):
    """Remove ``logger.debug(...)`` calls from the protected tree.

    Debug lines are developer navigation aids: they name internal helpers and
    leak the shape of the pipeline to anyone reading the bundle.  They are
    standalone expression statements, so dropping the statement cannot change
    behaviour (the logging framework already filters them out in a shipped
    build, where no handler listens at DEBUG level).
    """

    @staticmethod
    def _is_debug_call(node: ast.AST) -> bool:
        if not isinstance(node, ast.Call):
            return False
        func = node.func
        if not isinstance(func, ast.Attribute):
            return False
        if func.attr not in {"debug", "log_debug"}:
            return False
        owner = func.value
        name = owner.id if isinstance(owner, ast.Name) else getattr(owner, "attr", "")
        return "log" in str(name).lower()

    def visit_Expr(self, node):
        self.generic_visit(node)
        if self._is_debug_call(node.value):
            # ``Pass`` keeps an otherwise-empty block (if/for/try) valid.
            return ast.copy_location(ast.Pass(), node)
        return node


class SensitiveStringEncryptor(ast.NodeTransformer):
    """AST transformer that encrypts sensitive strings (URLs, API keys, regexes)."""

    def __init__(self):
        super().__init__()
        self.count = 0
        self.in_joined_str = False

    def visit_JoinedStr(self, node):
        prev = self.in_joined_str
        self.in_joined_str = True
        self.generic_visit(node)
        self.in_joined_str = prev
        return node

    def visit_Constant(self, node):
        if self.in_joined_str:
            return node
        if isinstance(node.value, str) and len(node.value) >= 4:
            val = node.value
            # Target URLs, API keys, and regex patterns
            if any(k in val for k in ["http://", "https://", "AIzaSy", "\\d", "(?", "\\b", "ordercart"]):
                self.count += 1
                enc_bytes = xor_encrypt(val)
                call_node = ast.Call(
                    func=ast.Name(id="_d", ctx=ast.Load()),
                    args=[ast.Constant(value=enc_bytes)],
                    keywords=[]
                )
                return ast.copy_location(call_node, node)
        return node

def obfuscate_python_source(src_text: str) -> str:
    """Parse python source, remove docstrings, and encrypt sensitive strings."""
    try:
        tree = ast.parse(src_text)

        # 1. Strip docstrings
        stripper = DocstringAndCommentStripper()
        tree = stripper.visit(tree)

        # 1b. Drop developer-only debug logging
        tree = DebugLogStripper().visit(tree)

        # 2. Encrypt sensitive strings
        encryptor = SensitiveStringEncryptor()
        tree = encryptor.visit(tree)

        # If strings were encrypted, insert decryption helper AFTER any __future__ imports
        if encryptor.count > 0:
            # The helper must be self-contained: it carries this build's
            # keystream inline so a module can be imported with no shared
            # runtime state.  (The old version interpolated an undefined
            # ``KEY``, so every protected module raised NameError at import.)
            ks_literal = "b'" + "".join(f"\\x{b:02x}" for b in KEYSTREAM) + "'"
            helper_src = (
                f"def _d(b, _k={ks_literal}):\n"
                "    _n = len(_k)\n"
                "    return bytes([x ^ _k[i % _n] for i, x in enumerate(b)])"
                ".decode('utf-8', errors='ignore')\n"
            )
            helper_ast = ast.parse(helper_src).body[0]
            insert_pos = 0
            for idx, node in enumerate(tree.body):
                if isinstance(node, ast.ImportFrom) and node.module == "__future__":
                    insert_pos = idx + 1
            tree.body.insert(insert_pos, helper_ast)

        ast.fix_missing_locations(tree)
        cleaned_code = ast.unparse(tree)
        return cleaned_code
    except Exception as e:
        # Task 3.1: fail CLOSED.  The old behaviour returned the original
        # source on any parse error, silently shipping unobfuscated code
        # (docstrings, regexes, the Lens endpoint) with only a warning line.
        # A release build must stop here instead.
        raise RuntimeError(
            f"obfuscation failed on this module ({e}) - refusing to build with "
            "unprotected source; fix the parse error and rebuild"
        ) from e

def minify_javascript(js_code: str) -> str:
    """Strip comments, indentation and blank lines from ``ui/app.js``.

    Deliberately conservative: identifiers are never renamed and expressions
    are never rewritten.  The UI is DOM-driven (``$("#id")`` lookups from both
    sides of the bridge), so a semantic minifier buys little and can only
    break it.  What does go away is everything a reader uses to navigate the
    file - banner comments, indentation and blank lines.

    Only comments that **begin** a line are removed, and only while the scan
    is outside a string / template literal.  A trailing comment, a regex
    literal such as ``/\\/\\//`` and a multi-line template are all left exactly
    as they were - the first version of this function tried to strip ``//``
    anywhere and cut a regex in half.
    """
    quote: str | None = None
    in_block = False
    kept: list[str] = []

    for raw in js_code.splitlines():
        line = raw.strip()

        if in_block:
            end = line.find("*/")
            if end < 0:
                continue
            line = line[end + 2:].strip()
            in_block = False
            if not line:
                continue

        if quote is None:
            # Drop whole-line comments (repeatedly: a banner may stack).
            while line.startswith("//") or line.startswith("/*"):
                if line.startswith("//"):
                    line = ""
                    break
                end = line.find("*/", 2)
                if end < 0:
                    in_block = True
                    line = ""
                    break
                line = line[end + 2:].strip()

        if not line:
            continue

        kept.append(line)

        # Track string / template state so a ``//`` or ``/*`` inside a
        # multi-line template is never mistaken for a comment.
        index = 0
        while index < len(line):
            char = line[index]
            if quote is not None:
                if char == "\\":
                    index += 2
                    continue
                if char == quote:
                    quote = None
            elif char in ("'", '"', "`"):
                quote = char
            index += 1

    return "\n".join(kept)

def _remove_readonly(func, path, _exc):
    """Retry a failing delete after clearing the ReadOnly bit.

    ``shutil.copy2`` preserves permissions, so a read-only source asset such
    as ``ui/logo.png`` lands in ``build_protected`` read-only too.  Windows
    then refuses to unlink it and every later run dies in ``rmtree`` before
    building anything.
    """
    os.chmod(path, stat.S_IWRITE)
    func(path)


def build_protected_tree(src_root: Path, target_dir: Path):
    """Build the protected source tree into target_dir."""
    print(f"[*] Preparing protected build directory: {target_dir}")
    if target_dir.exists():
        if sys.version_info >= (3, 12):
            shutil.rmtree(target_dir, onexc=_remove_readonly)
        else:
            shutil.rmtree(target_dir, onerror=_remove_readonly)
    target_dir.mkdir(parents=True, exist_ok=True)

    # 1. Process Python modules
    def _protect(rel_path_str: str) -> None:
        """Obfuscate one module into the protected tree."""
        src_file = src_root / rel_path_str
        if not src_file.exists():
            return
        dest_file = target_dir / rel_path_str
        dest_file.parent.mkdir(parents=True, exist_ok=True)

        content = src_file.read_text(encoding="utf-8")
        obfuscated = obfuscate_python_source(content)
        dest_file.write_text(obfuscated, encoding="utf-8")
        print(f"  [+] Protected Python module: {rel_path_str}")

    for rel_path_str in APP_MODULES:
        _protect(rel_path_str)

    for package in APP_PACKAGES:
        pkg_dir = src_root / package
        if not pkg_dir.is_dir():
            continue
        for py_file in sorted(pkg_dir.rglob("*.py")):
            _protect(str(py_file.relative_to(src_root)).replace("\\", "/"))

    # 2. Copy and minify UI assets
    #
    # rglob, not iterdir: ``ui/fonts/`` holds the @font-face files that
    # ``ui/style.css`` loads with a relative ``url("fonts/...")``.  A flat
    # iterdir silently dropped the whole folder, so a protected build rendered
    # in the system fallback face while the plain build looked correct - the
    # one visual difference between the two bundles.
    ui_src = src_root / "ui"
    ui_dest = target_dir / "ui"
    ui_dest.mkdir(parents=True, exist_ok=True)

    #: Local mockups that live in ``ui/`` but are never served by the app.
    ui_skip = {"_preview.html"}

    for item in sorted(ui_src.rglob("*")):
        if item.is_dir() or "__pycache__" in item.parts:
            continue
        rel = item.relative_to(ui_src)
        if rel.as_posix() in ui_skip:
            continue
        dest_item = ui_dest / rel
        dest_item.parent.mkdir(parents=True, exist_ok=True)
        if item.suffix == ".js":
            js_code = item.read_text(encoding="utf-8")
            minified = minify_javascript(js_code)
            dest_item.write_text(minified, encoding="utf-8")
            print(f"  [+] Minified JavaScript: ui/{rel.as_posix()}")
        else:
            shutil.copy2(item, dest_item)
            print(f"  [+] Copied UI asset: ui/{rel.as_posix()}")

    # 3. Copy top-level required support files
    for support_file in ["app.ico", "config.example.yaml", "VERSION", "build_info.json"]:
        p = src_root / support_file
        if p.exists():
            shutil.copy2(p, target_dir / support_file)

    # 4. The first-run wizard launches this script from the bundle
    setup_script = src_root / "installer" / "waha-setup.ps1"
    if setup_script.exists():
        (target_dir / "installer").mkdir(parents=True, exist_ok=True)
        shutil.copy2(setup_script, target_dir / "installer" / "waha-setup.ps1")
        print("  [+] Copied installer/waha-setup.ps1")

    print("[*] Protected source tree built successfully.\n")

if __name__ == "__main__":
    root = Path(__file__).resolve().parent.parent
    dest = root / "build_protected"
    build_protected_tree(root, dest)