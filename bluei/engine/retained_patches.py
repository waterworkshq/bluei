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

import fcntl
import hashlib
import json
import os
import secrets
import subprocess
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterable, Optional

from bluei.engine.models import now_iso

PROVENANCE_KEY = "fix_patch_provenance"
POINTER_KEYS = ("verified_fix_patch", "selected_fix_patch")
PATCH_PREFIXES = ("local-fix", "selected-fix", "batch-fix")
MAX_PATCH_BYTES = 1 << 20
EVENTS_FILE = "retained_patch_events.jsonl"
# Run phases whose lock, when held, means a cycle is mutating this repository.
RUN_LOCK_PHASES = ("orchestrated", "pr-cycle", "issue-cycle", "refactor-cycle", "review-merge")


class PatchRefusal(Exception):
    """A precondition failed; nothing was mutated. The CLI maps this to exit 2."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class PatchOperationError(Exception):
    """An apply or its rollback failed after mutation began; see the event log."""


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


# ---------------------------------------------------------------------------
# Selection and listing
# ---------------------------------------------------------------------------

def _pointer(issue: Dict[str, Any]) -> Optional[str]:
    for key in POINTER_KEYS:
        value = issue.get(key)
        if value:
            return str(value)
    return None


def pending_issues(issues_data: Dict[str, Any]) -> list:
    """Issues that still point at a retained patch, in file order."""
    return [issue for issue in issues_data.get("issues", []) if _pointer(issue)]


def _issue_ids(issue: Dict[str, Any]) -> set:
    return {str(issue.get(k)) for k in ("id", "finding_id") if issue.get(k)}


def select_pending(issues_data: Dict[str, Any], selector: str) -> list:
    """Return every issue sharing the one patch the selector names.

    The selector is an issue id, a finding id or a patch file name. A batch
    patch covers several issues; they are always selected together.
    """
    selector = (selector or "").strip()
    if not selector:
        raise PatchRefusal("a pending issue, finding id or patch name is required")
    matched = [
        issue for issue in pending_issues(issues_data)
        if selector in _issue_ids(issue) or Path(_pointer(issue)).name == selector
        or _pointer(issue) == selector
    ]
    patches = {_pointer(issue) for issue in matched}
    if not matched:
        raise PatchRefusal(f"no pending patch matches {selector!r}")
    if len(patches) != 1:
        raise PatchRefusal(f"{selector!r} matches {len(patches)} different patches; name one patch")
    patch = next(iter(patches))
    return [issue for issue in pending_issues(issues_data) if _pointer(issue) == patch]


# ---------------------------------------------------------------------------
# Verification (read-only)
# ---------------------------------------------------------------------------

def _git(repo: Path, *args: str, input_bytes: Optional[bytes] = None, timeout: int = 120):
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(
        ["git", *args], cwd=str(repo), input=input_bytes, capture_output=True,
        timeout=timeout, check=True, env=env,
    )


def _head(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD").stdout.decode().strip()


def _checkout_clean(repo: Path) -> bool:
    status = _git(repo, "status", "--porcelain=v1", "--untracked-files=all").stdout
    return not status.strip()


def resolve_patch(state_dir: Path, provenance: Dict[str, Any]) -> Path:
    """Locate a retained patch by its recorded relative path, inside state only."""
    rel = provenance.get("patch_rel")
    name = provenance.get("patch_name")
    if not isinstance(rel, str) or not rel or not isinstance(name, str):
        raise PatchRefusal("patch is not recorded under repository state; apply refuses it")
    if Path(name).name != name or not any(name.startswith(prefix + "-") for prefix in PATCH_PREFIXES):
        raise PatchRefusal("patch name does not identify a supported retained patch")
    state_dir = Path(state_dir).resolve()
    path = state_dir / rel
    if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(state_dir):
        raise PatchRefusal("retained patch is missing or escapes repository state")
    return path


def verify_pending(*, repo_path: Path, state_dir: Path, checks, issues: list) -> Dict[str, Any]:
    """Prove the exact retained bytes still apply to the registered checkout.

    Every check refuses without mutating anything: provenance present and
    complete, patch readable in bounds with the recorded digest, configured
    checks unchanged, checkout clean at the recorded base, and ``git apply
    --check`` accepting the bytes.
    """
    provenance = issues[0].get(PROVENANCE_KEY)
    if not isinstance(provenance, dict):
        raise PatchRefusal(
            "pending patch has no provenance (retained before provenance was recorded); "
            "discard it and run again to retain a new patch"
        )
    for issue in issues[1:]:
        if issue.get(PROVENANCE_KEY) != provenance:
            raise PatchRefusal("issues sharing this patch disagree on its provenance")
    for key in ("patch_sha256", "base", "checks_sha256", "prefix"):
        if not isinstance(provenance.get(key), str) or not provenance[key]:
            raise PatchRefusal(f"provenance lacks {key}")
    if provenance["prefix"] not in PATCH_PREFIXES:
        raise PatchRefusal("unsupported retained patch prefix")
    patch_path = resolve_patch(state_dir, provenance)
    try:
        digest = patch_sha256(patch_path)
    except ValueError as exc:
        raise PatchRefusal(str(exc)) from exc
    if not secrets.compare_digest(digest, provenance["patch_sha256"]):
        raise PatchRefusal("retained patch bytes changed since retention")
    if not checks:
        raise PatchRefusal("no configured checks; apply cannot qualify a repair")
    if not secrets.compare_digest(checks_digest(checks), provenance["checks_sha256"]):
        raise PatchRefusal("configured checks changed since retention")
    if not _checkout_clean(repo_path):
        raise PatchRefusal("registered checkout is not clean")
    head = _head(repo_path)
    if head != provenance["base"]:
        raise PatchRefusal(f"registered checkout moved: HEAD {head[:12]} != retained base {provenance['base'][:12]}")
    patch_bytes = patch_path.read_bytes()
    try:
        _git(repo_path, "apply", "--check", "--binary", "--whitespace=nowarn", "-", input_bytes=patch_bytes)
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.decode(errors="replace").strip().splitlines()[:3]
        raise PatchRefusal("retained patch no longer applies: " + " | ".join(detail)) from exc
    return {
        "provenance": provenance, "patch_path": patch_path, "patch_bytes": patch_bytes,
        "head": head, "issues": issues,
    }


# ---------------------------------------------------------------------------
# Audit events and the repository lock
# ---------------------------------------------------------------------------

def append_event(state_dir: Path, event: Dict[str, Any]) -> None:
    """Append one operator decision to the per-repository, append-only ledger."""
    from bluei.engine.jsonl import append_jsonl

    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / EVENTS_FILE
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        append_jsonl(path, {**event, "actor": "operator:cli", "timestamp": now_iso()})


@contextmanager
def repo_lock(workspace: Path, repo_name: str):
    """Hold the repository's patch lock; refuse while a cycle holds a run lock."""
    lock_dir = Path(workspace) / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    handle = open(lock_dir / f"{repo_name}-patches.lock", "a+", encoding="utf-8")
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise PatchRefusal("another patch operation is running for this repository") from None
        for phase in RUN_LOCK_PHASES:
            probe = open(lock_dir / f"{repo_name}-{phase}.lock", "a+", encoding="utf-8")
            try:
                fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise PatchRefusal(f"a {phase} run is in progress for this repository") from None
            finally:
                probe.close()
        handle.seek(0)
        handle.truncate()
        handle.write(f"pid={os.getpid()} started_at={now_iso()}\n")
        handle.flush()
        yield
    finally:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


# ---------------------------------------------------------------------------
# Apply
# ---------------------------------------------------------------------------

def _scope_limits(repo_config) -> tuple:
    limits = getattr(repo_config, "limits", None) or {}
    getter = limits.get if isinstance(limits, dict) else lambda key, default=None: getattr(limits, key, default)
    return int(getter("max_files_changed", 5) or 5), int(getter("max_loc_diff", 200) or 200)


def _findings_for(issues: list) -> list:
    from bluei.engine.gh.issue_ops import finding_from_issue_record

    findings = []
    for issue in issues:
        finding = finding_from_issue_record(issue)
        if finding is None:
            raise PatchRefusal(f"issue record for {issue.get('finding_id')!r} cannot reconstruct its finding")
        findings.append(finding)
    return findings


def _commit_patch_files(repo_path: Path, provenance: Dict[str, Any], findings: list) -> str:
    """Commit exactly the applied files locally; never push."""
    changed = [p for p in _git(repo_path, "diff", "--name-only", "-z", "HEAD").stdout.split(b"\0") if p]
    if not changed:
        raise PatchOperationError("applied patch left no tracked change to commit")
    paths = [p.decode() for p in changed]
    _git(repo_path, "add", "--", *paths)
    summary = ", ".join(sorted({f.rule for f in findings}))
    message = f"bluei: apply retained patch {provenance['patch_name']} ({summary})"
    try:
        _git(repo_path, "commit", "-q", "-m", message)
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.decode(errors="replace").strip().splitlines()[:3]
        raise PatchOperationError("local commit failed: " + " | ".join(detail)) from exc
    return _head(repo_path)


def _annotate_github(repo_path: Path, repo_config, issue: Dict[str, Any], provenance: Dict[str, Any],
                     findings: list, commit: str) -> Optional[str]:
    """Comment the verification summary and close the source issue when live."""
    github = issue.get("github") or {}
    number = github.get("issue_number")
    if not (getattr(repo_config, "github", None) or {}).get("live_actions") or not number:
        return None
    from bluei.engine.gh.issue_ops import gh_issue_close
    from bluei.engine.gh.repo import get_origin_url, parse_github_repo

    try:
        owner, name = parse_github_repo(get_origin_url(Path(repo_path)))
    except Exception as exc:
        return f"github annotation skipped: origin unavailable ({type(exc).__name__})"
    body = (
        f"bluei applied retained patch `{provenance['patch_name']}` in commit `{commit[:12]}` "
        f"after qualified checks, detector closure and an unchanged candidate; "
        f"patch sha256 `{provenance['patch_sha256'][:16]}`."
    )
    if not gh_issue_close(f"{owner}/{name}", int(number), body, cwd=Path(repo_path)):
        return "github comment/close failed; local verified state is kept"
    return None


def apply_retained(*, repo_path: Path, repo_config, repo_name: str, state_dir: Path, workspace: Path,
                   issues_file: Path, issues_data: Dict[str, Any], checks, selector: str, dry_run: bool,
                   log_file: Path) -> Dict[str, Any]:
    """Apply the exact retained bytes to the registered checkout and verify them.

    Dry-run verifies and stops. Otherwise: checkpoint the checkout, prove the
    baseline, apply the bytes, run the shared acceptance gate (qualified
    checks, closure for every member, unchanged candidate), commit exactly the
    applied files locally, then record the outcome. Any failure restores the
    checkout and leaves the issues exactly as they were.
    """
    from bluei.engine.cascade import default_checkpoint_dir
    from bluei.engine.issue_lifecycle import set_issue_status
    from bluei.engine.repair_acceptance import prepare_baseline, validate_candidate
    from bluei.engine.state import save_issues
    from bluei.engine.worktree_checkpoint import (
        CheckpointError, capture_checkpoint, discard_checkpoint, restore_checkpoint,
    )

    repo_path = Path(repo_path).resolve()
    issues = select_pending(issues_data, selector)
    verified = verify_pending(repo_path=repo_path, state_dir=state_dir, checks=checks, issues=issues)
    provenance, patch_bytes = verified["provenance"], verified["patch_bytes"]
    findings = _findings_for(issues)
    base = verified["head"]
    summary = {
        "patch_name": provenance["patch_name"], "patch_sha256": provenance["patch_sha256"],
        "finding_ids": [f.finding_id for f in findings], "rules": sorted({f.rule for f in findings}),
        "base": base, "dry_run": bool(dry_run),
    }
    if dry_run:
        append_event(state_dir, {"event": "apply-dry-run", **summary})
        return {**summary, "applied": False}

    def _record(event: str, **extra) -> None:
        append_event(state_dir, {"event": event, **summary, **extra})

    with repo_lock(workspace, repo_name):
        try:
            checkpoint = capture_checkpoint(repo_path, default_checkpoint_dir())
        except (CheckpointError, OSError, ValueError, subprocess.SubprocessError) as exc:
            raise PatchRefusal(f"checkpoint unavailable: {exc}") from exc
        try:
            restored = False

            def _restore_and_release() -> None:
                nonlocal restored
                restore_checkpoint(checkpoint)
                restored = True
                discard_checkpoint(checkpoint)

            try:
                baseline, gate = prepare_baseline(
                    worktree_path=repo_path, source_repo=repo_path, checks=checks,
                    repo_baseline_results={}, allow_unchanged_baseline_failures=True,
                    log_file=log_file,
                )
                if not gate.get("passed") or not gate.get("qualified"):
                    raise PatchRefusal(f"baseline unqualified: {gate.get('message', '')}")
                _record("apply-started")
                _git(repo_path, "apply", "--binary", "--whitespace=nowarn", "-", input_bytes=patch_bytes)
                max_files, max_loc = _scope_limits(repo_config)
                verdict = validate_candidate(
                    worktree_path=repo_path, source_repo=repo_path, candidate_base=base,
                    findings=findings, checks=checks, baseline_results=baseline,
                    allow_unchanged_baseline_failures=True, max_files_changed=max_files,
                    max_loc_diff=max_loc, log_file=log_file,
                )
                if not verdict.get("passed") or not verdict.get("qualified"):
                    raise PatchRefusal(f"applied candidate not accepted: {verdict.get('message', '')}")
            except BaseException as exc:
                # Includes KeyboardInterrupt/SystemExit: restore unless already
                # restored or the failed restore retained its backup.
                if not restored and not checkpoint.retained:
                    _restore_and_release()
                reason = exc.reason if isinstance(exc, PatchRefusal) else f"{type(exc).__name__}: {exc}"
                _record("apply-failed", reason=reason, restored=restored or not checkpoint.retained)
                if isinstance(exc, PatchRefusal):
                    raise
                if isinstance(exc, Exception):
                    raise PatchOperationError(f"apply failed and the checkout was restored: {reason}") from exc
                raise
            try:
                discard_checkpoint(checkpoint)
            except OSError as exc:
                raise CheckpointError(
                    f"applied and verified, but checkpoint cleanup failed; stop: {checkpoint.backup_dir}"
                ) from exc
        finally:
            # Release the pinned git directory descriptor on every path,
            # including a refused baseline or a restore that kept its backup.
            if checkpoint.git_dir_fd is not None:
                os.close(checkpoint.git_dir_fd)
                checkpoint.git_dir_fd = None

        # The checkout now holds verified bytes. Commit them, then persist the
        # outcome; a commit failure leaves verified uncommitted changes and is
        # reported, never rolled back from a disposed checkpoint.
        commit = _commit_patch_files(repo_path, provenance, findings)
        for issue in issues:
            issue["applied_fix_patch"] = {
                "patch_name": provenance["patch_name"], "patch_sha256": provenance["patch_sha256"],
                "commit": commit, "applied_at": now_iso(),
            }
            for key in POINTER_KEYS:
                issue.pop(key, None)
            issue.pop(PROVENANCE_KEY, None)
            set_issue_status(issue, "resolved_verified", f"retained patch applied in {commit[:12]} after verification")
        save_issues(issues_file, issues_data)
        remote_note = None
        for issue, finding in zip(issues, findings):
            note = _annotate_github(repo_path, repo_config, issue, provenance, [finding], commit)
            remote_note = remote_note or note
        _record("applied", commit=commit, github=remote_note or "ok")
        return {**summary, "applied": True, "commit": commit, "github": remote_note}


# ---------------------------------------------------------------------------
# Discard
# ---------------------------------------------------------------------------

def discard_retained(*, state_dir: Path, issues_file: Path, issues_data: Dict[str, Any],
                     selector: str, reason: str, dry_run: bool) -> Dict[str, Any]:
    """Drop the pending pointer; keep the issue open and the patch bytes intact.

    Accepted evidence and the shared ledgers are never touched: a discarded
    patch stays readable wherever it is referenced, and discarding is
    reversible by re-pointing an issue at the same file.
    """
    from bluei.engine.issue_lifecycle import set_issue_status
    from bluei.engine.state import save_issues

    issues = select_pending(issues_data, selector)
    provenance = issues[0].get(PROVENANCE_KEY) or {}
    patch_name = Path(_pointer(issues[0])).name
    summary = {
        "patch_name": patch_name,
        "patch_sha256": provenance.get("patch_sha256"),
        "finding_ids": [str(i.get("finding_id")) for i in issues],
        "reason": (reason or "").strip(),
        "dry_run": bool(dry_run),
    }
    if dry_run:
        return {**summary, "discarded": False}
    append_event(state_dir, {"event": "discarded", **summary})
    for issue in issues:
        record = {
            "patch": _pointer(issue), "patch_name": patch_name,
            "patch_sha256": provenance.get("patch_sha256"), "reason": summary["reason"],
            "discarded_at": now_iso(),
        }
        issue.setdefault("discarded_fix_patches", []).append(record)
        for key in POINTER_KEYS:
            issue.pop(key, None)
        issue.pop(PROVENANCE_KEY, None)
        set_issue_status(
            issue, "open",
            "retained patch discarded by operator" + (f": {summary['reason']}" if summary["reason"] else ""),
        )
    save_issues(issues_file, issues_data)
    return {**summary, "discarded": True}
