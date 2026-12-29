"""Retained patch lifecycle: provenance at retention, then apply and discard.

Real Git controls only: a retained patch is the exact ``git diff`` of an
accepted candidate, and everything the lifecycle later verifies — digest,
base commit, configured checks — must come from the record written at
retention, never from a regenerated diff.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import subprocess
import sys

import pytest

from bluei.engine import repair_acceptance as acceptance
from bluei.engine import retained_patches as rp


def _git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text("value = 1\n")
    _git(repo, "init", "-q")
    # Repository-local identity so the apply commit never depends on the host's.
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
         "add", "app.py")
    _git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
         "commit", "-qm", "fixture")
    return repo


def _retain(repo, state_dir, identity="f1", prefix="local-fix", extra=None):
    """Retain the working tree's change; ``extra`` adds a staged new file."""
    (repo / "app.py").write_text("value = 2\n")
    for rel, text in (extra or {}).items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
        _git(repo, "add", "--", rel)
    return acceptance.retain_candidate_patch(
        worktree_path=repo, output_dir=state_dir, identity=identity, prefix=prefix,
    )


def _checks():
    return {"control": ["python3", "-c", "assert True"]}


class TestChecksDigest:
    def test_digest_follows_commands_not_check_names(self):
        a = rp.checks_digest({"lint": ["ruff", "check"], "tests": ["pytest"]})
        b = rp.checks_digest({"renamed": ["ruff", "check"], "other": ["pytest"]})
        c = rp.checks_digest({"lint": ["ruff", "check"], "tests": ["pytest", "-x"]})
        d = rp.checks_digest([["ruff", "check"], ["pytest"]])
        assert a == b == d
        assert a != c

    def test_empty_checks_have_a_stable_digest(self):
        assert rp.checks_digest({}) == rp.checks_digest([])


class TestPatchDigest:
    def test_digest_is_of_the_exact_bytes(self, tmp_path):
        patch = tmp_path / "p.patch"
        patch.write_bytes(b"diff --git a/x b/x\n")
        assert rp.patch_sha256(patch) == hashlib.sha256(b"diff --git a/x b/x\n").hexdigest()

    def test_symlink_missing_and_oversize_are_refused(self, tmp_path):
        real = tmp_path / "real.patch"
        real.write_bytes(b"x")
        link = tmp_path / "link.patch"
        link.symlink_to(real)
        with pytest.raises(ValueError, match="unavailable"):
            rp.patch_sha256(link)
        with pytest.raises(ValueError, match="unavailable"):
            rp.patch_sha256(tmp_path / "absent.patch")
        big = tmp_path / "big.patch"
        big.write_bytes(b"x" * (rp.MAX_PATCH_BYTES + 1))
        with pytest.raises(ValueError, match="bounded size"):
            rp.patch_sha256(big)


class TestProvenance:
    def test_record_carries_exact_bytes_base_checks_and_members(self, tmp_path):
        repo = _repo(tmp_path)
        state_dir = tmp_path / "state"
        base = _git(repo, "rev-parse", "HEAD").stdout.decode().strip()
        patch = _retain(repo, state_dir)
        record = rp.build_provenance(
            patch_path=patch, state_dir=state_dir, base=base, checks=_checks(),
            prefix="local-fix", finding_ids=["f1", "f1"], issue_ids=["ISS-1", None],
        )
        assert record["prefix"] == "local-fix"
        assert record["patch_name"] == patch.name
        assert record["patch_sha256"] == hashlib.sha256(patch.read_bytes()).hexdigest()
        assert record["base"] == base
        assert record["checks_sha256"] == rp.checks_digest(_checks())
        assert record["finding_ids"] == ["f1"]
        assert record["issue_ids"] == ["ISS-1"]
        assert record["patch_rel"] == patch.name
        assert (state_dir / record["patch_rel"]).resolve() == patch.resolve()
        assert record["retained_at"]

    def test_patch_outside_state_dir_records_no_relative_path(self, tmp_path):
        repo = _repo(tmp_path)
        patch = _retain(repo, tmp_path / "elsewhere")
        record = rp.build_provenance(
            patch_path=patch, state_dir=tmp_path / "state", base=None, checks=_checks(),
            prefix="batch-fix", finding_ids=["f1"], issue_ids=[],
        )
        assert record["patch_rel"] is None
        assert record["patch_name"] == patch.name
        assert record["base"] is None

    def test_unsupported_prefix_and_unreadable_patch_are_refused(self, tmp_path):
        repo = _repo(tmp_path)
        state_dir = tmp_path / "state"
        patch = _retain(repo, state_dir)
        with pytest.raises(ValueError, match="unsupported"):
            rp.build_provenance(
                patch_path=patch, state_dir=state_dir, base=None, checks=_checks(),
                prefix="campaign-fix", finding_ids=[], issue_ids=[],
            )
        patch.unlink()
        with pytest.raises(ValueError, match="unavailable"):
            rp.build_provenance(
                patch_path=patch, state_dir=state_dir, base=None, checks=_checks(),
                prefix="local-fix", finding_ids=[], issue_ids=[],
            )

    def test_is_applicable_mirrors_the_resolver(self, tmp_path):
        """`list` promises exactly what apply accepts: complete fields, a
        relative location inside state for solo/selected patches, an absolute
        one inside a trusted root for batch patches only."""
        repo = _repo(tmp_path)
        state_dir = tmp_path / "state"
        patch = _retain(repo, state_dir)
        solo = rp.build_provenance(
            patch_path=patch, state_dir=state_dir, base=None, checks=_checks(),
            prefix="local-fix", finding_ids=["f1"], issue_ids=[],
        )
        complete = {**solo, "base": "0" * 40}
        assert rp.is_applicable(complete) is True
        assert rp.is_applicable(complete, state_dir=state_dir) is True
        assert rp.is_applicable(None) is False
        assert rp.is_applicable({**complete, "patch_sha256": None}) is False
        assert rp.is_applicable({**complete, "base": None}) is False
        assert rp.is_applicable({**complete, "checks_sha256": ""}) is False
        assert rp.is_applicable({**complete, "prefix": "campaign-fix"}) is False
        # A relative path that climbs out of state is not applicable.
        assert rp.is_applicable({**complete, "patch_rel": "../elsewhere/x.patch"},
                                state_dir=state_dir) is False
        assert rp.is_applicable({**complete, "patch_rel": "/etc/passwd"},
                                state_dir=state_dir) is False
        assert rp.is_applicable({**complete, "patch_rel": "/etc/passwd"}) is False
        # Same arithmetic as the resolver: an absolute rel that lands inside
        # state is contained; without the state dir nothing can vouch for it.
        assert rp.is_applicable({**complete, "patch_rel": str(patch)}, state_dir=state_dir) is True
        assert rp.is_applicable({**complete, "patch_rel": str(patch)}) is False
        assert rp.resolve_patch(state_dir, {**complete, "patch_rel": str(patch)}) == patch
        # A solo record demoted to an absolute location: apply refuses it, so
        # list must not call it applicable.
        demoted = {**complete, "patch_rel": None, "patch_path": str(patch)}
        assert rp.is_applicable(demoted) is False
        batch_path = tmp_path / "batch-fix-x.patch"
        batch = {**complete, "patch_rel": None, "patch_path": str(batch_path),
                 "prefix": "batch-fix", "patch_name": "batch-fix-x.patch"}
        # Absolute batch records count only under a trusted root (the default
        # batch dir or the workspace).
        assert rp.is_applicable(batch) is False
        assert rp.is_applicable(batch, workspace=tmp_path) is True
        assert rp.is_applicable({**batch, "prefix": "local-fix"}, workspace=tmp_path) is False
        assert rp.is_applicable({**batch, "patch_path": str(tmp_path / "other.patch")},
                                workspace=tmp_path) is False
        assert rp.is_applicable({**complete, "patch_name": "campaign-fix-x.patch"}) is False


# ---------------------------------------------------------------------------
# Apply and discard: a real checkout, real checks, a real retained patch.
# ---------------------------------------------------------------------------

PATCHED = "value = 2\n"


def _pending(tmp_path, *, checks=None, members=1, extra=None, batch_root=None):
    """A clean checkout at ``base`` plus a retained patch for it on ``members`` issues.

    With ``batch_root`` the patch is retained the way the batch lane retains
    it by default — next to the batch state file, outside repository state —
    and recorded by absolute path.
    """
    from bluei.engine.state import save_issues

    repo = _repo(tmp_path)
    state_dir = tmp_path / "state"
    base = _git(repo, "rev-parse", "HEAD").stdout.decode().strip()
    if batch_root is None:
        patch = _retain(repo, state_dir, identity="f1", extra=extra)
    else:
        patch = _retain(repo, batch_root / "batch-patches", identity="f1", prefix="batch-fix", extra=extra)
    _git(repo, "reset", "-q", "--hard")  # tree and index back to the pristine base
    for rel in extra or {}:
        (repo / rel).unlink(missing_ok=True)  # reset --hard already drops staged adds
    assert _git(repo, "status", "--porcelain", "--untracked-files=all").stdout == b""
    checks = checks if checks is not None else _checks()
    provenance = rp.build_provenance(
        patch_path=patch, state_dir=None if batch_root is not None else state_dir,
        base=base, checks=checks,
        prefix="batch-fix" if batch_root is not None else "local-fix",
        finding_ids=[f"f{i}" for i in range(members)],
        issue_ids=[f"ISS-{i}" for i in range(members)],
    )
    issues = [
        {"id": f"ISS-{i}", "finding_id": f"f{i}", "repo": "fixture", "path": "app.py", "line": 1,
         "rule": "ruff-x001", "snippet": "diagnostic", "status": "open",
         "verified_fix_patch": str(patch), rp.PROVENANCE_KEY: dict(provenance)}
        for i in range(members)
    ]
    issues_file = state_dir / "issues.json"
    save_issues(issues_file, {"issues": issues})
    return repo, state_dir, issues_file, {"issues": issues}, checks, patch, base


def _closed(worktree, finding, log_file, **options):
    from types import SimpleNamespace

    return SimpleNamespace(is_closed=True)


def _apply(repo, state_dir, issues_file, issues_data, checks, tmp_path, selector="f0", dry_run=False):
    return rp.apply_retained(
        repo_path=repo, repo_config=None, repo_name="fixture", state_dir=state_dir,
        workspace=tmp_path / "workspace", issues_file=issues_file, issues_data=issues_data,
        checks=checks, selector=selector, dry_run=dry_run, log_file=tmp_path / "run.log",
    )


def _events(state_dir):
    from bluei.engine.jsonl import read_jsonl

    path = state_dir / rp.EVENTS_FILE
    return read_jsonl(path) if path.exists() else []


class TestApply:
    def test_dry_run_verifies_and_mutates_nothing(self, tmp_path, monkeypatch):
        monkeypatch.setattr(acceptance, "verify_fix_closed", _closed)
        repo, state_dir, issues_file, data, checks, patch, base = _pending(tmp_path)
        result = _apply(repo, state_dir, issues_file, data, checks, tmp_path, dry_run=True)
        assert result["applied"] is False and result["dry_run"] is True
        assert (repo / "app.py").read_text() == "value = 1\n"
        assert _git(repo, "rev-parse", "HEAD").stdout.decode().strip() == base
        assert _git(repo, "status", "--porcelain").stdout == b""
        assert data["issues"][0]["status"] == "open"
        # A dry run is not a decision: nothing reaches the ledger either.
        assert _events(state_dir) == []

    def test_apply_commits_exact_bytes_and_resolves_the_issue(self, tmp_path, monkeypatch):
        monkeypatch.setattr(acceptance, "verify_fix_closed", _closed)
        repo, state_dir, issues_file, data, checks, patch, base = _pending(tmp_path)
        result = _apply(repo, state_dir, issues_file, data, checks, tmp_path)
        assert result["applied"] is True
        # The exact retained bytes landed and nothing else: one commit, clean tree.
        assert (repo / "app.py").read_text() == PATCHED
        assert _git(repo, "status", "--porcelain").stdout == b""
        assert result["commit"] != base
        assert _git(repo, "rev-list", "--count", "HEAD").stdout.decode().strip() == "2"
        assert _git(repo, "log", "-1", "--format=%s").stdout.decode().strip() \
            == f"bluei: apply retained patch {patch.name} (ruff-x001)"
        # The issue is verified-resolved with the commit recorded; the pointer is gone.
        from bluei.engine.state import load_issues

        issue = load_issues(issues_file)["issues"][0]
        assert issue["status"] == "resolved_verified"
        assert "verified_fix_patch" not in issue and rp.PROVENANCE_KEY not in issue
        assert issue["applied_fix_patch"]["commit"] == result["commit"]
        assert issue["applied_fix_patch"]["patch_sha256"] == hashlib.sha256(patch.read_bytes()).hexdigest()
        # The patch file itself is kept as the audit artifact.
        assert patch.exists()
        assert [e["event"] for e in _events(state_dir)] == ["apply-started", "applied"]
        with pytest.raises(rp.PatchRefusal, match="no pending patch"):
            _apply(repo, state_dir, issues_file, data, checks, tmp_path)

    def test_shared_batch_patch_updates_every_member(self, tmp_path, monkeypatch):
        monkeypatch.setattr(acceptance, "verify_fix_closed", _closed)
        repo, state_dir, issues_file, data, checks, patch, base = _pending(tmp_path, members=3)
        result = _apply(repo, state_dir, issues_file, data, checks, tmp_path, selector="ISS-1")
        assert result["applied"] is True
        assert result["finding_ids"] == ["f0", "f1", "f2"]
        from bluei.engine.state import load_issues

        issues = load_issues(issues_file)["issues"]
        assert all(issue["status"] == "resolved_verified" for issue in issues)
        assert all("verified_fix_patch" not in issue for issue in issues)

    def test_batch_patch_outside_repository_state_applies_from_a_trusted_root(self, tmp_path, monkeypatch):
        """Default batch patches live next to the batch state file, not under
        repository state; apply accepts them only under the workspace (or the
        engine's default batch directory) and refuses them anywhere else."""
        monkeypatch.setattr(acceptance, "verify_fix_closed", _closed)
        repo, state_dir, issues_file, data, checks, patch, base = _pending(
            tmp_path, members=2, batch_root=tmp_path / "workspace",
        )
        provenance = data["issues"][0]["fix_patch_provenance"]
        assert provenance["patch_path"] == str(patch.resolve())
        result = _apply(repo, state_dir, issues_file, data, checks, tmp_path, selector="ISS-0")
        assert result["applied"] is True and result["finding_ids"] == ["f0", "f1"]
        assert (repo / "app.py").read_text() == PATCHED

    def test_batch_patch_outside_every_trusted_root_is_refused(self, tmp_path, monkeypatch):
        monkeypatch.setattr(acceptance, "verify_fix_closed", _closed)
        repo, state_dir, issues_file, data, checks, patch, base = _pending(
            tmp_path, batch_root=tmp_path / "elsewhere",
        )
        with pytest.raises(rp.PatchRefusal, match="outside repository state and the trusted batch directory"):
            _apply(repo, state_dir, issues_file, data, checks, tmp_path)

    def test_ambient_git_location_variables_cannot_redirect_the_checkout(self, tmp_path, monkeypatch):
        monkeypatch.setattr(acceptance, "verify_fix_closed", _closed)
        repo, state_dir, issues_file, data, checks, patch, base = _pending(tmp_path)
        (tmp_path / "decoy").mkdir()
        decoy = _repo(tmp_path / "decoy")
        monkeypatch.setenv("GIT_DIR", str(decoy / ".git"))
        monkeypatch.setenv("GIT_WORK_TREE", str(decoy))
        result = _apply(repo, state_dir, issues_file, data, checks, tmp_path)
        assert result["applied"] is True
        assert (repo / "app.py").read_text() == PATCHED
        assert (decoy / "app.py").read_text() == "value = 1\n"
        assert _git(decoy, "rev-parse", "HEAD").stdout.decode().strip() != result["commit"]

    def test_repository_hooks_cannot_rewrite_the_verified_commit(self, tmp_path, monkeypatch):
        monkeypatch.setattr(acceptance, "verify_fix_closed", _closed)
        repo, state_dir, issues_file, data, checks, patch, base = _pending(tmp_path)
        hook = repo / ".git" / "hooks" / "pre-commit"
        hook.write_text("#!/bin/sh\necho '# hook touched this' >> app.py\ngit add app.py\n")
        hook.chmod(0o755)
        result = _apply(repo, state_dir, issues_file, data, checks, tmp_path)
        assert _git(repo, "show", "HEAD:app.py").stdout.decode() == PATCHED
        assert (repo / "app.py").read_text() == PATCHED
        assert _git(repo, "status", "--porcelain").stdout == b""

    def test_new_and_multiple_files_land_in_tree_index_and_commit(self, tmp_path, monkeypatch):
        """A patch that adds a file and edits another is applied to the index
        too, so the gate sees every path and the commit carries all of them."""
        monkeypatch.setattr(acceptance, "verify_fix_closed", _closed)
        repo, state_dir, issues_file, data, checks, patch, base = _pending(
            tmp_path, extra={"pkg/new.py": "VALUE = 2\n"})
        assert b"new file mode" in patch.read_bytes()
        result = _apply(repo, state_dir, issues_file, data, checks, tmp_path)
        assert result["applied"] is True
        assert (repo / "app.py").read_text() == PATCHED
        assert (repo / "pkg" / "new.py").read_text() == "VALUE = 2\n"
        assert _git(repo, "status", "--porcelain", "--untracked-files=all").stdout == b""
        committed = _git(repo, "show", "--name-status", "--format=", "HEAD").stdout
        assert b"M\tapp.py" in committed and b"A\tpkg/new.py" in committed
        assert _git(repo, "ls-tree", "-r", "--name-only", "HEAD").stdout.count(b"pkg/new.py") == 1

    def test_commit_failure_reports_and_leaves_the_issue_pending(self, tmp_path, monkeypatch):
        monkeypatch.setattr(acceptance, "verify_fix_closed", _closed)
        repo, state_dir, issues_file, data, checks, patch, base = _pending(tmp_path)
        _git(repo, "config", "--unset", "user.name")
        _git(repo, "config", "--unset", "user.email")
        saved = {k: v for k, v in os.environ.items() if k.startswith("GIT_AUTHOR") or k.startswith("GIT_COMMITTER")}
        for k in saved:
            os.environ.pop(k, None)
        os.environ["GIT_CONFIG_GLOBAL"] = os.devnull
        try:
            with pytest.raises(rp.PatchOperationError, match="local commit failed"):
                _apply(repo, state_dir, issues_file, data, checks, tmp_path)
        finally:
            os.environ.pop("GIT_CONFIG_GLOBAL", None)
            os.environ.update(saved)
        # Verified bytes stay uncommitted in the checkout; the issue is untouched.
        assert (repo / "app.py").read_text() == PATCHED
        assert _git(repo, "rev-parse", "HEAD").stdout.decode().strip() == base
        from bluei.engine.state import load_issues

        issue = load_issues(issues_file)["issues"][0]
        assert issue["status"] == "open" and issue["verified_fix_patch"] == str(patch)
        # Nothing claims the apply completed: the ledger stops at the refusal.
        assert "applied" not in [e["event"] for e in _events(state_dir)]

    def test_persistence_failure_keeps_the_commit_on_the_ledger(self, tmp_path, monkeypatch):
        monkeypatch.setattr(acceptance, "verify_fix_closed", _closed)
        repo, state_dir, issues_file, data, checks, patch, base = _pending(tmp_path)
        import bluei.engine.state as state_module

        def boom(*args, **kwargs):
            raise OSError("issues.json unreadable")

        monkeypatch.setattr(state_module, "save_issues", boom)
        with pytest.raises(OSError):
            _apply(repo, state_dir, issues_file, data, checks, tmp_path)
        head = _git(repo, "rev-parse", "HEAD").stdout.decode().strip()
        assert head != base
        events = _events(state_dir)
        assert events[-1]["event"] == "applied" and events[-1]["commit"] == head
        from bluei.engine.state import load_issues

        issue = load_issues(issues_file)["issues"][0]
        assert issue["status"] == "open" and issue["verified_fix_patch"] == str(patch)

    def test_restore_failure_is_recorded_with_the_backup(self, tmp_path, monkeypatch):
        from types import SimpleNamespace

        import bluei.engine.worktree_checkpoint as wc

        repo, state_dir, issues_file, data, checks, patch, base = _pending(tmp_path)

        def broken_restore(checkpoint):
            # The real restore keeps the backup and flags it before raising.
            checkpoint.retained = True
            raise wc.CheckpointRestoreError("disk gone")

        monkeypatch.setattr(wc, "restore_checkpoint", broken_restore)
        monkeypatch.setattr(acceptance, "verify_fix_closed",
                            lambda *a, **k: SimpleNamespace(is_closed=False))
        with pytest.raises(rp.PatchOperationError, match="could not be restored"):
            _apply(repo, state_dir, issues_file, data, checks, tmp_path)
        events = _events(state_dir)
        assert [e["event"] for e in events] == ["apply-started", "apply-failed"]
        assert events[-1]["restored"] is False
        assert "CheckpointRestoreError" in events[-1]["restore_error"]
        assert events[-1]["backup_dir"]

    def test_restored_checkout_with_failed_cleanup_is_reported_as_such(self, tmp_path, monkeypatch):
        from types import SimpleNamespace

        import bluei.engine.worktree_checkpoint as wc

        repo, state_dir, issues_file, data, checks, patch, base = _pending(tmp_path)

        def flaky_discard(checkpoint):
            # The real cleanup wraps its OSError in a CheckpointError.
            raise wc.CheckpointError("backup dir busy")

        monkeypatch.setattr(wc, "discard_checkpoint", flaky_discard)
        monkeypatch.setattr(acceptance, "verify_fix_closed",
                            lambda *a, **k: SimpleNamespace(is_closed=False))
        with pytest.raises(rp.PatchOperationError, match="was restored, but the checkpoint cleanup failed"):
            _apply(repo, state_dir, issues_file, data, checks, tmp_path)
        events = _events(state_dir)
        assert events[-1]["event"] == "apply-failed"
        assert events[-1]["restored"] is True
        assert events[-1]["restore_error"] is None
        assert "CheckpointError" in events[-1]["cleanup_error"]
        assert events[-1]["backup_dir"]
        # The checkout itself is back to the pristine base.
        assert (repo / "app.py").read_text() == "value = 1\n"
        assert _git(repo, "status", "--porcelain").stdout == b""

    def _failing_ledger(self, monkeypatch, *, only_event=None):
        real_append = rp.append_event

        def flaky(state_dir, event):
            if only_event is None or event.get("event") == only_event:
                raise OSError("ledger disk full")
            return real_append(state_dir, event)

        monkeypatch.setattr(rp, "append_event", flaky)

    def test_ledger_failure_before_applying_mutates_nothing(self, tmp_path, monkeypatch):
        monkeypatch.setattr(acceptance, "verify_fix_closed", _closed)
        repo, state_dir, issues_file, data, checks, patch, base = _pending(tmp_path)
        self._failing_ledger(monkeypatch, only_event="apply-started")
        with pytest.raises(rp.PatchOperationError, match="ledger write failed before applying"):
            _apply(repo, state_dir, issues_file, data, checks, tmp_path)
        assert (repo / "app.py").read_text() == "value = 1\n"
        assert _git(repo, "status", "--porcelain").stdout == b""
        # Nothing was applied; the refusal itself still reached the ledger.
        assert [e["event"] for e in _events(state_dir)] == ["apply-failed"]

    def test_ledger_failure_after_the_commit_is_reported_not_hidden(self, tmp_path, monkeypatch):
        monkeypatch.setattr(acceptance, "verify_fix_closed", _closed)
        repo, state_dir, issues_file, data, checks, patch, base = _pending(tmp_path)
        self._failing_ledger(monkeypatch, only_event="applied")
        result = _apply(repo, state_dir, issues_file, data, checks, tmp_path)
        assert result["applied"] is True and "ledger disk full" in result["ledger_error"]
        # The commit and the issue state are kept regardless of the ledger.
        from bluei.engine.state import load_issues

        issue = load_issues(issues_file)["issues"][0]
        assert issue["status"] == "resolved_verified"
        assert issue["applied_fix_patch"]["commit"] == result["commit"]
        assert [e["event"] for e in _events(state_dir)] == ["apply-started"]

    def test_ledger_failure_in_the_failure_handler_does_not_mask_the_apply_failure(
        self, tmp_path, monkeypatch
    ):
        from types import SimpleNamespace

        repo, state_dir, issues_file, data, checks, patch, base = _pending(tmp_path)
        self._failing_ledger(monkeypatch, only_event="apply-failed")
        monkeypatch.setattr(acceptance, "verify_fix_closed",
                            lambda *a, **k: SimpleNamespace(is_closed=False))
        with pytest.raises(rp.PatchOperationError, match="detector-still-firing.*ledger write failed"):
            _apply(repo, state_dir, issues_file, data, checks, tmp_path)
        assert (repo / "app.py").read_text() == "value = 1\n"
        assert [e["event"] for e in _events(state_dir)] == ["apply-started"]

    def test_discard_completion_ledger_failure_is_reported_with_success(self, tmp_path, monkeypatch):
        repo, state_dir, issues_file, data, checks, patch, base = _pending(tmp_path)
        self._failing_ledger(monkeypatch, only_event="discarded")
        result = rp.discard_retained(
            state_dir=state_dir, issues_file=issues_file, issues_data=data,
            selector="f0", reason="", dry_run=False,
        )
        assert result["discarded"] is True and "ledger disk full" in result["ledger_error"]
        from bluei.engine.state import load_issues

        issue = load_issues(issues_file)["issues"][0]
        assert "verified_fix_patch" not in issue
        assert [e["event"] for e in _events(state_dir)] == ["discard-started"]


class TestApplyRefusals:
    @pytest.mark.parametrize("drift", ["patch-bytes", "head", "dirty", "checks", "provenance",
                                       "outside-state", "deleted", "no-checks"])
    def test_drift_refuses_before_any_mutation(self, tmp_path, monkeypatch, drift):
        monkeypatch.setattr(acceptance, "verify_fix_closed", _closed)
        repo, state_dir, issues_file, data, checks, patch, base = _pending(tmp_path)
        issue = data["issues"][0]
        if drift == "patch-bytes":
            patch.write_bytes(patch.read_bytes() + b"# drift\n")
            expect = "bytes changed"
        elif drift == "head":
            (repo / "other.txt").write_text("moved\n")
            _git(repo, "add", "other.txt")
            _git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "commit", "-qm", "moved")
            expect = "moved"
        elif drift == "dirty":
            (repo / "other.txt").write_text("untracked\n")
            expect = "not clean"
        elif drift == "checks":
            checks = {"control": ["python3", "-c", "assert False"]}
            expect = "configured checks differ"
        elif drift == "provenance":
            issue.pop(rp.PROVENANCE_KEY)
            expect = "no provenance"
        elif drift == "outside-state":
            # A solo patch demoted to an absolute path is refused outright:
            # only batch patches are trusted by absolute location.
            issue[rp.PROVENANCE_KEY]["patch_rel"] = None
            expect = "absolute paths are trusted only for batch-fix patches"
        elif drift == "deleted":
            patch.unlink()
            expect = "missing or escapes"
        else:
            checks = {}
            expect = "no configured checks"
        with pytest.raises(rp.PatchRefusal, match=expect):
            _apply(repo, state_dir, issues_file, data, checks, tmp_path)
        assert (repo / "app.py").read_text() == "value = 1\n"
        assert _events(state_dir) == []

    def test_selector_must_name_one_patch(self, tmp_path):
        repo, state_dir, issues_file, data, checks, patch, base = _pending(tmp_path)
        data["issues"].append({**data["issues"][0], "verified_fix_patch": str(tmp_path / "other.patch")})
        with pytest.raises(rp.PatchRefusal, match="2 different patches"):
            rp.select_pending(data, "f0")
        with pytest.raises(rp.PatchRefusal, match="no pending patch"):
            rp.select_pending(data, "absent")
        with pytest.raises(rp.PatchRefusal, match="is required"):
            rp.select_pending(data, "  ")

    def test_legacy_patch_name_is_refused(self, tmp_path):
        repo, state_dir, issues_file, data, checks, patch, base = _pending(tmp_path)
        issue = data["issues"][0]
        # Provenance cannot be pointed at a different file than the issue is.
        issue[rp.PROVENANCE_KEY]["patch_name"] = "campaign-fix-x.patch"
        with pytest.raises(rp.PatchRefusal, match="name different patches"):
            _apply(repo, state_dir, issues_file, data, checks, tmp_path, dry_run=True)
        # Even a consistent record is refused for an unsupported patch kind.
        issue["verified_fix_patch"] = str(state_dir / "campaign-fix-x.patch")
        with pytest.raises(rp.PatchRefusal, match="does not identify a supported retained patch"):
            _apply(repo, state_dir, issues_file, data, checks, tmp_path, dry_run=True)


class TestApplyRollback:
    def test_open_detector_restores_checkout_and_issue(self, tmp_path, monkeypatch):
        from types import SimpleNamespace

        repo, state_dir, issues_file, data, checks, patch, base = _pending(tmp_path)
        monkeypatch.setattr(acceptance, "verify_fix_closed",
                            lambda *a, **k: SimpleNamespace(is_closed=False))
        with pytest.raises(rp.PatchRefusal, match="not accepted: detector-still-firing"):
            _apply(repo, state_dir, issues_file, data, checks, tmp_path)
        assert (repo / "app.py").read_text() == "value = 1\n"
        assert _git(repo, "status", "--porcelain").stdout == b""
        assert _git(repo, "rev-parse", "HEAD").stdout.decode().strip() == base
        from bluei.engine.state import load_issues

        issue = load_issues(issues_file)["issues"][0]
        assert issue["status"] == "open" and issue["verified_fix_patch"] == str(patch)
        events = _events(state_dir)
        assert [e["event"] for e in events] == ["apply-started", "apply-failed"]
        assert events[-1]["reason"].startswith("applied candidate not accepted")
        assert events[-1]["restored"] is True

    def test_validator_mutation_restores_checkout(self, tmp_path, monkeypatch):
        repo, state_dir, issues_file, data, checks, patch, base = _pending(tmp_path)

        def mutating_closure(worktree, finding, log_file, **options):
            (repo / "app.py").write_text("value = 3\n")
            return SimpleNamespace(is_closed=True)

        from types import SimpleNamespace

        monkeypatch.setattr(acceptance, "verify_fix_closed", mutating_closure)
        with pytest.raises(rp.PatchRefusal, match="candidate-changed-during-validation"):
            _apply(repo, state_dir, issues_file, data, checks, tmp_path)
        assert (repo / "app.py").read_text() == "value = 1\n"
        assert _git(repo, "status", "--porcelain").stdout == b""

    def test_unqualified_baseline_refuses_before_applying(self, tmp_path, monkeypatch):
        repo, state_dir, issues_file, data, checks, patch, base = _pending(
            tmp_path, checks={"control": [sys.executable, "-c", "raise SystemExit(1)"]},
        )
        monkeypatch.setattr(acceptance, "verify_fix_closed", _closed)
        with pytest.raises(rp.PatchRefusal, match="baseline unqualified"):
            _apply(repo, state_dir, issues_file, data, checks, tmp_path)
        assert (repo / "app.py").read_text() == "value = 1\n"
        # Nothing was applied, but the refused attempt is still on the ledger.
        events = _events(state_dir)
        assert [e["event"] for e in events] == ["apply-failed"]
        assert events[0]["reason"].startswith("baseline unqualified")


class TestDiscard:
    def test_dry_run_then_discard_keeps_issue_open_and_bytes(self, tmp_path):
        repo, state_dir, issues_file, data, checks, patch, base = _pending(tmp_path, members=2)

        def _discard(dry_run):
            return rp.discard_retained(
                state_dir=state_dir, issues_file=issues_file, issues_data=data,
                selector="ISS-0", reason="wrong target", dry_run=dry_run,
                workspace=tmp_path / "workspace", repo_name="fixture",
            )

        plan = _discard(True)
        assert plan["discarded"] is False and plan["patch_name"] == patch.name
        assert data["issues"][0]["verified_fix_patch"] == str(patch)
        assert _events(state_dir) == []
        done = _discard(False)
        assert done["discarded"] is True
        from bluei.engine.state import load_issues

        issues = load_issues(issues_file)["issues"]
        for issue in issues:
            assert issue["status"] == "open"
            assert "verified_fix_patch" not in issue and rp.PROVENANCE_KEY not in issue
            assert issue["discarded_fix_patches"][0]["patch_name"] == patch.name
            assert issue["discarded_fix_patches"][0]["reason"] == "wrong target"
            assert issue["status_detail"] == "retained patch discarded by operator: wrong target"
        assert patch.exists()
        assert [e["event"] for e in _events(state_dir)] == ["discard-started", "discarded"]
        with pytest.raises(rp.PatchRefusal, match="no pending patch"):
            _discard(False)

    def test_discard_persistence_failure_leaves_the_pointer_and_an_honest_ledger(self, tmp_path, monkeypatch):
        repo, state_dir, issues_file, data, checks, patch, base = _pending(tmp_path)
        import bluei.engine.state as state_module

        def boom(*args, **kwargs):
            raise OSError("issues.json unreadable")

        monkeypatch.setattr(state_module, "save_issues", boom)
        with pytest.raises(OSError):
            rp.discard_retained(
                state_dir=state_dir, issues_file=issues_file, issues_data=data,
                selector="f0", reason=" persistence", dry_run=False,
            )
        # Nothing was persisted: the issue on disk still points at the patch,
        # and the ledger shows intent without a completed decision.
        from bluei.engine.state import load_issues

        issue = load_issues(issues_file)["issues"][0]
        assert issue["verified_fix_patch"] == str(patch)
        assert [e["event"] for e in _events(state_dir)] == ["discard-started"]


class TestLock:
    def test_apply_refuses_while_a_run_lock_is_held(self, tmp_path, monkeypatch):
        monkeypatch.setattr(acceptance, "verify_fix_closed", _closed)
        repo, state_dir, issues_file, data, checks, patch, base = _pending(tmp_path)
        workspace = tmp_path / "workspace"
        lock_dir = workspace / "locks"
        lock_dir.mkdir(parents=True)
        held = open(lock_dir / "fixture-pr-cycle.lock", "a+")
        fcntl.flock(held.fileno(), fcntl.LOCK_EX)
        try:
            with pytest.raises(rp.PatchRefusal, match="pr-cycle run is in progress"):
                _apply(repo, state_dir, issues_file, data, checks, tmp_path)
        finally:
            fcntl.flock(held.fileno(), fcntl.LOCK_UN)
            held.close()
        assert (repo / "app.py").read_text() == "value = 1\n"
        assert _events(state_dir) == []

    def test_patch_lock_is_held_for_the_whole_operation(self, tmp_path, monkeypatch):
        monkeypatch.setattr(acceptance, "verify_fix_closed", _closed)
        repo, state_dir, issues_file, data, checks, patch, base = _pending(tmp_path)
        workspace = tmp_path / "workspace"
        with rp.repo_lock(workspace, "fixture"):
            # A second patch operation is refused, and so is a run: the phase
            # locks stay held until the context exits.
            with pytest.raises(rp.PatchRefusal, match="another patch operation"):
                _apply(repo, state_dir, issues_file, data, checks, tmp_path)
            probe = open(workspace / "locks" / "fixture-pr-cycle.lock", "a+")
            with pytest.raises(BlockingIOError):
                fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            probe.close()
        probe = open(workspace / "locks" / "fixture-pr-cycle.lock", "a+")
        fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        probe.close()
        assert (repo / "app.py").read_text() == "value = 1\n"
