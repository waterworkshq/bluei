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
# Run phases whose lock, held for the whole patch operation, keeps a cycle from
# mutating the checkout or issues.json concurrently (and refuses here if one
# is already running).
RUN_LOCK_PHASES = ("orchestrated", "pr-cycle", "issue-cycle", "refactor-cycle", "review-merge",
                   "verify-only")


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
    return hashlib.sha256(_read_patch(path)).hexdigest()


def _read_patch(path: Path) -> bytes:
    """Read a retained patch in bounds; refuse symlinks, non-files and oversize."""
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError("retained patch unavailable")
    with path.open("rb") as stream:
        data = stream.read(MAX_PATCH_BYTES + 1)
    if len(data) > MAX_PATCH_BYTES:
        raise ValueError("retained patch exceeds bounded size")
    return data


def build_provenance(*, patch_path: Path, state_dir: Optional[Path], base: Optional[str],
                     checks, prefix: str, finding_ids: Iterable[str],
                     issue_ids: Iterable[Any], allow_unchanged_baseline_failures: bool = True,
                     discovery_scope: str = "repository") -> Dict[str, Any]:
    """Describe one retained patch so a later apply can verify it exactly.

    ``patch_rel`` is the patch's path under the repository state directory, or
    ``None`` when the patch was retained elsewhere (an explicit batch patch
    directory); apply refuses the latter rather than trust a path it cannot
    contain. The validation policy the run used is recorded so apply replays
    the same gate rather than the default one. Raises ``ValueError`` when the
    patch cannot be read in bounds.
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
        "patch_path": str(resolved),
        "patch_name": patch_path.name,
        "patch_sha256": patch_sha256(patch_path),
        "base": base,
        "checks_sha256": checks_digest(checks),
        "prefix": prefix,
        "finding_ids": sorted({str(f) for f in finding_ids if f}),
        "issue_ids": sorted({str(i) for i in issue_ids if i}),
        "allow_unchanged_baseline_failures": bool(allow_unchanged_baseline_failures),
        "discovery_scope": str(discovery_scope or "repository"),
        "retained_at": now_iso(),
    }


# ---------------------------------------------------------------------------
# Selection and listing
# ---------------------------------------------------------------------------

def pointer(issue: Dict[str, Any]) -> Optional[str]:
    for key in POINTER_KEYS:
        value = issue.get(key)
        if value:
            return str(value)
    return None


def pending_issues(issues_data: Dict[str, Any]) -> list:
    """Issues that still point at a retained patch, in file order."""
    return [issue for issue in issues_data.get("issues", []) if pointer(issue)]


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
        if selector in _issue_ids(issue) or Path(pointer(issue)).name == selector
        or pointer(issue) == selector
    ]
    patches = {pointer(issue) for issue in matched}
    if not matched:
        raise PatchRefusal(f"no pending patch matches {selector!r}")
    if len(patches) != 1:
        raise PatchRefusal(f"{selector!r} matches {len(patches)} different patches; name one patch")
    patch = next(iter(patches))
    return [issue for issue in pending_issues(issues_data) if pointer(issue) == patch]


# ---------------------------------------------------------------------------
# Verification (read-only)
# ---------------------------------------------------------------------------

# Environment variables that would redirect git away from the checkout given
# as cwd; apply never lets an ambient one point at another repository.
_GIT_LOCATION_VARS = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
    "GIT_COMMON_DIR", "GIT_NAMESPACE", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_PREFIX", "GIT_CEILING_DIRECTORIES",
)


@contextmanager
def _without_git_location_vars():
    """Drop ambient git location variables for the whole operation.

    The shared acceptance primitives run their own git commands; stripping the
    variables only from this module's calls would leave those primitives
    looking at whatever ``GIT_DIR`` points at. The process is the CLI's own
    and short-lived, so the removal is scoped to the operation and restored.
    """
    saved = {key: os.environ.pop(key) for key in _GIT_LOCATION_VARS if key in os.environ}
    try:
        yield
    finally:
        os.environ.update(saved)


def _git(repo: Path, *args: str, input_bytes: Optional[bytes] = None, timeout: int = 120):
    env = {key: value for key, value in os.environ.items() if key not in _GIT_LOCATION_VARS}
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


def _trusted_roots(workspace: Optional[Path]) -> list:
    """Roots an absolutely recorded patch may live in: the engine's default
    batch-state directory (where ``--batch-state-file`` points by default, and
    therefore where default batch patches are retained) and the workspace."""
    from bluei.engine.constants import DEFAULT_BATCH_STATE

    roots = [Path(DEFAULT_BATCH_STATE).parent]
    if workspace is not None:
        roots.append(Path(workspace))
    return roots


def _recorded_location(provenance: Dict[str, Any]) -> tuple:
    """Validate the record's shape and return ``(patch_rel, patch_path)``.

    Pure: no filesystem access, so ``list`` can ask the same question the
    resolver asks without touching a checkout.
    """
    rel = provenance.get("patch_rel")
    absolute = provenance.get("patch_path")
    name = provenance.get("patch_name")
    if not isinstance(name, str) or not name:
        raise PatchRefusal("patch is not recorded under repository state; apply refuses it")
    if Path(name).name != name or not any(name.startswith(prefix + "-") for prefix in PATCH_PREFIXES):
        raise PatchRefusal("patch name does not identify a supported retained patch")
    if isinstance(rel, str) and rel:
        return rel, None
    if not isinstance(absolute, str) or not absolute:
        raise PatchRefusal("patch is not recorded under repository state; apply refuses it")
    # Absolute retention is batch-only: solo and selected patches always live
    # under repository state and stay on the relative path above.
    if provenance.get("prefix") != "batch-fix" or not name.startswith("batch-fix-"):
        raise PatchRefusal(
            "patch is not recorded under repository state; apply refuses it "
            "(absolute paths are trusted only for batch-fix patches)"
        )
    if Path(absolute).name != name:
        raise PatchRefusal("recorded patch path and name disagree")
    return None, absolute


def is_applicable(provenance: Optional[Dict[str, Any]], state_dir: Optional[Path] = None,
                   workspace: Optional[Path] = None) -> bool:
    """Whether apply would accept this retention record: complete fields and
    a location inside repository state (relative) or a trusted batch root
    (absolute, batch-only). The resolver still checks the file itself."""
    if not isinstance(provenance, dict):
        return False
    for key in ("patch_sha256", "base", "checks_sha256", "prefix"):
        if not isinstance(provenance.get(key), str) or not provenance[key]:
            return False
    if provenance["prefix"] not in PATCH_PREFIXES:
        return False
    try:
        rel, absolute = _recorded_location(provenance)
    except PatchRefusal:
        return False
    if rel is not None:
        if state_dir is not None:
            # Same arithmetic as the resolver: an absolute rel lands wherever
            # it points, and only containment decides.
            base_dir = Path(state_dir).resolve()
            return (base_dir / rel).resolve().is_relative_to(base_dir)
        if Path(rel).is_absolute():
            return False
        return ".." not in Path(rel).parts
    resolved = Path(absolute).resolve()
    return any(resolved.is_relative_to(root.resolve()) for root in _trusted_roots(workspace))


def resolve_patch(state_dir: Path, provenance: Dict[str, Any],
                  workspace: Optional[Path] = None) -> Path:
    """Locate a retained patch, inside repository state or a trusted root only.

    Solo and selected patches are recorded relative to the repository state
    directory. Batch patches are retained next to the batch state file, which
    is not the repository state directory, so they are recorded by absolute
    path and accepted only under a trusted root.
    """
    name = provenance.get("patch_name")
    rel, absolute = _recorded_location(provenance)
    if rel is not None:
        state_dir = Path(state_dir).resolve()
        path = state_dir / rel
        if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(state_dir):
            raise PatchRefusal("retained patch is missing or escapes repository state")
        return path
    path = Path(absolute)
    resolved = path.resolve()
    if path.is_symlink() or not path.is_file() or not any(
        resolved.is_relative_to(root.resolve()) for root in _trusted_roots(workspace)
    ):
        raise PatchRefusal("retained patch is missing or outside repository state and the trusted batch directory")
    return path


def verify_pending(*, repo_path: Path, state_dir: Path, checks, issues: list,
                   workspace: Optional[Path] = None) -> Dict[str, Any]:
    """Prove the exact retained bytes still apply to the registered checkout.

    Every check refuses without mutating anything: provenance present and
    complete, patch readable in bounds with the recorded digest, configured
    checks unchanged, checkout clean at the recorded base, and ``git apply
    --check --index`` accepting the bytes against both tree and index.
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
    if provenance.get("patch_name") != Path(pointer(issues[0])).name:
        raise PatchRefusal("the pending pointer and the recorded provenance name different patches")
    patch_path = resolve_patch(state_dir, provenance, workspace)
    try:
        patch_bytes = _read_patch(patch_path)
    except ValueError as exc:
        raise PatchRefusal(str(exc)) from exc
    if not secrets.compare_digest(hashlib.sha256(patch_bytes).hexdigest(), provenance["patch_sha256"]):
        raise PatchRefusal("retained patch bytes changed since retention")
    if not checks:
        raise PatchRefusal("no configured checks; apply cannot qualify a repair")
    if not secrets.compare_digest(checks_digest(checks), provenance["checks_sha256"]):
        raise PatchRefusal(
            "configured checks differ from the ones recorded at retention "
            "(a run with an explicit --baseline-checks override cannot be replayed)"
        )
    try:
        clean = _checkout_clean(repo_path)
        head = _head(repo_path)
    except (OSError, subprocess.SubprocessError) as exc:
        raise PatchRefusal(f"registered checkout unreadable: {exc}") from exc
    if not clean:
        raise PatchRefusal("registered checkout is not clean")
    if head != provenance["base"]:
        raise PatchRefusal(f"registered checkout moved: HEAD {head[:12]} != retained base {provenance['base'][:12]}")
    try:
        _git(repo_path, "apply", "--check", "--index", "--binary", "--whitespace=nowarn", "-",
             input_bytes=patch_bytes)
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.decode(errors="replace").strip().splitlines()[:3]
        raise PatchRefusal("retained patch no longer applies: " + " | ".join(detail)) from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise PatchRefusal(f"patch could not be checked against the checkout: {exc}") from exc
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
    """Hold the repository's patch lock and every run lock for the duration.

    A cycle that starts while an apply is running fails to take its own phase
    lock and is refused by the runner; a cycle already running makes the
    probe here fail and the patch operation refuse. Locks are advisory file
    locks released by the OS if this process dies.
    """
    lock_dir = Path(workspace) / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    handle = open(lock_dir / f"{repo_name}-patches.lock", "a+", encoding="utf-8")
    held = []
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
                probe.close()
                raise PatchRefusal(f"a {phase} run is in progress for this repository") from None
            held.append(probe)
        handle.seek(0)
        handle.truncate()
        handle.write(f"pid={os.getpid()} started_at={now_iso()}\n")
        handle.flush()
        yield
    finally:
        for probe in reversed(held):
            try:
                fcntl.flock(probe.fileno(), fcntl.LOCK_UN)
            finally:
                probe.close()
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
    changed = [os.fsdecode(p) for p in
               _git(repo_path, "diff", "--name-only", "-z", "HEAD").stdout.split(b"\0") if p]
    if not changed:
        raise PatchOperationError("applied patch left no tracked change to commit")
    # The patch was applied with --index, so every path it touched is already
    # staged; adding by name is a no-op guard against anything unstaged.
    _git(repo_path, "add", "--", *changed)
    rules = ", ".join(sorted({f.rule for f in findings}))
    message = f"bluei: apply retained patch {provenance['patch_name']} ({rules})"
    try:
        # Repository hooks are skipped for this one commit: a pre-commit hook
        # could rewrite the staged bytes, and the commit must be the verified
        # candidate, nothing else.
        _git(repo_path, "-c", "core.hooksPath=", "commit", "-q", "-m", message)
    except subprocess.SubprocessError as exc:
        detail = getattr(exc, "stderr", b"") or b""
        lines = detail.decode(errors="replace").strip().splitlines()[:3]
        raise PatchOperationError(
            "local commit failed (the checkout keeps the verified changes uncommitted and "
            "the issue stays pending): " + " | ".join(lines or [str(exc)])
        ) from exc
    return _head(repo_path)


def _annotate_github(repo_path: Path, repo_config, issue: Dict[str, Any],
                     provenance: Dict[str, Any], commit: str) -> Optional[str]:
    """Comment the verification summary and close the source issue when live."""
    github = issue.get("github") or {}
    number = github.get("issue_number")
    if not (getattr(repo_config, "github", None) or {}).get("live_actions") or not number:
        return None
    from bluei.engine.gh.issue_ops import gh_issue_close
    from bluei.engine.gh.repo import get_origin_url, parse_github_repo

    try:
        int(number)
    except (TypeError, ValueError):
        return f"github annotation skipped: malformed issue number {number!r}"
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
                   log_file: Path, docs_index_file: Optional[Path] = None) -> Dict[str, Any]:
    """Apply the exact retained bytes to the registered checkout and verify them.

    Dry-run verifies and stops, writing nothing. Otherwise: under the
    repository's run locks, checkpoint the checkout, prove the baseline with
    the recorded policy, apply the bytes to tree and index, run the shared
    acceptance gate (qualified checks, closure for every member, unchanged
    candidate), commit exactly the applied files locally, then record the
    outcome. Any failure restores the checkout and leaves the issues exactly
    as they were. Ambient git location variables are dropped for the whole
    operation so every git command — ours and the shared primitives' — sees
    the checkout given as ``repo_path``.
    """
    with _without_git_location_vars():
        return _apply_retained(
            repo_path=repo_path, repo_config=repo_config, repo_name=repo_name, state_dir=state_dir,
            workspace=workspace, issues_file=issues_file, issues_data=issues_data, checks=checks,
            selector=selector, dry_run=dry_run, log_file=log_file, docs_index_file=docs_index_file,
        )


def _apply_retained(*, repo_path: Path, repo_config, repo_name: str, state_dir: Path, workspace: Path,
                    issues_file: Path, issues_data: Dict[str, Any], checks, selector: str, dry_run: bool,
                    log_file: Path, docs_index_file: Optional[Path] = None) -> Dict[str, Any]:
    from bluei.engine.cascade import default_checkpoint_dir
    from bluei.engine.issue_lifecycle import set_issue_status
    from bluei.engine.repair_acceptance import prepare_baseline, validate_candidate
    from bluei.engine.state import save_issues
    from bluei.engine.worktree_checkpoint import (
        CheckpointError, capture_checkpoint, discard_checkpoint, restore_checkpoint,
    )

    repo_path = Path(repo_path).resolve()
    issues = select_pending(issues_data, selector)
    verified = verify_pending(repo_path=repo_path, state_dir=state_dir, checks=checks, issues=issues,
                              workspace=workspace)
    provenance, patch_bytes = verified["provenance"], verified["patch_bytes"]
    base = verified["head"]
    findings = _findings_for(issues)
    policy = {
        "allow_unchanged_baseline_failures": bool(provenance.get("allow_unchanged_baseline_failures", True)),
        "discovery_scope": str(provenance.get("discovery_scope", "repository")),
    }
    summary = {
        "patch_name": provenance["patch_name"], "patch_sha256": provenance["patch_sha256"],
        "finding_ids": [f.finding_id for f in findings], "rules": sorted({f.rule for f in findings}),
        "base": base, "dry_run": bool(dry_run),
    }
    if dry_run:
        return {**summary, "applied": False}

    def _record(event: str, **extra) -> Optional[str]:
        """Append to the ledger; return the error instead of raising, so a
        ledger failure can never mask the outcome it is recording."""
        try:
            append_event(state_dir, {"event": event, **summary, **extra})
            return None
        except Exception as exc:
            return f"{type(exc).__name__}: {exc}"

    with repo_lock(workspace, repo_name):
        # Re-assert the preconditions the lock now makes stable: nothing may
        # have touched the checkout between verification and the checkpoint.
        if not _checkout_clean(repo_path):
            raise PatchRefusal("registered checkout is not clean")
        if _head(repo_path) != base:
            raise PatchRefusal("registered checkout moved after verification")
        try:
            checkpoint = capture_checkpoint(repo_path, default_checkpoint_dir())
        except (CheckpointError, OSError, ValueError, subprocess.SubprocessError) as exc:
            raise PatchRefusal(f"checkpoint unavailable: {exc}") from exc
        restored = False
        try:
            try:
                baseline, gate = prepare_baseline(
                    worktree_path=repo_path, source_repo=repo_path, checks=checks,
                    repo_baseline_results={},
                    allow_unchanged_baseline_failures=policy["allow_unchanged_baseline_failures"],
                    log_file=log_file,
                )
                if not gate.get("passed") or not gate.get("qualified"):
                    raise PatchRefusal(f"baseline unqualified: {gate.get('message', '')}")
                started_error = _record("apply-started")
                if started_error:
                    # Write-ahead: never mutate the checkout without the
                    # intent on the ledger.
                    raise PatchOperationError(f"ledger write failed before applying: {started_error}")
                _git(repo_path, "apply", "--index", "--binary", "--whitespace=nowarn", "-", input_bytes=patch_bytes)
                if any(line.startswith(b"??") for line in
                       _git(repo_path, "status", "--porcelain=v1", "--untracked-files=all").stdout.splitlines()):
                    raise PatchRefusal("applied patch left files outside the index")
                max_files, max_loc = _scope_limits(repo_config)
                verdict = validate_candidate(
                    worktree_path=repo_path, source_repo=repo_path, candidate_base=base,
                    findings=findings, checks=checks, baseline_results=baseline,
                    max_files_changed=max_files, max_loc_diff=max_loc, log_file=log_file,
                    docs_index_file=docs_index_file, **policy,
                )
                if not verdict.get("passed") or not verdict.get("qualified"):
                    raise PatchRefusal(f"applied candidate not accepted: {verdict.get('message', '')}")
            except BaseException as exc:
                # Includes KeyboardInterrupt/SystemExit: restore unless already
                # restored or a failed restore kept its backup. Restore and
                # cleanup are reported separately — a restored checkout whose
                # backup could not be removed is not a failed restore.
                restore_error = cleanup_error = None
                if not restored and not checkpoint.retained:
                    try:
                        restore_checkpoint(checkpoint)
                        restored = True
                    except BaseException as restore_exc:
                        restore_error = f"{type(restore_exc).__name__}: {restore_exc}"
                    if restored:
                        try:
                            discard_checkpoint(checkpoint)
                        except (OSError, CheckpointError) as cleanup_exc:
                            cleanup_error = f"{type(cleanup_exc).__name__}: {cleanup_exc}"
                reason = exc.reason if isinstance(exc, PatchRefusal) else f"{type(exc).__name__}: {exc}"
                ledger_error = _record(
                    "apply-failed", reason=reason, restored=restored or not checkpoint.retained,
                    restore_error=restore_error, cleanup_error=cleanup_error,
                    backup_dir=str(checkpoint.backup_dir) if (restore_error or cleanup_error) else None)
                ledger_note = f"; additionally the ledger write failed: {ledger_error}" if ledger_error else ""
                if not isinstance(exc, Exception):
                    raise  # KeyboardInterrupt/SystemExit: the ledger got its chance
                if restore_error is not None:
                    raise PatchOperationError(
                        f"apply failed ({reason}) and the checkout could not be restored; "
                        f"backup kept at {checkpoint.backup_dir}: {restore_error}{ledger_note}"
                    ) from exc
                if cleanup_error is not None:
                    raise PatchOperationError(
                        f"apply failed ({reason}) and the checkout was restored, but the checkpoint "
                        f"cleanup failed; stop before further work, backup kept at {checkpoint.backup_dir}: "
                        f"{cleanup_error}{ledger_note}"
                    ) from exc
                if ledger_note:
                    raise PatchOperationError(f"apply failed ({reason}){ledger_note}") from exc
                if isinstance(exc, PatchRefusal):
                    raise
                raise PatchOperationError(f"apply failed and the checkout was restored: {reason}") from exc
            try:
                discard_checkpoint(checkpoint)
            except (OSError, CheckpointError) as exc:
                raise CheckpointError(
                    f"applied and verified, but checkpoint cleanup failed; stop: {checkpoint.backup_dir}"
                ) from exc
        finally:
            # Release the pinned git directory descriptor on every path,
            # including a refusal before any restore and a failed restore.
            if checkpoint.git_dir_fd is not None:
                os.close(checkpoint.git_dir_fd)
                checkpoint.git_dir_fd = None

        # The checkout now holds verified bytes. Commit them and record that
        # fact before any further bookkeeping: a persistence or GitHub failure
        # after this point is reported with the commit already on the ledger,
        # the issue left pending and the patch still in place.
        commit = _commit_patch_files(repo_path, provenance, findings)
        # Best-effort from here on: the commit exists, and a ledger failure
        # must not stop the issues from being persisted or be hidden.
        ledger_error = _record("applied", commit=commit)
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
        for issue in issues:
            note = _annotate_github(repo_path, repo_config, issue, provenance, commit)
            if note:
                remote_note = remote_note or note
                ledger_error = ledger_error or _record(
                    "github-annotation-failed", issue_id=str(issue.get("finding_id")), note=note)
        return {**summary, "applied": True, "commit": commit, "github": remote_note,
                "ledger_error": ledger_error}


# ---------------------------------------------------------------------------
# Discard
# ---------------------------------------------------------------------------

def discard_retained(*, state_dir: Path, issues_file: Path, issues_data: Dict[str, Any],
                     selector: str, reason: str, dry_run: bool, workspace: Optional[Path] = None,
                     repo_name: str = "") -> Dict[str, Any]:
    """Drop the pending pointer; keep the issue open and the patch bytes intact.

    Accepted evidence and the shared ledgers are never touched: a discarded
    patch stays readable wherever it is referenced, and discarding is
    reversible by re-pointing an issue at the same file. A dry run writes
    nothing; a real discard holds the repository's run locks while it
    rewrites the issues file.
    """
    from bluei.engine.issue_lifecycle import set_issue_status
    from bluei.engine.state import save_issues

    issues = select_pending(issues_data, selector)
    provenance = issues[0].get(PROVENANCE_KEY) or {}
    patch_name = Path(pointer(issues[0])).name
    summary = {
        "patch_name": patch_name,
        "patch_sha256": provenance.get("patch_sha256"),
        "finding_ids": [str(i.get("finding_id")) for i in issues],
        "reason": (reason or "").strip(),
        "dry_run": bool(dry_run),
    }
    if dry_run:
        return {**summary, "discarded": False}

    def _discard() -> Dict[str, Any]:
        decision = {k: v for k, v in summary.items() if k != "dry_run"}
        # Write-ahead: the intent is on the ledger before the issues change,
        # and the completed decision only after it is persisted.
        append_event(state_dir, {"event": "discard-started", **decision})
        for issue in issues:
            record = {
                "patch": pointer(issue), "patch_name": patch_name,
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
        ledger_error = None
        try:
            append_event(state_dir, {"event": "discarded", **decision})
        except Exception as exc:  # already persisted; the ledger gap is reported, not fatal
            ledger_error = f"{type(exc).__name__}: {exc}"
        return {**summary, "discarded": True, "ledger_error": ledger_error}

    if workspace is not None and repo_name:
        with repo_lock(workspace, repo_name):
            return _discard()
    return _discard()
