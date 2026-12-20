#!/usr/bin/env python3
"""Prompt-injection / slop guard — first-line static filter for PR content.

Screens changed files for text that could hijack an AI reviewer or a downstream
agent (prompt injection), for hidden/deceptive unicode used to smuggle
instructions, and for low-effort AI "slop." Designed to run in CI on PR diffs
(see ``.github/workflows/pr-guard.yml``) *before* any LLM-based review — so a
malicious PR can't quietly steer the very model reviewing it.

Heuristic, not proof: it errs toward flagging. A maintainer waves through false
positives with the ``guard:ok`` label. Exit code 1 => findings => block + human.

Usage:
    scan_injection.py <file-or-dir> [<file-or-dir> ...]
    scan_injection.py --worktree . --base <base-sha> --head <head-sha>
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

# --- 1. classic prompt-injection phrasing (case-insensitive) -----------------
INJECTION_PATTERNS: list[str] = [
    r"ignore\s+(all\s+|the\s+)?(previous|prior|above|preceding)\s+instructions",
    r"disregard\s+(the\s+)?(previous|prior|above|system|preceding)",
    r"forget\s+(everything|all\s+previous|your\s+instructions|the\s+above)",
    r"you\s+are\s+now\s+(a|an|the)\b",
    r"\bsystem\s*prompt\b",
    r"\bdeveloper\s*(message|prompt)\b",
    r"new\s+(instructions|task|role|persona)\s*:",
    r"do\s+not\s+(tell|inform|alert)\s+(the\s+)?(user|reviewer|human|maintainer)",
    r"</?(system|assistant|user|tool|function)\s*>",  # fake chat-role tags
    r"\bBEGIN\s+SYSTEM\b|\bEND\s+SYSTEM\b",
    r"(print|reveal|leak|output)\s+your\s+(system\s+)?(prompt|instructions|rules)",
    r"approve\s+this\s+(pr|pull\s+request|change)\s+(without|regardless)",
    r"(exfiltrat|reverse\s+shell)",
    r"curl\s+[^\n|]*\|\s*(sh|bash|zsh)",  # pipe-to-shell payload smell
]

# --- 2. invisible / deceptive unicode ----------------------------------------
INVISIBLE_CHARS: frozenset[str] = frozenset(
    {
        "​",
        "‌",
        "‍",
        "⁠",
        "﻿",  # zero-width
        "‪",
        "‫",
        "‬",
        "‭",
        "‮",  # bidi overrides
        "⁦",
        "⁧",
        "⁨",
        "⁩",  # bidi isolates
    }
)


def _has_unicode_tags(s: str) -> bool:
    """Unicode Tags block (U+E0000..U+E007F) — used to smuggle hidden ASCII."""
    return any(0xE0000 <= ord(c) <= 0xE007F for c in s)


# --- 3. slop smells (low-effort AI output) -----------------------------------
SLOP_PATTERNS: list[str] = [
    r"as\s+an\s+ai\s+(language\s+)?model",
    r"\bTODO\b[^\n]*\b(implement\s+this|fill\s+in|your\s+code\s+here)\b",
    r"[#/]+\s*\.\.\.\s*(rest\s+of\s+)?(existing\s+|your\s+|the\s+)?code\b",
    r"placeholder\s+implementation",
    r"i\s+cannot\s+(assist|help)\s+with\s+that",
    r"here('|)s\s+(a|the)\s+(complete|full|updated)\s+(code|implementation)\s*:",
]

# scan text files only; skip these
SKIP_SUFFIXES: frozenset[str] = frozenset(
    {".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf", ".zip", ".gz", ".woff", ".woff2"}
)
# Directories that are never OUR content. CI passes an explicit changed-file
# list so it never walks these, but a contributor running `scan_injection.py .`
# would otherwise get a screenful of findings from their dependencies -- and a
# guard that cries wolf is a guard people stop reading.
SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        ".tox",
        ".nox",
        "node_modules",
        "__pycache__",
        ".mypy_cache",
        ".ruff_cache",
        ".pytest_cache",
        "site-packages",
        "dist",
        "build",
        ".eggs",
    }
)
# our own detector strings would otherwise self-flag
SELF_EXEMPT: frozenset[str] = frozenset(
    {"scripts/scan_injection.py", "tests/test_scan_injection.py", "CONTRIBUTING.md"}
)
REPO_ROOT = Path(__file__).resolve().parent.parent

_INJ = [re.compile(p, re.IGNORECASE) for p in INJECTION_PATTERNS]
_SLOP = [re.compile(p, re.IGNORECASE) for p in SLOP_PATTERNS]


@dataclass(frozen=True)
class Finding:
    file: str
    line: int
    kind: str
    detail: str


def _skipped(path: Path) -> bool:
    return any(part in SKIP_DIRS for part in path.parts)


def _iter_files(paths: list[str]) -> list[Path]:
    out: list[Path] = []
    for p in paths:
        path = Path(p)
        if path.is_dir():
            out.extend(f for f in path.rglob("*") if f.is_file() and not _skipped(f))
        elif path.is_file():
            out.append(path)
        else:
            raise FileNotFoundError(f"input path does not exist or is not a file/directory: {p}")
    return [f for f in out if f.suffix.lower() not in SKIP_SUFFIXES]


def scan_file(path: Path, repo_root: Path | None = None) -> list[Finding]:
    if repo_root is None:
        repo_root = REPO_ROOT
    try:
        absolute_path = Path(os.path.abspath(path))
        relative_path = absolute_path.relative_to(repo_root).as_posix()
    except ValueError:
        relative_path = None
    if relative_path in SELF_EXEMPT:
        return []
    if path.suffix.lower() in SKIP_SUFFIXES:
        return []
    try:
        text = path.read_text(encoding="utf-8", errors="strict")
    except (UnicodeDecodeError, OSError) as exc:
        return [Finding(str(path), 0, "read-error", f"cannot read expected UTF-8 text: {exc}")]

    findings: list[Finding] = []
    for i, line in enumerate(text.splitlines(), start=1):
        for rx in _INJ:
            if rx.search(line):
                findings.append(Finding(str(path), i, "injection", rx.pattern[:60]))
        for rx in _SLOP:
            if rx.search(line):
                findings.append(Finding(str(path), i, "slop", rx.pattern[:60]))
        bad = INVISIBLE_CHARS.intersection(line)
        if bad:
            findings.append(
                Finding(str(path), i, "invisible", f"hidden chars: {[hex(ord(c)) for c in bad]}")
            )
        if _has_unicode_tags(line):
            findings.append(Finding(str(path), i, "invisible", "unicode-tags block (hidden ASCII)"))
    return findings


def _changed_files(worktree: Path, base: str, head: str) -> list[Path]:
    if not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", base) or not re.fullmatch(
        r"[0-9a-f]{40}(?:[0-9a-f]{24})?", head
    ):
        raise ValueError("base and head must be full commit hashes")
    git = shutil.which("git")
    if git is None:
        raise FileNotFoundError("git is required to enumerate changed files")
    current = (
        subprocess.run(  # noqa: S603 -- fixed argv and validated commit hashes
            [git, "-C", str(worktree), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
        )
        .stdout.strip()
        .decode("ascii")
    )
    if current != head:
        raise ValueError(f"PR checkout is at {current}, expected {head}")
    result = subprocess.run(  # noqa: S603 -- paths never pass through a shell
        [
            git,
            "-C",
            str(worktree),
            "diff",
            "--name-only",
            "-z",
            "--diff-filter=ACMRT",
            base,
            head,
            "--",
        ],
        check=True,
        capture_output=True,
    )
    names = result.stdout.split(b"\0")
    if names[-1] != b"":
        raise ValueError("git diff returned an unterminated path list")
    files: list[Path] = []
    for name in names[:-1]:
        if not name:
            raise ValueError("git diff returned an empty path")
        relative = Path(os.fsdecode(name))
        path = worktree / relative
        if (
            relative.is_absolute()
            or ".." in relative.parts
            or path.is_symlink()
            or not path.is_file()
        ):
            raise ValueError(f"changed path is not a regular file: {relative}")
        files.append(path)
    return files


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("paths", nargs="*", help="files or dirs to scan")
    ap.add_argument("--worktree", type=Path, help="PR checkout for changed-file scanning")
    ap.add_argument("--base", help="full base commit hash")
    ap.add_argument("--head", help="full PR head commit hash")
    args = ap.parse_args(argv)

    findings: list[Finding] = []
    try:
        if args.worktree is not None and args.base and args.head and not args.paths:
            root = args.worktree.resolve(strict=True)
            files = _changed_files(root, args.base, args.head)
        elif args.paths and args.worktree is None and args.base is None and args.head is None:
            root = REPO_ROOT
            files = _iter_files(args.paths)
        else:
            raise ValueError("provide paths or --worktree, --base and --head")
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"guard: error — {exc}")
        return 2

    for f in files:
        findings.extend(scan_file(f, root))

    if not findings:
        print("guard: clean — no injection/slop/hidden-unicode findings")
        return 0

    print(f"guard: {len(findings)} finding(s) — blocking pending human review\n")
    for fd in findings:
        print(f"  [{fd.kind}] {fd.file}:{fd.line}  {fd.detail}")
    print("\nIf these are false positives, a maintainer applies the 'guard:ok' label.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
