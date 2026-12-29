"""Selected single-finding repair: fail-closed gating in the PR cycle.

Regression tests for repairing exactly one freshly discovered Python finding
with a single model attempt: candidate restriction before unrelated issue
mutations, duplicate/missing/ineligible fail-closed, cascade and governor
skips, accurate invocation counting, scoped final verification, no-learning
freeze, and retention of the local patch artifact.
"""

import hashlib
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest

from bluei.engine.commands.context import RunContext
from bluei.engine.commands.pr_cycle import _WorktreeSetup, run_pr_cycle_phase
from bluei.engine.models import Finding
from bluei.engine.retained_patches import checks_digest

SELECTED_ID = "py-f821-0001"

# Stage1 qualification boundary: run_named_checks results must carry
# runtime-available executed evidence and PER_REPO must configure an explicit
# check before any model attempt is allowed.
BASELINE_CMD = [sys.executable, "-c", "pass"]


def _strict_check_result(cmd=BASELINE_CMD, rc=0, output=""):
    """A run_named_checks-shaped record: executed, available, with a stable
    fingerprint so an executed failure counts as an unchanged baseline failure."""
    return {
        "rc": rc,
        "available": True,
        "unavailable_reason": None,
        "cmd": list(cmd),
        "output": output,
        "fingerprint": hashlib.sha256(output.encode()).hexdigest() if rc != 0 else "",
    }


def _git_worktree(tmp_path, name="wt"):
    """Real git repo standing in for the repair worktree.

    Stage1 runs a real ``git rev-parse HEAD`` before dispatch and again after
    the fix, so a fake no-git worktree path would raise. run_named_checks is
    strictly mocked (the worktree shape is not under test here), but the head
    guard and dirty-source checks execute against this repository for real.
    """
    wt = tmp_path / name
    (wt / "src").mkdir(parents=True)
    (wt / "src" / "billing.py").write_text(
        "def total(price, qty):\n    totl_price = price * qty\n    return totl_price\n"
    )
    for git_args in (
        ["git", "init", "-q"],
        ["git", "config", "user.email", "test@bluei.dev"],
        ["git", "config", "user.name", "Test"],
        ["git", "add", "."],
        ["git", "commit", "-qm", "fixture"],
    ):
        subprocess.run(git_args, cwd=str(wt), check=True, capture_output=True)
    return wt


def _fake_git_output(command, **kwargs):
    if command[1] == "diff":
        kwargs["stdout"].write(b"diff --git a/src/billing.py b/src/billing.py\n")
    # Honor text=True like the real subprocess: callers strip/compare stdout as str,
    # and a rev-parse of HEAD yields a commit id, not an empty string.
    stdout = ""
    if kwargs.get("text"):
        if command[:2] == ["git", "rev-parse"] and command[-1] == "HEAD":
            stdout = "0" * 40
        return SimpleNamespace(returncode=0, stdout=stdout)
    return SimpleNamespace(returncode=0, stdout=b"")


def _fresh_finding(**overrides):
    defaults = dict(
        finding_id=SELECTED_ID,
        repo="acme/widget",
        path="src/billing.py",
        line=7,
        rule="ruff-F821",
        snippet="totl_price = price * qty",
        confidence=0.9,
        quick_win=False,
        safe_to_autofix=False,
        fix_attempts=0,
    )
    defaults.update(overrides)
    return Finding(**defaults)


def _selected_args(tmp_path, **overrides):
    """Mirror the parser-forced namespace for a selected model-lane run."""
    defaults = dict(
        repo_path=str(tmp_path),
        run_phase="orchestrated",
        discovery_scope="python",
        finding_id=SELECTED_ID,
        no_learning=True,
        fix_engine="claude",
        live_github_actions=False,
        dry_run=False,
        allow_main_commit=False,
        force_push=False,
        max_prs_per_run=1,
        max_issues_per_run=1,
        max_fix_attempts_per_issue=1,
        open_prs_cap=5,
        issue_confidence_threshold=0.5,
        batch_pr_enabled=False,
        deterministic_only=False,
        max_files_changed=5,
        max_loc_diff=200,
        allow_unchanged_baseline_failures=True,
        claude_cmd_template="fake-model {prompt_file}",
        pattern_store_path=None,
        batch_state_file=str(tmp_path / "batches.jsonl"),
        workspace=str(tmp_path),
    )
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _issue(finding_id=SELECTED_ID, **overrides):
    defaults = dict(
        issue_id=f"issue-{finding_id}",
        finding_id=finding_id,
        status="open",
        rule="ruff-F821",
        path="src/billing.py",
        # Stale on purpose: the repair must use the fresh finding's line.
        line=99,
        snippet="totl_price = price * qty",
        confidence=0.9,
        quick_win=False,
        safe_to_autofix=False,
    )
    defaults.update(overrides)
    return defaults


def _ctx(tmp_path, args, issues, eligible=None):
    import subprocess
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    fresh = [] if eligible is None else eligible
    return RunContext(
        args=args,
        repo_path=tmp_path / "repo",
        state_file=tmp_path / "state" / "run.json",
        issues_file=tmp_path / "state" / "issues.json",
        findings_file=tmp_path / "findings.jsonl",
        log_file=tmp_path / "run.log",
        worktree_root=tmp_path / "worktrees",
        gh_repo_slug="acme/widget",
        state={},
        issues_data={"issues": issues},
        eligible_findings=fresh,
        findings=fresh,
        detector_outcomes={"plugin:plugin-python": {"status": "ran", "count": len(fresh)}},
        PER_REPO_BASELINE_CHECKS={},
        cost_tracker=MagicMock(exceeded_limit=Mock(return_value=False)),
        pattern_store=None,
        # Direct-API callers may arrive unpaused; the cycle must force it.
        learning_mode="active",
        safety_config={"mode": "observe"},
    )


class TestSelectedFailClosed:
    def test_missing_fresh_finding_fails_closed(self, tmp_path):
        unrelated = _issue(finding_id="other-1", issue_id="i-other")
        ctx = _ctx(tmp_path, _selected_args(tmp_path), [unrelated])
        with patch("bluei.engine.commands.pr_cycle.get_branch", return_value="x"), patch(
            "bluei.engine.commands.pr_cycle.apply_claude_fix"
        ) as fix:
            result = run_pr_cycle_phase(ctx)
        assert "not a single fresh eligible" in result["selected_error"]
        assert result["selected_error"] in result["blocked_reasons"]
        assert result["fix_attempts"] == 0
        assert result["fixes_verified"] == 0
        fix.assert_not_called()
        assert unrelated["status"] == "open"

    @pytest.mark.parametrize("status", ["failed", "unavailable", "skipped"])
    def test_incomplete_selected_producer_leaves_all_issues_untouched(self, tmp_path, status):
        issues = [_issue(), _issue(finding_id="other-1", rule="not-model-fixable")]
        before = [dict(issue) for issue in issues]
        ctx = _ctx(tmp_path, _selected_args(tmp_path), issues, eligible=[_fresh_finding()])
        ctx.detector_outcomes = {"plugin:plugin-python": {"status": status}}
        with patch("bluei.engine.commands.pr_cycle.apply_claude_fix") as fix, patch(
            "bluei.engine.commands.pr_cycle.create_worktree", side_effect=AssertionError("repair boundary reached")
        ):
            result = run_pr_cycle_phase(ctx)
        assert "not a single fresh eligible" in result["selected_error"] and result["fix_attempts"] == 0
        assert issues == before
        fix.assert_not_called()

    def test_suppressed_finding_does_not_fall_back_to_raw_discovery(self, tmp_path):
        issues = [_issue()]
        ctx = _ctx(tmp_path, _selected_args(tmp_path), issues)
        ctx.findings = [_fresh_finding()]
        with patch("bluei.engine.commands.pr_cycle.apply_claude_fix") as fix, patch(
            "bluei.engine.commands.pr_cycle.create_worktree", side_effect=AssertionError("repair boundary reached")
        ):
            result = run_pr_cycle_phase(ctx)
        assert "not a single fresh eligible" in result["selected_error"] and issues[0]["status"] == "open"
        fix.assert_not_called()

    @pytest.mark.parametrize("fresh_fields", [{"confidence": 0.1}, {"rule": "ruff-F999"}])
    def test_non_dry_selection_validates_fresh_not_stale_issue(self, tmp_path, fresh_fields):
        import copy
        issue = _issue()
        before = copy.deepcopy(issue)
        ctx = _ctx(tmp_path, _selected_args(tmp_path), [issue], eligible=[_fresh_finding(**fresh_fields)])
        with patch("bluei.engine.commands.pr_cycle.apply_claude_fix") as model, patch(
            "bluei.engine.commands.pr_cycle.create_worktree", side_effect=AssertionError("repair boundary reached")
        ):
            result = run_pr_cycle_phase(ctx)
        assert result["selected_error"] and ctx.issues_data["issues"] == [before]
        assert result["fix_attempts"] == 0
        model.assert_not_called()

    @pytest.mark.parametrize("error", [OSError("git unavailable"), __import__("subprocess").TimeoutExpired("git", 30)])
    def test_unavailable_source_status_is_recorded_fail_closed(self, tmp_path, error):
        ctx = _ctx(tmp_path, _selected_args(tmp_path), [_issue()], eligible=[_fresh_finding()])
        with patch("bluei.engine.commands.pr_cycle.subprocess.run", side_effect=error), patch(
            "bluei.engine.commands.pr_cycle.apply_claude_fix"
        ) as model:
            result = run_pr_cycle_phase(ctx)
        assert "not a single fresh eligible" in result["selected_error"]
        assert result["fix_attempts"] == 0
        model.assert_not_called()

    def test_duplicate_issue_records_fail_closed_untouched(self, tmp_path):
        dupes = [_issue(), _issue(issue_id="i-dup-2")]
        ctx = _ctx(tmp_path, _selected_args(tmp_path), dupes, eligible=[_fresh_finding()])
        with patch("bluei.engine.commands.pr_cycle.get_branch", return_value="x"), patch(
            "bluei.engine.commands.pr_cycle.apply_claude_fix"
        ) as fix:
            result = run_pr_cycle_phase(ctx)
        assert "exactly one issue" in result["selected_error"]
        assert result["fix_attempts"] == 0
        fix.assert_not_called()
        assert all(issue["status"] == "open" for issue in dupes)

    def test_selected_dry_run_can_validate_without_creating_an_issue(self, tmp_path):
        ctx = _ctx(tmp_path, _selected_args(tmp_path, dry_run=True), [], eligible=[_fresh_finding()])
        with patch("bluei.engine.commands.pr_cycle.apply_claude_fix") as model:
            result = run_pr_cycle_phase(ctx)
        assert not result["selected_error"] and result["fix_attempts"] == 0
        assert result["issues_data"] == {"issues": []}
        model.assert_not_called()

    def test_selected_dry_run_does_not_invoke_model_or_create_worktree(self, tmp_path):
        issue = _issue()
        before = dict(issue)
        ctx = _ctx(tmp_path, _selected_args(tmp_path, dry_run=True), [issue], eligible=[_fresh_finding()])
        with patch("bluei.engine.commands.pr_cycle.apply_claude_fix") as fix, patch(
            "bluei.engine.commands.pr_cycle.create_worktree"
        ) as worktree:
            result = run_pr_cycle_phase(ctx)
        assert not result["selected_error"] and result["fix_attempts"] == 0
        fix.assert_not_called()
        worktree.assert_not_called()
        assert issue == before

    def test_non_model_engine_direct_api_fails_closed(self, tmp_path):
        issues = [_issue()]
        ctx = _ctx(
            tmp_path,
            _selected_args(tmp_path, fix_engine="deterministic"),
            issues,
            eligible=[_fresh_finding()],
        )
        with patch("bluei.engine.commands.pr_cycle.get_branch", return_value="x"), patch(
            "bluei.engine.commands.pr_cycle.apply_claude_fix"
        ) as fix:
            result = run_pr_cycle_phase(ctx)
        assert "not a single fresh eligible" in result["selected_error"]
        fix.assert_not_called()
        assert issues[0]["status"] == "open"

    def test_non_llm_fixable_rule_fails_closed(self, tmp_path):
        issues = [_issue(rule="ruff-F999")]
        ctx = _ctx(
            tmp_path,
            _selected_args(tmp_path),
            issues,
            eligible=[_fresh_finding(rule="ruff-F999")],
        )
        with patch("bluei.engine.commands.pr_cycle.get_branch", return_value="x"), patch(
            "bluei.engine.commands.pr_cycle.apply_claude_fix"
        ) as fix, patch(
            "bluei.engine.commands.pr_cycle._get_llm_fixable_rules",
            return_value={},
        ):
            result = run_pr_cycle_phase(ctx)
        assert "not eligible" in result["selected_error"]
        assert result["fix_attempts"] == 0
        fix.assert_not_called()

    def test_unconfigured_baseline_refuses_before_model(self, tmp_path):
        """Stage1 fail-closed: with no PER_REPO checks configured the run must
        refuse before any model invocation — an empty check set never
        qualifies autonomous repair (run_validation_gate passed&qualified)."""
        issues = [_issue()]
        ctx = _ctx(tmp_path, _selected_args(tmp_path), issues, eligible=[_fresh_finding()])
        wt = _git_worktree(tmp_path)
        with patch("bluei.engine.commands.pr_cycle.get_branch", return_value="x"), patch(
            "bluei.engine.commands.pr_cycle._setup_worktree",
            return_value=_WorktreeSetup(worktree_path=wt, worktree_branch="fix/f001"),
        ), patch(
            "bluei.engine.commands.pr_cycle.apply_claude_fix"
        ) as fix, patch(
            "bluei.engine.commands.pr_cycle.remove_worktree"
        ), patch(
            "bluei.engine.lifecycle.apply_claude_fix",
            side_effect=AssertionError("internal model fallback reached"),
        ):
            result = run_pr_cycle_phase(ctx)
        fix.assert_not_called()
        assert result["claude_invocations"] == 0
        assert result["fix_attempts"] == 1
        assert result["fixes_verified"] == 0
        assert result["fixes_failed_verification"] == 1
        assert any(
            "unqualified: no checks configured" in reason
            for reason in result["blocked_reasons"]
        )
        # Honest public failure: no attempt was made, so the message must not
        # claim a model attempt — it reports no model was invoked.
        assert "did not produce an accepted patch; no model invoked" in result["selected_error"]
        assert "failed its single model attempt" not in result["selected_error"]
        assert result["selected_error"] in result["blocked_reasons"]

    @pytest.mark.parametrize("baseline_shape", ["passing", "stable-failure+control"])
    @pytest.mark.parametrize("engine", ["claude", "opencode"])
    def test_failed_model_attempt_is_public_failure(self, tmp_path, engine, baseline_shape):
        issues = [_issue()]
        ctx = _ctx(
            tmp_path,
            _selected_args(tmp_path, fix_engine=engine),
            issues,
            eligible=[_fresh_finding()],
        )
        baseline_checks = {"baseline": list(BASELINE_CMD)}
        baseline_results = {"baseline": _strict_check_result()}
        if baseline_shape == "stable-failure+control":
            # An executed failure is tolerated only alongside a passing
            # control: a second configured check exits 3 with a stable
            # fingerprint from baseline to post-fix. The all-failing shape
            # is deliberately absent — it never qualifies Stage1.
            baseline_checks["flaky"] = [sys.executable, "-c", "import sys; sys.exit(3)"]
            baseline_results["flaky"] = _strict_check_result(
                cmd=baseline_checks["flaky"], rc=3, output="boom\n"
            )
        ctx.PER_REPO_BASELINE_CHECKS = baseline_checks
        wt = _git_worktree(tmp_path)
        with patch("bluei.engine.commands.pr_cycle.get_branch", return_value="x"), patch(
            "bluei.engine.commands.pr_cycle._setup_worktree",
            return_value=_WorktreeSetup(worktree_path=wt, worktree_branch="fix/f001"),
        ), patch(
            "bluei.engine.commands.pr_cycle.apply_claude_fix",
            return_value=(1, "model exploded", "prompt.txt"),
        ) as fix, patch(
            "bluei.engine.commands.pr_cycle.remove_worktree"
        ), patch(
            "bluei.engine.commands.pr_cycle.run_named_checks", return_value=baseline_results
        ) as checks, patch(
            "bluei.engine.lifecycle.apply_claude_fix",
            side_effect=AssertionError("internal model fallback reached"),
        ):
            result = run_pr_cycle_phase(ctx)
        assert fix.call_count == 1
        assert fix.call_args.args[0].baseline_checks == {}
        assert fix.call_args.args[0].baseline_statuses == [record["rc"] for record in baseline_results.values()]
        assert fix.call_args.args[0].allow_unchanged_baseline_failures is True
        assert all(call.kwargs["checks"] is baseline_checks for call in checks.call_args_list)
        assert result["claude_invocations"] == 1
        assert result["fix_attempts"] == 1
        assert result["fixes_failed_verification"] == 1
        assert result["fixes_verified"] == 0
        assert result["created_prs"] == 0
        assert "failed its single model attempt" in result["selected_error"]
        assert result["selected_error"] in result["blocked_reasons"]


class TestSelectedSingleModelAttempt:
    def _run_success(
        self, tmp_path, engine="claude", finding=None, issue=None,
        detector_key="plugin:plugin-python",
    ):
        finding = _fresh_finding() if finding is None else finding
        issue = _issue() if issue is None else issue
        issues = [issue, _issue(finding_id="other-9", issue_id="i-unrel")]
        ctx = _ctx(
            tmp_path,
            _selected_args(tmp_path, fix_engine=engine),
            issues,
            eligible=[finding],
        )
        ctx.detector_outcomes = {detector_key: {"status": "ran", "count": 1}}
        # Explicit PER_REPO check with strict runtime-available results; the
        # real run_validation_gate then qualifies (passed AND qualified). The
        # gate itself is NOT mocked — faking past the Stage1 boundary is what
        # these regressions guard against.
        ctx.PER_REPO_BASELINE_CHECKS = {"baseline": list(BASELINE_CMD)}
        run_checks_result = {"baseline": _strict_check_result()}
        patches = [
            patch("bluei.engine.commands.pr_cycle.get_branch", return_value="feature"),
            patch(
                "bluei.engine.commands.pr_cycle.apply_claude_fix",
                return_value=(0, "fixed", "prompt.txt"),
            ),
            patch(
                "bluei.engine.commands.pr_cycle.create_worktree",
                return_value=SimpleNamespace(success=True),
            ),
            patch("bluei.engine.commands.pr_cycle.hydrate_worktree"),
            patch("bluei.engine.commands.pr_cycle.remove_worktree"),
            patch(
                "bluei.engine.commands.pr_cycle.run_named_checks",
                return_value=run_checks_result,
            ),
            patch(
                "bluei.engine.commands.pr_cycle.diff_stats",
                return_value=(1, 4),
            ),
            patch(
                "bluei.engine.commands.pr_cycle.verify_fix_closed",
                return_value=SimpleNamespace(is_closed=True),
            ),
            patch(
                "bluei.engine.commands.pr_cycle.load_authoritative_guidelines",
                return_value=None,
            ),
            patch(
                "bluei.engine.commands.pr_cycle.load_repo_taste", return_value=None
            ),
            patch(
                "bluei.engine.commands.pr_cycle.subprocess.run",
                side_effect=_fake_git_output,
            ),
            patch(
                "bluei.engine.model_governor.resolve_governed_model",
                new=MagicMock(),
            ),
            patch("bluei.engine.lifecycle.apply_cascade_fix", new=MagicMock()),
            patch("bluei.engine.sprt.run_sprt_check", new=MagicMock()),
        ]
        mocks = [p.start() for p in patches]
        try:
            result = run_pr_cycle_phase(ctx)
        finally:
            for p in patches:
                p.stop()
        fix = mocks[1]
        verify = mocks[7]
        sub_run = mocks[10]
        governor, cascade, sprt = mocks[11], mocks[12], mocks[13]
        return ctx, result, issues, fix, verify, sub_run, governor, cascade, sprt

    def test_selected_f821_single_model_attempt(self, tmp_path):
        (
            ctx,
            result,
            issues,
            fix,
            verify,
            sub_run,
            governor,
            cascade,
            sprt,
        ) = self._run_success(tmp_path)

        # One actual model call, no cascade, no governor, no SPRT (paused).
        assert fix.call_count == 1
        cascade.assert_not_called()
        governor.assert_not_called()
        sprt.assert_not_called()
        assert ctx.learning_mode == "paused"

        req = fix.call_args[0][0]
        # The fresh finding drives the attempt, not the stale issue copy.
        assert req.finding.line == 7
        assert req.finding.finding_id == SELECTED_ID
        # Operator template verbatim; no lesson reads/writes under no-learning.
        assert req.claude_cmd_template == "fake-model {prompt_file}"
        assert req.lessons_file is None
        # The F821 prompt hint from llm_fixable_rules.yaml reaches the model.
        assert "F821" in (req.extra_prompt or "")

        # Scoped final verification threads the discovery scope through.
        assert verify.call_count == 1
        assert verify.call_args.kwargs.get("discovery_scope") == "python"

        # No-live: nothing published, but the repair is verified and the diff
        # artifact is retained before the worktree cleanup.
        assert result["selected_error"] == ""
        assert result["created_prs"] == 0
        assert result["fixes_verified"] == 1
        assert result["claude_invocations"] == 1
        patch_path = Path(issues[0]["selected_fix_patch"])
        assert patch_path.exists()
        assert patch_path.read_bytes().startswith(b"diff --git")
        assert issues[0]["selected_fix_patch"] == str(patch_path)
        assert issues[0]["status"] == "open"
        # Retention records what a later apply needs to verify the exact bytes.
        provenance = issues[0]["fix_patch_provenance"]
        assert provenance["prefix"] == "selected-fix"
        assert provenance["finding_ids"] == [SELECTED_ID]
        assert isinstance(provenance["base"], str) and provenance["base"]
        assert provenance["patch_sha256"] == hashlib.sha256(patch_path.read_bytes()).hexdigest()
        assert provenance["checks_sha256"] == checks_digest({"baseline": list(BASELINE_CMD)})
        # The lane's validation policy is replayed by a later apply.
        assert provenance["discovery_scope"] == "python"
        assert provenance["allow_unchanged_baseline_failures"] is True
        assert any(call.args[0] == ["git", "diff", "--no-ext-diff", "--no-textconv", "--binary", "HEAD"]
                   for call in sub_run.call_args_list)
        assert str(sub_run.call_args.kwargs["cwd"]).startswith(str(ctx.worktree_root))

        # Only the selected issue was touched; the unrelated one is intact.
        assert issues[1]["status"] == "open"
        assert "selected_fix_patch" not in issues[1]

    def test_patch_artifacts_do_not_overwrite_previous_attempt(self, tmp_path):
        first = self._run_success(tmp_path)
        first_path = Path(first[2][0]["selected_fix_patch"])
        original = first_path.read_bytes()
        second = self._run_success(tmp_path)
        second_path = Path(second[2][0]["selected_fix_patch"])
        assert first_path != second_path and second_path.exists()
        assert first_path.read_bytes() == original
        assert second[1]["fixes_verified"] == 1

    def test_selected_opencode_entrypoint_reaches_model_lane(self, tmp_path):
        ctx, result, issues, fix, *_ = self._run_success(tmp_path, engine="opencode")
        assert fix.call_count == 1
        assert result["selected_error"] == ""
        assert result["claude_invocations"] == 1
        assert result["fixes_verified"] == 1


# ── PR13 review: preview must validate selection eligibility ──


@pytest.mark.parametrize("issue_updates", [
    {"github": {"pr_number": 17}},
    {"github": "invalid persisted metadata"},
    {"history": [{"event": "open"}, {"event": "fix_failed_verification"}]},
])
def test_selected_dry_run_existing_links_or_attempts_reject_without_mutation(tmp_path, issue_updates):
    import copy
    issue = _issue(**issue_updates)
    before = copy.deepcopy(issue)
    ctx = _ctx(tmp_path, _selected_args(tmp_path, dry_run=True), [issue], eligible=[_fresh_finding()])
    with patch("bluei.engine.commands.pr_cycle.apply_claude_fix") as model, patch(
        "bluei.engine.commands.pr_cycle.create_worktree"
    ) as worktree:
        result = run_pr_cycle_phase(ctx)
    assert result["selected_error"] and issue == before
    assert result["fix_attempts"] == 0
    model.assert_not_called()
    worktree.assert_not_called()


def test_selected_dry_run_existing_issue_below_confidence_rejects(tmp_path):
    issue = _issue()
    before = dict(issue)
    ctx = _ctx(
        tmp_path,
        _selected_args(tmp_path, dry_run=True),
        [issue],
        eligible=[_fresh_finding(confidence=0.4)],
    )
    with patch("bluei.engine.commands.pr_cycle.apply_claude_fix") as fix, patch(
        "bluei.engine.commands.pr_cycle.create_worktree"
    ) as worktree:
        result = run_pr_cycle_phase(ctx)
    assert result["selected_error"] and "confidence" in result["selected_error"]
    assert result["selected_error"] in result["blocked_reasons"]
    assert result["fix_attempts"] == 0
    fix.assert_not_called()
    worktree.assert_not_called()
    assert issue == before


def test_selected_dry_run_existing_issue_non_actionable_rejects_untouched(tmp_path):
    issue = _issue(status="resolved_merged")
    before = dict(issue)
    ctx = _ctx(
        tmp_path,
        _selected_args(tmp_path, dry_run=True),
        [issue],
        eligible=[_fresh_finding()],
    )
    with patch("bluei.engine.commands.pr_cycle.apply_claude_fix") as fix:
        result = run_pr_cycle_phase(ctx)
    assert result["selected_error"] and "resolved_merged" in result["selected_error"]
    assert result["fix_attempts"] == 0
    fix.assert_not_called()
    assert issue == before


def test_selected_dry_run_new_finding_below_confidence_rejects(tmp_path):
    ctx = _ctx(
        tmp_path,
        _selected_args(tmp_path, dry_run=True),
        [],
        eligible=[_fresh_finding(confidence=0.4)],
    )
    with patch("bluei.engine.commands.pr_cycle.apply_claude_fix") as fix:
        result = run_pr_cycle_phase(ctx)
    assert result["selected_error"] and "confidence" in result["selected_error"]
    assert result["fix_attempts"] == 0
    fix.assert_not_called()


# ── Selected lock-self-reentry repair: exact-ID model-lane exception ──

LOCK_RULE = "lock-self-reentry"


def _lock_finding(**overrides):
    return _fresh_finding(rule=LOCK_RULE, **overrides)


def _lock_ctx(tmp_path, args_overrides=None, issues=None, eligible=None):
    ctx = _ctx(
        tmp_path,
        _selected_args(tmp_path, **(args_overrides or {})),
        [] if issues is None else issues,
        eligible=[_lock_finding()] if eligible is None else eligible,
    )
    # lock-self-reentry is produced by the ast-python detector only.
    ctx.detector_outcomes = {"ast-python": {"status": "ran", "count": 1}}
    return ctx


class TestSelectedLockReentryException:
    def test_lock_dry_run_exact_rule_passes_preview(self, tmp_path):
        ctx = _lock_ctx(tmp_path, {"dry_run": True})
        with patch("bluei.engine.commands.pr_cycle.apply_claude_fix") as fix, patch(
            "bluei.engine.commands.pr_cycle.create_worktree",
            side_effect=AssertionError("repair boundary reached"),
        ), patch(
            "bluei.engine.lifecycle.apply_claude_fix",
            side_effect=AssertionError("internal model fallback reached"),
        ):
            result = run_pr_cycle_phase(ctx)
        assert result["selected_error"] == ""
        assert result["fix_attempts"] == 0 and result["claude_invocations"] == 0
        fix.assert_not_called()

    def test_lock_repair_dispatches_single_model_attempt(self, tmp_path):
        ctx, result, issues, fix, verify, *_ = TestSelectedSingleModelAttempt()._run_success(
            tmp_path,
            finding=_lock_finding(),
            issue=_issue(rule=LOCK_RULE),
            detector_key="ast-python",
        )
        assert result["selected_error"] == ""
        assert fix.call_count == 1
        assert fix.call_args[0][0].finding.rule == LOCK_RULE
        assert result["claude_invocations"] == 1 and result["fixes_verified"] == 1
        assert verify.call_count == 1

    @pytest.mark.parametrize("args_overrides", [
        {"finding_id": "py-lock-9999"},
        {"finding_id": None},
    ])
    def test_lock_without_exact_selection_stays_out_of_model_lane(self, tmp_path, args_overrides):
        issue = _issue(rule=LOCK_RULE)
        ctx = _lock_ctx(tmp_path, args_overrides, [issue])
        with patch("bluei.engine.commands.pr_cycle.get_branch", return_value="feature"), patch(
            "bluei.engine.commands.pr_cycle.apply_claude_fix"
        ) as fix, patch(
            "bluei.engine.lifecycle.apply_claude_fix",
            side_effect=AssertionError("internal model fallback reached"),
        ):
            result = run_pr_cycle_phase(ctx)
        fix.assert_not_called()
        assert result["fix_attempts"] == 0 and result["claude_invocations"] == 0
        if args_overrides["finding_id"] is None:
            # Normal cycle: the lock rule still has no model lane.
            assert issue["status"] == "needs-human-not-fixable"
        else:
            assert "not a single fresh eligible" in result["selected_error"]
            assert issue["status"] == "open"

    def test_unknown_rule_selection_stays_blocked(self, tmp_path):
        ctx = _lock_ctx(
            tmp_path,
            {},
            [],
            eligible=[_fresh_finding(rule="mystery-unknown-rule")],
        )
        with patch("bluei.engine.commands.pr_cycle.apply_claude_fix") as fix, patch(
            "bluei.engine.lifecycle.apply_claude_fix",
            side_effect=AssertionError("internal model fallback reached"),
        ):
            result = run_pr_cycle_phase(ctx)
        assert "not a single fresh eligible" in result["selected_error"]
        assert result["fix_attempts"] == 0
        fix.assert_not_called()

    def test_lock_duplicate_issue_records_fail_closed(self, tmp_path):
        dupes = [_issue(rule=LOCK_RULE), _issue(rule=LOCK_RULE, issue_id="i-dup-2")]
        ctx = _lock_ctx(tmp_path, {}, dupes)
        with patch("bluei.engine.commands.pr_cycle.apply_claude_fix") as fix, patch(
            "bluei.engine.lifecycle.apply_claude_fix",
            side_effect=AssertionError("internal model fallback reached"),
        ):
            result = run_pr_cycle_phase(ctx)
        assert "exactly one issue" in result["selected_error"]
        assert result["fix_attempts"] == 0
        fix.assert_not_called()
        assert all(issue["status"] == "open" for issue in dupes)

    def test_lock_stale_low_confidence_fresh_finding_rejects(self, tmp_path):
        import copy
        issue = _issue(rule=LOCK_RULE)
        before = copy.deepcopy(issue)
        ctx = _lock_ctx(tmp_path, {}, [issue], eligible=[_lock_finding(confidence=0.4)])
        with patch("bluei.engine.commands.pr_cycle.apply_claude_fix") as fix, patch(
            "bluei.engine.commands.pr_cycle.create_worktree",
            side_effect=AssertionError("repair boundary reached"),
        ), patch(
            "bluei.engine.lifecycle.apply_claude_fix",
            side_effect=AssertionError("internal model fallback reached"),
        ):
            result = run_pr_cycle_phase(ctx)
        assert "confidence" in result["selected_error"]
        assert result["fix_attempts"] == 0
        fix.assert_not_called()
        assert issue == before

    @pytest.mark.parametrize("status", ["failed", "skipped"])
    def test_lock_incomplete_ast_producer_blocks_repair(self, tmp_path, status):
        issues = [_issue(rule=LOCK_RULE)]
        before = [dict(issue) for issue in issues]
        ctx = _lock_ctx(tmp_path, {}, issues)
        ctx.detector_outcomes = {"ast-python": {"status": status}}
        with patch("bluei.engine.commands.pr_cycle.apply_claude_fix") as fix, patch(
            "bluei.engine.commands.pr_cycle.create_worktree",
            side_effect=AssertionError("repair boundary reached"),
        ), patch(
            "bluei.engine.lifecycle.apply_claude_fix",
            side_effect=AssertionError("internal model fallback reached"),
        ):
            result = run_pr_cycle_phase(ctx)
        assert "not a single fresh eligible" in result["selected_error"]
        assert result["fix_attempts"] == 0
        fix.assert_not_called()
        assert issues == before

    def test_lock_wrong_producer_blocks_repair(self, tmp_path):
        issues = [_issue(rule=LOCK_RULE)]
        before = [dict(issue) for issue in issues]
        ctx = _lock_ctx(tmp_path, {}, issues)
        ctx.detector_outcomes = {"plugin:plugin-python": {"status": "ran", "count": 1}}
        with patch("bluei.engine.commands.pr_cycle.apply_claude_fix") as fix, patch(
            "bluei.engine.commands.pr_cycle.create_worktree",
            side_effect=AssertionError("repair boundary reached"),
        ), patch(
            "bluei.engine.lifecycle.apply_claude_fix",
            side_effect=AssertionError("internal model fallback reached"),
        ):
            result = run_pr_cycle_phase(ctx)
        assert "not a single fresh eligible" in result["selected_error"]
        assert result["fix_attempts"] == 0
        fix.assert_not_called()
        assert issues == before
