"""Point-in-time snapshots: take / list / restore ``--to T``.

Layout (all under the configured snapshot dir, which the keep-list always
protects):

    blobs/<aa>/<sha256>      content-addressed file bodies (deduplicated)
    manifests/<id>.json      one manifest per snapshot

A manifest records, per target root: every file (relpath, sha256, size, mode,
mtime), every directory (so empty ones come back), and every symlink (the link
itself, never its destination). Snapshot ids are filesystem-safe on every
platform (UTC compact timestamp — no colons, which Windows forbids).

``restore`` is a true rollback: it rewrites recorded files, recreates dirs and
links, and removes anything present now that the snapshot doesn't know --
except keep-list entries, which are skipped and reported.
"""

from __future__ import annotations

import builtins  # the SnapshotStore.list method shadows the builtin in annotations
import contextlib
import hashlib
import json
import os
import secrets
import shutil
import stat
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from .config import KeepList

_BLOBS = "blobs"
_MANIFESTS = "manifests"

#: The store holds VERBATIM COPIES of whatever was in the wipe targets --
#: session transcripts, and any credential a user pointed a target at. It is
#: therefore created owner-only: a hygiene tool must not be the thing that
#: discloses the secrets it was asked to clean up around.
_STORE_DIR_MODE = 0o700
_BLOB_FILE_MODE = 0o600


class SnapshotError(RuntimeError):
    """A snapshot operation failed. The message says why."""


@dataclass(frozen=True)
class FileRecord:
    """One regular file inside a snapshot."""

    target: str  # absolute target root (native form)
    relpath: str  # POSIX-style path relative to the target root
    sha256: str
    size: int
    mode: int
    mtime: float


@dataclass(frozen=True)
class DirRecord:
    """One directory inside a snapshot -- with its mode.

    Modes matter: recreating a 0700 directory at the umask default would turn
    a private tree world-readable as a side effect of rolling back.
    """

    target: str
    relpath: str
    mode: int = 0o755


@dataclass(frozen=True)
class LinkRecord:
    """One symlink inside a snapshot -- the link itself, never what it points at."""

    target: str
    relpath: str
    link_to: str


@dataclass(frozen=True)
class Snapshot:
    """A restore point."""

    id: str
    label: str
    taken_at: datetime  # aware, UTC
    scopes: tuple[str, ...]
    targets: dict[str, tuple[str, ...]]  # scope -> absolute roots
    dir_roots: tuple[str, ...]  # roots that were directories when taken
    files: tuple[FileRecord, ...]
    dirs: tuple[DirRecord, ...]
    links: tuple[LinkRecord, ...]
    #: provider -> what existed remotely at T. Remote deletes are one-way, so
    #: this is a RECORD, not restorable content (DESIGN 7).
    remote_manifest: dict[str, Any] | None = None
    #: the memory keep entries in force when the snapshot was taken (see
    #: Config.memory_keep). None on manifests from before this field existed.
    memory_keep: dict[str, Any] | None = None

    @property
    def file_count(self) -> int:
        return len(self.files)

    @property
    def total_bytes(self) -> int:
        return sum(f.size for f in self.files)


@dataclass
class RestorePlan:
    """What a restore would do (dry-run) or did (commit)."""

    snapshot_id: str
    restored: list[str] = field(default_factory=list)  # written back from blobs
    removed: list[str] = field(default_factory=list)  # present now, absent at T
    skipped_keep: list[str] = field(default_factory=list)  # keep-list, untouched
    errors: list[str] = field(default_factory=list)

    @property
    def change_count(self) -> int:
        return len(self.restored) + len(self.removed)


def _hash_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _walk_tree(root: Path) -> tuple[list[Path], list[Path], list[Path]]:
    """(files, dirs, symlinks) under *root*, never following symlinks.

    Read errors RAISE rather than being swallowed: a snapshot that silently
    omits an unreadable subtree cannot restore it later, and the whole point
    of taking one before a wipe is that it is complete. The wiper reports
    such errors; the snapshot must refuse outright and fail the wipe closed.
    """
    files: list[Path] = []
    dirs: list[Path] = []
    links: list[Path] = []

    def _raise(exc: OSError) -> None:
        raise SnapshotError(
            f"cannot read {exc.filename} while taking a snapshot "
            f"({exc.strerror}) -- refusing to record an incomplete restore point"
        ) from exc

    # One explicit lstat on the root: `Path.exists()` is False for EACCES as
    # well as ENOENT, and an unreadable root recorded as "nothing here" is an
    # incomplete restore point wearing a complete one's face.
    try:
        st = os.lstat(root)
    except FileNotFoundError:
        return files, dirs, links
    except OSError as exc:
        _raise(exc)
    if stat.S_ISLNK(st.st_mode):
        return files, dirs, links
    if not stat.S_ISDIR(st.st_mode):
        return [root], dirs, links
    for cur, dnames, fnames in os.walk(root, followlinks=False, onerror=_raise):
        cur_p = Path(cur)
        for d in list(dnames):
            p = cur_p / d
            if p.is_symlink():
                dnames.remove(d)  # never descend through a link
                links.append(p)
            else:
                dirs.append(p)
        for f in fnames:
            p = cur_p / f
            if p.is_symlink():
                links.append(p)
            else:
                files.append(p)
    return files, dirs, links


def _parse_manifest(data: dict[str, Any]) -> Snapshot:
    return Snapshot(
        id=data["id"],
        label=data["label"],
        taken_at=datetime.fromisoformat(data["taken_at"]),
        scopes=tuple(data["scopes"]),
        targets={k: tuple(v) for k, v in data["targets"].items()},
        dir_roots=tuple(data["dir_roots"]),
        remote_manifest=data.get("remote_manifest"),
        memory_keep=data.get("memory_keep"),
        files=tuple(FileRecord(**f) for f in data["files"]),
        # tolerate the older 2-element form so pre-existing snapshots still load
        dirs=tuple(
            DirRecord(d[0], d[1], d[2] if len(d) > 2 else 0o755)
            if isinstance(d, list)
            else DirRecord(**d)
            for d in data["dirs"]
        ),
        links=tuple(LinkRecord(**ln) for ln in data["links"]),
    )


def parse_point_in_time(raw: str) -> datetime:
    """Parse ``--to``: ISO-8601, naive times taken as local time."""
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise SnapshotError(
            f"--to {raw!r} is neither a snapshot id nor an ISO-8601 time (e.g. 2026-07-09T04:00)"
        ) from exc
    if dt.tzinfo is None:
        try:
            dt = dt.astimezone()  # interpret as local time
        except (OSError, OverflowError, ValueError):
            # Windows localtime() can't map far-future/past dates -- outside
            # any plausible DST question, so plain UTC is the right reading.
            dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


class SnapshotStore:
    """Content-addressed snapshot store rooted at *root*."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.blob_dir = root / _BLOBS
        self.manifest_dir = root / _MANIFESTS
        #: manifests that could not be read on the last list() call
        self.corrupt: builtins.list[str] = []

    # -- take -----------------------------------------------------------------

    def _mkdir_private(self, path: Path) -> None:
        """Create *path* (and parents) owner-only where the OS supports it."""
        path.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            for d in (path, *[p for p in path.parents if self.root in p.parents or p == self.root]):
                with contextlib.suppress(OSError):
                    os.chmod(d, _STORE_DIR_MODE)

    def take(
        self,
        targets: dict[str, tuple[Path, ...]],
        label: str,
        remote_manifest: dict[str, Any] | None = None,
        memory_keep: dict[str, Any] | None = None,
    ) -> Snapshot:
        """Record every file/dir/symlink under the target roots.

        ``memory_keep`` is the record of which paths are agent memory
        (``Config.memory_keep.as_record()``); it travels with the restore
        point so memory stays protected on restore even after the preset
        that named it is gone. Omitted, it is recorded as UNKNOWN (``null``),
        exactly like a pre-0.2 manifest, and a restore over MCP refuses the
        snapshot. A caller who knows there is no memory says so explicitly:
        ``memory_keep={"paths": [], "patterns": []}``.
        """
        self._mkdir_private(self.blob_dir)
        self._mkdir_private(self.manifest_dir)
        if os.name != "nt":
            with contextlib.suppress(OSError):
                os.chmod(self.root, _STORE_DIR_MODE)

        now = datetime.now(UTC)
        slug = "".join(c if c.isalnum() or c in "-_" else "-" for c in label)[:40] or "snap"
        snap_id = f"{now.strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(2)}-{slug}"

        files: list[FileRecord] = []
        dirs: list[DirRecord] = []
        links: list[LinkRecord] = []
        dir_roots: set[str] = set()
        for _scope, roots in sorted(targets.items()):
            for root in roots:
                froms, ds, lns = _walk_tree(root)
                if root.is_dir() and not root.is_symlink():
                    dir_roots.add(str(root))
                base = root if root.is_dir() else root.parent
                for f in froms:
                    digest = self._store_blob(f)
                    st = f.stat()
                    files.append(
                        FileRecord(
                            target=str(root),
                            relpath=f.relative_to(base).as_posix(),
                            sha256=digest,
                            size=st.st_size,
                            mode=st.st_mode,
                            mtime=st.st_mtime,
                        )
                    )
                for d in ds:
                    dirs.append(
                        DirRecord(
                            target=str(root),
                            relpath=d.relative_to(base).as_posix(),
                            mode=stat.S_IMODE(d.stat().st_mode),
                        )
                    )
                for ln in lns:
                    links.append(
                        LinkRecord(
                            target=str(root),
                            relpath=ln.relative_to(base).as_posix(),
                            link_to=os.readlink(ln),
                        )
                    )

        snap = Snapshot(
            id=snap_id,
            label=label,
            taken_at=now,
            scopes=tuple(sorted(targets)),
            targets={scope: tuple(str(r) for r in roots) for scope, roots in targets.items()},
            dir_roots=tuple(sorted(dir_roots)),
            files=tuple(files),
            dirs=tuple(dirs),
            links=tuple(links),
            remote_manifest=remote_manifest,
            memory_keep=memory_keep,
        )
        manifest = {
            "id": snap.id,
            "label": snap.label,
            "taken_at": snap.taken_at.isoformat(),
            "scopes": list(snap.scopes),
            "targets": {k: list(v) for k, v in snap.targets.items()},
            "dir_roots": list(snap.dir_roots),
            "files": [vars(f) for f in snap.files],
            "dirs": [vars(d) for d in snap.dirs],
            "links": [vars(ln) for ln in snap.links],
            "remote_manifest": snap.remote_manifest,
            "memory_keep": snap.memory_keep,
        }
        path = self.manifest_dir / f"{snap_id}.json"
        path.write_text(json.dumps(manifest, indent=1), encoding="utf-8")
        if os.name != "nt":
            # a manifest lists every path that existed -- itself sensitive
            with contextlib.suppress(OSError):
                os.chmod(path, _BLOB_FILE_MODE)
        return snap

    def _store_blob(self, src: Path) -> str:
        digest = _hash_file(src)
        dest = self.blob_dir / digest[:2] / digest
        if not dest.exists():
            self._mkdir_private(dest.parent)
            tmp = dest.with_suffix(".tmp")
            tmp.write_bytes(src.read_bytes())
            if os.name != "nt":
                # the source may be a 0600 credential; the copy must not be
                # more permissive than the original ever was
                with contextlib.suppress(OSError):
                    os.chmod(tmp, _BLOB_FILE_MODE)
            tmp.replace(dest)
        return digest

    # -- list / resolve -------------------------------------------------------

    def list(self) -> builtins.list[Snapshot]:
        """All readable snapshots, oldest first.

        A corrupt manifest is SKIPPED, not raised: one truncated file must
        not make every other restore point in the store unreachable. The
        damaged ids are recorded in :attr:`corrupt` so callers can surface
        them -- silently losing a snapshot the user believes they have would
        be just as bad.
        """
        self.corrupt = []
        if not self.manifest_dir.is_dir():
            return []
        snaps: builtins.list[Snapshot] = []
        for mf in sorted(self.manifest_dir.glob("*.json")):
            try:
                snaps.append(_parse_manifest(json.loads(mf.read_text(encoding="utf-8"))))
            except (json.JSONDecodeError, KeyError, TypeError, ValueError, OSError) as exc:
                self.corrupt.append(f"{mf.name}: {exc}")
        snaps.sort(key=lambda s: s.taken_at)
        return snaps

    def resolve(self, to: str) -> Snapshot | None:
        """*to* is a snapshot id, or a time -- nearest snapshot at/before it.

        Snapshots that record no file targets at all (a remote-only wipe
        takes one purely to keep the id manifest) are skipped when resolving
        BY TIME: they carry nothing to roll a file tree back to, so letting
        one answer "restore me to now" would silently shadow the real restore
        point sitting just behind it. They remain resolvable by exact id.
        """
        snaps = self.list()
        for s in snaps:
            if s.id == to:
                return s
        point = parse_point_in_time(to)
        eligible = [s for s in snaps if s.taken_at <= point]
        with_content = [s for s in eligible if s.targets]
        if with_content:
            return with_content[-1]
        return eligible[-1] if eligible else None

    # -- restore --------------------------------------------------------------

    def plan_restore(self, snap: Snapshot, keep: KeepList) -> RestorePlan:
        return self._restore(snap, keep, commit=False)

    def restore(self, snap: Snapshot, keep: KeepList) -> RestorePlan:
        return self._restore(snap, keep, commit=True)

    def _restore(self, snap: Snapshot, keep: KeepList, *, commit: bool) -> RestorePlan:
        plan = RestorePlan(snapshot_id=snap.id)
        for roots in snap.targets.values():
            for root in roots:
                if Path(root).is_symlink():
                    plan.errors.append(f"target root is a symlink: {root}")
        if plan.errors:
            return plan
        with contextlib.ExitStack() as stack:
            staging: Path | None = None
            if commit:
                try:
                    staging = Path(
                        stack.enter_context(
                            tempfile.TemporaryDirectory(prefix=".restore-", dir=self.root)
                        )
                    )
                except OSError as exc:
                    plan.errors.append(f"could not stage restore data: {exc}")
                    return plan
            files = self._prepare_restore_files(snap, keep, plan, staging)
            if plan.errors:
                # No target writes, unlinks, rmdirs or chmods before every
                # required blob has passed validation. A partial rollback
                # would destroy newer state without restoring the old state.
                return plan
            return self._apply_restore(snap, keep, plan, files, commit=commit)

    def _prepare_restore_files(
        self, snap: Snapshot, keep: KeepList, plan: RestorePlan, staging: Path | None
    ) -> builtins.list[tuple[Path, FileRecord, Path]]:
        """Validate needed bytes; commits retain private copies until applied.

        Stream rather than loading an entire snapshot into memory. Staging
        also avoids re-reading mutable store blobs after target cleanup.
        Kept and already-matching files need no blob to be restored.
        """
        files: list[tuple[Path, FileRecord, Path]] = []
        dir_roots = set(snap.dir_roots)
        wanted_files = {(f.target, f.relpath): f for f in snap.files}
        for (target, relpath), rec in sorted(wanted_files.items()):
            dest = _dest(target, relpath, dir_roots)
            if keep.protects(dest):
                plan.skipped_keep.append(str(dest))
                continue
            try:
                root = Path(target)
                through_link = any(
                    parent.is_symlink()
                    for parent in reversed(dest.parents)
                    if parent == root or root in parent.parents
                )
                # Cleanup removes directory symlinks inside the target.
                # Matching bytes behind one will disappear with that link,
                # so they still need a verified blob to be restored.
                if (
                    not through_link
                    and dest.is_file()
                    and not dest.is_symlink()
                    and _hash_file(dest) == rec.sha256
                ):
                    continue
            except OSError as exc:
                plan.errors.append(f"could not inspect {dest}: {exc}")
                continue

            blob = self.blob_dir / rec.sha256[:2] / rec.sha256
            prepared = staging / rec.sha256 if staging is not None else blob
            digest = hashlib.sha256()
            size = 0
            try:
                with (
                    blob.open("rb") as source,
                    prepared.open("wb")
                    if staging is not None
                    else contextlib.nullcontext() as sink,
                ):
                    while chunk := source.read(1024 * 1024):
                        digest.update(chunk)
                        size += len(chunk)
                        if sink is not None:
                            sink.write(chunk)
            except FileNotFoundError:
                plan.errors.append(f"missing blob for {dest} ({rec.sha256[:12]}...)")
                continue
            except OSError as exc:
                plan.errors.append(f"could not read blob or stage restore data for {dest}: {exc}")
                continue
            if digest.hexdigest() != rec.sha256 or size != rec.size:
                plan.errors.append(f"corrupt blob for {dest} ({rec.sha256[:12]}...)")
                continue
            files.append((dest, rec, prepared))
        return files

    def _apply_restore(
        self,
        snap: Snapshot,
        keep: KeepList,
        plan: RestorePlan,
        files_to_restore: builtins.list[tuple[Path, FileRecord, Path]],
        *,
        commit: bool,
    ) -> RestorePlan:
        roots = [Path(r) for rs in snap.targets.values() for r in rs]

        wanted_files = {(f.target, f.relpath): f for f in snap.files}
        wanted_dirs = {(d.target, d.relpath): d for d in snap.dirs}
        wanted_links = {(ln.target, ln.relpath): ln for ln in snap.links}

        # 1. remove what exists now but didn't at T (keep-list excepted)
        for root in roots:
            base = root if root.is_dir() else root.parent
            files, dirs, links = _walk_tree(root)
            for p in files + links:
                key = (str(root), p.relative_to(base).as_posix())
                known = key in wanted_files or key in wanted_links
                if known:
                    continue
                if keep.protects(p):
                    plan.skipped_keep.append(str(p))
                    continue
                plan.removed.append(str(p))
                if commit:
                    _force_unlink(p)
            for d in sorted(dirs, key=lambda x: len(x.parts), reverse=True):
                key = (str(root), d.relative_to(base).as_posix())
                if key in wanted_dirs:
                    continue
                if keep.protects(d) or keep.shelters(d):
                    continue
                if commit:
                    with contextlib.suppress(OSError):
                        d.rmdir()  # only empties fall; kept content holds the dir

        # 2. put back what the snapshot recorded
        dir_roots = set(snap.dir_roots)
        for dest, rec, prepared in files_to_restore:
            plan.restored.append(str(dest))
            if not commit:
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists() or dest.is_symlink():
                _force_unlink(dest)
            shutil.copyfile(prepared, dest)
            os.chmod(dest, stat.S_IMODE(rec.mode))
            os.utime(dest, (rec.mtime, rec.mtime))
        for (target, relpath), drec in sorted(wanted_dirs.items()):
            dest = _dest(target, relpath, dir_roots)
            if keep.protects(dest):
                # the file and link loops already do this; the dirs loop
                # silently re-moded a hardened directory (0700 -> 0755) and
                # still printed "restored."
                # `protects` only, never `shelters`: a directory that merely
                # CONTAINS a keep entry must still be recreated.
                plan.skipped_keep.append(str(dest))
                continue
            if not commit:
                continue
            if not dest.is_dir():
                dest.mkdir(parents=True, exist_ok=True)
            if os.name != "nt":
                # restore the recorded mode: recreating a 0700 tree at the
                # umask default would leak it as a side effect of rolling back
                with contextlib.suppress(OSError):
                    os.chmod(dest, drec.mode)
        for (target, relpath), lrec in sorted(wanted_links.items()):
            dest = _dest(target, relpath, dir_roots)
            if keep.protects(dest):
                plan.skipped_keep.append(str(dest))
                continue
            if dest.is_symlink() and os.readlink(dest) == lrec.link_to:
                continue
            plan.restored.append(str(dest))
            if not commit:
                continue
            try:
                if dest.exists() or dest.is_symlink():
                    _force_unlink(dest)
                dest.parent.mkdir(parents=True, exist_ok=True)
                os.symlink(lrec.link_to, dest)
            except OSError as exc:  # e.g. Windows without symlink privilege
                plan.errors.append(f"could not recreate symlink {dest}: {exc}")
        return plan

    # -- retention ------------------------------------------------------------

    def prune(self, retention: int, *, protect: set[str] | None = None) -> builtins.list[str]:
        """Drop old snapshots, retaining any protected rollback point."""
        snaps = self.list()
        protected = protect or set()
        keep = {s.id for s in snaps[-retention:]} if retention else {s.id for s in snaps}
        keep.update(protected)
        doomed = [s for s in snaps if s.id not in keep]
        if not doomed:
            return []
        for s in doomed:
            (self.manifest_dir / f"{s.id}.json").unlink(missing_ok=True)
        alive = {f.sha256 for s in self.list() for f in s.files}
        if self.blob_dir.is_dir():
            for blob in self.blob_dir.glob("*/*"):
                if blob.name not in alive:
                    blob.unlink(missing_ok=True)
        return [s.id for s in doomed]


def _dest(target: str, relpath: str, dir_roots: set[str]) -> Path:
    """Absolute destination for a manifest entry.

    A directory root records children relative to itself; a single-file root
    records itself relative to its parent (so *relpath* is just its name).
    """
    root = Path(target)
    base = root if target in dir_roots else root.parent
    return base / Path(*PurePosixPath(relpath).parts)


def _force_unlink(path: Path) -> None:
    """Unlink, clearing a read-only attribute if that is what blocks us.

    The chmod recovery never runs on a symlink: os.chmod FOLLOWS links, so it
    would rewrite the mode of the destination -- a file outside the target
    that we were never authorized to touch. (This is the twin of the guard in
    wipers/local.py; it was missing here, and the old docstring claimed a
    safety property the code did not have.)
    """
    if path.is_dir() and not path.is_symlink():
        # the caller confused a tree for an entry; failing loudly beats
        # chmodding a directory and then failing anyway
        raise IsADirectoryError(f"refusing to unlink directory {path}")
    try:
        path.unlink()
    except PermissionError:
        if path.is_symlink():
            raise
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        path.unlink()
