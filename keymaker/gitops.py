"""
keymaker/gitops.py
==================

Small, defensive wrapper around the ``git`` command line.

The seller's ``clients.json`` is versioned, so every mutation is committed
automatically with a message that reads like a changelog
(``Revoked: Priya Sharma``).  Two rules keep that safe:

* **Only the files KeyMaker owns are staged.**  The OrderCart working tree is
  often dirty; a stray ``git add -A`` would sweep unrelated edits into a
  licence commit.  Every call passes an explicit path list.
* **Nothing happens outside a repository.**  A portable copy of KeyMaker works
  fine without git - the caller gets ``skipped=True`` and prints a hint.

Pushing is never automatic unless asked (``--push`` or the interactive
``[y/N]`` prompt), so a demo run cannot publish anything by accident.
"""

from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, List, Optional, Sequence


@dataclass
class GitResult:
    """Outcome of a git step: ``ok`` = it worked, ``skipped`` = nothing to do."""

    ok: bool
    skipped: bool = False
    detail: str = ""


def _run(args: Sequence[str], cwd: Path, timeout: int = 30) -> subprocess.CompletedProcess:
    """Run git without a shell, capturing text output."""
    return subprocess.run(
        list(args),
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        shell=False,
    )


def repo_root(path: Path | str) -> Optional[Path]:
    """The working-tree root containing ``path``, or None when not a repo."""
    try:
        result = _run(["git", "rev-parse", "--show-toplevel"], Path(path))
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    root = result.stdout.strip()
    return Path(root) if root else None


def _relative(root: Path, paths: Iterable[Path | str]) -> List[str]:
    """Repo-relative POSIX paths, dropping anything outside the repository."""
    result: List[str] = []
    for item in paths:
        try:
            result.append(Path(item).resolve().relative_to(root).as_posix())
        except ValueError:
            continue
    return sorted(set(result))


def commit(
    workdir: Path | str,
    paths: Iterable[Path | str],
    message: str,
) -> GitResult:
    """Stage exactly ``paths`` and commit them with ``message``.

    Returns ``skipped`` when the repo is absent or those files are already
    clean, so ``init``/repeated commands never create empty commits.
    """
    root = repo_root(workdir)
    if root is None:
        return GitResult(True, True, "not a git repository")

    relative = _relative(root, paths)
    if not relative:
        return GitResult(True, True, "nothing to commit")

    # Is there really a change in *these* files?  (Unrelated dirty files in the
    # OrderCart tree must not count.)
    try:
        status = _run(["git", "status", "--porcelain", "--", *relative], root)
        if status.returncode != 0:
            return GitResult(False, False, status.stderr.strip() or "git status failed")
        if not status.stdout.strip():
            return GitResult(True, True, "nothing to commit")

        added = _run(["git", "add", "--", *relative], root)
        if added.returncode != 0:
            return GitResult(False, False, added.stderr.strip() or "git add failed")

        # The pathspec on commit keeps other staged files out of this commit.
        result = _run(
            ["git", "commit", "-m", _clean_message(message), "--", *relative],
            root,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return GitResult(False, False, f"git failed: {exc}")

    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        return GitResult(False, False, detail or "git commit failed")
    first_line = (result.stdout or "").strip().splitlines()
    return GitResult(True, False, first_line[0] if first_line else "committed")


def _clean_message(message: str) -> str:
    """One line, no leading/trailing space, at most 72 characters."""
    text = " ".join((message or "KeyMaker update").split())
    return text[:72]


def push(workdir: Path | str, timeout: int = 60) -> GitResult:
    """``git push`` the current branch; an offline / no-remote failure is data."""
    root = repo_root(workdir)
    if root is None:
        return GitResult(True, True, "not a git repository")
    try:
        result = _run(["git", "push"], root, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return GitResult(False, False, f"git push failed: {exc}")
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()
        return GitResult(False, False, detail[-1] if detail else "git push failed")
    return GitResult(True, False, "pushed")


def ahead(workdir: Path | str, paths: Iterable[Path | str] | None = None) -> Optional[int]:
    """How many local commits are **not** on the upstream branch yet.

    Publishing the ledger is useless while the commit sits on this PC: the
    customer's app downloads the file over HTTP, so only a pushed commit can
    reach it.  That exact gap - "Add client: jeetu" committed, never pushed -
    is why a freshly issued key answered *"that licence key is not in the
    seller's list"*.  This turns the gap into a number the callers can warn
    about.

    Returns ``None`` when it cannot be answered (no repo, no remote, no
    upstream, git missing) - never raises, because it only drives a hint.
    """
    root = repo_root(workdir)
    if root is None:
        return None
    try:
        if paths is None:
            result = _run(["git", "rev-list", "--count", "@{u}..HEAD"], root)
        else:
            relative = _relative(root, paths)
            if not relative:
                return None
            result = _run(
                ["git", "rev-list", "--count", "@{u}..HEAD", "--", *relative], root
            )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    try:
        return int((result.stdout or "0").strip() or 0)
    except ValueError:
        return None


def offer_push(
    workdir: Path | str,
    *,
    mode: str = "ask",
    input_fn=input,
    stream=sys.stdout,
    interactive: Optional[bool] = None,
) -> GitResult:
    """Prompt (or force/skip) the push step.

    ``mode`` is ``"ask"`` (prompt only in a real terminal), ``"yes"``
    (``--push``) or ``"no"`` (``--no-push``).
    """
    if mode == "no":
        return GitResult(True, True, "push skipped")
    if interactive is None:
        interactive = sys.stdin.isatty()

    if mode == "ask":
        if not interactive:
            return GitResult(True, True, "push skipped (not a terminal)")
        try:
            answer = input_fn("Push these commits to the remote? [y/N] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            return GitResult(True, True, "push skipped")
        if answer not in ("y", "yes"):
            return GitResult(True, True, "push skipped")

    result = push(workdir)
    return result
