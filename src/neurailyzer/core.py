"""Core orchestration: snapshot -> wipe -> verify -> report.

Enforces the invariants individual wipers don't: snapshot-before-commit and the
keep-list. The CLI and MCP server are thin surfaces over these functions.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path

from . import liveness, presets
from .config import FILE_SCOPES, PENDING_SCOPES, REMOTE_SCOPE, Config
from .snapshots import Snapshot, SnapshotStore
from .timewindow import TimeWindow
from .wipers.base import WipePlan, Wiper
from .wipers.local import PathWiper
from .wipers.remote import PROVIDERS, RemoteWiper


class WipeRefused(RuntimeError):
    """The requested wipe violates a safety invariant."""


def _check_window(scopes: list[str], window: TimeWindow | None) -> None:
    """A time window is a file-mtime filter; a provider API has no such clock.

    Silently ignoring the window for ``remote`` would delete MORE than the
    caller asked for, on the one scope that cannot be restored -- so it is
    refused before anything is planned.
    """
    if window is not None and not window.is_open and REMOTE_SCOPE in scopes:
        raise WipeRefused(
            "a time window (--after/--before) applies to file scopes only; "
            "the remote scope has no per-item clock. Wipe remote separately."
        )


@dataclass(frozen=True)
class ScopeStatus:
    """What one scope looks like right now (for ``list-state``)."""

    scope: str
    configured: bool
    available: bool  # an adapter exists in this release
    roots: tuple[str, ...]
    #: -1 means "not counted" (the remote scope does not probe the network
    #: from list-state); it must never be rendered as 0.
    file_count: int
    total_bytes: int
    #: keep-list skips only -- never window notes or errors
    kept_count: int
    #: False when the survey could not see or date part of the target; a
    #: count from a partial view must never render as "ready"
    complete: bool = True

    @property
    def counted(self) -> bool:
        return self.file_count >= 0


@dataclass(frozen=True)
class WipeReport:
    """The outcome of an executed (or planned) wipe."""

    snapshot: Snapshot | None
    plans: tuple[WipePlan, ...]
    verified: dict[str, bool]
    planned_items: int | None = None
    planned_complete: bool = True

    @property
    def outcome(self) -> str:
        if (
            not self.planned_complete
            or not all(p.complete for p in self.plans)
            or (self.verified and not all(self.verified.values()))
        ):
            return "incomplete"
        planned_items = (
            self.planned_items
            if self.planned_items is not None
            else sum(p.item_count for p in self.plans)
        )
        if not self.plans or not planned_items:
            return "no-op"
        if not self.verified:
            return "planned"
        return "verified"


def check_liveness(config: Config, roots: tuple[Path, ...]) -> list[liveness.Liveness]:
    """Attribute WAL sidecars to their enabled preset or configured target."""
    by_preset: dict[str, tuple[Path, ...]] = {}
    for pid in config.presets:
        preset = presets.REGISTRY.get(pid)
        if preset is None:
            continue
        owned = presets.expand_existing((*preset.session, *preset.sandbox, *preset.memory))
        by_preset[pid] = tuple(root for root in owned if root in roots)
    return liveness.check_enabled(list(config.presets), roots, by_preset)


def expand_scopes(scopes: list[str]) -> list[str]:
    """``all`` means every scope that could have an adapter."""
    if "all" in scopes:
        return [*FILE_SCOPES, REMOTE_SCOPE, *PENDING_SCOPES]
    return list(dict.fromkeys(scopes))  # dedupe, keep order


def build_wipers(
    config: Config, scopes: list[str], window: TimeWindow | None = None
) -> list[Wiper]:
    """Wipers for every requested scope that is configured and available.

    Each file wiper gets the keep-list FOR ITS SCOPE: only the ``memory``
    wiper may remove memory; a ``session`` wiper walking the same tree keeps
    it (``Config.keep_for``).
    """
    _check_window(scopes, window)
    wipers: list[Wiper] = []
    for scope in scopes:
        roots = config.roots_for(scope)
        if scope in FILE_SCOPES and roots:
            wipers.append(PathWiper(scope, roots, config.keep_for(scope), window=window))
        elif scope == REMOTE_SCOPE:
            for provider_id, surfaces in config.remote.items():
                wipers.append(RemoteWiper(PROVIDERS[provider_id], surfaces))
    return wipers


def scope_status(config: Config, scope: str, window: TimeWindow | None = None) -> ScopeStatus:
    if scope == REMOTE_SCOPE:
        # list-state makes no network call, so counts are UNKNOWN here -- not
        # zero. Reporting 0 would read as "nothing to lose" for the one scope
        # whose deletes cannot be undone.
        providers = tuple(
            f"{pid}: {', '.join(surfaces)}" for pid, surfaces in config.remote.items()
        )
        return ScopeStatus(
            scope=scope,
            configured=bool(providers),
            available=True,
            roots=providers,
            file_count=-1,
            total_bytes=-1,
            kept_count=0,
        )
    roots = config.roots_for(scope)
    available = scope in FILE_SCOPES
    if not (available and roots):
        return ScopeStatus(scope, bool(roots), available, tuple(map(str, roots)), 0, 0, 0)
    plan = PathWiper(scope, roots, config.keep_for(scope), window=window).plan()
    unreadable = tuple(n for n in plan.notes if n.startswith("UNREADABLE:"))

    def unreadable_skip(note: str) -> bool:
        if not note.startswith("keep-list skip: "):
            return False
        path = note.removeprefix("keep-list skip: ")
        return any(f" {path}:" in error or error.endswith(f" {path}") for error in unreadable)

    plan = replace(
        plan,
        notes=tuple(note for note in plan.notes if not unreadable_skip(note)),
    )
    return ScopeStatus(
        scope=scope,
        configured=True,
        available=True,
        roots=tuple(map(str, roots)),
        file_count=plan.item_count,
        total_bytes=plan.bytes_total,
        kept_count=sum(1 for n in plan.notes if n.startswith("keep-list skip:")),
        complete=plan.complete,
    )


def plan_wipe(
    config: Config, scopes: list[str], window: TimeWindow | None = None
) -> list[WipePlan]:
    """Dry-run: what each configured scope would lose. Mutates nothing."""
    return [w.plan() for w in build_wipers(config, scopes, window)]


def execute_wipe(
    config: Config,
    scopes: list[str],
    *,
    take_snapshot: bool = True,
    label: str = "pre-wipe",
    window: TimeWindow | None = None,
) -> WipeReport:
    """Snapshot (unless waived), then commit each wiper, then verify.

    The snapshot-before-wipe invariant lives HERE, not in the CLI, so every
    surface (CLI, MCP, library) inherits it. The snapshot covers the WHOLE
    root, window or not: a time-windowed wipe is restored like any other.
    """
    wipers = build_wipers(config, scopes, window)
    if not wipers:
        return WipeReport(snapshot=None, plans=(), verified={})
    preplans = tuple(w.plan() for w in wipers)

    snapshot: Snapshot | None = None
    if take_snapshot:
        store = SnapshotStore(config.snapshot_dir)
        affected = {
            w.scope: tuple(config.roots_for(w.scope)) for w in wipers if w.scope != REMOTE_SCOPE
        }
        # Remote deletes can't be restored, so the restore point records a
        # MANIFEST of the ids that existed (DESIGN 7) -- the only honest
        # "before" a provider API allows.
        manifests = {
            w.provider.id: plan
            for w, plan in zip(wipers, preplans, strict=True)
            if isinstance(w, RemoteWiper)
        }
        snapshot = store.take(
            affected,
            label,
            remote_manifest={
                pid: {
                    "description": p.description,
                    # the ids ARE the restore point for a remote wipe: the
                    # delete is irreversible, so this is the only record of
                    # what existed at T
                    "item_ids": list(p.item_ids),
                    "complete": p.complete,
                    "notes": list(p.notes),
                }
                for pid, p in manifests.items()
            }
            or None,
            memory_keep=config.memory_keep.as_record(),
        )
        store.prune(config.retention)

    plans = tuple(w.commit() for w in wipers)
    verified: dict[str, bool] = {}
    for w in wipers:
        key = f"{w.scope}:{w.provider.id}" if isinstance(w, RemoteWiper) else w.scope
        verified[key] = w.verify()
    return WipeReport(
        snapshot=snapshot,
        plans=plans,
        verified=verified,
        planned_items=sum(plan.item_count for plan in preplans),
        planned_complete=all(plan.complete for plan in preplans),
    )
