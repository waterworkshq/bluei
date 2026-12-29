"""PR cycle phase: queue candidates, apply fixes, create PRs."""

from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import subprocess
import time

from bluei.engine.models import (
    Finding,
    FixEngine,
    IssueStatus,
    now_iso,
    canonical_ruff_rule,
    stable_finding_id,
)
from bluei.engine.state import (
    NON_ACTIONABLE_ISSUE_STATUSES,
    _append_text,
    guard_open_prs,
    increment_fix_attempt,
    mark_finding_activity,
)
from bluei.engine.gh import (
    create_or_update_github_issue,
    create_or_update_github_pr,
    find_existing_github_pr,
    finding_from_issue_record,
    gh_issue_close,
    gh_issue_comment,
    gh_pr_comment,
)
from bluei.engine.orchestrator import (
    check_finding_escalation_before_fix,
    classify_finding,
    count_failed_fix_attempts,
    route_findings_with_intent,
    set_issue_status,
)
from bluei.engine.git_ops import diff_stats, git_commit_all, git_push_branch
from bluei.engine.lifecycle import (
    ClaudeFixRequest,
    apply_autofix,
    apply_claude_fix,
    record_accepted_fix,
)
from bluei.engine.validation import (
    build_target_checks,
    choose_validation_baseline,
    run_named_checks,
    run_validation_gate,
    responsible_detector_ran,
)
from bluei.engine.verify import verify_fix_closed
from bluei.engine.utils import (
    branch_suffix,
    is_path_tracked,
)
from bluei.engine.reforge import RefactorClass
from bluei.engine.git_utils import get_branch
from bluei.engine.pattern_replay import try_replay
from bluei.engine.guideline_loader import load_authoritative_guidelines
from bluei.engine.repo_taste_loader import load_repo_taste
from bluei.engine.rule_family import derive_rule_family
from bluei.engine.report import infer_language_from_path
from bluei.engine.constants import (
    CLAUDE_REQUIRED_RULES,
    DEFAULT_BATCH_STATE,
)
from bluei.engine.commands.context import RunContext
from bluei.engine.commands.helpers import (
    _get_llm_fixable_rules,
    _load_batch_rules_for_args,
    _reconcile_issue_pr_link,
)
from bluei.engine.worktree import (
    create_worktree,
    hydrate_worktree,
    remove_worktree,
)


def _model_lane_eligible(finding: Finding) -> bool:
    """Shared model-lane predicate; keep in sync with selection eligibility."""
    if finding.safe_to_autofix:
        return True
    return (
        (canonical_ruff_rule(finding.rule) or finding.rule) in _get_llm_fixable_rules()
        or classify_finding(finding) == RefactorClass.CONTEXTUAL_FIX
    )


def _preview_ineligibility_reasons(
    issue: Any, finding: Finding, args: Any
) -> List[str]:
    """Non-mutating preview of the ``_select_candidates`` eligibility gates.

    Preview must reject on the same predicates selection would, without
    escalating or rewriting issue status/history.
    """
    reasons: List[str] = []
    if issue is not None:
        github = issue.get("github")
        if github is not None and not isinstance(github, dict):
            reasons.append("issue has malformed GitHub metadata")
            github = {}
        github = github or {}
        if github.get("pr_number") or github.get("pr_url"):
            reasons.append("issue already has a linked PR")
        if issue.get("status") in ("resolved_merged",) or issue.get(
            "status"
        ) in NON_ACTIONABLE_ISSUE_STATUSES:
            reasons.append(
                f"issue status {issue.get('status')} is not actionable"
            )
    if finding.rule.casefold() == "ruff-e722":
        reasons.append("raw E722 repair is outside this bounded Python scope")
    if classify_finding(finding) == RefactorClass.REFACTOR_CLASS:
        reasons.append("structural refactor finding routes to refactor review")
    # Bounded exception: only the operator-selected lock-self-reentry finding
    # (no model-lane rule of its own) may take the single model attempt.
    _selected_lock_reentry = (
        finding.rule == "lock-self-reentry"
        and getattr(args, "finding_id", None) == finding.finding_id
    )
    if not _model_lane_eligible(finding) and not _selected_lock_reentry:
        reasons.append("selected finding is not eligible for the model lane")
    if finding.confidence < args.issue_confidence_threshold:
        reasons.append(
            f"finding confidence {finding.confidence} is below the "
            f"issue-confidence-threshold {args.issue_confidence_threshold}"
        )
    if issue is not None and count_failed_fix_attempts(issue) >= (
        args.max_fix_attempts_per_issue
    ):
        reasons.append("max fix attempts already exceeded for this issue")
    return reasons


def _select_candidates(
    *,
    repo_path: Path,
    findings_file: Path,
    log_file: Path,
    gh_repo_slug: str,
    args: Any,
    issues_data: Dict[str, Any],
    fresh_findings: Optional[List[Finding]] = None,
    detector_outcomes: Optional[Dict[str, Dict[str, Any]]] = None,
    blocked_reasons: Optional[List[str]] = None,
) -> Tuple[List[Tuple[Dict[str, Any], Finding]], int]:
    """Phase A: walk the issue queue, filter and classify each issue.

    Returns (candidates, escalated_max_retries_incremented). Mutates
    ``issues_data`` in place (refactor metadata, blocked statuses).
    """
    candidates: List[Tuple[Dict[str, Any], Finding]] = []
    escalated = 0
    aliases: Dict[str, set[str]] = {}
    ambiguous_legacy: Dict[Tuple[str, str, Any, str, str], str] = {}
    by_fresh_id: Dict[str, List[Finding]] = {}
    if fresh_findings is not None:
        from bluei.engine.state import (
            _is_valid_column,
            _load_markdown_identities,
            _load_ruff_identities,
        )

        _load_markdown_identities(findings_file, aliases=aliases)
        _load_ruff_identities(
            findings_file,
            aliases=aliases,
            ambiguous_legacy=ambiguous_legacy,
        )
        for fresh in fresh_findings:
            by_fresh_id.setdefault(fresh.finding_id, []).append(fresh)
        active_ids = [
            str(item.get("finding_id") or "")
            for item in issues_data.get("issues", [])
            if item.get("status") not in NON_ACTIONABLE_ISSUE_STATUSES
        ]
        active_id_counts = Counter(active_ids)
    for issue in issues_data.get("issues", []):
        if issue.get("status") in ("resolved_merged",):
            continue
        if issue.get("github") is not None and not isinstance(issue.get("github"), dict):
            _append_text(log_file, "skip: malformed GitHub metadata requires manual resolution")
            continue
        issue_github = issue.get("github") or {}
        if issue_github.get("pr_number") or issue_github.get("pr_url"):
            if not args.live_github_actions:
                continue
            if _reconcile_issue_pr_link(
                issue=issue,
                repo_slug=gh_repo_slug,
                repo_path=repo_path,
                log_file=log_file,
            ):
                continue
        finding = finding_from_issue_record(issue)
        if finding is None:
            continue
        if issue.get("status") in NON_ACTIONABLE_ISSUE_STATUSES:
            continue
        retained_patch = issue.get("verified_fix_patch") or issue.get("selected_fix_patch")
        if retained_patch:
            _append_text(
                log_file, f"pr-cycle: retained patch pending application for finding={finding.finding_id}",
            )
            continue

        if fresh_findings is not None:
            ids = aliases.get(finding.finding_id, {finding.finding_id})
            matching = [fresh for fid in ids for fresh in by_fresh_id.get(fid, [])]
            complete = (
                detector_outcomes is not None
                and not any(record.get("status") in {"failed", "unavailable"}
                            for record in detector_outcomes.values())
                and len(matching) == 1
                and responsible_detector_ran(matching[0].rule, detector_outcomes)
            )
            if not complete or sum(active_id_counts.get(fid, 0) for fid in ids) != 1:
                _append_text(
                    log_file, f"pr-cycle: unqualified queue finding={finding.finding_id}; "
                    "absent, ambiguous or incomplete fresh evidence",
                )
                continue
            fresh = matching[0]
            ruff_rule = canonical_ruff_rule(str(fresh.rule))
            if (
                ruff_rule is not None
                and ambiguous_legacy
                and _is_valid_column(fresh.column)
            ):
                legacy_key = (
                    str(fresh.repo),
                    str(fresh.path),
                    fresh.line,
                    ruff_rule,
                    str(fresh.snippet),
                )
                legacy_id = ambiguous_legacy.get(legacy_key)
                if legacy_id is not None and fresh.finding_id == stable_finding_id(
                    fresh.repo,
                    fresh.path,
                    fresh.line,
                    fresh.rule,
                    fresh.snippet,
                    column=fresh.column,
                ):
                    reason = (
                        f"Ruff alias conflict for {fresh.finding_id} "
                        f"(ambiguous legacy record {legacy_id}); manual resolution required"
                    )
                    _append_text(log_file, reason)
                    if blocked_reasons is not None:
                        blocked_reasons.append(reason)
                    continue
            # Retain issue identity/history while using only current detector
            # metadata for classification, confidence and fix applicability.
            finding = replace(fresh, finding_id=finding.finding_id)

        if args.live_github_actions and not is_path_tracked(repo_path, finding.path):
            set_issue_status(
                issue,
                "blocked_untracked_path",
                f"path not tracked in git HEAD: {finding.path}",
            )
            continue
        finding_class = classify_finding(finding)
        if finding_class == RefactorClass.REFACTOR_CLASS:
            routed = route_findings_with_intent(
                [finding],
                confidence_threshold=args.issue_confidence_threshold,
                findings_file=findings_file,
                worktree_path=repo_path,
                log_file=log_file,
            )
            refactor_item = (routed.get("refactor_queue") or [{}])[0]
            refactor_meta = issue.setdefault("refactor", {})
            if refactor_item.get("queued_work_id"):
                refactor_meta["queue_work_id"] = refactor_item["queued_work_id"]
            if refactor_item.get("refactor_work") is not None:
                refactor_meta["phase"] = refactor_item["refactor_work"].phase.value
            refactor_meta["review_reason"] = refactor_item.get("reason", "planning")
            if issue.get("status") != IssueStatus.NEEDS_HUMAN_REFACTOR_REVIEW.value:
                set_issue_status(
                    issue,
                    IssueStatus.NEEDS_HUMAN_REFACTOR_REVIEW.value,
                    refactor_item.get("reason", "planning"),
                )
            _append_text(
                log_file,
                f"pr-cycle: routed structural refactor issue={issue.get('issue_id')} finding_id={finding.finding_id} to refactor review lane",
            )
            continue

        if not _model_lane_eligible(finding):
            if issue.get("status") != IssueStatus.NEEDS_HUMAN_NOT_FIXABLE.value:
                set_issue_status(
                    issue,
                    IssueStatus.NEEDS_HUMAN_NOT_FIXABLE.value,
                    f"rule {finding.rule} is not autofixable and not LLM-fixable",
                )
                _append_text(
                    log_file,
                    f"skip: issue={issue.get('issue_id')} rule={finding.rule} "
                    f"not autofixable and not in LLM_FIXABLE_RULES",
                )
            continue
        if finding.confidence < args.issue_confidence_threshold:
            continue

        _consec_escalated = check_finding_escalation_before_fix(
            issue=issue,
            issues_data=issues_data,
            consecutive_threshold=args.max_fix_attempts_per_issue,
            escalation_config=None,
            log_file=log_file,
        )
        if _consec_escalated:
            if (
                issue.get("status")
                != IssueStatus.NEEDS_HUMAN_MAX_RETRIES_EXCEEDED.value
            ):
                _failed = count_failed_fix_attempts(issue)
                set_issue_status(
                    issue,
                    IssueStatus.NEEDS_HUMAN_MAX_RETRIES_EXCEEDED.value,
                    f"escalated: {_failed} consecutive fix failures (threshold: {args.max_fix_attempts_per_issue})",
                )
                escalated += 1
            continue

        failed_attempts = count_failed_fix_attempts(issue)
        if failed_attempts >= args.max_fix_attempts_per_issue:
            if (
                issue.get("status")
                != IssueStatus.NEEDS_HUMAN_MAX_RETRIES_EXCEEDED.value
            ):
                set_issue_status(
                    issue,
                    IssueStatus.NEEDS_HUMAN_MAX_RETRIES_EXCEEDED.value,
                    f"exceeded max fix attempts ({failed_attempts}/{args.max_fix_attempts_per_issue})",
                )
                escalated += 1
                _append_text(
                    log_file,
                    f"escalation: issue={issue.get('issue_id')} finding_id={finding.finding_id} "
                    f"exceeded max_fix_attempts_per_issue ({failed_attempts}/{args.max_fix_attempts_per_issue}) "
                    f"-> marking as {IssueStatus.NEEDS_HUMAN_MAX_RETRIES_EXCEEDED.value}",
                )
            continue

        candidates.append((issue, finding))

    return candidates, escalated


class _BreakLoop(Exception):
    """Internal signal: ``_process_one_issue`` uses this to break the orchestrator's
    per-issue loop, replicating the original ``break`` statements.
    """


@dataclass
class FinalizeResult:
    """Result of PR finalization.

    Attributes:
        success: Whether the PR was created successfully (or no_changes).
        pr_number: PR number if created.
        pr_url: PR URL if created.
        run_status: Human-readable status string.
        should_break: If True, caller should raise _BreakLoop.
        fixes_verified_delta: Change to fixes_verified counter.
        fixes_failed_verification_delta: Change to fixes_failed_verification counter.
        created_prs_delta: Change to created_prs counter.
        open_prs_delta: Change to open_prs counter.
        blocked_reasons_additions: New entries for blocked_reasons list.
    """

    success: bool
    pr_number: Optional[int] = None
    pr_url: str = ""
    run_status: str = ""
    should_break: bool = False
    fixes_verified_delta: int = 0
    fixes_failed_verification_delta: int = 0
    created_prs_delta: int = 0
    open_prs_delta: int = 0
    blocked_reasons_additions: List[str] = field(default_factory=list)


@dataclass
class CounterDeltas:
    """Snapshot of mutable counters returned by _process_one_issue.

    Successor to the untyped Dict[str, int] previously returned. Field names
    match RunContext counter fields for straightforward accumulation:
    ctx.created_prs += deltas.created_prs, etc.
    """

    created_prs: int = 0
    open_prs: int = 0
    fix_attempts: int = 0
    fixes_verified: int = 0
    fixes_failed_verification: int = 0
    claude_invocations: int = 0
    deterministic_invocations: int = 0
    blocked_reasons: List[str] = field(default_factory=list)


@dataclass
class _IssueCounters:
    """Mutable counter state for _process_one_issue.

    Initialized from RunContext, mutated in place by the function body,
    converted to CounterDeltas via to_deltas() for the return value.
    Replaces 8 individual local variables + the _counter_snapshot helper.
    """

    created_prs: int = 0
    open_prs: int = 0
    fix_attempts: int = 0
    fixes_verified: int = 0
    fixes_failed_verification: int = 0
    claude_invocations: int = 0
    deterministic_invocations: int = 0
    blocked_reasons: List[str] = field(default_factory=list)

    @classmethod
    def from_ctx(cls, ctx: "RunContext") -> "_IssueCounters":
        return cls(
            created_prs=ctx.created_prs,
            open_prs=ctx.open_prs,
            fix_attempts=ctx.fix_attempts,
            fixes_verified=ctx.fixes_verified,
            fixes_failed_verification=ctx.fixes_failed_verification,
            claude_invocations=ctx.claude_invocations,
            deterministic_invocations=ctx.deterministic_invocations,
            blocked_reasons=list(ctx.blocked_reasons),
        )

    def to_deltas(self) -> CounterDeltas:
        return CounterDeltas(
            created_prs=self.created_prs,
            open_prs=self.open_prs,
            fix_attempts=self.fix_attempts,
            fixes_verified=self.fixes_verified,
            fixes_failed_verification=self.fixes_failed_verification,
            claude_invocations=self.claude_invocations,
            deterministic_invocations=self.deterministic_invocations,
            blocked_reasons=list(self.blocked_reasons),
        )


def _finalize_pr_for_issue(
    *,
    issue: Dict[str, Any],
    issue_github: Dict[str, Any],
    issue_number: Optional[int],
    issue_url: str,
    finding: Finding,
    worktree_path: Path,
    worktree_branch: str,
    repo_path: Path,
    gh_repo_slug: str,
    log_file: Path,
    args: Any,
    state: Dict[str, Any],
    safety_config: Optional[Dict[str, Any]] = None,
    # D7-C-1: receives the RepoConfig DATACLASS from RunContext.repo_config;
    # resolve_base_branch (via create_or_update_github_pr) accepts both
    # dict and dataclass shapes.
    repo_config: Any = None
) -> FinalizeResult:
    """Commit, push, create PR, and link to issue after a successful fix verification.

    Returns a FinalizeResult with counter deltas. The caller updates its own
    counters from the result and checks should_break before raising _BreakLoop.
    """
    set_issue_status(
        issue,
        "resolved_verified",
        "detector no longer firing after fix + validation",
    )

    pr_number: Optional[int] = None
    pr_url = ""

    if args.live_github_actions:
        commit_message = f"fix(bluei): {finding.rule} [{finding.finding_id[:8]}]"
        commit_result = git_commit_all(
            worktree_path,
            commit_message,
            log_file=log_file,
            dry_run=args.dry_run,
        )
        if commit_result == "no_changes":
            set_issue_status(
                issue,
                "resolved_verified",
                "detector no longer firing and no repo diff remained to commit",
            )
            mark_finding_activity(
                state=state,
                finding_ids=[finding.finding_id],
                action="resolved-verified-noop",
                failure_count=0,
                last_error=None,
            )
            if (
                args.live_github_actions
                and issue_number is not None
                and not args.dry_run
            ):
                gh_issue_comment(
                    gh_repo_slug,
                    issue_number,
                    "Post-fix verification passed and the effective fix was already present, so no new commit/PR was needed.",
                    cwd=repo_path,
                )
            return FinalizeResult(
                success=True,
                run_status="resolved-verified-noop",
                fixes_verified_delta=0,
            )
        if commit_result != "committed":
            run_status = IssueStatus.NEEDS_HUMAN_COMMIT_FAILED.value
            set_issue_status(issue, "fix_failed_verification", run_status)
            return FinalizeResult(
                success=False,
                run_status=run_status,
                should_break=True,
                fixes_failed_verification_delta=1,
                blocked_reasons_additions=[run_status],
            )

        pushed = git_push_branch(
            worktree_path,
            worktree_branch,
            log_file=log_file,
            dry_run=args.dry_run,
            safety_config=safety_config,
        )
        if not pushed:
            run_status = IssueStatus.NEEDS_HUMAN_PUSH_FAILED.value
            set_issue_status(issue, "fix_failed_verification", run_status)
            return FinalizeResult(
                success=False,
                run_status=run_status,
                should_break=True,
                fixes_failed_verification_delta=1,
                blocked_reasons_additions=[run_status],
            )

        pr_result = create_or_update_github_pr(
            repo_slug=gh_repo_slug,
            finding=finding,
            branch=worktree_branch,
            issue_number=issue_number,
            dry_run=args.dry_run,
            log_file=log_file,
            cwd=worktree_path,
            safety_config=safety_config,
            repo_config=repo_config,
        )
        pr_number = (
            pr_result.get("number") if pr_result.get("number") is not None else None
        )
        pr_url = str(pr_result.get("url") or "")
        if not args.dry_run and pr_number is None:
            run_status = "needs-human-pr-creation-failed"
            set_issue_status(issue, "fix_failed_verification", run_status)
            return FinalizeResult(
                success=False, run_status=run_status, should_break=True,
                fixes_failed_verification_delta=1,
                blocked_reasons_additions=[run_status],
            )
        if pr_number is not None:
            issue_github["pr_number"] = pr_number
        if pr_url:
            issue_github["pr_url"] = pr_url
        issue_github["branch"] = worktree_branch

        if issue_number is not None and not args.dry_run:
            gh_issue_comment(
                gh_repo_slug,
                issue_number,
                f"Post-fix verification passed. PR: {pr_url or '(pending URL)'}",
                cwd=repo_path,
            )
        if pr_number is not None and not args.dry_run:
            gh_pr_comment(
                gh_repo_slug,
                pr_number,
                f"Automated verification passed for finding {finding.finding_id}.",
                cwd=worktree_path,
            )

    published = bool(args.live_github_actions and not args.dry_run and pr_number is not None)
    if published:
        set_issue_status(issue, "pr_opened", "autofix PR created from issue queue")

    entry = {
        "type": "pr" if published else "local_fix",
        "repo": str(repo_path),
        "branch": worktree_branch,
        "dry_run": args.dry_run,
        "live_github_actions": bool(args.live_github_actions),
        "created_at": now_iso(),
        "linked_issue_ids": [issue.get("id") or issue["issue_id"]],
        "linked_finding_ids": [finding.finding_id],
        "github_issue_url": issue_url,
        "github_issue_number": issue_number,
        "github_pr_url": pr_url,
        "github_pr_number": pr_number,
        "note": "live GitHub PR workflow complete after fix+verify"
        if published
        else "local fix verified; no GitHub PR was created",
    }
    state.setdefault("created", []).append(entry)
    mark_finding_activity(
        state=state,
        finding_ids=[finding.finding_id],
        action="pr-opened" if published else "resolved-local",
        failure_count=0,
        last_error=None,
    )

    run_status = "pr-live-created" if published else "local-resolved-verified"
    return FinalizeResult(
        success=True,
        pr_number=pr_number,
        pr_url=pr_url,
        run_status=run_status,
        fixes_verified_delta=1,
        created_prs_delta=int(published),
        open_prs_delta=int(published),
    )


@dataclass
class _WorktreeSetup:
    """Result of Phase 2: worktree path/branch handed to subsequent phases."""

    worktree_path: Path
    worktree_branch: str
    existing_pr_for_repair: Optional[Dict[str, Any]] = None


def _resolve_github(
    ctx: RunContext,
    counters: _IssueCounters,
    issue: Dict[str, Any],
    finding: Finding,
) -> bool:
    """Phase 1: Resolve GitHub issue + check for existing PR.

    Creates/updates the GitHub issue when live actions are on and no issue
    number is known, then looks for an existing PR for the finding. When an
    open PR exists that is not under repair, short-circuits the whole pipeline.

    Returns True if the orchestrator should short-circuit (existing open PR
    found, no repair needed); False to continue to worktree setup. Mutates the
    ``issue`` dict in place (issue_number/issue_url/PR metadata + a transient
    ``_existing_pr_for_repair`` entry consumed by Phase 2).
    """
    args = ctx.args
    gh_repo_slug = ctx.gh_repo_slug
    repo_path = ctx.repo_path
    log_file = ctx.log_file
    state = ctx.state

    issue_github = issue.setdefault("github", {})
    issue_number: Optional[int] = issue_github.get("issue_number")
    issue_url: str = str(issue_github.get("issue_url") or "")

    if args.live_github_actions and issue_number is None:
        gh_issue = create_or_update_github_issue(
            repo_slug=gh_repo_slug,
            finding=finding,
            dry_run=args.dry_run,
            log_file=log_file,
            cwd=repo_path,
        )
        issue_number = (
            gh_issue.get("number")
            if gh_issue.get("number") is not None
            else issue_number
        )
        issue_url = str(gh_issue.get("url") or issue_url)
        if issue_number is not None:
            issue_github["issue_number"] = issue_number
        if issue_url:
            issue_github["issue_url"] = issue_url

    existing_pr_for_repair: Optional[Dict[str, Any]] = None
    if args.live_github_actions:
        existing_pr = find_existing_github_pr(
            gh_repo_slug, finding.finding_id, cwd=repo_path
        )
        if existing_pr and str(existing_pr.get("state") or "").upper() == "OPEN":
            pr_number = int(existing_pr["number"])
            pr_url = str(existing_pr.get("url") or "")
            issue_github["pr_number"] = pr_number
            issue_github["pr_url"] = pr_url
            issue_github["branch"] = str(
                existing_pr.get("headRefName") or issue_github.get("branch") or ""
            )
            if issue.get("status") == "pr_merge_conflict":
                existing_pr_for_repair = existing_pr
                _append_text(
                    log_file,
                    f"pr-cycle: resuming existing PR #{pr_number} for merge-conflict repair",
                )
            else:
                if issue_number is not None and not args.dry_run:
                    gh_issue_comment(
                        gh_repo_slug,
                        issue_number,
                        f"Existing PR already open for this finding: {pr_url}",
                        cwd=repo_path,
                    )
                set_issue_status(
                    issue,
                    "pr_opened",
                    "existing live PR already present for finding",
                )
                mark_finding_activity(
                    state=state,
                    finding_ids=[finding.finding_id],
                    action="pr-open-existing",
                )
                return True
        elif existing_pr:
            _append_text(
                log_file,
                f"pr-cycle: ignoring closed linked PR #{existing_pr.get('number')} for finding={finding.finding_id}",
            )

    issue["_existing_pr_for_repair"] = existing_pr_for_repair
    return False


def _setup_worktree(
    ctx: RunContext,
    counters: _IssueCounters,
    idx: int,
    issue: Dict[str, Any],
    finding: Finding,
    existing_pr_for_repair: Optional[Dict[str, Any]],
) -> Optional[_WorktreeSetup]:
    """Phase 2: Compute branch, create + hydrate the worktree.

    Returns None when worktree creation failed (short-circuit with a blocked
    reason recorded on ``counters``); otherwise returns a ``_WorktreeSetup``
    describing the path/branch for the subsequent phases.
    """
    args = ctx.args
    worktree_root = ctx.worktree_root
    repo_path = ctx.repo_path
    log_file = ctx.log_file
    issue_github = issue.setdefault("github", {})

    from uuid import uuid4

    ts = datetime.now().strftime("%Y%m%d%H%M%S")
    attempt_suffix = uuid4().hex[:10]
    finding_suffix = finding.finding_id[:8]
    if args.live_github_actions:
        worktree_branch = str(
            (existing_pr_for_repair or {}).get("headRefName")
            or issue_github.get("branch")
            or f"qa/live-{branch_suffix(finding.rule)}-{finding_suffix}"
        )
    else:
        worktree_branch = f"bluei/{ts}-{idx}-{attempt_suffix}"
    worktree_path = worktree_root.resolve() / f"bluei-{ts}-{idx}-{finding_suffix}-{attempt_suffix}"

    wt_result = create_worktree(
        repo_path=repo_path,
        branch=worktree_branch,
        worktree_path=worktree_path,
        log_file=log_file,
    )
    if not wt_result.success:
        counters.blocked_reasons.append("failed-to-create-worktree")
        return None

    hydrate_worktree(
        repo_path=repo_path, worktree_path=worktree_path, log_file=log_file
    )

    return _WorktreeSetup(
        worktree_path=worktree_path,
        worktree_branch=worktree_branch,
        existing_pr_for_repair=existing_pr_for_repair,
    )


def _process_one_issue(
    ctx: RunContext,
    idx: int,
    issue: Dict[str, Any],
    finding: Finding,
    baseline_results: Dict[str, Dict[str, Any]],
) -> CounterDeltas:
    """Phase D+E: process a single (issue, finding) through worktree setup,
    fix dispatch, verification, and PR publication.

    Counter semantics are preserved exactly: this function reads initial
    counter values from ``ctx``, mutates them via local rebinding, and returns
    the new values as a ``CounterDeltas`` snapshot. The orchestrator's locals
    are then updated from the return value.

    Raises ``_BreakLoop`` with the final ``CounterDeltas`` so counters from an
    aborted attempt still reach the orchestrator's metrics.
    """
    repo_path = ctx.repo_path
    findings_file = ctx.findings_file
    log_file = ctx.log_file
    worktree_root = ctx.worktree_root
    gh_repo_slug = ctx.gh_repo_slug
    docs_index_file = ctx.docs_index_file
    lessons_file = ctx.lessons_file
    args = ctx.args
    state = ctx.state
    pattern_store = ctx.pattern_store
    cost_tracker = ctx.cost_tracker
    PER_REPO_BASELINE_CHECKS = ctx.PER_REPO_BASELINE_CHECKS
    counters = _IssueCounters.from_ctx(ctx)
    safety_config = getattr(ctx, "safety_config", None)
    repo_config = getattr(ctx, "repo_config", None)

    # Phase 1: GitHub resolution (create/update issue + existing PR check).
    # Short-circuits when an existing open PR is found and not under repair.
    if _resolve_github(ctx, counters, issue, finding):
        return counters.to_deltas()

    # Re-derive issue metadata after Phase 1, which may have created/updated
    # the GitHub issue and mutated the issue dict in place. The transient
    # ``_existing_pr_for_repair`` entry is popped so it never persists.
    issue_github = issue.setdefault("github", {})
    issue_number: Optional[int] = issue_github.get("issue_number")
    issue_url: str = str(issue_github.get("issue_url") or "")
    existing_pr_for_repair: Optional[Dict[str, Any]] = issue.pop(
        "_existing_pr_for_repair", None
    )

    # Phase 2: Worktree setup (branch computation + create + hydrate).
    # Short-circuits when worktree creation fails (records blocked reason).
    wt = _setup_worktree(ctx, counters, idx, issue, finding, existing_pr_for_repair)
    if wt is None:
        return counters.to_deltas()
    worktree_path = wt.worktree_path
    worktree_branch = wt.worktree_branch

    run_status = "unknown"
    model_request = None
    ordinary_autofix = False
    retained_attempt = None
    cascade_acceptance = []
    # Scoped runs verify closure against the same discovery scope that
    # produced the finding; repository runs keep the default verification.
    _verify_kwargs = (
        {"discovery_scope": args.discovery_scope}
        if getattr(args, "discovery_scope", "repository") != "repository"
        else {}
    )
    try:
        candidate_base = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=worktree_path,
            capture_output=True, text=True, timeout=60, check=True,
        ).stdout.strip()
        counters.fix_attempts += 1
        set_issue_status(issue, "fix_attempted", "starting sandbox autofix attempt")

        worktree_baseline_results = run_named_checks(
            repo_path=worktree_path,
            checks=PER_REPO_BASELINE_CHECKS,
            log_file=log_file,
            phase="worktree-baseline",
            environment_repo=repo_path,
        )
        validation_baseline = choose_validation_baseline(
            repo_baseline_results=baseline_results,
            worktree_baseline_results=worktree_baseline_results,
            log_file=log_file,
        )

        target_checks = build_target_checks(finding)
        baseline_gate = run_validation_gate(
            repo_path=worktree_path,
            worktree_path=worktree_path,
            checks=PER_REPO_BASELINE_CHECKS,
            baseline_results=validation_baseline,
            post_fix_results=validation_baseline,
            target_results={},
            allow_unchanged_baseline_failures=args.allow_unchanged_baseline_failures,
            log_file=log_file,
        )
        if not baseline_gate.get("passed") or not baseline_gate.get("qualified"):
            run_status = (
                f"{IssueStatus.NEEDS_HUMAN_VALIDATION_FAILED.value}:"
                f"{baseline_gate.get('message', 'baseline checks unqualified')}"
            )
            counters.blocked_reasons.append(run_status)
            set_issue_status(issue, "fix_failed_verification", run_status)
            counters.fixes_failed_verification += 1
            return counters.to_deltas()

        # File-level checkpoint for Dry Replay (ADR-0011). try_replay below
        # mutates the worktree file; we need the pre-fix state to replay
        # alternate Patterns non-destructively after the winner is chosen.
        _dr_target_file = worktree_path / finding.path if finding.path else None
        _dr_original_content = None
        if _dr_target_file and _dr_target_file.exists():
            try:
                _dr_original_content = _dr_target_file.read_text(encoding="utf-8")
            except OSError as _dr_cp_exc:
                _append_text(
                    log_file,
                    f"dry-replay-checkpoint-failed: path={finding.path} error={type(_dr_cp_exc).__name__}",
                )
                _dr_original_content = None

        replay_succeeded = False
        replay_pid: Optional[str] = None
        replay_pattern_hint: Optional[str] = None
        _gov_candidate: Optional[Any] = None
        # Fail-closed tracking: a pattern-resolution failure must not silently
        # take the "no candidate" path (that path RUNS the standalone replay,
        # bypassing the governance check). _standalone_attempted records
        # whether the replay actually ran — a skipped replay never attempted
        # its candidate, so the id must not enter attempted_pattern_ids below.
        _gov_resolve_failed = False
        _standalone_attempted = False

        if pattern_store is not None:
            from bluei.engine.governance import (
                format_asset_ref,
                is_governance_active,
            )
            from bluei.engine.pattern_replay import _resolve_pattern

            # Governance gate (ADR-0008): consult the SAME projection the
            # cascade's PatternReplayCascadeStage.can_handle consults before
            # replaying a pattern. The pattern the standalone try_replay
            # would resolve must be ACTIVE — a PAUSED/RETIRED pattern must
            # not auto-replay on the mainline. All candidate patterns
            # excluded → skip the standalone replay entirely (fall through
            # to the cascade/LLM path below).
            try:
                _gov_candidate = _resolve_pattern(finding, pattern_store, log_file)
            except Exception:
                _gov_candidate = None
                _gov_resolve_failed = True
            if _gov_resolve_failed:
                # Fail closed: a transient resolution failure must not bypass
                # the governance check by landing in the replay branch. Skip
                # the standalone replay entirely and fall through to the
                # cascade/LLM, whose pattern stage consults governance
                # independently.
                _append_text(
                    log_file,
                    (
                        f"pattern-replay-skip: rule={finding.rule} "
                        f"reason=resolve_failed_fail_closed"
                    ),
                )
            elif _gov_candidate is not None and not is_governance_active(
                format_asset_ref("pattern", _gov_candidate.pattern_id),
                ctx.governance_state,
            ):
                _append_text(
                    log_file,
                    (
                        f"pattern-replay-skip: rule={finding.rule} "
                        f"pattern_id={_gov_candidate.pattern_id} "
                        f"reason=governance_inactive"
                    ),
                )
            else:
                _standalone_attempted = True
                _replay_t0 = time.monotonic()
                # Negative replay observations are immediate; positive evidence
                # waits for outer validation, closure and artifact acceptance.
                # Paused mode freezes both without disabling application.
                replayed, replay_pid = try_replay(
                    worktree_path=worktree_path,
                    finding=finding,
                    store=pattern_store,
                    baseline_checks=PER_REPO_BASELINE_CHECKS,
                    log_file=log_file,
                    record_outcome=(ctx.learning_mode != "paused"),
                    record_success=False,
                )
                _replay_latency_ms = int((time.monotonic() - _replay_t0) * 1000)
                if replayed:
                    replay_succeeded = True
                    _append_text(
                        log_file,
                        f"pattern-replay-savings: pattern_id={replay_pid} rule={finding.rule}",
                    )
                elif replay_pid is not None:
                    from bluei.engine.pattern_replay import format_pattern_hint

                    pattern = pattern_store.get_pattern(replay_pid)
                    if pattern is not None:
                        replay_pattern_hint = format_pattern_hint(pattern)

        if not replay_succeeded:
            # Selected repairs are model-only: the cascade would run its own
            # deterministic (and potentially model) stages ahead of the single
            # approved model attempt, so it is skipped entirely.
            if (
                getattr(finding, "refactor_class", "") == "cascade_fix"
                and not getattr(args, "finding_id", None)
            ):
                from bluei.engine.lifecycle import apply_cascade_fix

                try:
                    applied = apply_cascade_fix(
                        worktree_path,
                        finding,
                        log_file,
                        # Inner tier/replay success is not final acceptance.
                        pattern_store_path=None,
                        deterministic_only=(
                            args.deterministic_only
                            or args.fix_engine == FixEngine.DETERMINISTIC.value
                        ),
                        ledger_path=ctx.state_file.parent / "cascade_resolutions.jsonl",
                        cycle=args.run_phase,
                        ledger_records=ctx.ledger_records,
                        run_id=ctx.run_id,
                        cost_tracker=ctx.cost_tracker,
                        governance_state=ctx.governance_state,
                        baseline_checks=PER_REPO_BASELINE_CHECKS,
                        baseline_results=validation_baseline,
                        environment_repo=repo_path,
                        claude_cmd_template=args.claude_cmd_template,
                        backend=args.fix_engine,
                        allow_unchanged_baseline_failures=args.allow_unchanged_baseline_failures,
                        deferred_acceptance=cascade_acceptance,
                        max_files_changed=args.max_files_changed,
                        max_loc_diff=args.max_loc_diff,
                        # The standalone replay attempted (and recorded) this
                        # pattern for the finding when it actually RAN — the
                        # cascade's pattern stage must not re-attempt and
                        # double-record it. The gate-resolved candidate id counts
                        # ONLY when the standalone replay was attempted (the
                        # governance/resolve-failure skips never tried the
                        # pattern, so the cascade stage is free to attempt it);
                        # it is the reliable id source because try_replay
                        # returns the pid only on some outcomes (a
                        # snippet-not-found MISS records internally but returns
                        # None).
                        attempted_pattern_ids={
                            pid
                            for pid in (
                                getattr(_gov_candidate, "pattern_id", None)
                                if _standalone_attempted
                                else None,
                                replay_pid,
                            )
                            if pid
                        }
                        or None,
                    )
                finally:
                    counters.claude_invocations += sum(
                        record.get("model_invocations", 0) for record in cascade_acceptance
                    )
                    counters.deterministic_invocations += sum(
                        record.get("deterministic_invocations", 0) for record in cascade_acceptance
                    )
                    ctx.claude_invocations = counters.claude_invocations
                    ctx.deterministic_invocations = counters.deterministic_invocations
                if applied:
                    run_status = "fix-applied:cascade"
                    _append_text(
                        log_file,
                        f"cascade-fix: succeeded finding_id={finding.finding_id} rule={finding.rule}",
                    )
                else:
                    run_status = "fix-noop:cascade-exhausted"
                    counters.fixes_failed_verification += 1
                    _append_text(
                        log_file,
                        f"cascade-fix: exhausted finding_id={finding.finding_id} rule={finding.rule}",
                    )
                    if finding.finding_id:
                        increment_fix_attempt(
                            finding.finding_id,
                            findings_file,
                            f"cascade exhausted rule={finding.rule}",
                        )
                    return counters.to_deltas()
            else:
                llm_rules = _get_llm_fixable_rules()
                rule_key = canonical_ruff_rule(finding.rule) or finding.rule
                is_llm_fixable = (
                    not finding.safe_to_autofix and rule_key in llm_rules
                )
                use_claude_engine = (
                    args.fix_engine != FixEngine.DETERMINISTIC.value
                    and not getattr(args, "deterministic_only", False)
                    and (
                        args.fix_engine in (FixEngine.CLAUDE.value, FixEngine.OPENCODE.value)
                        or bool(getattr(args, "finding_id", None))
                        or finding.rule in CLAUDE_REQUIRED_RULES
                        or is_llm_fixable
                    )
                )
                if not use_claude_engine:
                    counters.deterministic_invocations += 1
                extra_prompt = (
                    llm_rules.get(rule_key, {}).get("prompt_hint")
                    if is_llm_fixable
                    else None
                )
                learned_patterns = replay_pattern_hint
                guideline_lang = getattr(finding, "language", None) or (
                    infer_language_from_path(finding.path, fallback="all")
                )
                authoritative_guidelines = load_authoritative_guidelines(
                    finding.rule, guideline_lang
                )
                framework = repo_config.framework if repo_config else None
                repo_taste = load_repo_taste(
                    framework,
                    guideline_lang,
                    rule_family=derive_rule_family(finding.rule),
                )

                if use_claude_engine and cost_tracker.exceeded_limit():
                    _append_text(
                        log_file,
                        f"cost-limit: skipping claude fix for {finding.finding_id} "
                        f"({finding.rule}) — hard limit (${cost_tracker.cycle_total():.2f}) reached",
                    )
                    run_status = "fix-skipped:cost-limit-reached"
                    set_issue_status(issue, "fix_skipped", run_status)
                    counters.fixes_failed_verification += 1
                    return counters.to_deltas()

                # Model Governor resolution (ADR-0022 amendment 1). The helper
                # records a recommendation for EVERY Finding reaching this point
                # (not only Claude-routed) AND resolves the recommended tier to
                # a concrete model, injecting --model into the template. Under
                # empty operator config (ctx.discovery is None) the template is
                # returned unchanged and model_name == DEFAULT_ESTIMATE_LABEL —
                # byte-identical to alpha.6 (AC-P1-5). apply_claude_fix is
                # unchanged (AC-P1-3): the resolved template reaches it via
                # ClaudeFixRequest.claude_cmd_template below.
                from bluei.engine.model_governor import resolve_governed_model

                if getattr(args, "finding_id", None):
                    # The operator explicitly chose the engine for this one
                    # attempt; the governor must neither swap the model nor
                    # append ledger records here.
                    _gov_resolved = None
                    resolved_tmpl = args.claude_cmd_template
                    model_name = str(args.fix_engine)
                else:
                    _gov_rec, _gov_resolved, resolved_tmpl, model_name = (
                        resolve_governed_model(
                            finding=finding,
                            selection_fn=ctx.selection_fn,
                            pattern_store=ctx.pattern_store,
                            discovery=ctx.discovery,
                            base_template=args.claude_cmd_template,
                            ledger_path=ctx.governor_ledger_path,
                            run_id=ctx.run_id,
                        )
                    )

                if use_claude_engine:
                    # Counted at the actual call, after the cost-limit check,
                    # so a skipped attempt is never reported as an invocation.
                    counters.claude_invocations += 1
                    learning_enabled = (
                        not getattr(args, "no_learning", False)
                        and ctx.learning_mode != "paused"
                    )
                    model_request = ClaudeFixRequest(
                        worktree_path=worktree_path,
                        finding=finding,
                        baseline_checks={},
                        baseline_statuses=[
                            record.get("rc") for record in validation_baseline.values()
                        ],
                        allow_unchanged_baseline_failures=args.allow_unchanged_baseline_failures,
                        target_checks=target_checks,
                        claude_cmd_template=resolved_tmpl,
                        max_files_changed=args.max_files_changed,
                        max_loc_diff=args.max_loc_diff,
                        log_file=log_file,
                        findings_file=findings_file,
                        lessons_file=lessons_file if learning_enabled else None,
                        extra_prompt=extra_prompt,
                        pattern_store_path=(
                            Path(args.pattern_store_path)
                            if learning_enabled and args.pattern_store_path else None
                        ),
                        learned_patterns=learned_patterns,
                        authoritative_guidelines=authoritative_guidelines,
                        repo_taste=repo_taste,
                    )
                    rc, claude_output, prompt_file = apply_claude_fix(model_request)
                    cost_tracker.record_invocation(
                        model=model_name,
                        input_tokens=3000,
                        output_tokens=300,
                        rates={
                            "input_per_1k": _gov_resolved.input_per_1k,
                            "output_per_1k": _gov_resolved.output_per_1k,
                        }
                        if _gov_resolved is not None
                        else None,
                    )
                    if rc != 0:
                        run_status = "fix-failed-verification:claude-command-failed"
                        set_issue_status(issue, "fix_failed_verification", run_status)
                        counters.fixes_failed_verification += 1
                        if (
                            args.live_github_actions
                            and issue_number is not None
                            and not args.dry_run
                        ):
                            gh_issue_comment(
                                gh_repo_slug,
                                issue_number,
                                (
                                    "Claude autofix command failed "
                                    f"(rc={rc}) for {finding.rule} in {finding.path}:{finding.line}. "
                                    f"Prompt: {prompt_file}. Output: {(claude_output or '<empty>')[:300]}"
                                ),
                                cwd=repo_path,
                            )
                        current_entry = state.get("finding_activity", {}).get(
                            finding.finding_id, {}
                        )
                        current_failures = current_entry.get("failure_count", 0)
                        mark_finding_activity(
                            state=state,
                            finding_ids=[finding.finding_id],
                            action="fix-failed-verification",
                            failure_count=current_failures + 1,
                            last_error=f"claude rc={rc}",
                        )
                        return counters.to_deltas()
                else:
                    options = {}
                    if (
                        repo_config is not None and repo_config.id
                        and ctx.learning_mode in {"active", "audit_only"} and not args.live_github_actions
                        and not args.dry_run and not getattr(args, "finding_id", None)
                        and not getattr(args, "no_learning", False)
                        and canonical_ruff_rule(finding.rule) == "ruff-b904"
                    ):
                        from bluei.app.config import WORKSPACE
                        from bluei.engine.lifecycle import start_retained_autofix

                        retained_attempt = start_retained_autofix(
                            workspace=WORKSPACE, worktree=worktree_path,
                            finding=finding, repo_id=repo_config.id, log_file=log_file,
                        )
                        if retained_attempt is not None and ctx.learning_mode == "active":
                            options["retained_state"] = (
                                ctx.state_file.parent, repo_config.id, repo_config.baseline_checks,
                                retained_attempt[0],
                            )
                    applied = apply_autofix(
                        worktree_path, finding, log_file, pattern_store_path=None, **options,
                    )
                    ordinary_autofix = applied
                    if not applied:
                        from bluei.engine.context_fix import record_context_failure
                        from bluei.engine.reforge import get_context_rule, match_context

                        # Contextual fallback repeats this same transformation or
                        # invokes a model outside the chosen deterministic lane.
                        ctx_rule = get_context_rule(finding.rule)
                        matched_ctx = match_context(finding.path, ctx_rule) if ctx_rule else None
                        failures_path = ctx.state_file.parent / "context_failures.jsonl"
                        record_context_failure(
                            failures_path, finding.rule, finding.path,
                            matched_ctx.framework if matched_ctx else "",
                            matched_ctx.fix_strategy if matched_ctx else "deterministic",
                        )
                    if not applied:
                        run_status = "fix-noop"
                        set_issue_status(
                            issue,
                            "fix_failed_verification",
                            "autofix could not modify target pattern",
                        )
                        counters.fixes_failed_verification += 1
                        if finding.finding_id:
                            increment_fix_attempt(
                                finding.finding_id,
                                findings_file,
                                f"autofix no-op for rule={finding.rule}",
                            )
                        if (
                            args.live_github_actions
                            and issue_number is not None
                            and not args.dry_run
                        ):
                            gh_issue_comment(
                                gh_repo_slug,
                                issue_number,
                                f"Autofix could not update pattern for {finding.rule} in {finding.path}:{finding.line}.",
                                cwd=repo_path,
                            )
                        current_entry = state.get("finding_activity", {}).get(
                            finding.finding_id, {}
                        )
                        current_failures = current_entry.get("failure_count", 0)
                        mark_finding_activity(
                            state=state,
                            finding_ids=[finding.finding_id],
                            action="fix-failed-verification",
                            failure_count=current_failures + 1,
                            last_error=f"autofix no-op rule={finding.rule}",
                        )
                        return counters.to_deltas()

        # Dry Replay phase (ADR-0011) — counterfactual evidence collection for
        # matched-but-not-selected Patterns. Restores original → applies each
        # candidate → validates → records outcome → restores winner. Worktree
        # state is unchanged after this phase. Guarded so it stays inert when
        # learning is paused, no pattern store, or no checkpointed content.
        if (
            ctx.learning_mode != "paused"
            and _dr_original_content is not None
            and pattern_store is not None
            and finding.path
        ):
            _dr_target = worktree_path / finding.path
            _dr_winner_content = (
                _dr_target.read_text(encoding="utf-8") if _dr_target.exists() else None
            )

            if _dr_winner_content is not None:
                from bluei.engine.dry_replay import (
                    collect_dry_replay_candidates,
                    run_dry_replay,
                )

                _dr_winner_pid = replay_pid if replay_succeeded else None
                _dr_candidates = collect_dry_replay_candidates(
                    finding,
                    pattern_store,
                    ctx.governance_state,
                    winner_pattern_id=_dr_winner_pid,
                )

                _dr_cap = 20  # default; TODO: read from config
                _dr_path = ctx.state_file.parent / "dry_replay.jsonl"

                _dr_count = run_dry_replay(
                    finding,
                    _dr_candidates,
                    worktree_path,
                    _dr_original_content,
                    _dr_winner_content,
                    PER_REPO_BASELINE_CHECKS,
                    log_file,
                    ctx.run_id,
                    _dr_path,
                    cap=_dr_cap,
                )

                # cap-hit tracking surfaced to finalize
                ctx._dry_replay_performed = (
                    getattr(ctx, "_dry_replay_performed", 0) + _dr_count
                )
                ctx._dry_replay_capped = len(_dr_candidates) > _dr_cap

        current_head = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=worktree_path,
            capture_output=True, text=True, timeout=60, check=True,
        ).stdout.strip()
        if current_head != candidate_base:
            run_status = "fix-failed-verification:candidate-changed-head"
            set_issue_status(issue, "fix_failed_verification", run_status)
            counters.fixes_failed_verification += 1
            counters.blocked_reasons.append(run_status)
            return counters.to_deltas()
        try:
            files_changed, loc_diff = diff_stats(worktree_path)
        except (OSError, ValueError, subprocess.SubprocessError):
            run_status = "fix-failed-verification:candidate-diff-unavailable"
            set_issue_status(issue, "fix_failed_verification", run_status)
            counters.fixes_failed_verification += 1
            counters.blocked_reasons.append(run_status)
            return counters.to_deltas()
        _append_text(
            log_file,
            f"fix-scope-stats: files_changed={files_changed} loc_diff={loc_diff}",
        )

        if files_changed == 0 and loc_diff == 0:
            vfc_result = verify_fix_closed(
                worktree_path,
                finding,
                log_file,
                docs_index_file=docs_index_file,
                **_verify_kwargs,
            )
            verified_without_changes = vfc_result.is_closed
            if verified_without_changes:
                set_issue_status(
                    issue,
                    "resolved_verified",
                    "finding already closed on branch; no code change needed",
                )
                if (
                    args.live_github_actions
                    and issue_number is not None
                    and not args.dry_run
                ):
                    gh_issue_comment(
                        gh_repo_slug,
                        issue_number,
                        "Finding no longer reproduces on the current branch. Closing without a new PR.",
                        cwd=repo_path,
                    )
                    gh_issue_close(
                        gh_repo_slug,
                        issue_number,
                        "Resolved by existing branch state; no additional change required.",
                        cwd=repo_path,
                    )
                mark_finding_activity(
                    state=state,
                    finding_ids=[finding.finding_id],
                    action="resolved-noop-verified",
                )
                return counters.to_deltas()

        if files_changed > args.max_files_changed or loc_diff > args.max_loc_diff:
            run_status = IssueStatus.NEEDS_HUMAN_SCOPE_LIMIT_EXCEEDED.value
            counters.blocked_reasons.append(run_status)
            set_issue_status(issue, "fix_failed_verification", run_status)
            counters.fixes_failed_verification += 1
            if (
                args.live_github_actions
                and issue_number is not None
                and not args.dry_run
            ):
                gh_issue_comment(
                    gh_repo_slug,
                    issue_number,
                    f"Fix exceeded scope limits (files={files_changed}, loc={loc_diff}); needs human follow-up.",
                    cwd=repo_path,
                )
            # Signal orchestrator to break out of the loop (preserves original break).
            raise _BreakLoop(counters.to_deltas())

        from bluei.engine.repair_acceptance import candidate_signature

        try:
            checked_candidate = candidate_signature(worktree_path)
        except (OSError, ValueError, subprocess.SubprocessError):
            run_status = "fix-failed-verification:candidate-diff-unavailable"
            set_issue_status(issue, "fix_failed_verification", run_status)
            counters.fixes_failed_verification += 1
            counters.blocked_reasons.append(run_status)
            return counters.to_deltas()

        post_fix_results = run_named_checks(
            repo_path=worktree_path,
            checks=PER_REPO_BASELINE_CHECKS,
            log_file=log_file,
            phase="post-fix",
            environment_repo=repo_path,
        )
        target_results = (
            run_named_checks(
                repo_path=worktree_path,
                checks=target_checks,
                log_file=log_file,
                phase="target-check",
                environment_repo=repo_path,
            )
            if target_checks
            else {}
        )

        validation_result = run_validation_gate(
            repo_path=worktree_path,
            worktree_path=worktree_path,
            checks=PER_REPO_BASELINE_CHECKS,
            baseline_results=validation_baseline,
            post_fix_results=post_fix_results,
            target_results=target_results,
            allow_unchanged_baseline_failures=args.allow_unchanged_baseline_failures,
            log_file=log_file,
        )
        checks_ok = (
            validation_result.get("passed", False)
            and validation_result.get("qualified", False)
        )
        validation_reason = validation_result.get("message", "")
        if not checks_ok:
            run_status = (
                f"{IssueStatus.NEEDS_HUMAN_VALIDATION_FAILED.value}:{validation_reason}"
            )
            counters.blocked_reasons.append(run_status)
            set_issue_status(issue, "fix_failed_verification", run_status)
            counters.fixes_failed_verification += 1
            if (
                args.live_github_actions
                and issue_number is not None
                and not args.dry_run
            ):
                gh_issue_comment(
                    gh_repo_slug,
                    issue_number,
                    f"Validation gate failed after autofix ({validation_reason}); keeping issue open for manual intervention.",
                    cwd=repo_path,
                )
            raise _BreakLoop(counters.to_deltas())

        vfc_result = verify_fix_closed(
            worktree_path,
            finding,
            log_file,
            docs_index_file=docs_index_file,
            **_verify_kwargs,
        )
        verified = vfc_result.is_closed
        if not verified:
            run_status = "fix-failed-verification"
            set_issue_status(
                issue,
                "fix_failed_verification",
                "detector still firing after fix + validation",
            )
            counters.fixes_failed_verification += 1
            if (
                args.live_github_actions
                and issue_number is not None
                and not args.dry_run
            ):
                gh_issue_comment(
                    gh_repo_slug,
                    issue_number,
                    "Post-fix verification failed: detector still firing.",
                    cwd=repo_path,
                )
            current_entry = state.get("finding_activity", {}).get(
                finding.finding_id, {}
            )
            current_failures = current_entry.get("failure_count", 0)
            mark_finding_activity(
                state=state,
                finding_ids=[finding.finding_id],
                action="fix-failed-verification",
                failure_count=current_failures + 1,
                last_error="detector still firing after fix",
            )
            return counters.to_deltas()

        try:
            candidate_unchanged = candidate_signature(worktree_path) == checked_candidate
        except (OSError, ValueError, subprocess.SubprocessError):
            candidate_unchanged = False
        if not candidate_unchanged:
            run_status = "fix-failed-verification:candidate-changed-during-validation"
            set_issue_status(issue, "fix_failed_verification", run_status)
            counters.fixes_failed_verification += 1
            counters.blocked_reasons.append(run_status)
            return counters.to_deltas()

        selected_repair = bool(getattr(args, "finding_id", None))
        if selected_repair or not args.live_github_actions or args.dry_run:
            from bluei.engine.repair_acceptance import retain_candidate_patch

            try:
                _patch_prefix = "selected-fix" if selected_repair else "local-fix"
                _patch_path = retain_candidate_patch(
                    worktree_path=worktree_path, output_dir=ctx.state_file.parent,
                    identity=finding.finding_id, prefix=_patch_prefix,
                    expected_signature=checked_candidate,
                )
                from bluei.engine.retained_patches import PROVENANCE_KEY, build_provenance

                # Record what a later apply needs to verify the exact bytes:
                # digest, base commit, the checks validation actually ran and
                # the validation policy it used.
                issue[PROVENANCE_KEY] = build_provenance(
                    patch_path=_patch_path, state_dir=ctx.state_file.parent,
                    base=candidate_base, checks=PER_REPO_BASELINE_CHECKS,
                    prefix=_patch_prefix, finding_ids=[finding.finding_id],
                    issue_ids=[issue.get("id") or issue.get("finding_id")],
                    allow_unchanged_baseline_failures=bool(
                        getattr(args, "allow_unchanged_baseline_failures", False)
                    ),
                    discovery_scope=getattr(args, "discovery_scope", "repository"),
                )
                # One pending pointer at a time: an older selected or batch
                # pointer must not shadow the patch recorded just now.
                for _stale_key in ("verified_fix_patch", "selected_fix_patch"):
                    issue.pop(_stale_key, None)
                issue["selected_fix_patch" if selected_repair else "verified_fix_patch"] = str(_patch_path)
                set_issue_status(issue, "open", "candidate patch verified; source finding remains open until applied")
                if issue in ctx.issues_data.get("issues", []):
                    from bluei.engine.state import save_issues

                    save_issues(ctx.issues_file, ctx.issues_data)
            except (OSError, ValueError, subprocess.SubprocessError) as _patch_exc:
                counters.fixes_failed_verification += 1
                set_issue_status(issue, "fix_failed_verification", f"patch retention failed: {_patch_exc}")
                counters.blocked_reasons.append("repair patch could not be retained")
                return counters.to_deltas()
            mark_finding_activity(state=state, finding_ids=[finding.finding_id], action="patch-verified")
            counters.fixes_verified += 1
            run_status = "selected-patch-verified" if selected_repair else "local-patch-verified"
            _append_text(log_file, f"{_patch_prefix}-patch: path={_patch_path}")
            accepted_artifact = True
            if (
                ordinary_autofix and not selected_repair and not args.dry_run
                and ctx.learning_mode != "paused" and not getattr(args, "no_learning", False)
                and getattr(args, "pattern_store_path", None) and repo_config is not None
                and repo_config.baseline_checks
                and list(PER_REPO_BASELINE_CHECKS.values()) == repo_config.baseline_checks
                and all(r.get("available") is True and r.get("rc") == 0
                        for r in (*post_fix_results.values(), *target_results.values()))
            ):
                from bluei.app.config import WORKSPACE
                from bluei.engine.lifecycle import record_retained_autofix

                record_retained_autofix(
                    worktree=worktree_path, patch_path=_patch_path, base=candidate_base,
                    finding=finding, repo_id=repo_config.id, workspace=WORKSPACE,
                    state_dir=ctx.state_file.parent, log_file=log_file,
                    attempt=retained_attempt,
                )
        else:
            finalize_result = _finalize_pr_for_issue(
                issue=issue,
                issue_github=issue_github,
                issue_number=issue_number,
                issue_url=issue_url,
                finding=finding,
                worktree_path=worktree_path,
                worktree_branch=worktree_branch,
                repo_path=repo_path,
                gh_repo_slug=gh_repo_slug,
                log_file=log_file,
                args=args,
                state=state,
                safety_config=safety_config,
                repo_config=repo_config,
            )
            counters.fixes_verified += finalize_result.fixes_verified_delta
            counters.fixes_failed_verification += (
                finalize_result.fixes_failed_verification_delta
            )
            counters.created_prs += finalize_result.created_prs_delta
            counters.open_prs += finalize_result.open_prs_delta
            counters.blocked_reasons.extend(finalize_result.blocked_reasons_additions)
            run_status = finalize_result.run_status
            if finalize_result.should_break:
                raise _BreakLoop(counters.to_deltas())
            accepted_artifact = finalize_result.success and finalize_result.pr_number is not None

        if accepted_artifact:
            for record in cascade_acceptance:
                confirm = record.get("confirm")
                if confirm is not None:
                    confirm()
            if model_request is not None:
                record_accepted_fix(model_request)
            if replay_succeeded and replay_pid and ctx.learning_mode != "paused":
                from bluei.engine.pattern_store import ReplayOutcome

                pattern_store.record_replay_outcome(replay_pid, ReplayOutcome.HIT)
                saved = cost_tracker.estimate_invocation_cost(
                    "claude-sonnet-4", input_tokens=4000, output_tokens=2000,
                )
                cost_tracker.record_pattern_replay_savings(
                    model="claude-sonnet-4", saved_cost=saved,
                    pattern_id=replay_pid, rule=finding.rule,
                )
                ctx.ledger_records.append({
                    "cycle": args.run_phase, "finding_id": finding.finding_id,
                    "rule": finding.rule, "stages_tried": [],
                    "final_stage": "pattern-replay", "outcome": "resolved_deterministic",
                    "via": "standalone-replay", "pattern_id": replay_pid,
                    "latency_ms": _replay_latency_ms, "timestamp": now_iso(),
                })

    finally:
        remove_worktree(
            worktree_path=worktree_path,
            repo_path=repo_path,
            branch=worktree_branch,
            delete_branch=not args.live_github_actions,
            log_file=log_file,
        )
        _append_text(log_file, f"cleanup: branch={worktree_branch} status={run_status}")

    return counters.to_deltas()


def execute_structural_entry(ctx, item, finding, baseline_results, idx):
    """Execute one explicitly eligible durable item through the qualified solo path."""
    from bluei.engine.governance import resolve_learning_mode
    from bluei.app.config import load_global_config

    _project_repo_safety(ctx)
    ctx.learning_mode = (
        "paused" if getattr(ctx.args, "no_learning", False)
        else resolve_learning_mode(load_global_config())
    )
    matches = [issue for issue in ctx.issues_data.get("issues", [])
               if issue.get("finding_id") == finding.finding_id]
    if len(matches) > 1:
        raise ValueError("ambiguous structural finding issues")
    if matches:
        issue = matches[0]
    else:
        issue = dict(finding.to_dict(), issue_id=f"refactor-{item.work_id}",
                     status="open", github={}, history=[])
        ctx.issues_data.setdefault("issues", []).append(issue)
    if issue.get("verified_fix_patch") or issue.get("selected_fix_patch"):
        return _IssueCounters.from_ctx(ctx).to_deltas(), issue
    if count_failed_fix_attempts(issue) >= ctx.args.max_fix_attempts_per_issue:
        raise ValueError("structural finding exhausted its configured attempt limit")
    try:
        delta = _process_one_issue(ctx, idx, issue, finding, baseline_results)
    except _BreakLoop as exc:
        delta = exc.args[0]
    for name in CounterDeltas.__dataclass_fields__:
        setattr(ctx, name, getattr(delta, name))
    return delta, issue


def _project_repo_safety(ctx: "RunContext") -> None:
    """Match registered checkout paths, preserving injected policy; fail closed."""
    if getattr(ctx, "safety_config", None) is not None:
        return
    config = getattr(ctx, "repo_config", None)
    if config is not None:
        ctx.safety_config = config.safety
        return

    import logging
    import yaml

    from bluei.app.config import ConfigManager

    try:
        manager = ConfigManager()
        checkout = ctx.repo_path.resolve()
        # registry.yaml retains identity even when its config is missing/broken.
        try:
            with (manager.workspace / "registry.yaml").open() as stream:
                registry = yaml.safe_load(stream)
        except FileNotFoundError:
            registry = {"repos": []}
        identities = {}
        for entry in registry["repos"]:
            name, path = entry["name"], Path(entry["path"]).resolve()
            if name in identities and identities[name] != path:
                raise ValueError(f"Conflicting registration identity for {name}")
            identities[name] = path
        registered_names = {name for name, path in identities.items() if path == checkout}

        matches = {}
        for name in manager.list_repo_configs():
            # Registry identity proves these configs unrelated even when broken.
            if name in identities and identities[name] != checkout:
                continue
            # Unmapped configs can still be config-only aliases of this checkout;
            # inspect them to detect ambiguity, failing closed if unreadable.
            candidate = manager.load_repo_config(name)
            if candidate is None or not isinstance(candidate.safety, dict):
                raise ValueError(f"Cannot load registration {name}")
            if Path(candidate.path).resolve() == checkout:
                matches[name] = candidate
        if len(matches) > 1 or (registered_names and registered_names != set(matches)):
            raise ValueError("Missing or ambiguous checkout registration")
        config = next(iter(matches.values()), None)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, yaml.YAMLError) as exc:
        # Unknown identity is not permission to borrow a same-basename policy.
        ctx.safety_config = {"mode": "observe", "block_push": True}
        logging.getLogger(__name__).warning(
            "repository safety: cannot resolve registration for %s; "
            "using fail-closed observe policy: %s", ctx.repo_path, exc,
        )
        return

    ctx.repo_config = config
    ctx.safety_config = (
        config.safety if config is not None else {"mode": "observe", "block_push": True}
    )


def run_pr_cycle_phase(*args, **kwargs) -> Dict[str, Any]:
    """Run the PR cycle: queue candidates, apply fixes, create PRs."""
    if args:
        ctx = args[0]
    else:
        ctx = RunContext(
            args=kwargs["args"],
            repo_path=kwargs["repo_path"],
            findings_file=kwargs["findings_file"],
            log_file=kwargs["log_file"],
            worktree_root=kwargs["worktree_root"],
            gh_repo_slug=kwargs["gh_repo_slug"],
            review_state_file=kwargs["review_state_file"],
            docs_index_file=kwargs["docs_index_file"],
            lessons_file=kwargs["lessons_file"],
            state=kwargs["state"],
            issues_data=kwargs["issues_data"],
            eligible_findings=kwargs["eligible_findings"],
            findings=kwargs["findings"],
            PER_REPO_BASELINE_CHECKS=kwargs["PER_REPO_BASELINE_CHECKS"],
            cost_tracker=kwargs["cost_tracker"],
            pattern_store=kwargs["pattern_store"],
            created_prs=kwargs["created_prs"],
            open_prs=kwargs["open_prs"],
            fix_attempts=kwargs["fix_attempts"],
            fixes_verified=kwargs["fixes_verified"],
            fixes_failed_verification=kwargs["fixes_failed_verification"],
            issues_escalated_max_retries=kwargs["issues_escalated_max_retries"],
            claude_invocations=kwargs["claude_invocations"],
            deterministic_invocations=kwargs["deterministic_invocations"],
            blocked_reasons=kwargs["blocked_reasons"],
        )
    repo_path = ctx.repo_path
    findings_file = ctx.findings_file
    log_file = ctx.log_file
    gh_repo_slug = ctx.gh_repo_slug
    review_state_file = ctx.review_state_file
    args = ctx.args
    state = ctx.state
    issues_data = ctx.issues_data
    eligible_findings = ctx.eligible_findings
    findings = ctx.findings
    PER_REPO_BASELINE_CHECKS = ctx.PER_REPO_BASELINE_CHECKS
    created_prs = ctx.created_prs
    open_prs = ctx.open_prs
    fix_attempts = ctx.fix_attempts
    fixes_verified = ctx.fixes_verified
    fixes_failed_verification = ctx.fixes_failed_verification
    issues_escalated_max_retries = ctx.issues_escalated_max_retries
    claude_invocations = ctx.claude_invocations
    deterministic_invocations = ctx.deterministic_invocations
    blocked_reasons = ctx.blocked_reasons

    # Governance State projection (ADR-0008): read-time view of the
    # approval_records.jsonl trail. Empty until the first record is written
    # (substrate no-op — is_governance_active returns True for all refs).
    from bluei.engine.governance import (
        _read_trail,
        project_governance_state,
        resolve_learning_mode,
    )
    from bluei.engine.jsonl import read_jsonl

    # Torn-trail visibility (D2-H2): route the projection's trail read
    # through _read_trail so torn/corrupt lines are counted and loudly
    # warned instead of silently dropped by read_jsonl(skip_errors=True).
    _approval_records, _ = _read_trail(
        ctx.state_file.parent / "approval_records.jsonl"
    )
    ctx.governance_state = project_governance_state(_approval_records)

    # Share repository identity and safety policy with merge-only cycles.
    _project_repo_safety(ctx)

    # Learning mode (ADR-0013): resolve the global tri-state ceiling once at
    # cycle start. Defaults to ``active`` when no config.yaml is present.
    from bluei.app.config import load_global_config

    if getattr(args, "no_learning", False):
        ctx.learning_mode = "paused"
        ctx.pattern_store = None
        args.pattern_store_path = None
    else:
        ctx.learning_mode = resolve_learning_mode(load_global_config())

    queue_fresh_findings = ctx.findings if ctx.run_issue_cycle else None
    if not ctx.run_issue_cycle and getattr(args, "run_phase", "") == "pr-cycle":
        from bluei.engine.discovery import discover_findings
        from bluei.engine.state import append_findings

        ctx.detector_outcomes = {}
        queue_fresh_findings = discover_findings(
            repo_path, log_file=log_file, docs_index_file=ctx.docs_index_file,
            outcomes=ctx.detector_outcomes,
            discovery_scope=getattr(args, "discovery_scope", "repository"),
        )
        append_findings(findings_file, queue_fresh_findings)

    # Restrict the walk before any unrelated issue can be mutated.
    selected_id = getattr(args, "finding_id", None)
    selected_error = ""
    _walk_issues_data = issues_data
    _selected_fresh_finding = None
    if selected_id is not None:
        try:
            _source_status = subprocess.run(
                ["git", "status", "--porcelain=v1", "--untracked-files=all"], cwd=str(repo_path),
                capture_output=True, timeout=30,
            )
            _source_dirty = _source_status.returncode != 0 or bool(_source_status.stdout.strip())
        except (OSError, subprocess.TimeoutExpired):
            _source_dirty = True
        _fresh = [
            f
            for f in ctx.eligible_findings
            if f.finding_id == selected_id
        ]
        if (
            getattr(args, "run_phase", "orchestrated") != "orchestrated"
            or getattr(args, "discovery_scope", "repository") != "python"
            or str(getattr(args, "fix_engine", "")) not in ("claude", "opencode")
            or getattr(args, "live_github_actions", False)
            or not getattr(args, "no_learning", False)
            or _source_dirty
            or len(_fresh) != 1
            or any(record.get("status") in {"failed", "unavailable"}
                   for record in ctx.detector_outcomes.values())
            or not responsible_detector_ran(_fresh[0].rule, ctx.detector_outcomes)
        ):
            selected_error = (
                f"selected finding {selected_id} is not a single fresh eligible "
                "model-lane finding of a local scoped run"
            )
        else:
            _matching = [
                issue
                for issue in issues_data.get("issues", [])
                if (
                    _f := finding_from_issue_record(issue)
                )
                is not None
                and _f.finding_id == selected_id
            ]
            if not _matching and args.dry_run:
                _selected_fresh_finding = _fresh[0]
                _reasons = _preview_ineligibility_reasons(
                    None, _selected_fresh_finding, args
                )
                if _reasons:
                    selected_error = "; ".join(_reasons)
                _walk_issues_data = {"issues": []}
            elif len(_matching) != 1:
                selected_error = (
                    f"selected finding {selected_id} must map to exactly one "
                    "issue in the fresh queue"
                )
            else:
                _walk_issues_data = dict(issues_data)
                _walk_issues_data["issues"] = _matching
                _selected_fresh_finding = _fresh[0]
                _reasons = _preview_ineligibility_reasons(
                    _matching[0], _selected_fresh_finding, args
                )
                if _reasons:
                    selected_error = "; ".join(_reasons)

    queue_candidates, _escalated = _select_candidates(
        repo_path=repo_path,
        findings_file=findings_file,
        log_file=log_file,
        gh_repo_slug=gh_repo_slug,
        args=args,
        issues_data={"issues": []} if selected_id is not None else _walk_issues_data,
        fresh_findings=queue_fresh_findings,
        detector_outcomes=ctx.detector_outcomes,
        blocked_reasons=blocked_reasons,
    )
    issues_escalated_max_retries += _escalated

    if selected_id is not None and not selected_error and not args.dry_run:
        queue_candidates = [(_matching[0], _selected_fresh_finding)]
    if selected_error or (selected_id is not None and args.dry_run):
        if selected_error:
            _append_text(log_file, f"pr-cycle: fail-closed: {selected_error}")
            blocked_reasons.append(selected_error)
        else:
            _append_text(log_file, f"selected-repair-preview: {selected_id}; no model invoked")
        return {
            "created_prs": created_prs,
            "open_prs": open_prs,
            "fix_attempts": fix_attempts,
            "fixes_verified": fixes_verified,
            "fixes_failed_verification": fixes_failed_verification,
            "issues_escalated_max_retries": issues_escalated_max_retries,
            "claude_invocations": claude_invocations,
            "deterministic_invocations": deterministic_invocations,
            "blocked_reasons": blocked_reasons,
            "state": state,
            "issues_data": issues_data,
            "eligible_findings": eligible_findings,
            "selected_error": selected_error,
        }

    if not queue_candidates:
        _append_text(log_file, "pr-cycle: no eligible issue-queue items for autofix")

    baseline_results: Dict[str, Dict[str, Any]] = {}
    if queue_candidates:
        baseline_results = run_named_checks(
            repo_path=repo_path,
            checks=PER_REPO_BASELINE_CHECKS,
            log_file=log_file,
            phase="baseline-main",
        )
        baseline_failures = [
            name
            for name, result in baseline_results.items()
            if result.get("rc") is None or int(result.get("rc", 1)) != 0
        ]
        if baseline_failures:
            _append_text(
                log_file,
                f"baseline-main: failing_checks={','.join(baseline_failures)}",
            )
        else:
            _append_text(log_file, "baseline-main: all checks passing")

    current_branch = get_branch(repo_path)
    if current_branch == "main" and not args.allow_main_commit:
        _append_text(
            log_file,
            "safety: main branch direct commit blocked; using isolated worktree branch",
        )

    if (
        getattr(args, "batch_pr_enabled", False)
        and selected_id is None
        and queue_candidates
    ):
        from bluei.engine.batch_pr import (
            group_findings_for_batch,
            parse_pr_count,
            process_batch as _process_batch,
        )
        from bluei.engine.state import save_batch_record as _save_batch_record

        _batch_rules = _load_batch_rules_for_args(args)
        _batch_groups = group_findings_for_batch(queue_candidates, _batch_rules)
        _append_text(
            log_file,
            f"batch-cycle: {len(_batch_groups)} batch groups from {len(queue_candidates)} candidates",
        )

        _solo_items = []
        for _bg in _batch_groups:
            if _bg.is_solo:
                _solo_items.append((_bg.issues[0], _bg.findings[0]))
            else:
                if created_prs >= args.max_prs_per_run:
                    break
                ok, reason = guard_open_prs(open_prs, args.open_prs_cap)
                _append_text(log_file, reason)
                if not ok:
                    blocked_reasons.append(reason)
                    break
                _pr_budget = [
                    min(
                        args.max_prs_per_run - created_prs,
                        args.open_prs_cap - open_prs,
                    )
                ]
                _batch_result = _process_batch(
                    batch=_bg,
                    repo_path=repo_path,
                    args=args,
                    log_file=log_file,
                    safety_config=ctx.safety_config,
                    repo_config=ctx.repo_config,
                    selection_fn=ctx.selection_fn,
                    governor_ledger_path=ctx.governor_ledger_path,
                    run_id=ctx.run_id,
                    discovery=ctx.discovery,
                    cost_tracker=ctx.cost_tracker,
                    pr_budget=_pr_budget,
                    baseline_checks=PER_REPO_BASELINE_CHECKS,
                    repo_baseline_results=baseline_results,
                    docs_index_file=ctx.docs_index_file,
                    artifact_dir=ctx.state_file.parent / "batch-patches",
                )
                _success, _detail = _batch_result
                _batch_metrics = getattr(_batch_result, "metrics", None)
                if _batch_metrics is not None:
                    fix_attempts += _batch_metrics.attempts
                    deterministic_invocations += _batch_metrics.deterministic_fixes
                    claude_invocations += _batch_metrics.model_fixes
                    fixes_verified += _batch_metrics.verified_fixes
                    fixes_failed_verification += max(
                        0, _batch_metrics.attempts - _batch_metrics.verified_fixes,
                    )
                    created_prs += _batch_metrics.prs_created
                    open_prs += _batch_metrics.prs_created
                    if _batch_metrics.issue_patches:
                        from bluei.engine.state import save_issues

                        save_issues(ctx.issues_file, issues_data)
                if _success:
                    # Legacy callers return only PR detail; current batches carry
                    # exact artifact/member/backend counters independently.
                    if _batch_metrics is None:
                        _n_prs = parse_pr_count(_detail)
                        created_prs += _n_prs
                        open_prs += _n_prs
                    _bsf = Path(
                        getattr(args, "batch_state_file", str(DEFAULT_BATCH_STATE))
                    )
                    _save_batch_record(_bsf, _bg.to_record())
                    _append_text(log_file, f"batch-cycle: {_bg.batch_id} -> {_detail}")
                else:
                    _append_text(
                        log_file, f"batch-cycle: {_bg.batch_id} failed: {_detail}"
                    )
                    if _detail and _detail.startswith("batch repair unqualified:"):
                        print(f"[UNQUALIFIED] {_detail}")
                        blocked_reasons.append(_detail)
                        for _issue in _bg.issues:
                            set_issue_status(_issue, "open", _detail)

        _iteration_items = _solo_items
    else:
        _iteration_items = queue_candidates

    # Per-issue processing: delegate to _process_one_issue (extracted helper).
    for idx, (issue, finding) in enumerate(_iteration_items, start=1):
        if created_prs >= args.max_prs_per_run:
            break
        ok, reason = guard_open_prs(open_prs, args.open_prs_cap)
        _append_text(log_file, reason)
        if not ok:
            blocked_reasons.append(reason)
            break
        # Sync ctx counters from current locals so _process_one_issue's
        # from_ctx seeding and abort snapshots see cumulative counts.
        ctx.created_prs = created_prs
        ctx.open_prs = open_prs
        ctx.fix_attempts = fix_attempts
        ctx.fixes_verified = fixes_verified
        ctx.fixes_failed_verification = fixes_failed_verification
        ctx.claude_invocations = claude_invocations
        ctx.deterministic_invocations = deterministic_invocations
        ctx.blocked_reasons = list(blocked_reasons)
        _should_break = False
        try:
            _delta = _process_one_issue(
                ctx,
                idx,
                issue,
                finding,
                baseline_results,
            )
        except _BreakLoop as _exc:
            # Carry the aborted attempt's counters into the run metrics.
            _delta = _exc.args[0]
            _should_break = True
        created_prs = _delta.created_prs
        open_prs = _delta.open_prs
        fix_attempts = _delta.fix_attempts
        fixes_verified = _delta.fixes_verified
        fixes_failed_verification = _delta.fixes_failed_verification
        claude_invocations = _delta.claude_invocations
        deterministic_invocations = _delta.deterministic_invocations
        blocked_reasons = _delta.blocked_reasons
        if _should_break:
            break
    # end for

    # A selected run that made its one attempt but did not come back verified
    # is a public failure, not a silent no-op success. Dry-run previews finalize
    # without publishing and are exempt.
    if (
        selected_id is not None
        and not selected_error
        and not getattr(args, "dry_run", False)
        and fixes_verified < 1
    ):
        selected_error = (
            f"selected finding {selected_id} failed its single model attempt"
            if claude_invocations else
            f"selected finding {selected_id} did not produce an accepted patch; no model invoked"
        )
        blocked_reasons.append(selected_error)
        _append_text(log_file, f"pr-cycle: fail-closed: {selected_error}")

    # SPRT check (ADR-0012): batch-evaluate LLR for every Pattern that had
    # Dry Replays this cycle. Runs in both ``active`` and ``audit_only`` modes;
    # in ``audit_only`` the decisions are computed but NOT written (no
    # ApprovalRecords appended). ``paused`` skips everything.
    if ctx.learning_mode != "paused":
        from bluei.engine.sprt import run_sprt_check
        from bluei.engine.jsonl import append_jsonl as _sprt_append_jsonl

        _dr_path = ctx.state_file.parent / "dry_replay.jsonl"
        _ar_path = ctx.state_file.parent / "approval_records.jsonl"

        if _dr_path.exists():
            _dr_records = read_jsonl(_dr_path, skip_errors=True)
            _pattern_ids = list(
                set(r.get("pattern_id") for r in _dr_records if r.get("pattern_id"))
            )

            # Per-pattern rule families (ADR-0012 calibration): thread each
            # Pattern's stored family through to run_sprt_check so SPRT uses
            # per-family calibrated p_healthy/p_broken where a sane,
            # non-degenerate calibration entry exists. Missing patterns or
            # empty families map to None → config/defaults.
            _pattern_families: Dict[str, Optional[str]] = {}
            if ctx.pattern_store is not None:
                for _pid in _pattern_ids:
                    try:
                        _pat = ctx.pattern_store.get_pattern(_pid)
                    except Exception:
                        _pat = None
                    _pattern_families[_pid] = (
                        (getattr(_pat, "rule_family", "") or None)
                        if _pat is not None
                        else None
                    )

            _new_records = run_sprt_check(
                _pattern_ids,
                _dr_path,
                _ar_path,
                load_global_config(),
                pattern_families=_pattern_families,
            )

            # Only write decisions in active mode; audit_only computes but
            # does not fire (ADR-0013).
            if ctx.learning_mode == "active":
                for _record in _new_records:
                    _sprt_append_jsonl(_ar_path, _record)

    return {
        "created_prs": created_prs,
        "open_prs": open_prs,
        "fix_attempts": fix_attempts,
        "fixes_verified": fixes_verified,
        "fixes_failed_verification": fixes_failed_verification,
        "issues_escalated_max_retries": issues_escalated_max_retries,
        "claude_invocations": claude_invocations,
        "deterministic_invocations": deterministic_invocations,
        "blocked_reasons": blocked_reasons,
        "state": state,
        "issues_data": issues_data,
        "eligible_findings": eligible_findings,
        "selected_error": selected_error,
    }
