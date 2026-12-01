"""Is the harness still running?

Wiping a session store out from under a live writer is the one way this tool
can *corrupt* rather than reset: several harnesses keep history in WAL-mode
SQLite (Hermes ``state.db``, Codex's ``*.sqlite``), where deleting the ``-wal``
sidecar mid-write leaves a torn database rather than a clean slate.

Detection is two-tier. Where a harness publishes its own pid (Claude Code's
``sessions/<pid>.json``, Grok Build's ``leader.lock``) we read it and check
that the process is actually alive -- exact, and immune to stale files from a
crashed run. Everywhere else we fall back to matching command lines, which is
fuzzy. So this is an explicit **best-effort advisory**, and it is honest
about that:

- a positive result ("looks like it's running") is a strong signal,
- a negative result is NOT proof that nothing is running.

``wipe --commit`` warns on a positive; ``--force`` proceeds anyway. We never
silently skip the check, and we never claim certainty we don't have.
"""

from __future__ import annotations

import csv
import json
import os
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePath

#: Harnesses that publish a pid: a glob of files whose name (or JSON body)
#: identifies a live process. This is the STRONG signal -- a live pid means
#: the harness is running, no guessing. Verified against the upstream
#: layouts (Claude Code's sessions/<pid>.json, Grok Build's leader.lock).
PID_SOURCES: dict[str, tuple[str, ...]] = {
    "claude-code": (
        "$CLAUDE_CONFIG_DIR/sessions/*.json",
        "~/.claude/sessions/*.json",
        "~/.claude/ide/*.lock",
    ),
    "grok-build": (
        "$GROK_HOME/leader*.lock",
        "~/.grok/leader*.lock",
    ),
    "opencode": (
        "$XDG_STATE_HOME/opencode/server.json",
        "~/.local/state/opencode/server.json",
        "$XDG_STATE_HOME/opencode/locks/*.lock/meta.json",
        "~/.local/state/opencode/locks/*.lock/meta.json",
    ),
}

#: process-name fragments per preset id -- the WEAK fallback, used only where
#: no pid file exists. Matched against executable identity or a supported
#: interpreter entry point.
PROCESS_HINTS: dict[str, tuple[str, ...]] = {
    "codex": ("codex",),
    "hermes": ("hermes",),
    "scion": ("scion",),
    "venice-web": ("Google Chrome", "chrome", "firefox", "Brave Browser", "msedge"),
}

#: WAL sidecars: if these exist, a writer either is live or died uncleanly.
_WAL_SUFFIXES = ("-wal", "-shm")

#: stands in for hand-configured [targets] paths, which belong to no preset
#: (no process/pid contract is known for them -- only sidecars can fire).
TARGETS_PSEUDO_PRESET = "configured targets"


@dataclass(frozen=True)
class Liveness:
    """What we could tell about a harness still holding its state open."""

    preset_id: str
    likely_running: bool
    reasons: tuple[str, ...] = ()

    @property
    def advice(self) -> str:
        return (
            f"{self.preset_id} looks like it is RUNNING -- close it before "
            "wiping its session store, or pass --force"
        )


def _pid_is_alive(pid: int) -> bool:
    """Does a process with this pid exist? (Not whether we may signal it.)"""
    if pid <= 0:
        return False
    if os.name == "nt":
        exe = shutil.which("tasklist")
        if not exe:
            return False
        try:
            out = subprocess.run(  # noqa: S603 -- absolute path, fixed argv
                [exe, "/fi", f"PID eq {pid}", "/nh"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            ).stdout
        except (OSError, subprocess.SubprocessError):
            return False
        return str(pid) in out
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by someone else
    except OSError:
        return False
    return True


def _pids_from(templates: tuple[str, ...]) -> list[tuple[int, str]]:
    """(pid, source) pairs from a harness's pid files -- live ones only.

    The pid may be the filename stem (Claude Code's ``sessions/<pid>.json``)
    or a ``pid`` field in a JSON body (its ``ide/<port>.lock``), or the
    entire body of a plain-integer lock file. Stale files
    from a crashed run are common, so every pid is checked for liveness --
    a leftover file must not block a wipe forever.
    """
    out: list[tuple[int, str]] = []
    for template in templates:
        expanded = Path(os.path.expandvars(template)).expanduser()
        if "$" in str(expanded):  # unset env var -- skip, don't glob a literal '$'
            continue
        for path in sorted(_glob(expanded)):
            pids: set[int] = set()
            if path.stem.isdigit():
                pids.add(int(path.stem))
            try:
                body = json.loads(path.read_text(encoding="utf-8"))
                if type(body) is int:
                    pids.add(body)
                elif isinstance(body, dict) and type(body.get("pid")) is int:
                    pids.add(body["pid"])
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                pass  # a lock file need not be JSON
            for pid in pids:
                if pid != os.getpid() and _pid_is_alive(pid):
                    out.append((pid, str(path)))
    return out


def _glob(pattern: Path) -> list[Path]:
    import glob as globmod

    return [Path(m) for m in globmod.glob(str(pattern))]


#: Test hook: with the process scan on, a developer machine has dozens of
#: processes whose command line contains "claude", so a test that seeds a WAL
#: sidecar would pass no matter what. Setting this lets a test prove the
#: sidecar itself is what trips the guard.
ENV_DISABLE_PROCESS_SCAN = "NEURAILYZER_DISABLE_PROCESS_SCAN"


def _running_process_hits(fragments: tuple[str, ...]) -> list[str]:
    """Best-effort process scan. Empty list on any platform we can't ask."""
    hits: list[str] = []
    if os.environ.get(ENV_DISABLE_PROCESS_SCAN):
        return hits
    if os.name == "nt":
        exe = shutil.which("tasklist")
        cmd = [exe, "/fo", "csv", "/nh"] if exe else None
    else:
        exe = shutil.which("ps")
        cmd = [exe, "-eo", "pid=,command="] if exe else None
    if not cmd:
        return hits
    try:
        out = subprocess.run(  # noqa: S603 -- absolute path from shutil.which, fixed argv
            cmd, capture_output=True, text=True, timeout=10, check=False
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return hits
    # Exclude OURSELVES by pid. Matching on the substring "neurailyzer"
    # instead would blind the guard to any harness launched from a directory
    # with that name -- exactly the machine where someone runs this tool.
    mine = {os.getpid(), os.getppid()}
    tasklist_rows = (
        [row for row in csv.reader(out.splitlines()) if len(row) >= 2 and row[1].strip().isdigit()]
        if os.name == "nt"
        else []
    )
    if tasklist_rows:
        for row in tasklist_rows:
            if int(row[1]) in mine:
                continue
            for frag in fragments:
                if _name_matches(row[0], frag):
                    hits.append(frag)
                    break
    else:
        # ps's comm field is the OS process identity. Unlike the rendered
        # command line, it keeps a macOS executable's spaces intact.
        try:
            names = subprocess.run(  # noqa: S603 -- absolute path, fixed argv
                [cmd[0], "-eo", "pid=,comm="],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            ).stdout
        except (OSError, subprocess.SubprocessError):
            names = ""
        identities: dict[int, str] = {}
        for line in names.splitlines():
            identity_pid, sep, identity = line.strip().partition(" ")
            if sep and identity_pid.isdigit():
                identities[int(identity_pid)] = identity.strip()
        for line in out.splitlines():
            pid_text, sep, command = line.strip().partition(" ")
            if not sep or not pid_text.isdigit():
                continue
            pid = int(pid_text)
            if pid in mine:
                continue
            # Check the OS identity first: a later argument can contain an
            # unmatched quote, which must not hide a live executable.
            matched = next(
                (frag for frag in fragments if _name_matches(identities.get(pid, ""), frag)),
                None,
            )
            if matched is not None:
                hits.append(matched)
                continue
            # ps renders raw argv, not shell syntax. A quote in a later
            # argument must not invalidate the executable or entry point.
            try:
                argv = shlex.split(command)
            except ValueError:
                argv = command.split()
            if not argv:
                continue
            for frag in fragments:
                if _name_matches(argv[0], frag) or _interpreter_matches(argv, frag):
                    hits.append(frag)
                    break
    return sorted(set(hits))


def _name_matches(path: str, fragment: str) -> bool:
    """Match an executable basename, including a platform executable suffix."""
    name = PurePath(path.strip('"')).name.casefold()
    hint = fragment.casefold()
    return name == hint or name == hint + ".exe"


def _interpreter_matches(argv: list[str], fragment: str) -> bool:
    """Recognize only a Python module/script or Node script in argv's entry slot."""
    if len(argv) < 2:
        return False
    program = PurePath(argv[0]).name.casefold()
    args = argv[1:]
    if program == "env" and args:
        program, args = PurePath(args[0]).name.casefold(), args[1:]
    python = re.fullmatch(r"(?:pythonw?|pypy)(?:\d+(?:\.\d+)?)?", program) is not None
    node = program in {"node", "nodejs"}
    if not (python or node) or not args:
        return False
    if python:
        while args and args[0] in {"-u", "-B", "-E", "-I", "-s", "-S", "-O", "-OO", "-q"}:
            args = args[1:]
    if not args:
        return False
    hint = fragment.casefold()
    if python and len(args) >= 2 and args[0] == "-m":
        return args[1].casefold() == hint
    suffixes = (".py", ".pyw") if python else (".js", ".mjs", ".cjs")
    return PurePath(args[0]).name.casefold() in {hint + suffix for suffix in suffixes}


def _open_wal_sidecars(roots: tuple[Path, ...], limit: int = 10) -> list[str]:
    """SQLite -wal/-shm files under the targets (live writer or unclean exit).

    Stops at *limit* hits rather than materializing a whole tree: on a real
    ~/.claude this walk would otherwise stat a gigabyte of transcripts on
    every wipe, once per enabled preset.
    """
    found: list[str] = []
    for root in roots:
        if not root.exists():
            continue
        if root.is_file():
            if root.name.endswith(_WAL_SUFFIXES):
                found.append(str(root))
            continue
        for path in root.rglob("*"):
            if path.name.endswith(_WAL_SUFFIXES) and path.is_file():
                found.append(str(path))
                if len(found) >= limit:
                    return sorted(found)
    return sorted(found)


def check(preset_id: str, roots: tuple[Path, ...] = ()) -> Liveness:
    """Best-effort: does *preset_id* look like it is currently running?

    Prefers the harness's own pid files where it publishes them (exact), and
    falls back to command-line matching (fuzzy) only where it doesn't.
    """
    reasons: list[str] = []
    pid_hits = _pids_from(PID_SOURCES.get(preset_id, ()))
    for pid, source in pid_hits:
        reasons.append(f"live process {pid} recorded in {source}")
    if not pid_hits and preset_id not in PID_SOURCES:
        for hit in _running_process_hits(PROCESS_HINTS.get(preset_id, ())):
            reasons.append(f"a process matching {hit!r} is running")
    for sidecar in _open_wal_sidecars(roots):
        reasons.append(f"SQLite write-ahead file present: {sidecar}")
    return Liveness(preset_id=preset_id, likely_running=bool(reasons), reasons=tuple(reasons))


def check_enabled(
    preset_ids: list[str],
    roots: tuple[Path, ...] = (),
    roots_by_preset: dict[str, tuple[Path, ...]] | None = None,
) -> list[Liveness]:
    """Check every enabled preset; only positives come back.

    Pass *roots_by_preset* so a WAL sidecar is blamed on the harness that
    actually owns it -- otherwise one sidecar under Codex's tree reports
    every enabled preset as running, naming harnesses the user may not even
    have installed.
    """
    out = []
    claimed: set[Path] = set()
    for pid in preset_ids:
        scoped = roots_by_preset.get(pid, ()) if roots_by_preset is not None else roots
        claimed.update(scoped)
        out.append(check(pid, scoped))
    # Roots configured by hand belong to no preset. They still hold state a
    # live writer may own, so they are checked too -- scoping the sidecar
    # search per preset must not leave [targets] paths unguarded.
    unowned = tuple(r for r in roots if r not in claimed)
    if unowned:
        out.append(check(TARGETS_PSEUDO_PRESET, unowned))
    return [live for live in out if live.likely_running]
