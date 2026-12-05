"""OrderCart Native C Machine-Code Compiler.

Compiles critical proprietary modules into native Windows `.pyd` (x86_64 machine code DLLs).
Once compiled:
- The .py source file is deleted.
- Python imports the .pyd native DLL.
- Bytecode decompilers (pycdc, uncompyle6, etc.) cannot reverse it.
"""

import os
import subprocess
import sys
from pathlib import Path

MODULES_TO_COMPILE = [
    "ocr/proto.py",
    "ocr/lens.py",
    "extractor/rules.py",
    "extractor/parser.py",
]

def compile_modules(base_dir: Path):
    cache_dir = Path.cwd() / ".nuitka_cache"
    env = os.environ.copy()
    env["NUITKA_CACHE_DIR"] = str(cache_dir)

    python_exe = sys.executable

    for rel_path_str in MODULES_TO_COMPILE:
        target_file = base_dir / rel_path_str
        if not target_file.exists():
            continue

        target_dir = target_file.parent
        module_name = target_file.stem
        print(f"[*] Compiling {rel_path_str} to native C machine code...")

        cmd = [
            python_exe,
            "-m", "nuitka",
            "--module",
            str(target_file),
            f"--output-dir={target_dir}",
            "--assume-yes-for-downloads",
            "--no-pyi-file",
            "--remove-output",
        ]

        res = subprocess.run(cmd, env=env, capture_output=True, text=True)
        if res.returncode != 0:
            print(f"[!] Compilation failed for {rel_path_str}:\n{res.stderr}")
            sys.exit(1)

        # Look for the generated .pyd file
        pyd_files = list(target_dir.glob(f"{module_name}*.pyd"))
        if not pyd_files:
            print(f"[!] Error: No .pyd generated for {rel_path_str}")
            sys.exit(1)

        # Remove the original .py file so only the .pyd binary exists!
        target_file.unlink()
        print(f"  [+] Generated native machine-code binary: {pyd_files[0].name}")
        print(f"  [+] Removed plaintext source: {rel_path_str}")

if __name__ == "__main__":
    root = Path(__file__).resolve().parent.parent
    target = root / "build_protected"
    compile_modules(target)

