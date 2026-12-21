"""NeurAIlyzer CLI -- state hygiene for AI agents.

Safety-first by construction: ``wipe`` and ``restore`` are **dry-run by
default**; ``--commit`` is required to change anything, and a snapshot is taken
before every commit-wipe (and before every commit-restore, so a restore is
itself reversible). ``--scope all --commit`` additionally demands
``--confirm all``.
"""

from __future__ import annotations

import os
import re
import tomllib
from enum import StrEnum
from pathlib import Path
from tempfile import NamedTemporaryFile

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from . import __version__, core
from .config import (
    DEFAULT_CONFIG_PATH,
    ENV_CONFIG,
    FILE_SCOPES,
    MEMORY_SCOPE,
    REMOTE_SCOPE,
    ConfigError,
    KeepList,
    load,
)
from .config import Config as Config  # noqa: PLC0414 — re-exported for library use
from .experimental.cli import moved_to_lacunai
from .snapshots import RestorePlan, SnapshotError, SnapshotStore
from .timewindow import TimeWindow, TimeWindowError, parse_when
from .wipers.base import WipePlan

app = typer.Typer(
    name="neurailyzer",
    help=(
        "Wipe the drift, restore to a point in time.\n\n"
        "Exit codes: 0 ok · 1 the operation ran but did not fully succeed "
        "(nothing to restore, verify failed) · 2 refused before doing "
        "anything (bad config, missing confirmation) · 3 refused because a "
        "targeted harness looks like it is running (--force overrides)."
    ),
    no_args_is_help=True,
    add_completion=False,
)
app.command(
    "experimental",
    help="Deprecated: weight editing moved to LacunAI; this command refuses execution.",
    add_help_option=False,
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
)(moved_to_lacunai)
console = Console()
err_console = Console(stderr=True)

_state: dict[str, str | None] = {"config": None}


class Scope(StrEnum):
    """Wipe scopes, least-blast-radius first. See docs/DESIGN.md#scopes."""

    session = "session"
    rag = "rag"
    sandbox = "sandbox"
    memory = "memory"
    models = "models"
    remote = "remote"
    all = "all"


_AFTER_HELP = (
    "Only state modified at/after this moment: ISO-8601 (2026-11-01, "
    "2026-11-01T04:00) or a span back from now (30m, 12h, 7d, 2w). "
    "The neuralizer flash: erase all state since then."
)
_BEFORE_HELP = "Only state modified before this moment (same forms). The retention cut."


def _window(after: str | None, before: str | None) -> TimeWindow | None:
    """Read --after/--before into a TimeWindow; a bad moment is exit 2."""
    if after is None and before is None:
        return None
    try:
        return TimeWindow(
            after=parse_when(after) if after is not None else None,
            before=parse_when(before) if before is not None else None,
        )
    except TimeWindowError as exc:
        err_console.print(f"[red]refusing[/red] time window: {escape(str(exc))}")
        raise typer.Exit(code=2) from exc


def _load_config() -> Config:
    try:
        return load(_state["config"])
    except ConfigError as exc:
        err_console.print(f"[red]config error:[/red] {escape(str(exc))}")
        raise typer.Exit(code=2) from exc


def _version_cb(value: bool) -> None:
    if value:
        console.print(f"neurailyzer {__version__}")
        raise typer.Exit


@app.callback()
def main(
    _version: bool = typer.Option(
        None, "--version", callback=_version_cb, is_eager=True, help="Show version and exit."
    ),
    config: Path | None = typer.Option(
        None, "--config", "-c", help="Config file (default: ~/.neurailyzer/config.toml)."
    ),
) -> None:
    """NeurAIlyzer root."""
    _state["config"] = str(config) if config is not None else None


@app.command("list-state")
def list_state(
    scope: list[Scope] | None = typer.Option(
        None,
        "--scope",
        "-s",
        help="Scopes to inspect (default: every scope; with --after/--before, the file scopes).",
    ),
    after: str | None = typer.Option(None, "--after", help=_AFTER_HELP),
    before: str | None = typer.Option(None, "--before", help=_BEFORE_HELP),
) -> None:
    """Show what state exists and what a wipe at these scopes *would* affect."""
    cfg = _load_config()
    window = _window(after, before)
    if scope is None:
        # the default inventory covers every scope; a windowed one covers the
        # file scopes, since a provider API has no per-item clock. Naming
        # `remote` explicitly beside a window is still a refusal below.
        scope = [
            s
            for s in Scope
            if s is not Scope.all and not (window is not None and s is Scope.remote)
        ]
    if window is not None and Scope.remote in scope:
        err_console.print(
            "[red]refusing[/red] --after/--before with the remote scope: a provider "
            "API has no per-item clock. Inspect remote without a window."
        )
        raise typer.Exit(code=2)
    title = "neurailyzer list-state"
    if window is not None:
        title += f" ({window.describe()})"
    table = Table(title=title)
    for col in ("scope", "status", "targets", "files", "bytes", "kept"):
        table.add_column(col)
    for s in scope:
        if s is Scope.all:
            continue
        st = core.scope_status(cfg, s.value, window if s.value in FILE_SCOPES else None)
        if not st.available:
            status = "[dim]no adapter yet (planned)[/dim]"
        elif not st.configured:
            status = "[yellow]not configured[/yellow]"
        elif not st.complete:
            status = "[red]incomplete[/red] -- part unread; counts are a floor"
        else:
            status = "[green]ready[/green]"
        shown = st.configured and st.available and st.counted
        table.add_row(
            s.value,
            status,
            "\n".join(st.roots) or "--",
            str(st.file_count) if shown else "?" if st.configured else "--",
            str(st.total_bytes) if shown else "?" if st.configured else "--",
            str(st.kept_count) if shown else "--",
        )
    console.print(table)
    _print_caveats(cfg)
    if cfg.remote:
        console.print(
            "[dim]remote: '?' means not counted -- list-state makes no network "
            "call. Run `neurailyzer wipe remote` for a real plan.[/dim]"
        )
    if cfg.source is None:
        console.print("[dim]no config file found -- nothing is targeted. see README Config.[/dim]")


@app.command()
def detect(
    enable: bool = typer.Option(
        False, "--enable", help="Write/merge a [presets] block enabling everything found."
    ),
) -> None:
    """Find known harnesses installed on this machine and what they accumulate."""
    from . import presets as presets_mod

    found = presets_mod.detect_installed()
    if not found:
        console.print(
            "[dim]no known harnesses found. "
            f"known presets: {', '.join(sorted(presets_mod.REGISTRY))}[/dim]"
        )
        return
    for det in found:
        p = det.preset
        console.print(f"[bold]{p.name}[/bold] ({p.id}) -- {p.vendor}")
        for scope, templates in (("session", p.session), ("sandbox", p.sandbox)):
            for path in presets_mod.expand_existing(templates):
                console.print(f"  {scope}: {escape(str(path))}")
        for raw in p.keep:
            console.print(f"  [cyan]keep:[/cyan] {escape(raw)}")
        if p.notes:
            console.print(f"  [dim]{p.notes}[/dim]")
    if not enable:
        console.print(
            "[dim]run `neurailyzer detect --enable` to enable these presets in config, "
            "then `neurailyzer list-state` / `wipe`.[/dim]"
        )
        return

    ids = sorted(det.preset.id for det in found)
    cfg_path = (
        Path(_state["config"])
        if _state["config"]
        else Path(os.environ.get(ENV_CONFIG, str(DEFAULT_CONFIG_PATH))).expanduser()
    )
    try:
        _merge_presets_into_config(cfg_path, ids)
    except (ValueError, tomllib.TOMLDecodeError) as exc:
        err_console.print(
            f"[red]refusing[/red] to edit {escape(str(cfg_path))}: {escape(str(exc))}",
            soft_wrap=True,
        )
        raise typer.Exit(code=2) from exc
    console.print(f"[green]enabled[/green] {', '.join(ids)} in {cfg_path}")
    console.print("[dim]close a harness before wiping its live session store.[/dim]")


def _merge_presets_into_config(cfg_path: Path, ids: list[str]) -> None:
    """Create or minimally edit the TOML file so [presets] enabled covers *ids*."""
    original: dict[str, object] = {}
    if not cfg_path.exists():
        text = "[presets]\nenabled = [" + ", ".join(f'"{i}"' for i in ids) + "]\n"
    else:
        text = cfg_path.read_text(encoding="utf-8")
        original = tomllib.loads(text)
        presets = original.get("presets", {})
        if not isinstance(presets, dict):
            raise ValueError("[presets] must be a TOML table")
        existing = presets.get("enabled", [])
        if not isinstance(existing, list) or not all(isinstance(item, str) for item in existing):
            raise ValueError("[presets].enabled must be an array of strings")
        merged = existing + [item for item in ids if item not in existing]
        rendered = ", ".join(f'"{item}"' for item in merged)

        structural_lines = list(_toml_lines_outside_multiline_strings(text))
        headers = [
            (offset, line)
            for offset, line in structural_lines
            if re.match(r"^[ \t]*(?:\[\[.*\]\]|\[.*\])[ \t]*(?:#.*)?\r?\n?$", line)
            and _is_toml_table_header(line)
        ]
        presets_header = next(
            ((offset, line) for offset, line in headers if _is_presets_table_header(line)),
            None,
        )
        if presets_header is None:
            text = text.rstrip("\n") + "\n\n[presets]\nenabled = [" + rendered + "]\n"
        else:
            presets_start = presets_header[0]
            next_header = next(
                (offset for offset, _ in headers if offset > presets_start),
                len(text),
            )
            table = text[presets_start:next_header]
            enabled_line = next(
                (
                    (offset, match)
                    for offset, line in structural_lines
                    if presets_start <= offset < next_header
                    if (
                        match := re.match(
                            r"^[ \t]*(?:enabled|'enabled'|\"enabled\")[ \t]*=[ \t]*\[",
                            line,
                        )
                    )
                ),
                None,
            )
            if enabled_line is None:
                table = table.rstrip("\n") + "\nenabled = [" + rendered + "]\n"
            else:
                line_offset, enabled = enabled_line
                value_start = line_offset - presets_start + enabled.end() - 1
                value_end = _toml_array_end(table, value_start)
                table = table[:value_start] + "[" + rendered + "]" + table[value_end + 1 :]
            text = text[:presets_start] + table + text[next_header:]

    _write_validated_config(cfg_path, text, original, merged if cfg_path.exists() else None)


def _toml_array_end(text: str, start: int) -> int:
    """Return a TOML array's closing bracket, ignoring quoted strings and comments."""
    depth = 0
    quote: str | None = None
    multiline = False
    escaped = False
    comment = False
    index = start
    while index < len(text):
        char = text[index]
        if comment:
            if char == "\n":
                comment = False
            index += 1
            continue
        if quote is not None:
            if multiline and text.startswith(quote * 3, index) and not escaped:
                quote = None
                multiline = False
                index += 3
                continue
            if not multiline and char == quote and not escaped:
                quote = None
            escaped = quote == '"' and char == "\\" and not escaped
            index += 1
            continue
        if char == "#":
            comment = True
        elif char in ('"', "'"):
            quote = char
            multiline = text.startswith(char * 3, index)
            if multiline:
                index += 2
        elif char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
            if depth == 0:
                return index
        index += 1
    raise ValueError("[presets].enabled has no closing array bracket")


def _is_presets_table_header(line: str) -> bool:
    """Check a real TOML table header's parsed path, including quoted key forms."""
    parsed = _parse_toml_table_header(line)
    return parsed is not None and set(parsed) == {"presets"} and parsed["presets"] == {}


def _is_toml_table_header(line: str) -> bool:
    """Reject array literals and other bracket-shaped lines that are not table headers."""
    return _parse_toml_table_header(line) is not None


def _parse_toml_table_header(line: str) -> dict[str, object] | None:
    try:
        parsed = tomllib.loads(line)
    except tomllib.TOMLDecodeError:
        return None
    return parsed


def _toml_lines_outside_multiline_strings(text: str) -> list[tuple[int, str]]:
    """Return source lines that begin outside multiline strings and open arrays/tables."""
    lines: list[tuple[int, str]] = []
    multiline: str | None = None
    depth = 0
    offset = 0
    for line in text.splitlines(keepends=True):
        if multiline is None and depth == 0:
            lines.append((offset, line))
        index = 0
        quote: str | None = None
        escaped = False
        while index < len(line):
            char = line[index]
            if multiline is not None:
                if line.startswith(multiline * 3, index) and not escaped:
                    multiline = None
                    index += 3
                    continue
                escaped = multiline == '"' and char == "\\" and not escaped
                index += 1
                continue
            if quote is not None:
                if char == quote and not escaped:
                    quote = None
                escaped = quote == '"' and char == "\\" and not escaped
                index += 1
                continue
            if char == "#":
                break
            if char in ('"', "'"):
                if line.startswith(char * 3, index):
                    multiline = char
                    index += 3
                    continue
                quote = char
            elif char in "[{":
                depth += 1
            elif char in "]}" and depth > 0:
                depth -= 1
            index += 1
        offset += len(line)
    return lines


def _write_validated_config(
    cfg_path: Path,
    text: str,
    original: dict[str, object],
    enabled: list[str] | None,
) -> None:
    """Validate and atomically replace the config after confirming only enabled changed."""
    updated = tomllib.loads(text)
    if enabled is not None:
        expected = dict(original)
        presets = expected.get("presets")
        expected_presets = dict(presets) if isinstance(presets, dict) else {}
        expected_presets["enabled"] = enabled
        expected["presets"] = expected_presets
        if updated != expected:
            raise ValueError("updated config changed settings outside [presets].enabled")
    # Write through a symlinked config: replace the real file, not the link.
    target = cfg_path.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    mode = target.stat().st_mode if target.exists() else None
    with NamedTemporaryFile("w", encoding="utf-8", dir=target.parent, delete=False) as temp:
        temp.write(text)
        temp_path = Path(temp.name)
    if mode is not None:
        temp_path.chmod(mode)
    temp_path.replace(target)


@app.command()
def snapshot(
    label: str = typer.Option("manual", "--label", "-l", help="Human label for the restore point."),
    list_: bool = typer.Option(False, "--list", help="List existing restore points and exit."),
) -> None:
    """Take a restore point of all configured state (or list existing ones)."""
    cfg = _load_config()
    store = SnapshotStore(cfg.snapshot_dir)
    if list_:
        snaps = store.list()
        for bad in store.corrupt:
            err_console.print(f"[red]unreadable snapshot[/red] {escape(bad)}")
        if not snaps:
            console.print("[dim]no snapshots yet[/dim]")
            return
        table = Table(title="snapshots")
        for col in ("id", "taken at (UTC)", "label", "scopes", "files", "bytes"):
            table.add_column(col)
        for s in snaps:
            table.add_row(
                s.id,
                s.taken_at.strftime("%Y-%m-%d %H:%M:%SZ"),
                s.label,
                ",".join(s.scopes),
                str(s.file_count),
                str(s.total_bytes),
            )
        console.print(table)
        return
    targets = {s: cfg.roots_for(s) for s in FILE_SCOPES if cfg.roots_for(s)}
    if not targets:
        console.print("[yellow]nothing to snapshot[/yellow] -- no targets configured.")
        raise typer.Exit(code=1)
    snap = store.take(targets, label, memory_keep=cfg.memory_keep.as_record())
    store.prune(cfg.retention)
    console.print(
        f"[green]snapshot[/green] {snap.id} ({snap.file_count} file(s), {snap.total_bytes} bytes)"
    )


@app.command()
def wipe(
    scope: list[Scope] = typer.Argument(..., help="One or more scopes to reset."),
    commit: bool = typer.Option(
        False, "--commit", help="Actually wipe. Without this flag, dry-run only."
    ),
    no_snapshot: bool = typer.Option(
        False, "--no-snapshot", help="Skip the pre-wipe snapshot (dangerous)."
    ),
    confirm: str = typer.Option(
        "", "--confirm", help="Required for --scope all --commit: type 'all'."
    ),
    force: bool = typer.Option(
        False, "--force", help="Wipe even if a targeted harness looks like it is running."
    ),
    after: str | None = typer.Option(None, "--after", help=_AFTER_HELP),
    before: str | None = typer.Option(None, "--before", help=_BEFORE_HELP),
) -> None:
    """Reset state at the given scope(s). Dry-run unless --commit.

    Scopes: session (transcripts), sandbox (scratch/caches), memory (the
    agent's durable memory -- kept by every other scope), remote, all.
    --after/--before narrow a file scope to a time window.
    """
    cfg = _load_config()
    scopes = core.expand_scopes([s.value for s in scope])
    label = ", ".join(s.value for s in scope)
    window = _window(after, before)
    if window is not None and REMOTE_SCOPE in scopes:
        err_console.print(
            "[red]refusing[/red] --after/--before with the remote scope: a provider "
            "API has no per-item clock, so a window would mean deleting MORE than "
            "asked on the one scope that cannot be restored. Wipe remote separately."
        )
        raise typer.Exit(code=2)
    if window is not None:
        console.print(f"[cyan]time window:[/cyan] {escape(window.describe())}")

    for preset_id, written, actual in cfg.escaped_targets:
        console.print(
            f"[yellow]skipped:[/yellow] {escape(written)} points outside the "
            f"{preset_id} directory (at [bold]{escape(actual)}[/bold]), so it "
            "is not that harness's state -- left alone"
        )
    for preset_id, written, actual in cfg.redirected_memory:
        console.print(
            f"[yellow]skipped:[/yellow] memory dir {escape(written)} is a symlink "
            f"(lands on [bold]{escape(actual)}[/bold]); a redirected memory target "
            f"could turn `wipe memory` into a wipe of whatever it points at -- "
            f"left alone ({preset_id})"
        )
    for written, actual in cfg.symlinked_targets:
        console.print(
            f"[yellow]note:[/yellow] {escape(written)} is a symlink -- the wipe lands "
            f"on [bold]{escape(actual)}[/bold]"
        )
    if not commit:
        plans = core.plan_wipe(cfg, scopes, window)
        console.print(f"[yellow]DRY-RUN[/yellow] would wipe: [bold]{label}[/bold]")
        _print_plans(plans, scopes)
        _print_caveats(cfg)
        console.print("[dim]nothing changed. re-run with --commit to act.[/dim]")
        return

    # --- the safety gate that tests assert on ---
    if Scope.all in scope and confirm != "all":
        err_console.print(
            "[red]refusing[/red] --scope all --commit without a confirmation token. "
            "Re-run with [bold]--confirm all[/bold] to factory-reset every scope."
        )
        raise typer.Exit(code=2)

    if not _liveness_ok(cfg, scopes, force=force):
        raise typer.Exit(code=3)

    report = core.execute_wipe(
        cfg,
        scopes,
        take_snapshot=not no_snapshot,
        label=f"pre-wipe-{label.replace(', ', '-')}",
        window=window,
    )
    if not report.plans:
        console.print("[yellow]nothing to wipe[/yellow] -- no configured targets in scope.")
        return
    if no_snapshot:
        console.print("[red bold]--no-snapshot: this wipe has NO restore point.[/red bold]")
    elif report.snapshot is not None:
        console.print(f"[dim]snapshot {report.snapshot.id} taken before wiping[/dim]")
    console.print(f"[red]COMMIT[/red] wipe: [bold]{label}[/bold]")
    _print_plans(list(report.plans), scopes)
    bad = [s for s, ok in report.verified.items() if not ok]
    incomplete = [p.scope for p in report.plans if not p.complete]
    if incomplete:
        err_console.print(
            f"[red]INCOMPLETE[/red] for: {', '.join(sorted(set(incomplete)))} -- "
            "part of the target could not be read or enumerated, so state you "
            "asked to remove may still exist. See the notes above."
        )
    if bad:
        err_console.print(f"[red]verify FAILED[/red] for: {', '.join(bad)}")
        raise typer.Exit(code=1)
    if incomplete:
        raise typer.Exit(code=1)
    _print_caveats(cfg)
    console.print("[green]verified[/green] -- everything the configured wipers cover is gone.")


def _liveness_ok(
    cfg: Config,
    scopes: list[str],
    *,
    force: bool,
    extra_roots: tuple[Path, ...] = (),
) -> bool:
    """Refuse (best-effort) to touch a live harness's session store."""
    from . import liveness
    from . import presets as presets_mod

    roots = tuple(r for s in scopes for r in cfg.roots_for(s)) + extra_roots
    # blame a WAL sidecar on the harness that owns it, not on every preset
    by_preset: dict[str, tuple[Path, ...]] = {}
    for pid in cfg.presets:
        preset = presets_mod.REGISTRY.get(pid)
        if preset is None:
            continue
        owned = presets_mod.expand_existing((*preset.session, *preset.sandbox, *preset.memory))
        by_preset[pid] = tuple(r for r in owned if r in roots) or (owned if not roots else ())
    live = liveness.check_enabled(list(cfg.presets), roots, by_preset)
    if not live:
        return True
    for entry in live:
        err_console.print(f"[yellow]{entry.advice}[/yellow]")
        for reason in entry.reasons:
            err_console.print(f"    [dim]{escape(reason)}[/dim]")
    if force:
        console.print("[red]--force:[/red] wiping anyway.")
        return True
    err_console.print(
        "[red]refusing[/red] -- wiping a live session store can corrupt it "
        "rather than reset it. Close the harness, or re-run with --force."
    )
    return False


def _print_caveats(cfg: Config) -> None:
    """State an enabled preset knowingly cannot clean.

    Printed on every wipe, not just `detect`: someone who enabled a preset
    days ago must not read "verified" and conclude their chats are gone.
    """
    for caveat in cfg.caveats:
        console.print(f"[yellow]caveat:[/yellow] {escape(caveat)}")


def _print_plans(plans: list[WipePlan], scopes: list[str]) -> None:
    covered = set()
    for p in plans:
        covered.add(p.scope)
        console.print(
            f"  - [bold]{p.scope}[/bold]: {escape(p.description)} "
            f"[dim]({p.item_count} item(s), {p.bytes_total} bytes)[/dim]"
        )
        for note in p.notes:
            console.print(f"      [cyan]{escape(note)}[/cyan]")
    for s in scopes:
        if s in covered:
            continue
        if s in FILE_SCOPES:
            console.print(f"  - {s}: [yellow]not configured -- skipped[/yellow]")
        elif s == REMOTE_SCOPE:
            console.print(
                f"  - {s}: [yellow]no providers configured -- skipped[/yellow] "
                "[dim](see \\[remote.<provider>] in the README)[/dim]"
            )
        else:
            console.print(f"  - {s}: [dim]no adapter yet -- skipped[/dim]")


@app.command()
def restore(
    to: str = typer.Option(..., "--to", help="Point in time (ISO-8601) or snapshot id."),
    commit: bool = typer.Option(False, "--commit", help="Actually restore. Dry-run without it."),
    force: bool = typer.Option(
        False, "--force", help="Restore even if a targeted harness looks like it is running."
    ),
) -> None:
    """Roll state back to a point in time (nearest snapshot at/before it)."""
    cfg = _load_config()
    store = SnapshotStore(cfg.snapshot_dir)
    try:
        snap = store.resolve(to)
        for bad in store.corrupt:
            err_console.print(
                f"[yellow]warning:[/yellow] unreadable snapshot {bad} -- "
                "it was skipped when resolving"
            )
    except SnapshotError as exc:
        err_console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=2) from exc
    if snap is None:
        err_console.print(f"[red]no snapshot at or before[/red] {to!r} -- see snapshot --list")
        raise typer.Exit(code=1)

    mode = "COMMIT" if commit else "DRY-RUN"
    console.print(
        f"[bold]{mode}[/bold] restore --to {to!r} -> snapshot [bold]{snap.id}[/bold] "
        f"(taken {snap.taken_at.isoformat()})"
    )
    if snap.remote_manifest:
        # Remote deletes cannot be undone, so the ids are all this snapshot
        # can offer. Reporting them is the whole reason it records them.
        console.print(
            "[yellow]note:[/yellow] this restore point also recorded remote "
            "objects that were deleted. They CANNOT be restored -- listed "
            "here only so you know what is gone:"
        )
        for provider, entry in sorted(snap.remote_manifest.items()):
            ids = entry.get("item_ids") or []
            console.print(f"  [bold]{provider}[/bold]: {len(ids)} object(s)")
            for item in ids[:20]:
                console.print(f"    [dim]{escape(str(item))}[/dim]")
            if len(ids) > 20:
                console.print(f"    [dim]... and {len(ids) - 20} more[/dim]")
    if commit:
        # a restore rewrites and deletes files, so the live-harness hazard
        # applies here too -- and a rewritten SQLite db under a live -wal is
        # worse than either alone.
        snap_roots = tuple(Path(p) for rs in snap.targets.values() for p in rs)
        if not _liveness_ok(cfg, [], force=force, extra_roots=snap_roots):
            raise typer.Exit(code=3)
        # a restore is destructive too -- snapshot current state first
        pre = store.take(
            {s: tuple(Path(p) for p in roots) for s, roots in snap.targets.items()},
            label="pre-restore",
            memory_keep=cfg.memory_keep.as_record(),
        )
        console.print(f"[dim]snapshot {pre.id} taken before restoring[/dim]")
    # A restore may touch memory ONLY if the snapshot was taken with the memory
    # scope in play (`wipe memory`, `wipe all`, a manual `snapshot`). A
    # `wipe session` restore point also holds memory bytes (the snapshot covers
    # the whole root), but rolling memory back from it would undo memory the
    # agent wrote since -- state the user never asked to touch.
    # The memory protection recorded WITH the snapshot is honoured too: a
    # preset disabled since then must not turn a session restore into a
    # memory rollback.
    keep = (
        cfg.keep_for(MEMORY_SCOPE)
        if MEMORY_SCOPE in snap.scopes
        else cfg.keep.merged(KeepList.from_record(snap.memory_keep))
    )
    plan = store.restore(snap, keep) if commit else store.plan_restore(snap, keep)
    _print_restore(plan)
    if plan.errors:
        raise typer.Exit(code=1)
    if not commit:
        console.print("[dim]nothing changed. re-run with --commit to act.[/dim]")
    else:
        console.print("[green]restored.[/green]")


def _print_restore(plan: RestorePlan) -> None:
    for p in plan.restored:
        console.print(f"  [green]restore[/green] {escape(p)}")
    for p in plan.removed:
        console.print(f"  [red]remove[/red]  {escape(p)} [dim](did not exist at that time)[/dim]")
    for p in plan.skipped_keep:
        console.print(f"  [cyan]keep[/cyan]    {escape(p)}")
    for e in plan.errors:
        err_console.print(f"  [red]error[/red]   {escape(e)}")
    if plan.change_count == 0 and not plan.errors:
        console.print("  [dim]state already matches this snapshot[/dim]")


mcp_app = typer.Typer(help="MCP server.")
app.add_typer(mcp_app, name="mcp")


@mcp_app.command("serve")
def mcp_serve(
    transport: str = typer.Option(
        "stdio", "--transport", "-t", help="stdio (default) or streamable-http."
    ),
) -> None:
    """Serve NeurAIlyzer's verbs as MCP tools (nl_list_state, nl_snapshot, ...)."""
    from .mcp_server import serve

    serve(config_path=_state["config"], transport=transport)


if __name__ == "__main__":  # pragma: no cover
    app()
