"""SHA-256 helpers, atomic writes and read-only / freeze checks (§3.3, §3.4, R.8).

Cross-platform notes
--------------------
* Read-only is applied with ``os.chmod``. On POSIX the write bits are removed
  from files and directories. On Windows only the file "read-only" attribute
  exists; directories cannot be made read-only that way, so ``verify_frozen``
  is the real guard: it re-hashes every file against ``artifact_index.tsv``
  and also reports files that were added after freezing.
* Paths written into indexes always use forward slashes (``as_posix``) so an
  index made on Windows verifies on Linux and vice versa.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

CHUNK = 1024 * 1024
INDEX_NAME = "artifact_index.tsv"


# ---------------------------------------------------------------------------
# Hashing
# ---------------------------------------------------------------------------


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def md5_file(path: str | Path) -> str:
    h = hashlib.md5()  # noqa: S324 - used only to compare against published md5 checksums
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def canonical_json(obj: Any) -> bytes:
    """Stable JSON encoding (sorted keys, no whitespace) for hashing params/packs."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")


def sha256_json(obj: Any) -> str:
    return sha256_bytes(canonical_json(obj))


def prefixed(digest: str) -> str:
    return digest if digest.startswith("sha256:") else f"sha256:{digest}"


def checksum_matches(path: str | Path, expected: str) -> tuple[bool, str, str]:
    """Compare a file against a published checksum.

    ``expected`` may be ``sha256:<hex>``, ``md5:<hex>``, or a bare hex digest
    (32 chars = md5, 64 chars = sha256). Returns (match, algorithm, actual).
    """
    exp = expected.strip().lower()
    algo: str
    if exp.startswith("sha256:"):
        algo, exp = "sha256", exp[7:]
    elif exp.startswith("md5:"):
        algo, exp = "md5", exp[4:]
    elif len(exp) == 64:
        algo = "sha256"
    elif len(exp) == 32:
        algo = "md5"
    else:
        raise ValueError(f"unrecognised checksum format: {expected!r}")
    actual = sha256_file(path) if algo == "sha256" else md5_file(path)
    return actual == exp, algo, actual


# ---------------------------------------------------------------------------
# Atomic writes (§3.3: write to *.tmp, rename on success)
# ---------------------------------------------------------------------------


def atomic_write_bytes(path: str | Path, data: bytes) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, p)
    return p


def atomic_write_text(path: str | Path, text: str) -> Path:
    return atomic_write_bytes(path, text.encode("utf-8"))


def atomic_write_json(path: str | Path, obj: Any) -> Path:
    return atomic_write_text(path, json.dumps(obj, indent=2, ensure_ascii=False, default=str) + "\n")


# ---------------------------------------------------------------------------
# Read-only and freeze
# ---------------------------------------------------------------------------

_WRITE_BITS = stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH


def iter_files(root: str | Path) -> Iterator[Path]:
    root = Path(root)
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for f in sorted(filenames):
            yield Path(dirpath) / f


def is_read_only(path: str | Path) -> bool:
    p = Path(path)
    mode = p.stat().st_mode
    if os.name == "nt":
        return not os.access(p, os.W_OK) if p.is_file() else True
    return not (mode & _WRITE_BITS)


def make_read_only(path: str | Path) -> None:
    """Remove write permission from a file or a whole tree (files first, then dirs)."""
    p = Path(path)
    if p.is_file():
        os.chmod(p, p.stat().st_mode & ~_WRITE_BITS)
        return
    for f in iter_files(p):
        os.chmod(f, f.stat().st_mode & ~_WRITE_BITS)
    if os.name != "nt":
        dirs = [Path(d) for d, _, _ in os.walk(p)]
        for d in sorted(dirs, key=lambda x: len(x.parts), reverse=True):
            os.chmod(d, d.stat().st_mode & ~_WRITE_BITS)


def make_writable(path: str | Path) -> None:
    """Undo ``make_read_only`` (for tests and cleanup tooling only)."""
    p = Path(path)
    if p.is_file():
        os.chmod(p, p.stat().st_mode | stat.S_IWUSR)
        return
    if os.name != "nt":
        for d, _, _ in os.walk(p, topdown=True):
            os.chmod(d, Path(d).stat().st_mode | stat.S_IWUSR)
    for f in iter_files(p):
        os.chmod(f, f.stat().st_mode | stat.S_IWUSR)


def tree_is_read_only(path: str | Path) -> list[str]:
    """Return relative paths that are still writable (empty list = fully read-only)."""
    p = Path(path)
    writable = [f.relative_to(p).as_posix() for f in iter_files(p) if not is_read_only(f)]
    if os.name != "nt":
        for d, _, _ in os.walk(p):
            if not is_read_only(d):
                writable.append((Path(d).relative_to(p).as_posix() or ".") + "/")
    return writable


@dataclass
class IndexEntry:
    path: str
    sha256: str
    size_bytes: int
    stage: Optional[str] = None
    frozen_on: Optional[str] = None


def build_index(root: str | Path, stage: Optional[str] = None, exclude: Iterable[str] = (INDEX_NAME,)) -> list[IndexEntry]:
    root = Path(root)
    today = _dt.date.today().isoformat()
    excl = set(exclude)
    out = []
    for f in iter_files(root):
        rel = f.relative_to(root).as_posix()
        if rel in excl or rel.endswith(".tmp"):
            continue
        out.append(IndexEntry(rel, sha256_file(f), f.stat().st_size, stage, today))
    return out


def write_index(path: str | Path, entries: Iterable[IndexEntry]) -> Path:
    lines = ["path\tsha256\tsize_bytes\tstage\tfrozen_on"]
    for e in entries:
        lines.append(f"{e.path}\t{e.sha256}\t{e.size_bytes}\t{e.stage or ''}\t{e.frozen_on or ''}")
    return atomic_write_text(path, "\n".join(lines) + "\n")


def read_index(path: str | Path) -> list[IndexEntry]:
    from .contracts import ArtifactIndexRow, validate_tsv

    rows, errors = validate_tsv(path, ArtifactIndexRow)
    if errors:
        raise ValueError(f"invalid artifact index {path}: {errors[0].message}")
    return [IndexEntry(r.path, r.sha256.removeprefix("sha256:"), r.size_bytes, r.stage, r.frozen_on) for r in rows]


class FreezeError(RuntimeError):
    pass


def freeze_dir(root: str | Path, stage: Optional[str] = None, *, index_name: str = INDEX_NAME) -> Path:
    """R.8 Freeze: hash every file into ``<root>/artifact_index.tsv``, then make the tree read-only.

    Refuses to re-freeze a tree that already has an index ("frozen folders are
    never overwritten"; a change is a new run_id).
    """
    root = Path(root)
    if not root.is_dir():
        raise FreezeError(f"cannot freeze {root}: not a directory")
    idx = root / index_name
    if idx.exists():
        raise FreezeError(f"{root} is already frozen ({index_name} exists); use a new run_id")
    entries = build_index(root, stage)
    if not entries:
        raise FreezeError(f"refusing to freeze empty directory {root}")
    write_index(idx, entries)
    make_read_only(root)
    return idx


@dataclass
class FreezeReport:
    ok: bool
    modified: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    added: list[str] = field(default_factory=list)
    writable: list[str] = field(default_factory=list)


def verify_frozen(root: str | Path, *, index_name: str = INDEX_NAME, check_permissions: bool = True) -> FreezeReport:
    """Re-hash a frozen tree against its index; report drift and writable files."""
    root = Path(root)
    idx = root / index_name
    if not idx.exists():
        return FreezeReport(ok=False, missing=[index_name])
    entries = {e.path: e for e in read_index(idx)}
    current = {f.relative_to(root).as_posix() for f in iter_files(root)} - {index_name}
    rep = FreezeReport(ok=True)
    for rel, e in entries.items():
        f = root / rel
        if not f.exists():
            rep.missing.append(rel)
        elif sha256_file(f) != e.sha256:
            rep.modified.append(rel)
    rep.added = sorted(current - set(entries))
    if check_permissions:
        rep.writable = tree_is_read_only(root)
    rep.ok = not (rep.modified or rep.missing or rep.added or rep.writable)
    return rep
