"""Configuration: wipe targets, the keep-list, and snapshot settings.

Credentials are never stored here: remote wipers read least-privilege,
per-provider tokens from the ENVIRONMENT at call time (see DESIGN, Safety
rails). Keyring sourcing is not implemented.

Discovery order for the config file:

1. an explicit ``--config`` path,
2. the ``NEURAILYZER_CONFIG`` environment variable,
3. ``~/.neurailyzer/config.toml``.

A missing file is not an error — it yields an empty config (no targets), so
every command stays a safe no-op until the user opts state in.
"""

from __future__ import annotations

import contextlib
import fnmatch
import glob as globmod
import os
import sys
import tomllib
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

#: scopes that have a working adapter in this release (file-tree state).
#: ``memory`` is the harness's durable agent-written memory: every OTHER
#: scope keeps it, so only an explicit ``memory`` (or ``all``) forgets it.
FILE_SCOPES: tuple[str, ...] = ("session", "sandbox", "memory")
MEMORY_SCOPE = "memory"
#: provider-side stored state, configured via [remote.<provider>].
REMOTE_SCOPE = "remote"
#: scopes reserved by the design but without a shipped adapter yet.
PENDING_SCOPES: tuple[str, ...] = ("rag", "models")

DEFAULT_CONFIG_PATH = Path("~/.neurailyzer/config.toml")
DEFAULT_SNAPSHOT_DIR = Path("~/.neurailyzer/snapshots")
DEFAULT_RETENTION = 20

ENV_CONFIG = "NEURAILYZER_CONFIG"


class ConfigError(ValueError):
    """The config file exists but can't be used. The message says why."""


def _expand(raw: str) -> Path:
    """Expand ``~`` and environment variables; resolve to an absolute path."""
    return Path(os.path.expandvars(raw)).expanduser().resolve()


#: Directories nobody means to hand to a wiper. A harness path that RESOLVES
#: into one of these is almost always an accident -- `~/.claude/downloads ->
#: ~/Downloads` is a natural thing to set up and a catastrophic thing to wipe.
_PRECIOUS_HOME_DIRS: tuple[str, ...] = (
    "Downloads",
    "Documents",
    "Desktop",
    "Pictures",
    "Music",
    "Movies",
    "Videos",
    "Public",
)


def _same(a: Path, b: Path) -> bool:
    """Path equality that respects the filesystem's case rules."""
    return _norm(a) == _norm(b)


def _within(path: Path, ancestor: Path) -> bool:
    return _same(path, ancestor) or any(_same(p, ancestor) for p in path.parents)


def _forbidden_target_reason(path: Path) -> str | None:
    """A target this broad is a config mistake, not a wipe request.

    Comparisons are case-insensitive where the filesystem is: on macOS
    ``~/downloads`` and ``~/Downloads`` are the same directory, so a
    byte-exact check would wave the dangerous spelling straight through.
    """
    home = Path.home().resolve()
    if _same(path, Path(path.anchor)):
        return "is a filesystem root"
    if _same(path, home):
        return "is your home directory"
    if any(_same(home, p) or _same(p, home) for p in [home, *home.parents]) and _within(home, path):
        return "contains your home directory"
    for name in _PRECIOUS_HOME_DIRS:
        candidate = home / name
        if _within(path, candidate):
            return (
                f"resolves inside {candidate} -- if a harness path links there, "
                "wipe the harness's own directory instead"
            )
    return None


#: Windows and (by default) macOS match filenames case-insensitively. NOTE:
#: os.path.normcase is a NO-OP on POSIX -- including macOS -- so relying on it
#: alone would leave macOS keep-lists case-sensitive and silently voidable.
_FOLD_CASE = sys.platform in ("win32", "darwin")


def _norm(path: Path | str) -> str:
    """Comparison key: case-folded where the filesystem is, NFC-normalized.

    `Path.resolve()` does NOT canonicalize case, so a keep entry spelled
    `~/projects` must still protect on-disk `~/Projects`. macOS also hands
    back NFD from the filesystem while a config file usually carries NFC.
    """
    text = unicodedata.normalize("NFC", str(path))
    text = os.path.normcase(text)  # also flips \\ to / on Windows
    return text.casefold() if _FOLD_CASE else text


def _spellings(path: Path) -> tuple[str, ...]:
    """Every way this path can legitimately be written: as given, and resolved.

    A keep entry may be a symlink whose destination is what the walker sees,
    or the reverse -- comparing only one spelling silently voids protection.
    """
    keys = {_norm(path)}
    with contextlib.suppress(OSError, RuntimeError):  # broken link / resolve loop
        keys.add(_norm(path.resolve()))
    return tuple(keys)


def _resolve_pattern(raw: str, expanded: Path) -> tuple[str, ...]:
    """Every spelling of a keep GLOB that should match on this machine.

    The split point comes from the RAW template, not the expanded path: the
    wildcards are the user's (``~/.claude/projects/*/memory``), while the
    expansion supplies text from the filesystem that may itself contain glob
    metacharacters. A home directory like ``/Users/me[1]`` would otherwise
    turn ``[1]`` into a character class and silently void the whole pattern --
    the keep-list failing open, which is the one direction it must never fail.

    Targets are stored resolved, so the resolved spelling is included too
    (stow/chezmoi put ``~/.claude`` in a dotfiles repo).
    """
    raw_parts = PurePosixPath(raw.replace(os.sep, "/")).parts
    wildcard_at = next(
        (i for i, part in enumerate(raw_parts) if any(c in part for c in "*?[")),
        len(raw_parts),
    )
    tail = raw_parts[wildcard_at:]
    if not tail:  # not a glob after all
        return (expanded.as_posix(),)

    exp_parts = PurePosixPath(expanded.as_posix()).parts
    if len(exp_parts) < len(tail):
        return (expanded.as_posix(),)
    prefix = Path(*exp_parts[: len(exp_parts) - len(tail)])

    out = {expanded.as_posix()}
    out.add(PurePosixPath(globmod.escape(str(prefix))).joinpath(*tail).as_posix())
    with contextlib.suppress(OSError, RuntimeError):
        resolved = prefix.resolve()
        out.add(PurePosixPath(str(resolved)).joinpath(*tail).as_posix())
        out.add(PurePosixPath(globmod.escape(str(resolved))).joinpath(*tail).as_posix())
    return tuple(out)


def _pattern_hits(path: Path, pattern: str) -> bool:
    """True if *path* or any ancestor matches the (absolute) glob *pattern*."""
    pat = _norm(pattern)
    for candidate in (path, *path.parents):
        for spelling in _spellings(candidate):
            if fnmatch.fnmatch(spelling, pat):
                return True
    return False


@dataclass(frozen=True)
class KeepList:
    """State that is NEVER wiped, no matter the scope.

    Matching is deliberately generous: a path is protected if EITHER its
    literal spelling or its resolved spelling matches a keep entry in either
    of ITS spellings, compared case-insensitively where the filesystem is.
    Every near-miss here is silent data loss, so the bias is toward keeping.
    """

    paths: tuple[Path, ...] = ()
    #: absolute glob patterns (POSIX separators), e.g. ``~/.claude/projects/*/memory``
    #: after expansion. Patterns protect matches created at ANY time, not just
    #: ones that existed when the config was loaded.
    patterns: tuple[str, ...] = ()
    collections: tuple[str, ...] = ()
    memory_keys: tuple[str, ...] = ()

    def _keys(self) -> set[str]:
        return {k for p in self.paths for k in _spellings(p)}

    def merged(self, other: KeepList | None) -> KeepList:
        """This list plus *other*'s entries (duplicates harmless)."""
        if other is None:
            return self
        return KeepList(
            paths=(*self.paths, *other.paths),
            patterns=(*self.patterns, *other.patterns),
            collections=(*self.collections, *other.collections),
            memory_keys=(*self.memory_keys, *other.memory_keys),
        )

    def as_record(self) -> dict[str, list[str]]:
        """A JSON-safe record of the path/pattern entries (for a manifest)."""
        return {"paths": [str(p) for p in self.paths], "patterns": list(self.patterns)}

    @classmethod
    def from_record(cls, data: object) -> KeepList | None:
        """Rebuild from ``as_record`` output; None when absent or malformed."""
        if not isinstance(data, Mapping):
            return None
        paths = data.get("paths", [])
        patterns = data.get("patterns", [])
        if not (isinstance(paths, list) and isinstance(patterns, list)):
            return None
        return cls(
            paths=tuple(Path(str(p)) for p in paths),
            patterns=tuple(str(p) for p in patterns),
        )

    def protects(self, path: Path) -> bool:
        """True if *path* is a keep entry, lives under one, or matches a pattern."""
        keys = self._keys()
        for candidate in (path, *path.parents):
            if keys.intersection(_spellings(candidate)):
                return True
        return any(_pattern_hits(path, pat) for pat in self.patterns)

    def shelters(self, path: Path) -> bool:
        """True if *path* contains a literal or currently matched glob entry."""
        here = set(_spellings(path))
        for kept in self.paths:
            for spelling in _spellings(kept):
                if spelling in here:
                    return True
                for parent in Path(spelling).parents:
                    if _norm(parent) in here:
                        return True
        for pattern in self.patterns:
            for match in globmod.iglob(pattern, recursive=True):
                matched = Path(match)
                if any(
                    _within(Path(spelling), Path(parent))
                    for spelling in _spellings(matched)
                    for parent in here
                ):
                    return True
        return False


@dataclass(frozen=True)
class Config:
    """NeurAIlyzer configuration (see README Configuration)."""

    #: the FULL keep-list: credentials, settings, the snapshot store AND every
    #: memory target. Anything that reads ``keep`` without asking for a scope
    #: gets the safe answer -- memory is protected.
    keep: KeepList = field(default_factory=KeepList)
    #: the keep-list WITHOUT the memory targets -- credentials, settings, the
    #: install, the snapshot store. Honoured by the ``memory`` scope's wiper
    #: and by RESTORE (a restore must be able to bring memory back after a
    #: memory wipe; the full ``keep`` would skip it). Never used by any other
    #: wiper.
    hard_keep: KeepList | None = None
    #: the memory entries alone (preset `memory` templates + [targets.memory]).
    #: Recorded into every snapshot so a restore can keep protecting memory
    #: even after the preset is disabled -- the protection travels with the
    #: restore point, not with whatever the config says today.
    memory_keep: KeepList = field(default_factory=KeepList)
    #: scope -> absolute target roots (FILE_SCOPES only).
    targets: Mapping[str, tuple[Path, ...]] = field(default_factory=dict)
    #: provider id -> enabled remote surfaces (see wipers/remote.py).
    remote: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    #: ids of the harness presets in play (drives the liveness guard).
    presets: tuple[str, ...] = ()
    #: what the enabled presets cannot clean -- printed on every wipe so a
    #: "verified" result is never read as more than it means.
    caveats: tuple[str, ...] = ()
    #: (as written, where it actually resolves) for targets that are symlinks
    #: -- surfaced in every plan so a redirected wipe is never a surprise.
    symlinked_targets: tuple[tuple[str, str], ...] = ()
    #: (preset, path, destination) for preset targets that resolve outside
    #: their own harness root. These are SKIPPED: a link out of the harness
    #: dir points at something that is not that harness's scratch.
    escaped_targets: tuple[tuple[str, str, str], ...] = ()
    #: (preset, path, destination) for MEMORY targets that are, or sit under,
    #: a symlink below the harness root. SKIPPED: a redirected memory dir
    #: would let `wipe memory` land on whatever the link points at.
    redirected_memory: tuple[tuple[str, str, str], ...] = ()
    snapshot_dir: Path = field(default_factory=lambda: DEFAULT_SNAPSHOT_DIR.expanduser().resolve())
    retention: int = DEFAULT_RETENTION
    #: where this config was loaded from (None = defaults, no file found).
    source: Path | None = None

    def roots_for(self, scope: str) -> tuple[Path, ...]:
        return tuple(self.targets.get(scope, ()))

    def keep_for(self, scope: str) -> KeepList:
        """The keep-list a wiper for *scope* must honour.

        Only the ``memory`` scope may touch memory; every other scope sees the
        full list. Fails closed: an unknown scope gets the full list too.
        """
        if scope != MEMORY_SCOPE:
            return self.keep
        # A Config built by hand (library use) that supplied `keep` but no
        # `hard_keep` must not hand the memory wiper an EMPTY keep-list: the
        # caller's protections hold for every scope until they say otherwise.
        return self.hard_keep if self.hard_keep is not None else self.keep


def _resolves_to(candidate: Path, target: Path) -> bool:
    """True if *candidate* is *target*: by spelling, by resolved identity, or
    by the filesystem's own word (``samefile``) -- so a case or Unicode
    variant of an ancestor on a case-insensitive volume is still that
    ancestor. Comparisons go through ``_same`` (case-folded where the
    filesystem folds, NFC-normalised), never raw string equality.
    """
    if _same(candidate, target):
        return True
    try:
        if _same(candidate.resolve(), target):
            return True
        return os.path.samefile(candidate, target)
    except OSError:
        return False


def _redirected_below_root(path: Path, roots_literal: set[Path], roots_resolved: set[Path]) -> bool:
    """True if *path* or any ancestor BELOW its harness root is a symlink.

    Walks up from the path. Reaching a harness root (by literal spelling or
    by resolved identity) ends the walk: the root itself may be a link (stow,
    chezmoi). A link anywhere beneath it redirects the target and is refused.
    """
    for cand in (path, *path.parents):
        if cand in roots_literal:
            return False
        # is_symlink BEFORE the resolved check: a link that points AT the
        # harness root would otherwise read as "reached the root" and pass --
        # the exact redirect this guard exists to catch.
        if cand.is_symlink():
            return True
        try:
            if cand.resolve() in roots_resolved:
                return False
        except OSError:
            return True  # cannot tell where it lands: refuse
    return False


def _parse_paths(section: str, value: object) -> tuple[Path, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ConfigError(f"[{section}] paths must be a list of strings")
    return tuple(_expand(v) for v in value)


def _is_glob(raw: str) -> bool:
    return any(c in raw for c in "*?[")


def _split_keep(section: str, value: object) -> tuple[tuple[Path, ...], tuple[str, ...]]:
    """Keep entries may be literal paths or glob patterns; sort them apart.

    Patterns are kept as expanded POSIX strings AND glob-resolved to real
    paths (existing matches also participate in shelter checks).
    """
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ConfigError(f"[{section}] paths must be a list of strings")
    paths: list[Path] = []
    patterns: list[str] = []
    for raw in value:
        expanded = Path(os.path.expandvars(raw)).expanduser()
        if _is_glob(raw):
            patterns.extend(_resolve_pattern(raw, expanded))
            for match in globmod.glob(str(expanded), recursive=True):
                paths.append(Path(match))  # both spellings kept by _spellings()
            # ALSO keep the literal spelling. A filename containing '[' is a
            # legal path, and reading it only as a glob would silently protect
            # nothing -- the keep-list failing open, which it must never do.
            paths.append(expanded)
        else:
            # store the path AS WRITTEN: _spellings() supplies the resolved
            # form too, so a symlinked keep entry still matches the link
            # itself, which is what the walker actually sees.
            paths.append(expanded)
    return tuple(paths), tuple(patterns)


def _parse(data: Mapping[str, object], source: Path) -> Config:
    keep_raw = data.get("keep", {})
    if not isinstance(keep_raw, Mapping):
        raise ConfigError("[keep] must be a table")
    keep_paths, keep_patterns = _split_keep("keep", keep_raw.get("paths", []))

    snap_raw = data.get("snapshots", {})
    if not isinstance(snap_raw, Mapping):
        raise ConfigError("[snapshots] must be a table")
    snap_dir_raw = snap_raw.get("dir", str(DEFAULT_SNAPSHOT_DIR))
    if not isinstance(snap_dir_raw, str):
        raise ConfigError("[snapshots] dir must be a string")
    snapshot_dir = _expand(snap_dir_raw)
    retention = snap_raw.get("retention", DEFAULT_RETENTION)
    if not isinstance(retention, int) or isinstance(retention, bool) or retention < 1:
        raise ConfigError("[snapshots] retention must be a positive integer")

    # -- presets: known-harness targets + keeps, defined in presets.py --------
    presets_raw = data.get("presets", {})
    if not isinstance(presets_raw, Mapping):
        raise ConfigError("[presets] must be a table")
    enabled = presets_raw.get("enabled", [])
    if not isinstance(enabled, list) or not all(isinstance(e, str) for e in enabled):
        raise ConfigError("[presets] enabled must be a list of strings")
    preset_targets: dict[str, list[Path]] = {s: [] for s in FILE_SCOPES}
    preset_keep_paths: list[Path] = []
    preset_keep_patterns: list[str] = []
    # memory templates double as keep entries for every scope but `memory`
    # (as patterns + literals, not only existing matches: memory written AFTER
    # enablement must be protected by a `session` wipe too)
    memory_keep_paths: list[Path] = []
    memory_keep_patterns: list[str] = []
    #: (preset, template path, where it actually resolves) for preset targets
    #: that point outside their own harness root -- skipped, never wiped.
    escaped_targets: list[tuple[str, str, str]] = []
    #: (preset, memory path, where it actually resolves) for memory targets
    #: that are symlinks below the harness root -- skipped, never wiped.
    redirected_memory: list[tuple[str, str, str]] = []
    preset_caveats: list[str] = []
    if enabled:
        from . import presets as presets_mod

        for pid in enabled:
            preset = presets_mod.REGISTRY.get(pid)
            if preset is None:
                raise ConfigError(
                    f"[presets] unknown preset {pid!r} "
                    f"(known: {', '.join(sorted(presets_mod.REGISTRY))})"
                )
            # Everywhere this preset legitimately claims: its detect roots and
            # the paths its own templates name, in resolved form. A preset may
            # span several trees (opencode follows XDG across data/cache/state
            # /tmp), so "inside the detect root" is too strict -- what matters
            # is that a target still lands where its own templates say.
            # The harness ROOT may legitimately be a symlink -- stow and
            # chezmoi keep ~/.claude in a dotfiles repo -- so its destination
            # counts as the harness's own ground.
            own = {r.resolve() for r in presets_mod.expand_existing(preset.detect)}
            # Sub-targets contribute only when they are NOT symlinks. Including
            # a link's destination here would be circular: the very redirect
            # being checked would authorize itself.
            own |= {
                r.resolve()
                for r in presets_mod.expand_existing(
                    (*preset.session, *preset.sandbox, *preset.memory)
                )
                if not r.is_symlink()
            }
            # expand_existing keeps, for each real path, the spelling with the
            # fewest symlink components -- so with `~/.claude -> $CLAUDE_CONFIG_DIR`
            # (stow) both the root and the memory paths come back in the real
            # spelling and the redirect walk below stops at the root instead of
            # reading the root's own link as a redirect beneath it.
            detect_literals = set(presets_mod.expand_existing(preset.detect))
            detect_resolved = {r.resolve() for r in detect_literals}
            for scope_name, templates in (
                ("session", preset.session),
                ("sandbox", preset.sandbox),
                (MEMORY_SCOPE, preset.memory),
            ):
                for path in presets_mod.expand_existing(templates):
                    resolved = path.resolve()
                    if scope_name == MEMORY_SCOPE and _redirected_below_root(
                        path, detect_literals, detect_resolved
                    ):
                        # A memory dir that is itself a symlink (or sits under
                        # one) lands SOMEWHERE ELSE -- and "somewhere else
                        # inside the harness" is exactly the attack: point
                        # projects/p/memory at ~/.claude and `wipe memory`
                        # becomes `wipe everything`. The harness ROOT may be a
                        # link (stow); nothing below it may be.
                        redirected_memory.append((pid, str(path), str(resolved)))
                        continue
                    if any(resolved == root or root in resolved.parents for root in own):
                        preset_targets[scope_name].append(path)
                        continue
                    # e.g. ~/.claude/downloads -> ~/src/myrepo. Following that
                    # link would empty a directory with nothing to do with the
                    # harness -- a real git repo was destroyed this way during
                    # pre-release testing.
                    escaped_targets.append((pid, str(path), str(resolved)))
            preset_caveats.extend(preset.caveats)
            kp, kpat = _split_keep(f"presets.{pid}", list(preset.keep))
            preset_keep_paths.extend(kp)
            preset_keep_patterns.extend(kpat)
            mk, mkpat = _split_keep(f"presets.{pid}.memory", list(preset.memory))
            memory_keep_paths.extend(mk)
            memory_keep_patterns.extend(mkpat)

    # -- remote providers -----------------------------------------------------
    remote_raw = data.get("remote", {})
    if not isinstance(remote_raw, Mapping):
        raise ConfigError("[remote] must be a table of provider tables")
    remote: dict[str, tuple[str, ...]] = {}
    if remote_raw:
        from .wipers.remote import PROVIDERS

        for provider_id, body in remote_raw.items():
            provider = PROVIDERS.get(provider_id)
            if provider is None:
                raise ConfigError(
                    f"[remote.{provider_id}] is not a known provider "
                    f"(known: {', '.join(sorted(PROVIDERS))})"
                )
            if not isinstance(body, Mapping):
                raise ConfigError(f"[remote.{provider_id}] must be a table")
            surfaces = body.get("surfaces", [])
            if not isinstance(surfaces, list) or not all(isinstance(s, str) for s in surfaces):
                raise ConfigError(f"[remote.{provider_id}] surfaces must be a list")
            for s in surfaces:
                if s not in provider.surfaces:
                    known = ", ".join(sorted(provider.surfaces)) or (
                        "none -- this provider stores no wipeable server-side state"
                    )
                    raise ConfigError(
                        f"[remote.{provider_id}] unknown surface {s!r} (known: {known})"
                    )
            if not surfaces:
                raise ConfigError(
                    f"[remote.{provider_id}] lists no surfaces -- each wipeable "
                    "surface is an explicit opt-in"
                )
            remote[provider_id] = tuple(surfaces)

    targets_raw = data.get("targets", {})
    if not isinstance(targets_raw, Mapping):
        raise ConfigError("[targets] must be a table")
    targets: dict[str, tuple[Path, ...]] = {}
    # a symlinked target redirects the wipe somewhere else entirely -- the
    # user must see that in the plan whether the path came from a preset or
    # from their own [targets] block
    symlinked_targets: list[tuple[str, str]] = []
    for scope, body in targets_raw.items():
        if scope == REMOTE_SCOPE:
            raise ConfigError(
                "[targets.remote] is not a path scope -- configure providers "
                "via [remote.<provider>] instead"
            )
        if scope in PENDING_SCOPES:
            raise ConfigError(
                f"[targets.{scope}] has no adapter in this release -- "
                f"supported scopes today: {', '.join(FILE_SCOPES)}"
            )
        if scope == MEMORY_SCOPE and isinstance(body, Mapping):
            # a hand-listed memory tree is memory for every scope: keep it
            # from session/sandbox exactly like a preset's memory
            raw_mem = body.get("paths", [])
            if isinstance(raw_mem, list) and all(isinstance(v, str) for v in raw_mem):
                mk, mkpat = _split_keep("targets.memory", raw_mem)
                memory_keep_paths.extend(mk)
                memory_keep_patterns.extend(mkpat)
        if scope not in FILE_SCOPES:
            raise ConfigError(
                f"[targets.{scope}] is not a known scope "
                f"(known: {', '.join((*FILE_SCOPES, *PENDING_SCOPES))})"
            )
        if not isinstance(body, Mapping):
            raise ConfigError(f"[targets.{scope}] must be a table")
        raw_paths = body.get("paths", [])
        paths = _parse_paths(f"targets.{scope}", raw_paths)
        if isinstance(raw_paths, list):
            for written, resolved in zip(raw_paths, paths, strict=False):
                # lexical absolute form: no symlink resolution, but `..` folded
                # and a relative path anchored, so `.parents` below is real.
                # A relative spelling must not slip past an ancestor check that
                # compares against an absolute resolved path.
                as_written = Path(
                    os.path.abspath(Path(os.path.expandvars(str(written))).expanduser())
                )
                if as_written != resolved:
                    # `.../projects/p/memory -> .../.claude`: the wipe root
                    # would become the parent tree, credentials included. A
                    # link to an ancestor is never a dotfiles layout; refuse.
                    # Compare against each ancestor's RESOLVED identity, not
                    # its spelling: with a stow root `~/.claude -> real` and
                    # `memory -> real`, no lexical parent equals `real`.
                    if any(_resolves_to(anc, resolved) for anc in as_written.parents):
                        raise ConfigError(
                            f"[targets.{scope}] refusing target {as_written}: it is a "
                            f"symlink to its own ancestor {resolved} -- following it "
                            "would wipe the parent tree, not the target"
                        )
                    symlinked_targets.append((str(as_written), str(resolved)))
        for p in paths:
            reason = _forbidden_target_reason(p)
            if reason is not None:
                raise ConfigError(f"[targets.{scope}] refusing target {p}: {reason}")
            if p == snapshot_dir or p in snapshot_dir.parents:
                raise ConfigError(
                    f"[targets.{scope}] {p} contains the snapshot store {snapshot_dir} -- "
                    "snapshots must live outside every wipe target"
                )
        targets[scope] = paths

    # merge preset targets after explicit ones, with the same guards
    for scope, extra in preset_targets.items():
        if not extra:
            continue
        merged = list(targets.get(scope, ()))
        for p in extra:
            rp = p.resolve()
            reason = _forbidden_target_reason(rp)
            if reason is not None:
                raise ConfigError(f"[presets] refusing target {rp}: {reason}")
            if rp == snapshot_dir or rp in snapshot_dir.parents:
                raise ConfigError(
                    f"[presets] {rp} contains the snapshot store {snapshot_dir} -- "
                    "move the snapshot store outside every wipe target"
                )
            if rp not in merged:
                merged.append(rp)
            if rp != p:
                # following a link is usually right (stow/chezmoi dotfiles),
                # but the user must SEE where the wipe actually lands
                symlinked_targets.append((str(p), str(rp)))
        targets[scope] = tuple(merged)

    # The snapshot store protects itself: it is always on the keep-list.
    hard_keep = KeepList(
        paths=(*keep_paths, *preset_keep_paths, snapshot_dir),
        patterns=(*keep_patterns, *preset_keep_patterns),
    )
    # ... and every other scope additionally keeps the memory targets.
    memory_keep = KeepList(paths=tuple(memory_keep_paths), patterns=tuple(memory_keep_patterns))
    keep = hard_keep.merged(memory_keep)
    return Config(
        keep=keep,
        hard_keep=hard_keep,
        memory_keep=memory_keep,
        targets=targets,
        remote=remote,
        symlinked_targets=tuple(symlinked_targets),
        escaped_targets=tuple(escaped_targets),
        redirected_memory=tuple(redirected_memory),
        caveats=tuple(dict.fromkeys(preset_caveats)),
        presets=tuple(enabled),
        snapshot_dir=snapshot_dir,
        retention=retention,
        source=source,
    )


def load(path: str | Path | None = None) -> Config:
    """Load configuration; a missing default file yields safe empty defaults."""
    explicit = path is not None or ENV_CONFIG in os.environ
    cfg_path = (
        Path(path)
        if path is not None
        else Path(os.environ.get(ENV_CONFIG, str(DEFAULT_CONFIG_PATH)))
    )
    cfg_path = cfg_path.expanduser()
    if not cfg_path.exists():
        if explicit:
            raise ConfigError(f"config file not found: {cfg_path}")
        store_only = KeepList(paths=(DEFAULT_SNAPSHOT_DIR.expanduser().resolve(),))
        return Config(keep=store_only, hard_keep=store_only)
    try:
        with cfg_path.open("rb") as fh:
            data = tomllib.load(fh)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{cfg_path}: invalid TOML: {exc}") from exc
    return _parse(data, cfg_path.resolve())
