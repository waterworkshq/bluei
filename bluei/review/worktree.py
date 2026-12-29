"""Worktree — extracted from review.cycle for single-responsibility.

Worktree lifecycle: prep, remediation, validation, commit/push, cleanup.
"""

from __future__ import annotations

import json
import logging
import os
import stat
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

_logger = logging.getLogger(__name__)

from bluei.common.models import now_iso, ReviewMode
from bluei.review.types import ReviewCycleResult
from bluei.engine.worktree import get_worktree_branch
from bluei.engine.safety_gates import check_push_allowed
from bluei.engine.git_ops import diff_stats


class WorktreeMixin:
    def _prepare_worktree(
        self, snapshot: Dict[str, Any], dry_run: bool, preserve_dirty: bool = False
    ) -> Dict[str, Any]:
        pr_number = int(snapshot["pr_number"])
        branch = str(snapshot.get("branch") or "")
        path = self._review_worktree_path(pr_number)
        local_branch = f"qa-review-pr-{pr_number}"
        pr_ref = f"refs/remotes/origin/pr/{pr_number}/head"
        if dry_run:
            return {
                "worktree_path": str(path),
                "local_branch": local_branch,
                "prepared": False,
                "dry_run": True,
            }
        if path.exists():
            worktree_branch = get_worktree_branch(path)
            if worktree_branch != local_branch:
                _logger.warning(
                    f"worktree-stale: path={path} expected_branch={local_branch} "
                    f"actual_branch={worktree_branch} — force-recreating"
                )
                self._run_repo_cmd(
                    ["git", "worktree", "remove", "--force", str(path)],
                    cwd=self.provider.repo_path,
                )
            else:
                status_output = self._run_repo_cmd(
                    ["git", "status", "--porcelain"], cwd=path, check=False
                )
                if status_output.strip():
                    if preserve_dirty:
                        # Pending-push: the dirty worktree holds validated
                        # remediation changes awaiting operator push —
                        # recreating would silently discard them.
                        _logger.info(
                            f"worktree-preserved: path={path} "
                            "pending-push changes retained"
                        )
                        return {
                            "worktree_path": str(path),
                            "local_branch": local_branch,
                            "prepared": True,
                            "dry_run": False,
                            "preserved_dirty": True,
                        }
                    _logger.warning(f"worktree-dirty: path={path} — force-recreating")
                    self._run_repo_cmd(
                        ["git", "worktree", "remove", "--force", str(path)],
                        cwd=self.provider.repo_path,
                    )

        if not path.exists():
            fetched = False
            try:
                self._run_repo_cmd(
                    [
                        "git",
                        "fetch",
                        "origin",
                        f"pull/{pr_number}/head:{pr_ref}",
                    ],
                    cwd=self.provider.repo_path,
                )
                fetched = True
            except Exception:
                pass

            start_point = pr_ref
            if not fetched:
                self._run_repo_cmd(
                    ["git", "fetch", "origin", branch], cwd=self.provider.repo_path
                )
                start_point = f"origin/{branch}"

            try:
                self._run_repo_cmd(
                    [
                        "git",
                        "worktree",
                        "add",
                        "-B",
                        local_branch,
                        str(path),
                        start_point,
                    ],
                    cwd=self.provider.repo_path,
                )
            except Exception:
                if start_point != f"origin/{branch}" and branch:
                    self._run_repo_cmd(
                        ["git", "fetch", "origin", branch], cwd=self.provider.repo_path
                    )
                    self._run_repo_cmd(
                        [
                            "git",
                            "worktree",
                            "add",
                            "-B",
                            local_branch,
                            str(path),
                            f"origin/{branch}",
                        ],
                        cwd=self.provider.repo_path,
                    )
                else:
                    raise
        return {
            "worktree_path": str(path),
            "local_branch": local_branch,
            "prepared": True,
            "dry_run": False,
        }

    def _render_remediation_prompt(
        self, snapshot: Dict[str, Any], attempts_used: int
    ) -> str:
        actionables = snapshot.get("actionable_comments", [])
        mnemo_context = self._build_mnemo_review_context(snapshot=snapshot)
        lines = [
            "# QA-Agent Review Remediation Task",
            "",
            f"Repository: {self.repo.config.name}",
            f"PR: #{snapshot.get('pr_number')}",
            f"URL: {snapshot.get('pr_url')}",
            f"Branch: {snapshot.get('branch')}",
            f"Attempt: {attempts_used + 1}/{int(self.repo.config.review_care.get('max_attempts', 3))}",
            "",
            "## Actionable review feedback",
        ]
        if actionables:
            for item in actionables:
                lines.append(
                    f"- ({item.get('author', 'reviewer')}) {item.get('body', '')}"
                )
        else:
            lines.append(
                "- Reviewer requested changes; inspect unresolved review context carefully."
            )
        lines.extend(
            [
                "",
                "## Constraints",
                "- Make the smallest safe change that resolves the review feedback.",
                "- Preserve existing behavior unless the review feedback explicitly requires change.",
                "- Run relevant tests/build/type checks before finishing.",
                "- Do NOT rebase or force-push.",
                "- Exit non-zero if the feedback cannot be resolved safely.",
                "",
                "## Current mode",
                "- This prompt is generated as part of bounded review remediation planning.",
            ]
        )
        if mnemo_context:
            lines.extend(["", mnemo_context.rstrip()])
        return "\n".join(lines) + "\n"

    def _plan_remediation(
        self, snapshot: Dict[str, Any], review_record: Dict[str, Any], dry_run: bool
    ) -> Optional[Dict[str, Any]]:
        attempts_used = int(review_record.get("attempts_used", 0))
        prompt_path = self._prompt_path(int(snapshot["pr_number"]))
        if not dry_run:
            prompt_path.parent.mkdir(parents=True, exist_ok=True)
            prompt_path.write_text(
                self._render_remediation_prompt(snapshot, attempts_used),
                encoding="utf-8",
            )
        backend = self._render_backend_command(prompt_path)
        # A validated-but-unpushed worktree (pending push) must survive
        # re-planning — its changes are revalidated, not discarded. The
        # preserve kwarg is passed only when needed, so the call shape for
        # the ordinary path is unchanged.
        if str(review_record.get("last_action") or "") == "retry_pending_push":
            worktree = self._prepare_worktree(
                snapshot, dry_run=dry_run, preserve_dirty=True
            )
        else:
            worktree = self._prepare_worktree(snapshot, dry_run=dry_run)
        return {
            "status": "retry_prepared" if worktree.get("prepared") else "retry_planned",
            "prompt_file": str(prompt_path),
            "planned_at": snapshot["fetched_at"],
            "attempt_number": attempts_used + 1,
            "backend_command": backend,
            "worktree": worktree,
        }

    def _run_shell(
        self, command: str, cwd: Path, timeout_seconds: int = 900
    ) -> Dict[str, Any]:
        try:
            result = subprocess.run(
                ["bash", "-lc", command],
                cwd=str(cwd),
                text=True,
                capture_output=True,
                check=False,
                timeout=timeout_seconds,
            )
            return {
                "returncode": result.returncode,
                "stdout": (result.stdout or "").strip(),
                "stderr": (result.stderr or "").strip(),
                "timed_out": False,
            }
        except subprocess.TimeoutExpired as exc:
            return {
                "returncode": 124,
                "stdout": (exc.stdout or "").strip()
                if isinstance(exc.stdout, str)
                else "",
                "stderr": (exc.stderr or "").strip()
                if isinstance(exc.stderr, str)
                else "",
                "timed_out": True,
            }

    def _collect_changed_files(self, cwd: Path) -> List[str]:
        # Raw subprocess, NOT _run_repo_cmd: that helper strips stdout, which
        # deletes porcelain v1's leading status column (" M app.py" →
        # "M app.py") and corrupts the path extracted below ("pp.py").
        result = subprocess.run(
            ["git", "status", "--porcelain", "-z"],
            cwd=str(cwd),
            text=True,
            capture_output=True,
            check=False,
        )
        # -z emits raw unquoted NUL-separated paths; rename/copy records are
        # "XY dest\0orig\0". Only dest exists in the worktree.
        out = result.stdout or ""
        nul_mode = "\0" in out
        entries = out.split("\0") if nul_mode else out.splitlines()
        files: List[str] = []
        i = 0
        while i < len(entries):
            entry = entries[i]
            i += 1
            if len(entry) < 4:
                continue
            files.append(entry[3:])
            if nul_mode and ("R" in entry[:2] or "C" in entry[:2]):
                i += 1  # skip orig path token
        return files

    def _run_git_result(self, args: List[str], cwd: Path) -> Dict[str, Any]:
        result = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            text=True,
            capture_output=True,
            check=False,
        )
        return {
            "command": ["git", *args],
            "returncode": result.returncode,
            "stdout": (result.stdout or "").strip()[-2000:],
            "stderr": (result.stderr or "").strip()[-2000:],
        }

    def _cleanup_worktree(self, worktree_path: Path) -> Dict[str, Any]:
        result = subprocess.run(
            ["git", "worktree", "remove", "--force", str(worktree_path)],
            cwd=str(self.provider.repo_path),
            text=True,
            capture_output=True,
            check=False,
        )
        return {
            "returncode": result.returncode,
            "stdout": (result.stdout or "").strip()[-2000:],
            "stderr": (result.stderr or "").strip()[-2000:],
            "removed": result.returncode == 0,
        }

    def _apply_commit_push_boundary(
        self,
        worktree_path: Path,
        snapshot: Dict[str, Any],
        changed_files: List[str],
        allow_review_push: bool,
    ) -> Dict[str, Any]:
        branch = str(snapshot.get("branch") or "")
        result: Dict[str, Any] = {
            "status": "pending_operator_confirmation",
            "allow_review_push": allow_review_push,
            "target_branch": branch,
            "changed_files": list(changed_files),
        }
        if not allow_review_push:
            return result
        if not changed_files:
            result["status"] = "no_changes"
            return result

        # A03: declared scope caps (same config.limits source and defaults
        # as the solo lane) — an over-broad remediation is never committed.
        limits = getattr(self.repo.config, "limits", None) or {}
        try:
            max_files_changed = int(limits.get("max_files_changed", 5))
            max_loc_diff = int(limits.get("max_loc_diff", 200))
            files_changed, loc_diff = diff_stats(worktree_path)
            # git add commits untracked files too — count them against the cap.
            # Bounded 64KB chunks, never following symlinks or opening non-regular files.
            untracked = subprocess.run(
                ["git", "ls-files", "--others", "--exclude-standard", "-z"],
                cwd=str(worktree_path), capture_output=True, text=True,
                encoding="utf-8", errors="surrogateescape", timeout=60, check=True,
            ).stdout
            for raw_path in untracked.split("\0") if isinstance(untracked, str) else []:
                if not raw_path or files_changed > max_files_changed or loc_diff > max_loc_diff:
                    continue
                candidate = worktree_path / raw_path
                if not stat.S_ISREG(os.lstat(candidate).st_mode):
                    raise ValueError("non-regular untracked candidate cannot satisfy line-diff bound")
                fd = os.open(
                    candidate,
                    os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
                )
                files_changed += 1
                breaks = 0
                last = b"\n"
                with os.fdopen(fd, "rb") as stream:
                    if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                        raise ValueError("non-regular untracked candidate cannot satisfy line-diff bound")
                    while chunk := stream.read(65536):
                        if b"\0" in chunk:
                            raise ValueError("binary untracked candidate cannot satisfy line-diff bound")
                        breaks += chunk.count(b"\n")
                        last = chunk[-1:]
                        if loc_diff + breaks > max_loc_diff:
                            break
                loc_diff += breaks + (1 if last != b"\n" else 0)
        except (OSError, ValueError, TypeError, subprocess.SubprocessError):
            result["status"] = "blocked_by_scope"
            result["scope_reason"] = "diff-unavailable"
            return result
        if files_changed > max_files_changed or loc_diff > max_loc_diff:
            result["status"] = "blocked_by_scope"
            result["scope_reason"] = (
                f"scope-limit-exceeded files={files_changed}/{max_files_changed} "
                f"loc={loc_diff}/{max_loc_diff}"
            )
            return result
        result["scope"] = {
            "files_changed": files_changed,
            "loc_diff": loc_diff,
            "max_files_changed": max_files_changed,
            "max_loc_diff": max_loc_diff,
        }

        add_result = self._run_git_result(
            ["add", "--", *changed_files], cwd=worktree_path
        )
        result["git_add"] = add_result
        if add_result["returncode"] != 0:
            result["status"] = "commit_failed"
            return result

        commit_message = (
            f"bluei: address review feedback for PR #{int(snapshot['pr_number'])}"
        )
        commit_result = self._run_git_result(
            ["commit", "-m", commit_message], cwd=worktree_path
        )
        result["git_commit"] = commit_result
        if commit_result["returncode"] != 0:
            result["status"] = "commit_failed"
            return result

        # Safety gate: block direct pushes to protected branches (F1 coverage)
        safety_config = getattr(self.repo.config, "safety", None) or {}
        push_allowed, block_reason = check_push_allowed(branch, safety_config)
        if not push_allowed:
            result["status"] = "blocked_by_safety_gate"
            result["block_reason"] = block_reason
            result["target_branch"] = branch
            return result

        push_result = self._run_git_result(
            ["push", "origin", f"HEAD:{branch}"], cwd=worktree_path
        )
        result["git_push"] = push_result
        if push_result["returncode"] != 0:
            result["status"] = "push_failed"
            return result

        result["status"] = "pushed"
        if self.repo.config.review_care.get("cleanup_worktrees_after_push", True):
            result["cleanup"] = self._cleanup_worktree(worktree_path)
        return result

    def _run_validation(self, worktree_path: Path) -> Dict[str, Any]:
        from bluei.engine.validation import run_named_checks

        # A03/A10: configured repo baseline_checks only — no inference
        # fallback. Empty config is unqualified, mirroring the solo lane.
        commands = self.repo.config.baseline_checks
        if not commands:
            return {"ok": False, "results": [], "reason": "unqualified: no-validation-configured"}
        checks = {f"review-{idx}": cmd for idx, cmd in enumerate(commands)}
        observed = run_named_checks(
            worktree_path, checks, Path("/dev/null"), "review-validation",
            environment_repo=Path(self.repo.config.path),
        )
        results = [{
            "command": record["cmd"], "returncode": record["rc"],
            "stdout": record["output"][-2000:], "stderr": "",
            "available": record["available"],
        } for record in observed.values()]
        ok = all(record["available"] and record["rc"] == 0 for record in observed.values())
        return {"ok": ok, "results": results, "reason": "completed" if ok else "validation-failed-or-unavailable"}

    def _execute_prepared_remediation(
        self,
        remediation_plan: Dict[str, Any],
        review_record: Dict[str, Any],
        dry_run: bool,
        allow_review_push: bool = False,
        snapshot: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        if not remediation_plan:
            return {"status": "no_plan"}
        attempts_used_prior = int(review_record.get("attempts_used", 0))
        max_attempts = int(self.repo.config.review_care.get("max_attempts", 3))
        if attempts_used_prior >= max_attempts:
            return {
                "status": "retry_exhausted",
                "executed": False,
                "attempts_used": attempts_used_prior,
            }
        worktree_path = Path(
            (remediation_plan.get("worktree") or {}).get("worktree_path", "")
        )
        if dry_run or not worktree_path:
            return {
                "status": remediation_plan.get("status", "retry_planned"),
                "executed": False,
                "attempts_used": attempts_used_prior,
            }

        # F1/F4: HEAD identity is a precondition, not an optional check. A
        # worktree we cannot inspect (missing cwd, git failure) must fail
        # closed BEFORE the backend runs or a pending-push result is reused —
        # an empty head_before would silently skip the head-change gate.
        try:
            head_result = self._run_git_result(
                ["rev-parse", "HEAD"], cwd=worktree_path
            )
        except OSError:
            head_result = {"returncode": 1, "stdout": "", "stderr": "unavailable"}
        if head_result["returncode"] != 0 or not head_result["stdout"]:
            return {
                "status": "retry_failed",
                "executed": True,
                "attempts_used": attempts_used_prior + 1,
                "backend_result": None,
                "changed_files": [],
                "validation": {
                    "ok": False,
                    "results": [],
                    "reason": "head-unavailable",
                },
                "push_result": None,
                "head_changed": False,
            }
        head_before = head_result["stdout"]

        prior_pending = (
            str(review_record.get("last_action") or "") == "retry_pending_push"
            and isinstance(review_record.get("execution_result"), dict)
        )
        if prior_pending:
            revalidated = self._revalidate_pending_push(
                worktree_path, review_record, head_before
            )
            if revalidated is not None:
                validation, changed_files = revalidated
                push_result = self._apply_commit_push_boundary(
                    worktree_path,
                    snapshot or {},
                    changed_files,
                    allow_review_push=allow_review_push,
                )
                push_status = push_result.get("status")
                if push_status == "pending_operator_confirmation":
                    status = "retry_pending_push"
                elif push_status == "pushed":
                    status = "retry_pushed"
                else:
                    status = "retry_failed_push"
                return {
                    "status": status,
                    "executed": False,
                    "revalidated": True,
                    "attempts_used": attempts_used_prior,
                    "backend_result": None,
                    "changed_files": changed_files,
                    "validation": validation,
                    "push_result": push_result,
                }
            # Revalidation failed (changes lost / validation no longer ok):
            # fall through to a fresh backend attempt below. The recorded
            # pending-push state is not trusted as acceptance evidence.

        shell_result = self._run_shell(
            remediation_plan["backend_command"], worktree_path
        )
        # F4: a vanished/uninspectable worktree after the backend run fails
        # closed instead of crashing or skipping the head gate.
        try:
            head_now_result = self._run_git_result(
                ["rev-parse", "HEAD"], cwd=worktree_path
            )
            head_changed = (
                head_now_result["returncode"] != 0
                or not head_now_result["stdout"]
                or head_now_result["stdout"] != head_before
            )
            changed_files = self._collect_changed_files(worktree_path)
        except OSError:
            head_changed = True
            changed_files = []
        if head_changed:
            validation = {
                "ok": False,
                "results": [],
                "reason": "head-changed-by-backend",
            }
        else:
            validation = (
                self._run_validation(worktree_path)
                if shell_result["returncode"] == 0
                else {"ok": False, "results": [], "reason": "backend-failed"}
            )
        attempts_used = attempts_used_prior + 1
        status = "retry_executed"
        push_result: Optional[Dict[str, Any]] = None
        if shell_result.get("timed_out"):
            status = "retry_failed_timeout"
        elif shell_result["returncode"] != 0:
            status = "retry_failed"
        elif head_changed:
            # A backend that moves HEAD (commits/rebases) is rejected: the
            # validated diff is no longer what was reviewed.
            status = "retry_failed"
        elif not validation.get("ok", False):
            status = "retry_failed_validation"
        elif not changed_files:
            status = "retry_no_changes"
        else:
            push_result = self._apply_commit_push_boundary(
                worktree_path,
                snapshot or {},
                changed_files,
                allow_review_push=allow_review_push,
            )
            if push_result.get("status") == "pending_operator_confirmation":
                status = "retry_pending_push"
            elif push_result.get("status") == "pushed":
                status = "retry_pushed"
            elif push_result.get("status") in {
                "commit_failed",
                "push_failed",
                "blocked_by_scope",
            }:
                status = "retry_failed_push"
        return {
            "status": status,
            "executed": True,
            "attempts_used": attempts_used,
            "backend_result": shell_result,
            "changed_files": changed_files,
            "validation": validation,
            "push_result": push_result,
            "head_changed": head_changed,
        }

    def _revalidate_pending_push(
        self,
        worktree_path: Path,
        review_record: Dict[str, Any],
        head_before: str,
    ) -> Optional[tuple]:
        """Revalidate a pending-push worktree before reusing its result.

        The stored pending-push execution_result is acceptance evidence only
        if the worktree still holds those validated changes and the current
        validation gate still passes at the same HEAD. Returns
        ``(validation, changed_files)`` when valid, None when the state has
        diverged (caller falls through to a fresh attempt).
        """
        prior = review_record.get("execution_result") or {}
        prior_changed = list(prior.get("changed_files") or [])
        if not prior_changed:
            return None
        try:
            current_changed = self._collect_changed_files(worktree_path)
        except Exception:
            return None
        if set(prior_changed) != set(current_changed):
            return None
        if not all((worktree_path / path).exists() for path in prior_changed):
            return None
        try:
            head_now = self._run_git_result(
                ["rev-parse", "HEAD"], cwd=worktree_path
            )
        except OSError:
            return None
        if head_now["returncode"] != 0 or head_now["stdout"] != head_before:
            return None
        validation = self._run_validation(worktree_path)
        if not validation.get("ok", False):
            return None
        return validation, prior_changed

    def _persist_review_state(
        self,
        active_state: Dict[str, Any],
        review_state: Dict[str, Any],
        result: ReviewCycleResult,
    ) -> None:
        active_state = dict(active_state or {})
        review_state = dict(review_state or {})
        active_state["prs"] = dict(active_state.get("prs", {}))
        review_state["prs"] = dict(review_state.get("prs", {}))
        self.state.save_active_prs(self.repo.config.name, active_state)
        self.state.save_review_state(self.repo.config.name, review_state)
        self._update_status_artifact(result)

    def _update_status_artifact(self, result: ReviewCycleResult) -> None:
        status = self.state.load_state(self.repo.config.name)
        status_file = self.state._get_state_dir(self.repo.config.name) / "status.json"
        data: Dict[str, Any] = {}
        if status_file.exists():
            try:
                with open(status_file) as f:
                    data = json.load(f)
            except Exception:
                data = {}
        data["review_care"] = {
            "enabled": bool(self.repo.config.review_care.get("enabled", True)),
            "provider_order": list(
                self.repo.config.review_care.get("provider_order", ["github"])
            ),
            "active_managed_prs": result.active_prs,
            "review_blocked_prs": result.blocked_prs,
            "retry_eligible_prs": result.retry_eligible_prs,
            "retry_planned_prs": result.retry_planned_prs,
            "retry_prepared_prs": result.retry_prepared_prs,
            "retry_executed_prs": result.retry_executed_prs,
            "retry_failed_prs": result.retry_failed_prs,
            "retry_exhausted_prs": result.retry_exhausted_prs,
            "merge_ready_prs": result.merge_ready_prs,
            "paused_prs": result.paused_prs,
            "last_review_cycle_at": now_iso(),
        }
        status_file.parent.mkdir(parents=True, exist_ok=True)
        with open(status_file, "w") as f:
            json.dump(data, f, indent=2)

    def _run_remediation_cycle(
        self, dry_run: bool = True, allow_review_push: bool = False
    ) -> ReviewCycleResult:
        if not dry_run:
            self.state.append_review_event(
                self.repo.config.name,
                {
                    "event": "remediation-not-implemented",
                    "provider": "github",
                    "details": {
                        "mode": ReviewMode.REMEDIATION.value,
                        "message": (
                            "remediation mode is not yet implemented; "
                            "no observation logic was run"
                        ),
                    },
                },
            )
        return ReviewCycleResult()
