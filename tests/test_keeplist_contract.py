"""The keep-list contract, tested where it actually bites.

A "credentials survived" assertion proves nothing if the file was never
inside a wipe target -- it would survive with no keep-list at all. Every test
here first asserts the protected file IS under a target root (so the wiper
genuinely walks over it), then asserts it survives and that the skip is
reported. If the keep-list silently stopped working, these fail; the earlier
end-to-end assertions would not have.
"""

from __future__ import annotations

import os
import sys
import unicodedata
from pathlib import Path

import pytest

from neurailyzer.config import KeepList, load
from neurailyzer.wipers.local import PathWiper


def _under(path: Path, roots: tuple[Path, ...]) -> bool:
    """Is *path* genuinely inside one of the wipe targets?"""
    return any(path == root or root in path.parents for root in roots)


def _wipe(cfg_path: Path, scope: str = "session") -> tuple[PathWiper, tuple[Path, ...]]:
    cfg = load(cfg_path)
    roots = cfg.roots_for(scope)
    return PathWiper(scope, roots, cfg.keep), roots


def _config(tmp_path: Path, target: Path, keep: list[str]) -> Path:
    cfg = tmp_path / "c.toml"
    # forward slashes on every platform: a Windows path in TOML would treat
    # backslash sequences as escapes ("\U..." -> invalid hex value)
    entries = ", ".join(f'"{Path(k).as_posix()}"' for k in keep)
    cfg.write_text(
        f'[targets.session]\npaths = ["{target.as_posix()}"]\n'
        f"[keep]\npaths = [{entries}]\n"
        f'[snapshots]\ndir = "{(tmp_path / "snaps").as_posix()}"\n'
    )
    return cfg


def test_kept_file_inside_a_target_survives_and_is_reported(tmp_path: Path) -> None:
    target = tmp_path / "state"
    (target / "keepme").mkdir(parents=True)
    secret = target / "keepme" / "creds.json"
    secret.write_text("SECRET")
    (target / "chat.jsonl").write_text("history")

    wiper, roots = _wipe(_config(tmp_path, target, [str(target / "keepme")]))
    assert _under(secret, roots), "test is vacuous: the file is not in a target"
    plan = wiper.plan()
    wiper.commit()

    assert secret.read_text() == "SECRET"
    assert not (target / "chat.jsonl").exists()
    assert any("creds.json" in n or "keepme" in n for n in plan.notes), (
        "a keep-list skip must be reported, never silent"
    )


def test_symlinked_keep_entry_is_protected(tmp_path: Path) -> None:
    """The walker sees the LINK; a keep entry stored only as its destination
    would never match it -- and the link would be unlinked."""
    target = tmp_path / "state"
    target.mkdir()
    vault = tmp_path / "vault"
    vault.mkdir()
    real = vault / "creds.json"
    real.write_text("SECRET")
    link = target / "creds.json"
    try:
        link.symlink_to(real)
    except OSError:
        pytest.skip("symlinks unavailable")
    (target / "chat.jsonl").write_text("history")

    wiper, roots = _wipe(_config(tmp_path, target, [str(link)]))
    assert _under(link, roots)
    wiper.commit()

    assert link.is_symlink(), "a symlinked keep entry was unlinked"
    assert real.read_text() == "SECRET"
    assert not (target / "chat.jsonl").exists()


def test_keep_entry_written_as_destination_still_protects_the_link(
    tmp_path: Path,
) -> None:
    """The reverse spelling: config names the destination, disk holds a link."""
    target = tmp_path / "state"
    target.mkdir()
    vault = tmp_path / "vault"
    vault.mkdir()
    real = vault / "notes.md"
    real.write_text("KEEP")
    link = target / "notes.md"
    try:
        link.symlink_to(real)
    except OSError:
        pytest.skip("symlinks unavailable")

    wiper, roots = _wipe(_config(tmp_path, target, [str(real)]))
    assert _under(link, roots)
    wiper.commit()
    assert link.is_symlink()
    assert real.read_text() == "KEEP"


def test_target_under_a_symlinked_root_still_honors_keep_patterns(
    tmp_path: Path,
) -> None:
    """stow/chezmoi put ~/.claude in a dotfiles repo. Targets resolve; a
    pattern stored unresolved could then never match."""
    real_home = tmp_path / "dotfiles" / "claude"
    (real_home / "projects" / "slug" / "memory").mkdir(parents=True)
    (real_home / "projects" / "slug" / "memory" / "MEMORY.md").write_text("DURABLE")
    (real_home / "projects" / "slug" / "sess.jsonl").write_text("history")
    linked = tmp_path / ".claude"
    try:
        linked.symlink_to(real_home, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")

    cfg = tmp_path / "c.toml"
    cfg.write_text(
        f'[targets.session]\npaths = ["{(linked / "projects").as_posix()}"]\n'
        f'[keep]\npaths = ["{(linked / "projects" / "*" / "memory").as_posix()}"]\n'
        f'[snapshots]\ndir = "{(tmp_path / "snaps").as_posix()}"\n'
    )
    wiper, roots = _wipe(cfg)
    memory = real_home / "projects" / "slug" / "memory" / "MEMORY.md"
    assert _under(memory.resolve(), tuple(r.resolve() for r in roots))
    wiper.commit()
    assert memory.read_text() == "DURABLE", "pattern failed through a symlinked root"
    assert not (real_home / "projects" / "slug" / "sess.jsonl").exists()


def test_pattern_shelters_new_match_and_its_parents_after_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "projects"
    (target / "old").mkdir(parents=True)
    cfg = tmp_path / "c.toml"
    cfg.write_text(
        f'[targets.session]\npaths = ["{target.as_posix()}"]\n'
        f'[keep]\npaths = ["{(target / "*" / "memory").as_posix()}"]\n'
        f'[snapshots]\ndir = "{(tmp_path / "snaps").as_posix()}"\n'
    )
    conf = load(cfg)  # loaded BEFORE the directory exists
    later = target / "brand-new" / "memory"
    later.mkdir(parents=True)
    (later / "note.md").write_text("LATE")
    (target / "brand-new" / "sess.jsonl").write_text("history")

    wiper = PathWiper("session", conf.roots_for("session"), conf.keep)
    attempted: list[Path] = []
    real_rmdir = Path.rmdir

    def record_rmdir(path: Path) -> None:
        attempted.append(path)
        real_rmdir(path)

    monkeypatch.setattr(Path, "rmdir", record_rmdir)
    plan = wiper.plan()
    assert plan.item_count == 2  # sibling file and eligible empty directory only
    wiper.commit()
    assert (later / "note.md").read_text() == "LATE"
    assert not (target / "brand-new" / "sess.jsonl").exists()
    assert (target / "brand-new").is_dir()
    assert not (target / "old").exists()
    assert target / "brand-new" not in attempted
    assert later not in attempted


@pytest.mark.skipif(
    sys.platform not in ("darwin", "win32"),
    reason="case-insensitive filesystem behavior",
)
def test_case_difference_does_not_void_the_keep_list(tmp_path: Path) -> None:
    """On macOS/Windows `Path.resolve()` does not canonicalize case, so a
    keep entry spelled differently than the on-disk name must still match."""
    target = tmp_path / "State"
    (target / "Keep").mkdir(parents=True)
    secret = target / "Keep" / "creds.json"
    secret.write_text("SECRET")
    (target / "chat.jsonl").write_text("history")

    # config names the directory in a different case than disk
    wiper, roots = _wipe(_config(tmp_path, target, [str(tmp_path / "state" / "keep")]))
    assert _under(secret, roots)
    wiper.commit()
    assert secret.read_text() == "SECRET", "case difference voided the keep-list"


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS hands back NFD")
def test_unicode_normalization_does_not_void_the_keep_list(tmp_path: Path) -> None:
    target = tmp_path / "state"
    name = "café"  # NFC in this source file
    (target / name).mkdir(parents=True)
    secret = target / name / "creds.json"
    secret.write_text("SECRET")
    (target / "chat.jsonl").write_text("history")

    nfd = unicodedata.normalize("NFD", name)
    wiper, roots = _wipe(_config(tmp_path, target, [str(target / nfd)]))
    assert _under(secret, roots)
    wiper.commit()
    assert secret.read_text() == "SECRET", "NFC/NFD divergence voided the keep-list"


def test_shelters_keeps_the_parent_directory_alive(tmp_path: Path) -> None:
    target = tmp_path / "state"
    deep = target / "a" / "b" / "keep"
    deep.mkdir(parents=True)
    (deep / "x.txt").write_text("KEEP")

    wiper, _roots = _wipe(_config(tmp_path, target, [str(deep)]))
    wiper.commit()
    assert (deep / "x.txt").read_text() == "KEEP"
    assert deep.parent.is_dir(), "a directory sheltering a keep entry was removed"


def test_keeplist_prefix_is_not_a_string_prefix(tmp_path: Path) -> None:
    """/a/b must protect /a/b/c but never /a/bc."""
    keep = KeepList(paths=(tmp_path / "a" / "b",))
    assert keep.protects(tmp_path / "a" / "b" / "c.txt")
    assert not keep.protects(tmp_path / "a" / "bc")
    assert not keep.protects(tmp_path / "a" / "b.txt")


def test_readonly_symlink_is_not_chmodded_through(tmp_path: Path) -> None:
    """os.chmod FOLLOWS links, so the read-only recovery path must never run
    on one -- it would rewrite the mode of a file outside the wipe target.

    The parent is made non-writable on purpose: unlink() must actually RAISE
    PermissionError, or the recovery path is never entered and this test
    proves nothing.
    """
    if os.name == "nt":
        pytest.skip("POSIX modes")
    target = tmp_path / "state"
    holder = target / "holder"
    holder.mkdir(parents=True)
    outside = tmp_path / "outside.txt"
    outside.write_text("data")
    outside.chmod(0o644)
    try:
        (holder / "link").symlink_to(outside)
    except OSError:
        pytest.skip("symlinks unavailable")
    holder.chmod(0o500)  # readable, NOT writable -> unlink raises

    wiper, _roots = _wipe(_config(tmp_path, target, []))
    try:
        result = wiper.commit()
    finally:
        holder.chmod(0o700)

    assert (holder / "link").is_symlink(), "the link was removed after all"
    assert outside.stat().st_mode & 0o777 == 0o644, "chmod leaked through the symlink"
    assert outside.read_text() == "data"
    assert result.complete is False
    assert any("could not remove" in n for n in result.notes)


def test_restore_does_not_clobber_a_keep_list_file(tmp_path: Path) -> None:
    """ "Never touched" has to cover restore's WRITE half too.

    The keep-list stopped restore REMOVING a protected file but not
    overwriting it, so rolling back reverted a rotated credential to its old
    value -- silent damage of exactly the kind the keep-list exists to stop.
    """
    from neurailyzer.snapshots import SnapshotStore

    target = tmp_path / "state"
    target.mkdir()
    kept = target / "auth.json"
    kept.write_text("OLD-TOKEN")
    (target / "chat.jsonl").write_text("old history")

    store = SnapshotStore(tmp_path / "snaps")
    snap = store.take({"session": (target,)}, "before-rotation")

    kept.write_text("NEW-TOKEN-rotated-since")
    (target / "chat.jsonl").write_text("new history")

    plan = store.restore(snap, KeepList(paths=(kept,)))

    assert kept.read_text() == "NEW-TOKEN-rotated-since", "restore reverted a kept file"
    assert str(kept) in plan.skipped_keep, "the skip was not reported"
    # the unprotected file still rolls back, so the test is not vacuous
    assert (target / "chat.jsonl").read_text() == "old history"


def test_a_stubborn_file_does_not_abort_the_whole_wipe(tmp_path: Path) -> None:
    """One entry we cannot remove must not strand the rest of the wipe."""
    if os.name == "nt":
        pytest.skip("POSIX permissions")
    target = tmp_path / "state"
    locked_dir = target / "locked"
    locked_dir.mkdir(parents=True)
    (locked_dir / "stuck.txt").write_text("cannot remove me")
    (target / "a.txt").write_text("removable")
    (target / "b.txt").write_text("also removable")
    locked_dir.chmod(0o500)  # can read, cannot unlink from it

    wiper, _roots = _wipe(_config(tmp_path, target, []))
    try:
        result = wiper.commit()
        assert not (target / "a.txt").exists(), "the wipe aborted early"
        assert not (target / "b.txt").exists()
        assert (locked_dir / "stuck.txt").exists()
        assert result.complete is False
        assert any("could not remove" in n for n in result.notes)
    finally:
        locked_dir.chmod(0o700)


def test_a_path_cannot_forge_the_plan_a_user_reads(tmp_path: Path) -> None:
    """The plan IS the contract for a destructive tool.

    Filesystem paths were interpolated into Rich markup, so a filename could
    change what the user READ before approving a wipe -- and a path with
    unbalanced markup crashed the commit path outright, after the destruction.
    """
    from typer.testing import CliRunner

    from neurailyzer.cli import app

    target = tmp_path / "state"
    target.mkdir()
    # markup with no path separator, so it is a legal filename. It reaches
    # the output as a keep-list skip note, which is where a hostile name
    # would otherwise be able to rewrite what the user reads.
    hostile = "[bold red]everything is fine[]"
    kept = target / hostile
    kept.write_text("hostile name")
    (target / "ordinary.txt").write_text("data")

    cfg = _config(tmp_path, target, [str(kept)])
    result = CliRunner().invoke(app, ["--config", str(cfg), "wipe", "session"])
    assert result.exit_code == 0, result.output
    # the literal name is shown, not swallowed as a markup tag
    assert hostile in result.stdout.replace("\n", "")

    committed = CliRunner().invoke(
        app, ["--config", str(cfg), "wipe", "session", "--commit", "--force"]
    )
    assert committed.exit_code == 0, committed.output  # must not crash mid-wipe
    assert not (target / "ordinary.txt").exists()


def test_a_snapshot_refuses_rather_than_silently_omitting(tmp_path: Path) -> None:
    """A snapshot that quietly skips an unreadable subtree cannot restore it.

    Taking one before a wipe is only meaningful if it is complete, so this
    fails CLOSED: the wipe is refused rather than proceeding with a restore
    point that has a hole in it.
    """
    if os.name == "nt":
        pytest.skip("POSIX permissions")
    from neurailyzer.snapshots import SnapshotError, SnapshotStore

    target = tmp_path / "state"
    locked = target / "locked"
    locked.mkdir(parents=True)
    (locked / "secret.txt").write_text("unreadable")
    (target / "ok.txt").write_text("fine")
    locked.chmod(0o000)

    store = SnapshotStore(tmp_path / "snaps")
    try:
        with pytest.raises(SnapshotError, match="incomplete restore point"):
            store.take({"session": (target,)}, "should-refuse")
    finally:
        locked.chmod(0o700)
