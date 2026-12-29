"""Retained patch lifecycle: provenance at retention, then list/apply/discard.

A retained patch (``local-fix-``, ``selected-fix-``, ``batch-fix-``) is the exact
``git diff`` of an accepted candidate, kept under repository state while the
registered checkout stays untouched and the source issue stays open. Nothing
applies or discards it today; this module records what a later apply needs —
the patch bytes' digest, the base commit, the configured checks' digest — and
consumes that record to apply or discard without weakening the acceptance
boundary: the exact retained bytes, never a regenerated diff; qualified checks,
detector closure and an unchanged candidate; rollback on any failure.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, Iterable, Optional

from bluei.engine.models import now_iso

PROVENANCE_KEY = "fix_patch_provenance"
PATCH_PREFIXES = ("local-fix", "selected-fix", "batch-fix")
MAX_PATCH_BYTES = 1 << 20


def checks_digest(checks) -> str:
    """Digest the configured checks in the shape validation ran them.

    A mapping is digested by its values (the command lists), so a renamed
    check with the same commands keeps the same digest and any changed,
    added or removed command changes it.
    """
    values = list(checks.values()) if isinstance(checks, dict) else list(checks)
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def patch_sha256(path: Path) -> str:
    """Digest a retained patch: a regular, non-symlink file of at most 1 MiB."""
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError("retained patch unavailable")
    with path.open("rb") as stream:
        data = stream.read(MAX_PATCH_BYTES + 1)
    if len(data) > MAX_PATCH_BYTES:
        raise ValueError("retained patch exceeds bounded size")
    return hashlib.sha256(data).hexdigest()


def build_provenance(*, patch_path: Path, state_dir: Optional[Path], base: Optional[str],
                     checks, prefix: str, finding_ids: Iterable[str],
                     issue_ids: Iterable[Any]) -> Dict[str, Any]:
    """Describe one retained patch so a later apply can verify it exactly.

    ``patch_rel`` is the patch's path under the repository state directory, or
    ``None`` when the patch was retained elsewhere (an explicit batch patch
    directory); apply refuses the latter rather than trust a path it cannot
    contain. Raises ``ValueError`` when the patch cannot be read in bounds.
    """
    if prefix not in PATCH_PREFIXES:
        raise ValueError("unsupported retained patch prefix")
    patch_path = Path(patch_path)
    resolved = patch_path.resolve()
    patch_rel = None
    if state_dir is not None:
        try:
            patch_rel = resolved.relative_to(Path(state_dir).resolve()).as_posix()
        except ValueError:
            patch_rel = None
    return {
        "patch_rel": patch_rel,
        "patch_name": patch_path.name,
        "patch_sha256": patch_sha256(patch_path),
        "base": base,
        "checks_sha256": checks_digest(checks),
        "prefix": prefix,
        "finding_ids": sorted({str(f) for f in finding_ids if f}),
        "issue_ids": sorted({str(i) for i in issue_ids if i}),
        "retained_at": now_iso(),
    }
