"""Adjacent-lane acceptance regressions (Stage 3, LANE-ACCEPTANCE-zhy98vs7).

Covers the campaign and review lanes' parity with the solo acceptance
contract: qualified configured baseline checks (no inference fallback),
per-fix candidate acceptance (scope caps, stable HEAD, closure), durable
patch retention before counting, full source-checkpoint rollback, and
pending-push revalidation semantics.

Existing tests that asserted the removed campaign pattern-replay branch
(tests/test_campaign_executor.py) are intentionally untouched here; their
disposition belongs to the parent.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from bluei.campaigns.executor import CampaignExecutor, autofix_fix_runner
from bluei.campaigns.planner import Campaign, CampaignPhase
from bluei.campaigns.state import CampaignStateManager
from bluei.campaigns.types import CampaignStatus
from bluei.common.models import Repo, RepoConfig
from bluei.review.cycle import ReviewCycleEngine


PASSING_CHECK = ["python3", "-c", "pass"]


def _commit_all(repo_path: Path, message: str = "init") -> None:
    subprocess.run(
        ["git", "add", "."], cwd=str(repo_path), capture_output=True, check=True
    )
    subprocess.run(
        ["git", "commit", "-m", message],
        cwd=str(repo_path),
        capture_output=True,
        check=True,
    )


def _make_git_worktree(tmp_path: Path) -> Path:
    worktree = tmp_path / "wt"
    worktree.mkdir()
    for args in (
        ["git", "init"],
        ["git", "config", "user.email", "test@test.com"],
        ["git", "config", "user.name", "Test"],
    ):
        subprocess.run(args, cwd=str(worktree), capture_output=True, check=True)
    (worktree / "app.py").write_text("print('broken')\n", encoding="utf-8")
    (worktree / "extra.py").write_text("x = 1\n", encoding="utf-8")
    (worktree / "sentinel.txt").write_text("clean\n", encoding="utf-8")
    _commit_all(worktree)
    return worktree


def _campaign_with_one_finding(finding_dict: dict) -> Campaign:
    phase = CampaignPhase(
        phase_id="phase-0", index=0, title="t", finding_ids=["f1"]
    )
    return Campaign(
        campaign_id="camp-test-00000001-abcdef12",
        repo="r",
        title="t",
        description="d",
        strategy="rule_based",
        target_rules=[],
        target_paths=[],
        target_findings=["f1"],
        finding_snapshots={"f1": finding_dict},
        phases=[phase],
        dependency_graph={},
    )


def _review_engine(repo: Repo) -> ReviewCycleEngine:
    engine = ReviewCycleEngine.__new__(ReviewCycleEngine)
    engine.repo = repo
    return engine


def _review_repo(tmp_path: Path, **overrides) -> Repo:
    repo_path = tmp_path / "repo"
    repo_path.mkdir(exist_ok=True)
    kwargs = dict(id="repo-test", name="test-repo", path=str(repo_path),
                  language="typescript")
    kwargs.update(overrides)
    return Repo(config=RepoConfig(**kwargs))


# --------------------------------------------------------------------------
# Campaign lane
# --------------------------------------------------------------------------


def test_mutating_run_without_baseline_checks_refused_unqualified(
    tmp_path, make_finding
):
    worktree = _make_git_worktree(tmp_path)
    store = CampaignStateManager(tmp_path / "campaigns")
    store.save(_campaign_with_one_finding(make_finding(path="app.py").to_dict()))
    runner_calls = []

    def fix_runner(**kwargs):
        runner_calls.append(kwargs)
        return {"status": "success", "method": "fix_runner"}

    result = CampaignExecutor(
        store, fix_runner=fix_runner
    ).run(
        "camp-test-00000001-abcdef12",
        dry_run=False,
        worktree_path=worktree,
        require_clean_worktree=True,
    )

    assert result["unqualified"] == "no registered baseline checks configured"
    assert result["status"] == CampaignStatus.paused
    assert runner_calls == []
    assert (worktree / "app.py").read_text() == "print('broken')\n"
    campaign = store.load("camp-test-00000001-abcdef12")
    assert campaign.pause_reason == "unqualified-baseline"


def test_accepted_fix_retains_patch_before_counting(tmp_path, make_finding, monkeypatch):
    from bluei.engine import repair_acceptance

    worktree = _make_git_worktree(tmp_path)
    store = CampaignStateManager(tmp_path / "campaigns")
    store.save(_campaign_with_one_finding(make_finding(path="app.py").to_dict()))

    monkeypatch.setattr(
        repair_acceptance,
        "verify_fix_closed",
        lambda *args, **kwargs: SimpleNamespace(is_closed=True),
        raising=True,
    )

    def fix_runner(**kwargs):
        (worktree / "app.py").write_text("print('fixed')\n", encoding="utf-8")
        return {"status": "success", "method": "fix_runner"}

    result = CampaignExecutor(
        store,
        fix_runner=fix_runner,
        baseline_checks={"baseline-0": PASSING_CHECK},
    ).run(
        "camp-test-00000001-abcdef12",
        dry_run=False,
        worktree_path=worktree,
        require_clean_worktree=True,
    )

    assert result["status"] == CampaignStatus.completed
    assert result["findings_fixed"] == 1
    patches = list(
        (tmp_path / "campaigns" / "camp-test-00000001-abcdef12" / "patches").glob(
            "campaign-fix-*.patch"
        )
    )
    assert len(patches) == 1
    assert b"print('fixed')" in patches[0].read_bytes()
    fixed_events = [
        event
        for event in store.events("camp-test-00000001-abcdef12", limit=50)
        if event.get("event") == "finding.fixed"
    ]
    assert fixed_events and fixed_events[0]["payload"]["patch"].endswith(".patch")


def test_rejected_candidate_rolls_back_all_touched_paths(
    tmp_path, make_finding, monkeypatch
):
    from bluei.engine import repair_acceptance

    worktree = _make_git_worktree(tmp_path)
    store = CampaignStateManager(tmp_path / "campaigns")
    store.save(_campaign_with_one_finding(make_finding(path="app.py").to_dict()))

    # The registered check passes at baseline but the fix breaks it, so the
    # per-fix candidate gate must reject and roll the whole phase back.
    guard = worktree / "guard.py"
    guard.write_text(
        'import sys\nfrom pathlib import Path\n'
        'raise SystemExit(0 if Path("sentinel.txt").read_text() == "clean\\n" else 1)\n',
        encoding="utf-8",
    )
    _commit_all(worktree, message="add guard")

    monkeypatch.setattr(
        repair_acceptance,
        "verify_fix_closed",
        lambda *args, **kwargs: SimpleNamespace(is_closed=True),
    )

    def fix_runner(**kwargs):
        (worktree / "app.py").write_text("print('fixed')\n", encoding="utf-8")
        # Out-of-finding-path modification: finding-path-only rollback would
        # leave this behind; the source checkpoint must restore it.
        (worktree / "extra.py").write_text("x = 2\n", encoding="utf-8")
        (worktree / "sentinel.txt").write_text("broken\n", encoding="utf-8")
        return {"status": "success", "method": "fix_runner"}

    result = CampaignExecutor(
        store,
        fix_runner=fix_runner,
        baseline_checks={"baseline-0": ["python3", str(guard)]},
    ).run(
        "camp-test-00000001-abcdef12",
        dry_run=False,
        worktree_path=worktree,
        require_clean_worktree=True,
    )

    assert result["status"] == CampaignStatus.paused
    assert result["findings_fixed"] == 0
    assert (worktree / "app.py").read_text() == "print('broken')\n"
    assert (worktree / "extra.py").read_text() == "x = 1\n"
    assert (worktree / "sentinel.txt").read_text() == "clean\n"
    campaign = store.load("camp-test-00000001-abcdef12")
    assert campaign.findings_fixed == 0
    rollback_events = [
        event
        for event in store.events("camp-test-00000001-abcdef12", limit=50)
        if event.get("event") == "phase.rollback.applied"
    ]
    assert rollback_events and rollback_events[0]["payload"]["mode"] == "source-checkpoint"


@pytest.mark.parametrize("stage, returncode", [("pre", 0), ("pre", 1), ("post", 0), ("post", 1)])
def test_phase_check_cannot_leave_edits_or_positive_evidence(
    tmp_path, make_finding, monkeypatch, stage, returncode
):
    from bluei.campaigns.types import LearningObjective, ObjectiveTarget
    from bluei.engine import repair_acceptance

    worktree = _make_git_worktree(tmp_path)
    store = CampaignStateManager(tmp_path / "campaigns")
    campaign = _campaign_with_one_finding(make_finding(path="app.py").to_dict())
    campaign.learning_objective = LearningObjective(
        target_type=ObjectiveTarget.emergent_rule, target_ref="er-target",
    )
    setattr(campaign.phases[0], f"{stage}_phase_checks", [[
        "python3", "-c",
        f"from pathlib import Path; Path('extra.py').write_text('x = 2\\n'); raise SystemExit({returncode})",
    ]])
    store.save(campaign)
    monkeypatch.setattr(repair_acceptance, "verify_fix_closed", lambda *a, **kw: SimpleNamespace(is_closed=True))
    evidence = []
    fixes = []

    def fix_runner(**kwargs):
        fixes.append(kwargs)
        (worktree / "app.py").write_text("print('fixed')\n")
        return {"status": "success"}

    result = CampaignExecutor(
        store, fix_runner=fix_runner, baseline_checks={"control": PASSING_CHECK},
        emergent_evidence_consumer=lambda **kwargs: evidence.append(kwargs) or {},
    ).run(campaign.campaign_id, worktree_path=worktree)

    assert result["status"] == CampaignStatus.paused
    assert result["findings_fixed"] == 0
    assert len(fixes) == (stage == "post")
    assert (worktree / "extra.py").read_text() == "x = 1\n"
    assert (worktree / "app.py").read_text() == "print('broken')\n"
    assert not evidence
    assert not list((store.campaigns_dir / campaign.campaign_id).rglob("campaign-fix-*.patch"))
    assert not any(e["event"] == "finding.fixed" for e in store.events(campaign.campaign_id, limit=50))


def test_campaign_keeps_existing_bluei_files(tmp_path, make_finding, monkeypatch):
    from bluei.engine import repair_acceptance

    worktree = _make_git_worktree(tmp_path)
    owner_file = worktree / ".bluei" / "notes.txt"
    owner_file.parent.mkdir()
    owner_file.write_text("owner notes\n")
    _commit_all(worktree)
    store = CampaignStateManager(tmp_path / "campaigns")
    campaign = _campaign_with_one_finding(make_finding(path="app.py").to_dict())
    store.save(campaign)
    collision = store.campaigns_dir / campaign.campaign_id / owner_file.name
    collision.write_text("state notes\n")
    monkeypatch.setattr(repair_acceptance, "verify_fix_closed", lambda *a, **kw: SimpleNamespace(is_closed=True))

    def fix_runner(**kwargs):
        (worktree / "app.py").write_text("print('fixed')\n")
        return {"status": "success"}

    result = CampaignExecutor(
        store, fix_runner=fix_runner, baseline_checks={"control": PASSING_CHECK},
    ).run(campaign.campaign_id, worktree_path=worktree)
    assert result["status"] == CampaignStatus.completed
    assert owner_file.read_text() == "owner notes\n"
    assert collision.read_text() == "state notes\n"
    patch_path, = (collision.parent / "patches").glob("campaign-fix-*.patch")
    assert ".bluei" not in patch_path.read_text()


def test_phase_save_failure_rolls_back_source_and_unpublishes_patches(
    tmp_path, make_finding, monkeypatch
):
    import json

    from bluei.campaigns import state as campaign_state
    from bluei.campaigns.types import PhaseStatus
    from bluei.engine import repair_acceptance

    worktree = _make_git_worktree(tmp_path)
    store = CampaignStateManager(tmp_path / "campaigns")
    campaign = _campaign_with_one_finding(make_finding(path="app.py").to_dict())
    store.save(campaign)
    write = campaign_state._atomic_json_write

    def fail_acceptance(path, data):
        if path.name == "campaign.json" and data["phases"][0]["status"] == PhaseStatus.completed:
            raise OSError("phase save refused")
        write(path, data)

    def fix_runner(**kwargs):
        (worktree / "app.py").write_text("print('fixed')\n")
        return {"status": "success"}

    monkeypatch.setattr(campaign_state, "_atomic_json_write", fail_acceptance)
    monkeypatch.setattr(
        repair_acceptance, "verify_fix_closed", lambda *a, **kw: SimpleNamespace(is_closed=True),
    )
    with pytest.raises(OSError, match="phase save refused"):
        CampaignExecutor(store, fix_runner=fix_runner, baseline_checks={"control": PASSING_CHECK}).run(
            campaign.campaign_id, worktree_path=worktree,
        )

    assert (worktree / "app.py").read_text() == "print('broken')\n"
    assert store.load(campaign.campaign_id).findings_fixed == 0
    state_dir = store.campaigns_dir / campaign.campaign_id
    phase_copy = json.loads((state_dir / "phases" / f"{campaign.phases[0].phase_id}.json").read_text())
    assert phase_copy["status"] != PhaseStatus.completed
    assert not list(state_dir.rglob("campaign-fix-*.patch"))
    assert not any(e["event"] == "finding.fixed" for e in store.events(campaign.campaign_id, limit=50))


def test_unretainable_patch_is_not_counted(tmp_path, make_finding, monkeypatch):
    from bluei.campaigns import executor as executor_module
    from bluei.engine import repair_acceptance

    worktree = _make_git_worktree(tmp_path)
    store = CampaignStateManager(tmp_path / "campaigns")
    store.save(_campaign_with_one_finding(make_finding(path="app.py").to_dict()))

    monkeypatch.setattr(
        repair_acceptance,
        "verify_fix_closed",
        lambda *args, **kwargs: SimpleNamespace(is_closed=True),
    )
    monkeypatch.setattr(
        executor_module,
        "retain_candidate_patch",
        lambda **kwargs: (_ for _ in ()).throw(ValueError("repair patch is empty")),
    )

    def fix_runner(**kwargs):
        (worktree / "app.py").write_text("print('fixed')\n", encoding="utf-8")
        return {"status": "success", "method": "fix_runner"}

    result = CampaignExecutor(
        store,
        fix_runner=fix_runner,
        baseline_checks={"baseline-0": PASSING_CHECK},
    ).run(
        "camp-test-00000001-abcdef12",
        dry_run=False,
        worktree_path=worktree,
        require_clean_worktree=True,
    )

    assert result["status"] == CampaignStatus.paused
    assert result["findings_fixed"] == 0
    assert (worktree / "app.py").read_text() == "print('broken')\n"


def test_campaign_fix_runner_never_replays_patterns(tmp_path, make_finding):
    src_file = tmp_path / "app.py"
    src_file.write_text("old_code()\n", encoding="utf-8")
    store_path = tmp_path / "fake_store.jsonl"
    store_path.write_text("{}\n", encoding="utf-8")

    mock_store = MagicMock()
    mock_pattern = MagicMock()
    mock_pattern.confidence = 0.95
    mock_pattern.before_snippet = "old_code()"
    mock_pattern.after_snippet = "new_code()"
    mock_store.lookup.return_value = mock_pattern

    from bluei.campaigns import executor as executor_module

    with patch.object(
        executor_module, "FixPatternStore", return_value=mock_store
    ) as store_cls:
        result = autofix_fix_runner(
            campaign=MagicMock(),
            phase=MagicMock(),
            finding_id="f1",
            finding=make_finding(path="app.py", snippet="old_code()").to_dict(),
            worktree_path=tmp_path,
            pattern_store_path=store_path,
        )

    assert store_cls.call_count == 0
    assert result.get("method") != "pattern_replay"
    assert src_file.read_text() == "old_code()\n"


# --------------------------------------------------------------------------
# Review lane
# --------------------------------------------------------------------------


def test_review_validation_has_no_inference_fallback(tmp_path):
    engine = _review_engine(_review_repo(tmp_path, baseline_checks=[]))
    # Enabled-path wiring would provide an inferrer; it must not be used.
    engine.baseline_inferrer = lambda repo_path, language: [["python3", "-c", "pass"]]
    result = engine._run_validation(tmp_path)
    assert result["ok"] is False
    assert result["reason"] == "unqualified: no-validation-configured"


def test_review_push_boundary_blocks_over_scope(tmp_path):
    worktree = _make_git_worktree(tmp_path)
    repo = _review_repo(tmp_path)
    engine = _review_engine(repo)
    changed_files = []
    for index in range(6):
        name = f"file{index}.py"
        (worktree / name).write_text(f"x = {index}\n", encoding="utf-8")
        changed_files.append(name)
    _commit_all(worktree, message="six files")
    for index in range(6):
        (worktree / f"file{index}.py").write_text(
            f"x = {index}\ny = {index}\n", encoding="utf-8"
        )

    result = engine._apply_commit_push_boundary(
        worktree,
        {"pr_number": 1, "branch": "qa/fix-1"},
        changed_files,
        allow_review_push=True,
    )
    assert result["status"] == "blocked_by_scope"
    assert result["scope_reason"].startswith("scope-limit-exceeded")
    # Nothing was committed.
    log = subprocess.run(
        ["git", "log", "--oneline"], cwd=str(worktree),
        capture_output=True, text=True, check=True,
    ).stdout.strip().splitlines()
    assert len(log) == 2  # init + six files


def test_review_push_boundary_counts_untracked_in_scope(tmp_path):
    worktree = _make_git_worktree(tmp_path)
    engine = _review_engine(_review_repo(tmp_path))
    (worktree / "app.py").write_text("print('fixed')\n", encoding="utf-8")
    changed_files = ["app.py"]
    for index in range(5):
        name = f"new{index}.py"
        (worktree / name).write_text(f"x = {index}\n", encoding="utf-8")
        changed_files.append(name)

    result = engine._apply_commit_push_boundary(
        worktree,
        {"pr_number": 1, "branch": "qa/fix-1"},
        changed_files,
        allow_review_push=True,
    )
    assert result["status"] == "blocked_by_scope"
    assert result["scope_reason"].startswith("scope-limit-exceeded")
    log = subprocess.run(
        ["git", "log", "--oneline"], cwd=str(worktree),
        capture_output=True, text=True, check=True,
    ).stdout.strip().splitlines()
    assert len(log) == 1  # only initial commit; nothing staged/committed


def test_pending_push_rejects_extra_dirty_files(tmp_path):
    worktree = _make_git_worktree(tmp_path)
    (worktree / "app.py").write_text("print('fixed')\n", encoding="utf-8")
    (worktree / "extra_dirty.py").write_text("stale = True\n", encoding="utf-8")
    engine = _review_engine(_review_repo(tmp_path))
    engine.provider = SimpleNamespace(repo_path=worktree)
    shell_calls = []

    def fake_shell(command, cwd, timeout_seconds=900):
        shell_calls.append(command)
        return {"returncode": 0, "stdout": "", "stderr": "", "timed_out": False}

    engine._run_shell = fake_shell
    engine._run_validation = lambda cwd: {"ok": True, "results": [], "reason": "completed"}
    engine._apply_commit_push_boundary = lambda *a, **k: {
        "status": "pending_operator_confirmation", "allow_review_push": False,
    }

    result = engine._execute_prepared_remediation(
        {
            "status": "retry_prepared",
            "worktree": {"worktree_path": str(worktree)},
            "backend_command": "x",
        },
        {
            "attempts_used": 1,
            "last_action": "retry_pending_push",
            "execution_result": {"status": "retry_pending_push", "changed_files": ["app.py"]},
        },
        dry_run=False,
        allow_review_push=False,
        snapshot={"pr_number": 1, "branch": "qa/fix-1"},
    )
    assert shell_calls  # diverged set -> fresh backend attempt instead of stale reuse
    assert result.get("revalidated") is not True
    assert result["executed"] is True


def test_collect_changed_files_handles_rename_and_spaces(tmp_path):
    worktree = _make_git_worktree(tmp_path)
    engine = _review_engine(_review_repo(tmp_path))
    subprocess.run(["git", "mv", "app.py", "renamed.py"], cwd=str(worktree), check=True)
    (worktree / "sp ace.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(worktree), check=True)

    files = engine._collect_changed_files(worktree)
    assert set(files) == {"renamed.py", "sp ace.py"}


def test_review_push_boundary_refuses_fifo_symlink_without_blocking(tmp_path):
    import os

    fifo = tmp_path / "pipe.fifo"
    os.mkfifo(fifo)
    worktree = _make_git_worktree(tmp_path)
    engine = _review_engine(_review_repo(tmp_path))
    (worktree / "link.fifo").symlink_to(fifo)
    result = engine._apply_commit_push_boundary(
        worktree,
        {"pr_number": 1, "branch": "qa/fix-1"},
        ["link.fifo"],
        allow_review_push=True,
    )
    assert result["status"] == "blocked_by_scope"


def test_review_backend_head_change_rejected(tmp_path):
    worktree = _make_git_worktree(tmp_path)
    engine = _review_engine(_review_repo(tmp_path))
    validation_called = []

    def fake_shell(command, cwd, timeout_seconds=900):
        subprocess.run(
            ["git", "commit", "--allow-empty", "-m", "backend-moved-head"],
            cwd=str(cwd), capture_output=True, check=True,
        )
        return {"returncode": 0, "stdout": "", "stderr": "", "timed_out": False}

    engine._run_shell = fake_shell
    engine._collect_changed_files = lambda cwd: ["app.py"]
    engine._run_validation = lambda cwd: (
        validation_called.append(1) or {"ok": True, "results": [], "reason": "completed"}
    )
    engine._apply_commit_push_boundary = MagicMock()

    result = engine._execute_prepared_remediation(
        {
            "status": "retry_prepared",
            "worktree": {"worktree_path": str(worktree)},
            "backend_command": "x",
        },
        {"attempts_used": 0},
        dry_run=False,
        allow_review_push=True,
        snapshot={"pr_number": 1, "branch": "qa/fix-1"},
    )
    assert result["status"] == "retry_failed"
    assert result["head_changed"] is True
    assert result["validation"]["reason"] == "head-changed-by-backend"
    assert result["push_result"] is None
    engine._apply_commit_push_boundary.assert_not_called()


def test_pending_push_revalidated_without_backend(tmp_path):
    worktree = _make_git_worktree(tmp_path)
    (worktree / "app.py").write_text("print('fixed')\n", encoding="utf-8")
    engine = _review_engine(_review_repo(tmp_path))
    engine.provider = SimpleNamespace(repo_path=worktree)
    shell_calls = []

    def fake_shell(command, cwd, timeout_seconds=900):
        shell_calls.append(command)
        return {"returncode": 0, "stdout": "", "stderr": "", "timed_out": False}

    engine._run_shell = fake_shell
    engine._run_validation = lambda cwd: {"ok": True, "results": [], "reason": "completed"}
    boundary_calls = []

    def fake_boundary(worktree_path, snapshot, changed_files, allow_review_push):
        boundary_calls.append((changed_files, allow_review_push))
        return {
            "status": "pending_operator_confirmation",
            "allow_review_push": allow_review_push,
        }

    engine._apply_commit_push_boundary = fake_boundary

    result = engine._execute_prepared_remediation(
        {
            "status": "retry_prepared",
            "worktree": {"worktree_path": str(worktree)},
            "backend_command": "x",
        },
        {
            "attempts_used": 1,
            "last_action": "retry_pending_push",
            "execution_result": {
                "status": "retry_pending_push",
                "changed_files": ["app.py"],
            },
        },
        dry_run=False,
        allow_review_push=False,
        snapshot={"pr_number": 1, "branch": "qa/fix-1"},
    )
    assert shell_calls == []
    assert result["revalidated"] is True
    assert result["executed"] is False
    assert result["attempts_used"] == 1  # no attempt burned
    assert result["status"] == "retry_pending_push"
    assert boundary_calls == [(["app.py"], False)]


def test_pending_push_falls_back_to_fresh_attempt_when_changes_lost(tmp_path):
    worktree = _make_git_worktree(tmp_path)  # clean worktree: changes gone
    engine = _review_engine(_review_repo(tmp_path))
    engine.provider = SimpleNamespace(repo_path=worktree)
    shell_calls = []

    def fake_shell(command, cwd, timeout_seconds=900):
        shell_calls.append(command)
        return {"returncode": 0, "stdout": "", "stderr": "", "timed_out": False}

    engine._run_shell = fake_shell
    engine._run_validation = lambda cwd: {"ok": True, "results": [], "reason": "completed"}

    result = engine._execute_prepared_remediation(
        {
            "status": "retry_prepared",
            "worktree": {"worktree_path": str(worktree)},
            "backend_command": "x",
        },
        {
            "attempts_used": 1,
            "last_action": "retry_pending_push",
            "execution_result": {
                "status": "retry_pending_push",
                "changed_files": ["app.py"],
            },
        },
        dry_run=False,
        allow_review_push=False,
        snapshot={"pr_number": 1, "branch": "qa/fix-1"},
    )
    assert shell_calls  # fresh backend attempt was made
    assert result["executed"] is True
    assert result["attempts_used"] == 2
    assert result["status"] == "retry_no_changes"


def test_prepare_worktree_preserves_dirty_pending_push(tmp_path, monkeypatch):
    from bluei import review

    dirty_dir = tmp_path / "review-pr-1"
    dirty_dir.mkdir()
    (dirty_dir / "app.py").write_text("pending\n", encoding="utf-8")
    engine = _review_engine(_review_repo(tmp_path))
    engine.provider = SimpleNamespace(repo_path=tmp_path)
    engine._review_worktree_path = lambda pr_number: dirty_dir
    monkeypatch.setattr(review.worktree, "get_worktree_branch", lambda path: "qa-review-pr-1")
    commands = []

    def fake_run_repo_cmd(cmd, cwd=None, check=True):
        commands.append(list(cmd))
        if cmd[:3] == ["git", "status", "--porcelain"]:
            return " M app.py"
        return ""

    engine._run_repo_cmd = fake_run_repo_cmd

    preserved = engine._prepare_worktree(
        {"pr_number": 1, "branch": "qa/fix-1"}, dry_run=False, preserve_dirty=True
    )
    assert preserved["prepared"] is True
    assert preserved.get("preserved_dirty") is True
    assert (dirty_dir / "app.py").read_text() == "pending\n"
    assert not any("worktree" in " ".join(c) and "remove" in " ".join(c) for c in commands)

    recreated = engine._prepare_worktree(
        {"pr_number": 1, "branch": "qa/fix-1"}, dry_run=False, preserve_dirty=False
    )
    assert any("remove" in " ".join(c) for c in commands)
    assert recreated.get("preserved_dirty") is None


# --------------------------------------------------------------------------
# Fail-closed HEAD preconditions (F1/F4) and registered cap propagation (F2)
# --------------------------------------------------------------------------


def test_review_head_unavailable_fails_closed_before_backend(tmp_path):
    """A worktree whose HEAD cannot be resolved refuses remediation up front.

    The head gate must be a precondition: an empty head_before would
    otherwise silently skip the head-change check (fail-open).
    """
    worktree = tmp_path / "not-a-git-dir"
    worktree.mkdir()
    engine = _review_engine(_review_repo(tmp_path))
    shell_calls = []
    engine._run_shell = (
        lambda command, cwd, timeout_seconds=900: shell_calls.append(command)
        or {"returncode": 0, "stdout": "", "stderr": "", "timed_out": False}
    )
    engine._apply_commit_push_boundary = MagicMock()

    result = engine._execute_prepared_remediation(
        {
            "status": "retry_prepared",
            "worktree": {"worktree_path": str(worktree)},
            "backend_command": "x",
        },
        {"attempts_used": 0},
        dry_run=False,
        allow_review_push=True,
        snapshot={"pr_number": 1, "branch": "qa/fix-1"},
    )
    assert result["status"] == "retry_failed"
    assert result["validation"]["reason"] == "head-unavailable"
    assert shell_calls == []  # backend never ran
    engine._apply_commit_push_boundary.assert_not_called()


def test_review_missing_worktree_oserror_fails_closed(tmp_path):
    """A vanished worktree (OSError from git spawn) fails closed, no crash."""
    engine = _review_engine(_review_repo(tmp_path))
    shell_calls = []
    engine._run_shell = (
        lambda command, cwd, timeout_seconds=900: shell_calls.append(command)
        or {"returncode": 0, "stdout": "", "stderr": "", "timed_out": False}
    )

    result = engine._execute_prepared_remediation(
        {
            "status": "retry_prepared",
            "worktree": {"worktree_path": str(tmp_path / "vanished")},
            "backend_command": "x",
        },
        {"attempts_used": 0},
        dry_run=False,
        allow_review_push=True,
        snapshot={"pr_number": 1, "branch": "qa/fix-1"},
    )
    assert result["status"] == "retry_failed"
    assert result["validation"]["reason"] == "head-unavailable"
    assert shell_calls == []


def test_registered_lower_cap_propagates_and_gates(tmp_path, make_finding):
    """Registered limits are the real campaign scope caps — not optional.

    A registered max_files_changed of 1 (lower than the product default 5)
    must reach the executor and reject a two-file candidate.
    """
    from bin.cmd_campaign import _load_campaign_check_source

    registered = SimpleNamespace(
        baseline_checks=[["git", "diff", "--check", "HEAD", "--"]],
        path=str(tmp_path),
        limits={"max_files_changed": 1, "max_loc_diff": 50},
    )
    config_manager = SimpleNamespace(
        load_repo_config=lambda repo: registered if repo == "demo" else None
    )
    checks, source, limits = _load_campaign_check_source(config_manager, "demo")
    assert checks == {"baseline-0": ["git", "diff", "--check", "HEAD", "--"]}
    assert source == Path(str(tmp_path))
    assert limits == {"max_files_changed": 1, "max_loc_diff": 50}

    # The CLI wiring translates the registered limits into executor caps;
    # with cap 1 a two-file candidate is rejected and rolled back.
    worktree = _make_git_worktree(tmp_path)
    (worktree / "second.py").write_text("y = 1\n", encoding="utf-8")
    _commit_all(worktree, message="second file")
    store = CampaignStateManager(tmp_path / "campaigns")
    store.save(_campaign_with_one_finding(make_finding(path="app.py").to_dict()))

    def fix_runner(**kwargs):
        (worktree / "app.py").write_text("print('fixed')\n", encoding="utf-8")
        (worktree / "second.py").write_text("y = 2\n", encoding="utf-8")
        return {"status": "success", "method": "fix_runner"}

    result = CampaignExecutor(
        store,
        fix_runner=fix_runner,
        baseline_checks=checks,
        max_files_changed=int(limits.get("max_files_changed", 5)),
        max_loc_diff=int(limits.get("max_loc_diff", 200)),
    ).run(
        "camp-test-00000001-abcdef12",
        dry_run=False,
        worktree_path=worktree,
        require_clean_worktree=True,
    )
    assert result["status"] == CampaignStatus.paused
    assert result["findings_fixed"] == 0
    assert (worktree / "app.py").read_text() == "print('broken')\n"
    assert (worktree / "second.py").read_text() == "y = 1\n"


def _pytest_cache_campaign(tmp_path, make_finding, monkeypatch, fix_runner):
    from bluei.engine import repair_acceptance

    worktree = _make_git_worktree(tmp_path)
    (worktree / ".gitignore").write_text(".pytest_cache/\n__pycache__/\n", encoding="utf-8")
    (worktree / "test_ok.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    _commit_all(worktree, message="add passing pytest and gitignore")

    monkeypatch.setattr(
        repair_acceptance,
        "verify_fix_closed",
        lambda *args, **kwargs: SimpleNamespace(is_closed=True),
        raising=True,
    )
    store = CampaignStateManager(tmp_path / "campaigns")
    store.save(_campaign_with_one_finding(make_finding(path="app.py").to_dict()))
    result = CampaignExecutor(
        store,
        fix_runner=fix_runner,
        baseline_checks={"baseline-0": [sys.executable, "-m", "pytest", "-q"]},
    ).run(
        "camp-test-00000001-abcdef12",
        dry_run=False,
        worktree_path=worktree,
        require_clean_worktree=True,
    )
    return worktree, store, result


def test_pytest_cache_does_not_pause_pre_baseline(tmp_path, make_finding, monkeypatch):
    def fix_runner(**kwargs):
        Path(kwargs["worktree_path"], "app.py").write_text("print('fixed')\n", encoding="utf-8")
        return {"status": "success", "method": "fix_runner"}

    worktree, _store, result = _pytest_cache_campaign(
        tmp_path, make_finding, monkeypatch, fix_runner
    )
    assert result["status"] == CampaignStatus.completed
    assert result["findings_fixed"] == 1
    assert not (worktree / ".pytest_cache").exists()
    assert not (worktree / "__pycache__").exists()


def test_pytest_cache_does_not_block_patch_retention(tmp_path, make_finding, monkeypatch):
    def fix_runner(**kwargs):
        Path(kwargs["worktree_path"], "app.py").write_text("print('fixed')\n", encoding="utf-8")
        return {"status": "success", "method": "fix_runner"}

    _worktree, store, result = _pytest_cache_campaign(
        tmp_path, make_finding, monkeypatch, fix_runner
    )
    assert result["status"] == CampaignStatus.completed
    patches = list(
        (tmp_path / "campaigns" / "camp-test-00000001-abcdef12" / "patches").glob(
            "campaign-fix-*.patch"
        )
    )
    assert len(patches) == 1
    patch_text = patches[0].read_text(encoding="utf-8")
    assert "print('fixed')" in patch_text and ".pytest_cache" not in patch_text
    assert store.load("camp-test-00000001-abcdef12").findings_fixed == 1


def test_untracked_module_still_pauses_with_pytest_cache_guard(
    tmp_path, make_finding, monkeypatch
):
    def fix_runner(**kwargs):
        cwd = Path(kwargs["worktree_path"])
        (cwd / "app.py").write_text("print('fixed')\n", encoding="utf-8")
        (cwd / "new_module.py").write_text("answer = 42\n", encoding="utf-8")
        return {"status": "success", "method": "fix_runner"}

    worktree, _store, result = _pytest_cache_campaign(
        tmp_path, make_finding, monkeypatch, fix_runner
    )
    assert result["status"] == CampaignStatus.paused
    assert result["findings_fixed"] == 0
    assert (worktree / "app.py").read_text(encoding="utf-8") == "print('broken')\n"
    assert not (worktree / "new_module.py").exists()
    assert not list(
        (tmp_path / "campaigns" / "camp-test-00000001-abcdef12" / "patches").glob("*.patch")
    )


def test_validator_cache_dir_handles_unresolvable_home(tmp_path, monkeypatch):
    from bluei.engine import validation

    fake_tmp = tmp_path / "temp"
    work = fake_tmp / "work"
    inside_tmp = work / "tmp"
    inside_tmp.mkdir(parents=True)
    monkeypatch.setattr(validation, "_VALIDATOR_CACHE_DIRS", {}, raising=False)
    monkeypatch.setattr(validation.tempfile, "gettempdir", lambda: str(inside_tmp))

    home_calls = []

    def _no_home():
        home_calls.append(1)
        raise RuntimeError("Could not determine home directory.")

    with monkeypatch.context() as m:
        m.setattr(Path, "home", staticmethod(_no_home))
        d = validation._validator_cache_dir(work)
        d_again = validation._validator_cache_dir(work)
    assert home_calls == [1]  # home branch actually exercised, then cached
    assert d == d_again
    assert d.resolve().is_relative_to(fake_tmp.resolve())
    assert not d.resolve().is_relative_to(work.resolve())


@pytest.mark.parametrize("limits", [{"max_files_changed": None}, {"max_loc_diff": "abc"}])
def test_review_push_boundary_refuses_malformed_limits_closed(tmp_path, limits):
    worktree = _make_git_worktree(tmp_path)
    (worktree / "app.py").write_text("print('fixed')\n", encoding="utf-8")
    engine = _review_engine(_review_repo(tmp_path))
    engine.repo.config.limits = limits
    result = engine._apply_commit_push_boundary(
        worktree,
        {"pr_number": 1, "branch": "qa/fix-1"},
        ["app.py"],
        allow_review_push=True,
    )
    assert result["status"] == "blocked_by_scope"

def test_validator_cache_dir_outside_each_worktree(tmp_path, monkeypatch):
    from bluei.engine import validation

    fake_tmp = tmp_path / "fake-tmp"
    fake_tmp.mkdir()
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(validation, "_VALIDATOR_CACHE_DIRS", {}, raising=False)
    monkeypatch.setattr(validation.tempfile, "gettempdir", lambda: str(fake_tmp))
    monkeypatch.setenv("HOME", str(fake_home))

    first = tmp_path / "wt1"
    first.mkdir()
    d1 = validation._validator_cache_dir(first)
    assert d1.is_dir() and not d1.resolve().is_relative_to(first.resolve())
    assert validation._validator_cache_dir(first) == d1

    containing = d1.parent
    d2 = validation._validator_cache_dir(containing)
    assert d2.resolve() != d1.resolve()
    assert not d2.resolve().is_relative_to(containing.resolve())
    # Replacement dir must be cached for reuse, not re-created per call.
    assert validation._validator_cache_dir(containing) == d2


def test_validator_cache_dir_outside_when_both_temp_and_home_inside(tmp_path, monkeypatch):
    from bluei.engine import validation

    wt = tmp_path / "wt-root"
    (wt / "tmp").mkdir(parents=True)
    (wt / "home").mkdir()
    monkeypatch.setattr(validation, "_VALIDATOR_CACHE_DIRS", {}, raising=False)
    monkeypatch.setattr(validation.tempfile, "gettempdir", lambda: str(wt / "tmp"))
    monkeypatch.setenv("HOME", str(wt / "home"))

    d = validation._validator_cache_dir(wt)
    assert d.is_dir() and not d.resolve().is_relative_to(wt.resolve())
    assert validation._validator_cache_dir(wt) == d


def test_validator_cache_uses_home_candidate_outside_worktree(tmp_path, monkeypatch):
    from bluei.engine import validation

    wt = tmp_path / "wt-root"
    (wt / "tmp").mkdir(parents=True)
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(validation, "_VALIDATOR_CACHE_DIRS", {}, raising=False)
    monkeypatch.setenv("TMPDIR", str(wt / "tmp"))
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setattr(validation.tempfile, "tempdir", None)

    d = validation._validator_cache_dir(wt)
    assert d.is_dir()
    assert d.resolve().is_relative_to((fake_home / ".cache").resolve())
    assert not d.resolve().is_relative_to(wt.resolve())
    assert validation._validator_cache_dir(wt) == d


def test_validator_cache_fallback_creation_errors_fail_closed(tmp_path, monkeypatch):
    """A RuntimeError from the last-resort mkdtemp (e.g. a symlink loop in
    TMPDIR) surfaces as an OSError and leaves nothing behind."""
    import tempfile as _tempfile

    from bluei.engine import validation

    validation._VALIDATOR_CACHE_DIRS.clear()
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmp"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(_tempfile, "tempdir", None)

    def _loop(*args, **kwargs):
        raise RuntimeError("symlink loop")

    monkeypatch.setattr(_tempfile, "mkdtemp", _loop)
    wt = tmp_path / "wt"
    wt.mkdir()
    with pytest.raises(OSError, match="validator cache directory unavailable"):
        validation._validator_cache_dir(wt)
    assert not list(tmp_path.rglob("bluei-validator-cache-*"))
    assert validation._VALIDATOR_CACHE_DIRS == {}


def test_validator_cache_unresolvable_worktree_fails_closed(tmp_path, monkeypatch):
    """A worktree path that cannot be resolved (symlink loop) is an OSError, so
    run_named_checks reports the checks unavailable instead of crashing."""
    import pathlib

    from bluei.engine import validation

    validation._VALIDATOR_CACHE_DIRS.clear()
    loop_a = tmp_path / "loop-a"
    loop_a.mkdir()
    # Python 3.11/3.12 raise RuntimeError from resolve() on a symlink loop and
    # 3.13 does not; simulate the raising resolve so the guard is tested the
    # same way on every supported version.
    real_resolve = pathlib.Path.resolve

    def looped_resolve(self, *args, **kwargs):
        if self == loop_a:
            raise RuntimeError("Symlink loop")
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "resolve", looped_resolve)
    with pytest.raises(OSError, match="cannot be resolved"):
        validation._validator_cache_dir(loop_a)
    results = validation.run_named_checks(
        loop_a, {"tests": ["python3", "-c", "pass"]}, tmp_path / "run.log", "validate"
    )
    assert results["tests"]["available"] is False
    assert results["tests"]["unavailable_reason"] == "validator-cache-unavailable"


def test_validator_cache_fallback_inside_worktree_fails_closed(tmp_path, monkeypatch):
    from bluei.engine import validation

    wt = tmp_path / "wt-root"
    (wt / "tmp").mkdir(parents=True)
    (wt / "home").mkdir()
    monkeypatch.setattr(validation, "_VALIDATOR_CACHE_DIRS", {}, raising=False)
    monkeypatch.setenv("TMPDIR", str(wt / "tmp"))
    monkeypatch.setenv("HOME", str(wt / "home"))
    monkeypatch.setattr(validation.tempfile, "tempdir", None)
    real_mkdtemp = validation.tempfile.mkdtemp

    def _deny_parent(prefix=None, dir=None, **kwargs):
        if dir is not None and Path(dir).resolve() == wt.parent.resolve():
            raise OSError("parent candidate unavailable")
        return real_mkdtemp(prefix=prefix, dir=dir, **kwargs)

    monkeypatch.setattr(validation.tempfile, "mkdtemp", _deny_parent)

    with pytest.raises(OSError, match="inside worktree"):
        validation._validator_cache_dir(wt)
    assert not list(wt.rglob("bluei-validator-cache-*"))

    log = tmp_path / "log.txt"
    marker = tmp_path / "smoke-ran.txt"
    results = validation.run_named_checks(
        wt,
        {"smoke": ["python3", "-c", f"open({str(marker)!r}, 'w').write('ran')"]},
        log,
        "baseline",
    )
    assert results["smoke"]["available"] is False
    assert results["smoke"]["unavailable_reason"] == "validator-cache-unavailable"
    assert results["smoke"]["rc"] == validation.RC_UNAVAILABLE
    assert not marker.exists()
    assert not list(wt.rglob("bluei-validator-cache-*"))
    assert "unavailable_reason=validator-cache-unavailable" in log.read_text()
    assert validation._VALIDATOR_CACHE_DIRS == {}


def test_per_finding_scope_caps_measure_incremental_diff(
    tmp_path, make_finding, monkeypatch
):
    from bluei.engine import repair_acceptance

    worktree = _make_git_worktree(tmp_path)
    monkeypatch.setattr(
        repair_acceptance,
        "verify_fix_closed",
        lambda *args, **kwargs: SimpleNamespace(is_closed=True),
        raising=True,
    )
    campaign = Campaign(
        campaign_id="camp-test-00000001-abcdef12",
        repo="r",
        title="t",
        description="d",
        strategy="rule_based",
        target_rules=[],
        target_paths=[],
        target_findings=["f1", "f2"],
        finding_snapshots={
            "f1": make_finding(path="app.py", finding_id="f1").to_dict(),
            "f2": make_finding(path="extra.py", finding_id="f2").to_dict(),
        },
        phases=[
            CampaignPhase(
                phase_id="phase-0", index=0, title="t", finding_ids=["f1", "f2"]
            )
        ],
        dependency_graph={},
    )
    store = CampaignStateManager(tmp_path / "campaigns")
    store.save(campaign)

    targets = {"f1": "app.py", "f2": "extra.py"}

    def fix_runner(**kwargs):
        rel = targets[kwargs["finding_id"]]
        cwd = Path(kwargs["worktree_path"])
        (cwd / rel).write_text(f"fixed {rel}\n", encoding="utf-8")
        return {"status": "success", "method": "fix_runner"}

    # Each finding edits one file; the per-fix cap is 1 file. Cumulative phase
    # measurement would wrongly reject finding 2 (and roll back finding 1).
    result = CampaignExecutor(
        store,
        fix_runner=fix_runner,
        baseline_checks={"baseline-0": PASSING_CHECK},
        max_files_changed=1,
        max_loc_diff=50,
    ).run(
        "camp-test-00000001-abcdef12",
        dry_run=False,
        worktree_path=worktree,
        require_clean_worktree=True,
    )
    assert result["status"] == CampaignStatus.completed
    assert result["findings_fixed"] == 2
    assert (worktree / "app.py").read_text(encoding="utf-8") == "fixed app.py\n"
    assert (worktree / "extra.py").read_text(encoding="utf-8") == "fixed extra.py\n"
