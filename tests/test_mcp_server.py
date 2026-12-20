"""MCP surface: tools registered, gates identical to the CLI's."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("mcp", reason="mcp extra not installed")

from neurailyzer import core  # noqa: E402
from neurailyzer.config import KeepList  # noqa: E402
from neurailyzer.mcp_server import build_server  # noqa: E402
from neurailyzer.snapshots import Snapshot, SnapshotStore  # noqa: E402


def _call(server: Any, tool: str, args: dict[str, Any]) -> Any:
    result = asyncio.run(server.call_tool(tool, args))
    assert not result.is_error, result.content
    out = result.structured_content
    # a non-dict tool return is wrapped as {"result": ...} by the SDK
    return out["result"] if isinstance(out, dict) and set(out) == {"result"} else out


def test_all_four_verbs_registered(state: dict[str, Path]) -> None:
    server = build_server(str(state["config"]))
    tools = {t.name for t in asyncio.run(server.list_tools())}
    assert {"nl_list_state", "nl_snapshot", "nl_wipe", "nl_restore"} <= tools


def test_nl_list_state_reports_scopes(state: dict[str, Path]) -> None:
    server = build_server(str(state["config"]))
    out = _call(server, "nl_list_state", {})
    assert out["ok"] is True
    by_scope = {r["scope"]: r for r in out["scopes"]}
    assert by_scope["session"]["configured"] is True
    assert by_scope["rag"]["adapter_available"] is False


def test_nl_wipe_defaults_to_dry_run(state: dict[str, Path]) -> None:
    server = build_server(str(state["config"]))
    out = _call(server, "nl_wipe", {"scopes": ["sandbox"]})
    assert out["dry_run"] is True
    assert (state["sandbox"] / "notes.txt").exists()  # nothing changed


def test_nl_wipe_all_is_refused_over_mcp(state: dict[str, Path]) -> None:
    server = build_server(str(state["config"]))
    out = _call(server, "nl_wipe", {"scopes": ["all"], "commit": True})
    assert out["ok"] is False
    assert (state["sandbox"] / "notes.txt").exists()


def test_nl_wipe_commit_snapshots_then_wipes(state: dict[str, Path]) -> None:
    server = build_server(str(state["config"]))
    out = _call(server, "nl_wipe", {"scopes": ["sandbox"], "commit": True})
    assert out["ok"] is True
    assert out["outcome"] == "verified"
    assert out["snapshot"] is not None
    assert not (state["sandbox"] / "notes.txt").exists()
    assert (state["keep"] / "pinned.txt").exists()


def test_nl_wipe_empty_and_incomplete_are_not_verified(
    state: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    server = build_server(str(state["config"]))
    empty = _call(server, "nl_wipe", {"scopes": ["rag"], "commit": True})
    assert empty["outcome"] == "no-op" and empty["ok"] is False
    assert empty["snapshot"] is None and empty["verified"] == {}

    original = core.PathWiper.commit

    def incomplete(self: Any) -> Any:
        return replace(original(self), complete=False)

    monkeypatch.setattr(core.PathWiper, "commit", incomplete)
    partial = _call(server, "nl_wipe", {"scopes": ["sandbox"], "commit": True})
    assert partial["outcome"] == "incomplete" and partial["ok"] is False
    assert partial["verified"] == {"sandbox": True}


def test_nl_wipe_only_empty_directories_is_verified(state: dict[str, Path]) -> None:
    empty = state["root"] / "empty-target"
    (empty / "child").mkdir(parents=True)
    cfg = state["config"]
    cfg.write_text(cfg.read_text().replace(state["sandbox"].as_posix(), empty.as_posix()))
    out = _call(build_server(str(cfg)), "nl_wipe", {"scopes": ["sandbox"], "commit": True})
    assert out["ok"] is True and out["outcome"] == "verified"
    assert not (empty / "child").exists()


def test_nl_snapshot_then_nl_restore_round_trip(state: dict[str, Path]) -> None:
    server = build_server(str(state["config"]))
    took = _call(server, "nl_snapshot", {"label": "mcp-golden"})
    assert took["ok"] is True
    (state["sandbox"] / "notes.txt").write_text("mutated")
    out = _call(server, "nl_restore", {"to": took["id"], "commit": True})
    assert out["ok"] is True
    assert (state["sandbox"] / "notes.txt").read_text() == "scratch note"


@pytest.mark.parametrize("commit", [False, True])
def test_damaged_restore_is_an_mcp_refusal_without_target_changes(
    state: dict[str, Path], damaged_restore: tuple[SnapshotStore, Snapshot, str], commit: bool
) -> None:
    store, snap, error = damaged_restore
    before = {s.id for s in store.list()}
    out = _call(build_server(str(state["config"])), "nl_restore", {"to": snap.id, "commit": commit})
    assert out["ok"] is False
    assert any(error in e for e in out["errors"])
    assert not out["restored"] and not out["removed"]
    assert {s.id for s in store.list()} == before
    assert (state["sandbox"] / "notes.txt").read_text() == "new notes"
    assert (state["sandbox"] / "deep" / "nested" / "artifact.bin").read_bytes() == b"new artifact"
    assert (state["sandbox"] / "new-dir" / "new.txt").read_text() == "new file"


def test_mcp_restore_prunes_but_preserves_usable_rollback(state: dict[str, Path]) -> None:
    cfg = state["config"]
    cfg.write_text(cfg.read_text().replace("retention = 5", "retention = 2"))
    server = build_server(str(cfg))
    golden = _call(server, "nl_snapshot", {"label": "golden"})["id"]
    _call(server, "nl_snapshot", {"label": "extra"})
    (state["sandbox"] / "notes.txt").write_text("newer")
    out = _call(server, "nl_restore", {"to": golden, "commit": True})
    store = SnapshotStore(state["snapdir"])
    snaps = store.list()
    assert out["ok"] is True and len(snaps) == 2
    rollback = next(s for s in snaps if s.label == "pre-restore")
    assert rollback.id != golden
    assert (state["sandbox"] / "notes.txt").read_text() == "scratch note"
    assert store.restore(rollback, KeepList()).errors == []
    assert (state["sandbox"] / "notes.txt").read_text() == "newer"


def test_nl_wipe_refuses_to_commit_remote_over_mcp(state: dict[str, Path]) -> None:
    """Local wipes are snapshot-protected; remote deletes are irreversible.

    An agent may look at the plan, but only a human commits a delete that no
    snapshot can undo.
    """
    cfg = state["config"]
    cfg.write_text(cfg.read_text() + '\n[remote.openai]\nsurfaces = ["files"]\n')
    server = build_server(str(cfg))
    out = _call(server, "nl_wipe", {"scopes": ["remote"], "commit": True})
    assert out["ok"] is False
    assert "irreversible" in out["reason"]


def test_nl_wipe_allows_planning_remote_over_mcp(state: dict[str, Path]) -> None:
    cfg = state["config"]
    cfg.write_text(cfg.read_text() + '\n[remote.openai]\nsurfaces = ["files"]\n')
    server = build_server(str(cfg))
    out = _call(server, "nl_wipe", {"scopes": ["remote"], "commit": False})
    assert out["ok"] is True
    assert out["dry_run"] is True


def test_nl_wipe_refuses_remote_hidden_inside_all(state: dict[str, Path]) -> None:
    """'all' expands to include remote -- the gate must catch that too."""
    server = build_server(str(state["config"]))
    out = _call(server, "nl_wipe", {"scopes": ["all"], "commit": True})
    assert out["ok"] is False


def test_nl_wipe_honors_the_liveness_guard(state: dict[str, Path]) -> None:
    """MCP is the surface where an agent wipes MID-SESSION -- the harness
    holding the store open is the one making the call, so this is the
    guaranteed-live case, not an edge case."""
    (state["sandbox"] / "state.db").write_bytes(b"SQLite format 3\x00")
    (state["sandbox"] / "state.db-wal").write_bytes(b"wal")
    cfg = state["config"]
    cfg.write_text(cfg.read_text() + '\n[presets]\nenabled = ["hermes"]\n')
    server = build_server(str(cfg))
    out = _call(server, "nl_wipe", {"scopes": ["sandbox"], "commit": True})
    assert out["ok"] is False
    assert "RUNNING" in out["reason"]
    assert out["liveness"]
    assert (state["sandbox"] / "notes.txt").exists()  # nothing was wiped


def test_nl_wipe_force_overrides_the_liveness_guard(state: dict[str, Path]) -> None:
    (state["sandbox"] / "state.db-wal").write_bytes(b"wal")
    cfg = state["config"]
    cfg.write_text(cfg.read_text() + '\n[presets]\nenabled = ["hermes"]\n')
    server = build_server(str(cfg))
    out = _call(server, "nl_wipe", {"scopes": ["sandbox"], "commit": True, "force": True})
    assert out["ok"] is True
    assert not (state["sandbox"] / "notes.txt").exists()


def test_nl_list_state_shows_the_remote_scope(state: dict[str, Path]) -> None:
    """An agent that cannot see the scope can still name it -- and it is the
    one whose deletes nothing can undo."""
    cfg = state["config"]
    cfg.write_text(cfg.read_text() + '\n[remote.openai]\nsurfaces = ["files"]\n')
    out = _call(build_server(str(cfg)), "nl_list_state", {})
    by_scope = {r["scope"]: r for r in out["scopes"]}
    assert "remote" in by_scope
    assert by_scope["remote"]["irreversible"] is True
    assert by_scope["remote"]["counted"] is False  # no network call was made
    assert by_scope["session"]["irreversible"] is False


def test_a_broken_config_is_a_refusal_not_a_traceback(tmp_path: Path) -> None:
    """An agent can act on {ok: false, reason}; it cannot act on a stack
    trace surfaced as a tool error."""
    missing = tmp_path / "nope" / "config.toml"
    server = build_server(str(missing))
    for tool, args in (
        ("nl_list_state", {}),
        ("nl_snapshot", {}),
        ("nl_wipe", {"scopes": ["session"]}),
        ("nl_restore", {"to": "2026-01-01T00:00"}),
    ):
        out = _call(server, tool, args)
        assert out["ok"] is False, tool
        assert "config" in out["reason"].lower(), tool
        assert "hint" in out, tool


def test_an_invalid_config_is_also_a_refusal(tmp_path: Path) -> None:
    bad = tmp_path / "bad.toml"
    bad.write_text('[targets.rag]\npaths = ["/x"]\n')
    out = _call(build_server(str(bad)), "nl_list_state", {})
    assert out["ok"] is False
    assert "no adapter" in out["reason"]


def test_nl_restore_honors_the_liveness_guard(state: dict[str, Path]) -> None:
    """An agent restoring mid-session is the live case, same as nl_wipe."""
    cfg = state["config"]
    cfg.write_text(cfg.read_text() + '\n[presets]\nenabled = ["hermes"]\n')
    server = build_server(str(cfg))
    took = _call(server, "nl_snapshot", {"label": "before"})
    assert took["ok"] is True
    (state["sandbox"] / "state.db-wal").write_bytes(b"live wal")
    out = _call(server, "nl_restore", {"to": took["id"], "commit": True})
    assert out["ok"] is False
    assert "RUNNING" in out["reason"]
    assert out["liveness"]
    assert (state["sandbox"] / "state.db-wal").exists()


def test_nl_restore_force_overrides(state: dict[str, Path]) -> None:
    cfg = state["config"]
    cfg.write_text(cfg.read_text() + '\n[presets]\nenabled = ["hermes"]\n')
    server = build_server(str(cfg))
    took = _call(server, "nl_snapshot", {"label": "before"})
    (state["sandbox"] / "state.db-wal").write_bytes(b"live wal")
    out = _call(server, "nl_restore", {"to": took["id"], "commit": True, "force": True})
    assert out["ok"] is True
