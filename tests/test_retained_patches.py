"""Retained patch lifecycle: provenance at retention, then apply and discard.

Real Git controls only: a retained patch is the exact ``git diff`` of an
accepted candidate, and everything the lifecycle later verifies — digest,
base commit, configured checks — must come from the record written at
retention, never from a regenerated diff.
"""

from __future__ import annotations

import hashlib
import subprocess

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
