"""Retained patch lifecycle: provenance at retention, then apply and discard.

Real Git controls only: a retained patch is the exact ``git diff`` of an
accepted candidate, and everything the lifecycle later verifies — digest,
base commit, configured checks — must come from the record written at
retention, never from a regenerated diff.
"""

from __future__ import annotations

import fcntl
import hashlib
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
    _git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
         "add", "app.py")
    _git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
         "commit", "-qm", "fixture")
    return repo


def _retain(repo, state_dir, identity="f1", prefix="local-fix"):
    (repo / "app.py").write_text("value = 2\n")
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


# ---------------------------------------------------------------------------
# Apply and discard: a real checkout, real checks, a real retained patch.
# ---------------------------------------------------------------------------

PATCHED = "value = 2\n"


def _pending(tmp_path, *, checks=None, members=1):
    """A clean checkout at ``base`` plus a retained patch for it on ``members`` issues."""
    from bluei.engine.state import save_issues

    repo = _repo(tmp_path)
    state_dir = tmp_path / "state"
    base = _git(repo, "rev-parse", "HEAD").stdout.decode().strip()
    patch = _retain(repo, state_dir, identity="f1")
    _git(repo, "checkout", "--", "app.py")  # checkout back to the pristine base
    checks = checks if checks is not None else _checks()
    provenance = rp.build_provenance(
        patch_path=patch, state_dir=state_dir, base=base, checks=checks,
        prefix="local-fix", finding_ids=[f"f{i}" for i in range(members)],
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
        assert [e["event"] for e in _events(state_dir)] == ["apply-dry-run"]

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
            expect = "configured checks changed"
        elif drift == "provenance":
            issue.pop(rp.PROVENANCE_KEY)
            expect = "no provenance"
        elif drift == "outside-state":
            issue[rp.PROVENANCE_KEY]["patch_rel"] = None
            expect = "not recorded under repository state"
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
        data["issues"][0][rp.PROVENANCE_KEY]["patch_name"] = "campaign-fix-x.patch"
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
        assert [e["event"] for e in _events(state_dir)] == ["discarded"]
        with pytest.raises(rp.PatchRefusal, match="no pending patch"):
            _discard(False)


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
