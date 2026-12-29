"""Read-only outcome funnel over existing per-repository state."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from bluei.engine.funnel import (
    SIDE_STAGES,
    STAGE_ORDER,
    build_outcome_funnel,
    load_outcome_funnel,
    render_funnel_text,
)

ALL_STAGES = (*STAGE_ORDER, *SIDE_STAGES)

ROOT = Path(__file__).resolve().parents[1]
BLUEI_CLI = ROOT / "bin" / "bluei.py"


def _finding(fid: str, rule: str = "ruff-b904") -> dict:
    return {
        "finding_id": fid,
        "rule": rule,
        "path": "app.py",
        "line": 1,
        "snippet": "x",
    }


def _issue(fid: str, rule: str = "ruff-b904", **overrides) -> dict:
    issue = {
        "issue_id": f"QA-{fid}",
        "finding_id": fid,
        "rule": rule,
        "status": "open",
        "history": [{"event": "open"}],
    }
    issue.update(overrides)
    return issue


def _retained_history() -> list:
    return [
        {"event": "open"},
        {
            "event": "open",
            "detail": "candidate patch verified; source finding remains open until applied",
        },
    ]


def test_each_stage_and_ratios():
    findings = [
        _finding("f1", "ruff-b904"),
        _finding("f2", "ruff-e501"),
        _finding("f3", "ruff-f401"),
        _finding("f4", "ruff-b904"),
        _finding("f5", "ruff-b904"),
    ]
    issues = {
        "issues": [
            _issue(
                "f1",
                "ruff-b904",
                status="resolved_verified",
                history=[
                    {"event": "open"},
                    {"event": "fix_attempted"},
                    *_retained_history()[1:],
                    {"event": "resolved_verified"},
                ],
                applied_fix_patch={"patch_name": "local-fix-f1.patch"},
                github={"pr_number": 12, "pr_url": "https://example.invalid/pull/12"},
            ),
            _issue(
                "f2",
                "ruff-e501",
                status="needs-human-not-fixable",
                history=[
                    {"event": "open"},
                    {"event": "fix_attempted"},
                    {"event": "needs-human-not-fixable"},
                ],
            ),
            _issue(
                "f3",
                "ruff-f401",
                history=[
                    {"event": "open"},
                    {"event": "fix_attempted"},
                    *_retained_history()[1:],
                ],
                verified_fix_patch="/state/local-fix-f3.patch",
            ),
            {
                "issue_id": "SUPPRESSED",
                "finding_id": "f4",
                "rule": "ruff-b904",
                "status": "suppressed_cross_cycle",
            },
        ]
    }
    state = {
        "created": [
            {
                "type": "pr",
                "linked_finding_ids": ["f1"],
                "github_pr_number": 12,
                "github_pr_url": "https://example.invalid/pull/12",
            }
        ]
    }
    result = build_outcome_funnel(
        findings=findings, issues=issues, state=state, events=[]
    )

    assert result["stages"] == {
        "discovered": 5,
        "admitted": 3,
        "attempted": 3,
        "verified": 2,
        "applied": 1,
        "discarded": 0,
        "resolved": 1,
        "needs_human": 1,
        "published": 1,
    }
    ratios = result["ratios"]
    assert ratios["discovered_to_admitted"] == pytest.approx(3 / 5)
    assert ratios["admitted_to_attempted"] == pytest.approx(1.0)
    assert ratios["attempted_to_verified"] == pytest.approx(2 / 3)
    assert ratios["verified_to_applied"] == pytest.approx(0.5)
    assert ratios["applied_to_resolved"] == pytest.approx(1.0)
    assert "resolved_to_published" not in ratios
    assert set(ratios) == {
        "discovered_to_admitted",
        "admitted_to_attempted",
        "attempted_to_verified",
        "verified_to_applied",
        "applied_to_resolved",
    }
    assert result["by_rule"] == {
        "ruff-b904": {
            "attempted": 1,
            "verified": 1,
            "applied": 1,
            "discarded": 0,
            "resolved": 1,
        },
        "ruff-e501": {
            "attempted": 1,
            "verified": 0,
            "applied": 0,
            "discarded": 0,
            "resolved": 0,
        },
        "ruff-f401": {
            "attempted": 1,
            "verified": 1,
            "applied": 0,
            "discarded": 0,
            "resolved": 0,
        },
    }
    assert result["sources"]["findings.jsonl"] == {
        "present": True,
        "records": 5,
        "skipped": 0,
        "rows_without_id": 0,
    }
    assert result["sources"]["issues.json"] == {
        "present": True,
        "records": 4,
        "skipped": 0,
    }
    assert result["sources"]["state.json"] == {"present": True, "records": 1}


def test_discarded_then_retained_and_applied_counts_once_in_each():
    findings = [_finding("f1")]
    issues = {
        "issues": [
            _issue(
                "f1",
                status="resolved_verified",
                history=[
                    {"event": "open"},
                    {"event": "fix_attempted"},
                    *_retained_history()[1:],
                    {"event": "open", "detail": "retained patch discarded by operator"},
                    *_retained_history()[1:],
                    {"event": "resolved_verified"},
                ],
                applied_fix_patch={"patch_name": "local-fix-f1.patch"},
                discarded_fix_patches=[
                    {"patch_name": "local-fix-f1.patch", "reason": "wrong target"}
                ],
            )
        ]
    }
    events = [
        {"event": "discard-started", "finding_ids": ["f1"]},
        {
            "event": "discarded",
            "finding_ids": ["f1"],
            "patch_name": "local-fix-f1.patch",
            "patch_sha256": "abc123",
            "reason": "wrong target",
        },
        {"event": "apply-started", "finding_ids": ["f1"]},
        {"event": "applied", "finding_ids": ["f1"], "rules": ["ruff-b904"]},
    ]
    result = build_outcome_funnel(
        findings=findings, issues=issues, state={}, events=events
    )

    assert result["stages"]["verified"] == 1
    assert result["stages"]["applied"] == 1
    assert result["stages"]["discarded"] == 1
    assert result["by_rule"]["ruff-b904"]["applied"] == 1
    assert result["by_rule"]["ruff-b904"]["discarded"] == 1


def test_applied_batch_patch_counts_all_member_issues():
    findings = [_finding(f"f{i}") for i in range(3)]
    issues = {"issues": [_issue(f"f{i}") for i in range(3)]}
    events = [
        {
            "event": "applied",
            "finding_ids": ["f0", "f1", "f2"],
            "rules": ["ruff-b904"],
            "patch_name": "batch-fix-b1.patch",
        }
    ]
    result = build_outcome_funnel(
        findings=findings, issues=issues, state={}, events=events
    )

    assert result["stages"]["applied"] == 3
    assert result["by_rule"]["ruff-b904"]["applied"] == 3


def test_missing_ledgers_produce_zeros_and_explicit_sources():
    result = build_outcome_funnel(
        findings=[_finding("f1")],
        issues=None,
        state=None,
        events=None,
    )

    assert result["stages"]["discovered"] == 1
    assert all(
        result["stages"][name] == 0
        for name in ALL_STAGES
        if name != "discovered"
    )
    assert result["by_rule"] == {}
    assert result["sources"]["findings.jsonl"] == {
        "present": True,
        "records": 1,
        "skipped": 0,
        "rows_without_id": 0,
    }
    assert result["sources"]["issues.json"] == {
        "present": False,
        "records": 0,
        "skipped": 0,
    }
    assert result["sources"]["state.json"] == {"present": False, "records": 0}
    assert result["sources"]["retained_patch_events.jsonl"] == {
        "present": False,
        "records": 0,
    }
    assert result["ratios"]["discovered_to_admitted"] == 0.0
    assert result["ratios"]["admitted_to_attempted"] is None


def test_empty_repo_is_all_zeros(tmp_path):
    missing = load_outcome_funnel(tmp_path / "absent-state")
    for stage in ALL_STAGES:
        assert missing["stages"][stage] == 0
    assert all(value is None for value in missing["ratios"].values())
    assert missing["by_rule"] == {}
    assert missing["sources"] == {
        "findings.jsonl": {
            "present": False,
            "records": 0,
            "skipped": 0,
            "rows_without_id": 0,
        },
        "issues.json": {"present": False, "records": 0, "skipped": 0},
        "state.json": {"present": False, "records": 0},
        "retained_patch_events.jsonl": {"present": False, "records": 0},
    }

    empty = build_outcome_funnel(
        findings=[], issues={"issues": []}, state={}, events=[]
    )
    assert all(empty["stages"][stage] == 0 for stage in ALL_STAGES)
    assert all(value is None for value in empty["ratios"].values())
    assert all(entry["present"] for entry in empty["sources"].values())


def test_verified_and_published_sources():
    issues = {
        "issues": [
            _issue("f1", status="needs-human-refactor-review"),
            _issue("f2"),
            _issue("f3", selected_fix_patch="/state/selected-fix-f3.patch"),
            _issue("f4", status="pr_opened"),
        ]
    }
    state = {
        "created": [
            {
                "type": "local_fix",
                "linked_finding_ids": ["f4"],
                "github_pr_number": None,
                "github_pr_url": "",
            },
            {
                "type": "pr",
                "linked_finding_ids": ["f6"],
                "github_pr_number": 9,
                "github_pr_url": "https://example.invalid/pull/9",
            },
        ],
    }
    result = build_outcome_funnel(
        findings=[_finding(f"f{i}") for i in range(1, 7)],
        issues=issues,
        state=state,
        events=[],
    )

    assert result["stages"]["verified"] == 3  # f3 pointer, f4 + f6 published
    assert result["stages"]["needs_human"] == 1
    assert result["stages"]["published"] == 2  # f4 status, f6 created PR


def test_finding_activity_last_action_does_not_count_as_verified():
    result = build_outcome_funnel(
        findings=[_finding("f5")],
        issues={"issues": []},
        state={"finding_activity": {"f5": {"last_action": "patch-verified"}}},
        events=[],
    )

    assert result["stages"]["verified"] == 0
    assert result["stages"]["attempted"] == 0
    assert result["stages"]["discovered"] == 1


def test_load_outcome_funnel_reports_file_presence(tmp_path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "findings.jsonl").write_text(
        json.dumps(_finding("f1")) + "\n", encoding="utf-8"
    )
    (state_dir / "issues.json").write_text(
        json.dumps({"issues": [_issue("f1")]}), encoding="utf-8"
    )
    result = load_outcome_funnel(state_dir)

    assert result["stages"]["discovered"] == 1
    assert result["stages"]["admitted"] == 1
    assert result["sources"]["findings.jsonl"] == {
        "present": True,
        "records": 1,
        "skipped": 0,
        "rows_without_id": 0,
    }
    assert result["sources"]["issues.json"] == {
        "present": True,
        "records": 1,
        "skipped": 0,
    }
    assert result["sources"]["state.json"] == {"present": False, "records": 0}
    assert result["sources"]["retained_patch_events.jsonl"] == {
        "present": False,
        "records": 0,
    }


def test_render_text_table_contains_stages_rules_and_sources():
    result = build_outcome_funnel(
        findings=[_finding("f1")],
        issues={
            "issues": [
                _issue(
                    "f1",
                    history=[{"event": "open"}, {"event": "fix_attempted"}],
                )
            ]
        },
        state=None,
        events=None,
    )
    text = render_funnel_text(result)

    assert "Outcome Funnel" in text
    for stage in ALL_STAGES:
        assert stage in text
    assert "side stage" in text
    assert "ruff-b904" in text
    assert "findings.jsonl: present (1 records)" in text
    assert "state.json: missing (0 records)" in text


def _env(ws: Path) -> dict:
    home = ws / "home"
    home.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["QA_AGENT_WORKSPACE"] = str(ws)
    env["HOME"] = str(home)
    env["PYTHONPATH"] = str(ROOT)
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _register(ws: Path, name: str, repo: Path) -> Path:
    (ws / "bluei").symlink_to(ROOT / "bluei", target_is_directory=True)
    (ws / "plugins").symlink_to(ROOT / "plugins", target_is_directory=True)
    repo_dir = ws / "repos" / name
    repo_dir.mkdir(parents=True, exist_ok=True)
    lines = [
        "id: " + json.dumps("repo-" + name),
        "name: " + json.dumps(name),
        "path: " + json.dumps(str(repo)),
        "language: python",
        "enabled: true",
    ]
    (repo_dir / "config.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return repo_dir / "state"


def test_cli_report_funnel_text_and_json(tmp_path):
    ws = tmp_path / "workspace"
    ws.mkdir()
    repo = tmp_path / "target"
    repo.mkdir()
    state_dir = _register(ws, "funnel-repo", repo)
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "findings.jsonl").write_text(
        "\n".join(
            [
                json.dumps(_finding("f1", "ruff-b904")),
                json.dumps(_finding("f2", "ruff-e501")),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    issue = _issue(
        "f1",
        "ruff-b904",
        status="resolved_verified",
        history=[
            {"event": "open"},
            {"event": "fix_attempted"},
            *_retained_history()[1:],
            {"event": "resolved_verified"},
        ],
        applied_fix_patch={"patch_name": "local-fix-f1.patch"},
        github={"pr_number": 4, "pr_url": "https://example.invalid/pull/4"},
    )
    (state_dir / "issues.json").write_text(
        json.dumps({"issues": [issue]}), encoding="utf-8"
    )
    (state_dir / "retained_patch_events.jsonl").write_text(
        json.dumps(
            {
                "event": "applied",
                "finding_ids": ["f1"],
                "rules": ["ruff-b904"],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    env = _env(ws)

    text_run = subprocess.run(
        [sys.executable, str(BLUEI_CLI), "report", "funnel-repo", "--funnel"],
        env=env,
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert text_run.returncode == 0, text_run.stdout + text_run.stderr
    assert "Outcome Funnel" in text_run.stdout
    rows = {
        line.split()[0]: line.split()[1]
        for line in text_run.stdout.splitlines()
        if line.split() and line.split()[0] in ALL_STAGES
    }
    assert rows == {
        "discovered": "2",
        "admitted": "1",
        "attempted": "1",
        "verified": "1",
        "applied": "1",
        "discarded": "0",
        "resolved": "1",
        "needs_human": "0",
        "published": "1",
    }
    assert "state.json: missing (0 records)" in text_run.stdout

    json_run = subprocess.run(
        [
            sys.executable,
            str(BLUEI_CLI),
            "report",
            "funnel-repo",
            "--funnel",
            "--format",
            "json",
        ],
        env=env,
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert json_run.returncode == 0, json_run.stdout + json_run.stderr
    data = json.loads(json_run.stdout)
    assert set(data) == {"stages", "ratios", "by_rule", "sources"}
    assert data["stages"]["discovered"] == 2
    assert data["stages"]["applied"] == 1
    assert data["stages"]["published"] == 1
    assert data["by_rule"]["ruff-b904"]["applied"] == 1
    assert data["sources"]["findings.jsonl"] == {
        "present": True,
        "records": 2,
        "skipped": 0,
        "rows_without_id": 0,
    }
    assert data["sources"]["issues.json"] == {
        "present": True,
        "records": 1,
        "skipped": 0,
    }
    assert data["sources"]["state.json"] == {"present": False, "records": 0}
    assert data["sources"]["retained_patch_events.jsonl"] == {
        "present": True,
        "records": 1,
    }


def test_live_pr_repair_counts_verified_applied_resolved_published():
    findings = [_finding("f1")]
    issues = {
        "issues": [
            _issue(
                "f1",
                status="resolved_verified",
                history=[
                    {"event": "open"},
                    {"event": "fix_attempted"},
                    {"event": "pr_opened"},
                    {"event": "resolved_verified"},
                ],
                github={
                    "pr_number": 7,
                    "pr_url": "https://example.invalid/pull/7",
                },
            )
        ]
    }
    result = build_outcome_funnel(
        findings=findings, issues=issues, state={}, events=[]
    )

    assert result["stages"]["verified"] == 1
    assert result["stages"]["applied"] == 1
    assert result["stages"]["resolved"] == 1
    assert result["stages"]["published"] == 1
    assert result["by_rule"]["ruff-b904"]["applied"] == 1


def test_batch_retained_patch_without_fix_attempted_counts_attempted_and_verified():
    findings = [_finding("f1")]
    issues = {
        "issues": [
            _issue(
                "f1",
                status="open",
                history=[{"event": "open"}],
                verified_fix_patch="/state/batch-fix-b1.patch",
            )
        ]
    }
    result = build_outcome_funnel(
        findings=findings, issues=issues, state={}, events=[]
    )

    assert result["stages"]["attempted"] == 1
    assert result["stages"]["verified"] == 1
    assert result["stages"]["applied"] == 0
    assert result["by_rule"]["ruff-b904"]["attempted"] == 1
    assert result["by_rule"]["ruff-b904"]["verified"] == 1


def test_reopened_issue_still_counts_as_ever_resolved():
    findings = [_finding("f1")]
    issues = {
        "issues": [
            _issue(
                "f1",
                status="open",
                history=[
                    {"event": "open"},
                    {"event": "fix_attempted"},
                    {"event": "resolved_verified"},
                    {"event": "open"},
                ],
            )
        ]
    }
    result = build_outcome_funnel(
        findings=findings, issues=issues, state={}, events=[]
    )

    assert result["stages"]["resolved"] == 1
    assert result["stages"]["verified"] == 1
    assert result["stages"]["published"] == 0


def test_fix_failed_verification_is_not_needs_human():
    findings = [_finding("f1")]
    issues = {
        "issues": [
            _issue(
                "f1",
                status="fix_failed_verification",
                history=[
                    {"event": "open"},
                    {"event": "fix_attempted"},
                    {"event": "fix_failed_verification"},
                ],
            )
        ]
    }
    result = build_outcome_funnel(
        findings=findings, issues=issues, state={}, events=[]
    )

    assert result["stages"]["needs_human"] == 0
    assert result["stages"]["attempted"] == 1
    assert result["stages"]["resolved"] == 0


def test_mismatched_finding_id_between_issue_and_event_no_double_count():
    findings = [_finding("f1"), _finding("f2")]
    issues = {
        "issues": [
            _issue(
                "f1",
                status="resolved_verified",
                history=[
                    {"event": "open"},
                    {"event": "fix_attempted"},
                    {"event": "resolved_verified"},
                ],
            )
        ]
    }
    events = [
        {
            "event": "applied",
            "finding_ids": ["f2"],
            "rules": ["ruff-b904"],
            "patch_name": "batch-fix-b1.patch",
        }
    ]
    result = build_outcome_funnel(
        findings=findings, issues=issues, state={}, events=events
    )

    # f2 is event-only, so closure counts it in every preceding stage too;
    # f1 and f2 remain distinct keys (no double count).
    assert result["stages"]["admitted"] == 2
    assert result["stages"]["attempted"] == 2
    assert result["stages"]["verified"] == 2
    assert result["stages"]["applied"] == 2
    assert result["stages"]["resolved"] == 1
    assert result["by_rule"]["ruff-b904"]["applied"] == 2


def test_cli_report_funnel_rejects_html_format(tmp_path):
    ws, _state_dir = _funnel_ws(tmp_path)
    run = subprocess.run(
        [
            sys.executable,
            str(BLUEI_CLI),
            "report",
            "funnel-repo",
            "--funnel",
            "--format",
            "html",
        ],
        env=_env(ws),
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert run.returncode == 1
    assert "text or json" in run.stderr


def test_cli_report_funnel_rejects_watch(tmp_path):
    ws, _state_dir = _funnel_ws(tmp_path)
    run = subprocess.run(
        [
            sys.executable,
            str(BLUEI_CLI),
            "report",
            "funnel-repo",
            "--funnel",
            "--watch",
        ],
        env=_env(ws),
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert run.returncode == 1
    assert "watch" in run.stderr.lower()


def test_cli_report_funnel_output_space_form_writes_file(tmp_path):
    ws, _state_dir = _funnel_ws(tmp_path)
    out = tmp_path / "funnel.txt"
    run = subprocess.run(
        [
            sys.executable,
            str(BLUEI_CLI),
            "report",
            "funnel-repo",
            "--funnel",
            "--output",
            str(out),
        ],
        env=_env(ws),
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    assert out.is_file()
    assert "Outcome Funnel" in out.read_text(encoding="utf-8")


def test_cli_report_funnel_output_unwritable_exits_1(tmp_path):
    ws, _state_dir = _funnel_ws(tmp_path)
    out_dir = tmp_path / "report-dir"
    out_dir.mkdir()
    run = subprocess.run(
        [
            sys.executable,
            str(BLUEI_CLI),
            "report",
            "funnel-repo",
            "--funnel",
            "--output",
            str(out_dir),
        ],
        env=_env(ws),
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert run.returncode == 1
    assert f"bluei: could not write report to {out_dir}" in run.stderr
    assert "Report written" not in run.stdout


def test_stages_are_cumulative_nested_across_every_source_kind():
    findings = [_finding("f1"), _finding("f2")]
    issues = {
        "issues": [
            # issue fields: applied/discarded pointers + resolved status
            _issue(
                "f1",
                status="resolved_verified",
                history=[{"event": "open"}],
                applied_fix_patch={"patch_name": "local-fix-f1.patch"},
                discarded_fix_patches=[
                    {"patch_name": "old-fix-f1.patch", "reason": "superseded"}
                ],
            ),
            # history: resolved_verified event without current resolved status
            _issue(
                "f2",
                history=[{"event": "open"}, {"event": "resolved_verified"}],
            ),
            # github.pr_number: applied and published
            _issue(
                "f5",
                github={
                    "pr_number": 5,
                    "pr_url": "https://example.invalid/pull/5",
                },
            ),
        ]
    }
    events = [
        {
            "event": "applied",
            "finding_ids": ["f3"],
            "rules": ["ruff-b904"],
        }
    ]
    state = {
        "created": [
            {
                "type": "pr",
                "linked_finding_ids": ["f4"],
                "github_pr_number": 8,
                "github_pr_url": "https://example.invalid/pull/8",
            }
        ]
    }
    result = build_outcome_funnel(
        findings=findings, issues=issues, state=state, events=events
    )

    stages = result["stages"]
    assert (
        stages["discovered"]
        >= stages["admitted"]
        >= stages["attempted"]
        >= stages["verified"]
        >= stages["applied"]
        >= stages["resolved"]
    )
    # published is a side stage: it joins verified (and earlier stages), but
    # is neither downstream of resolved nor a prerequisite of it.
    assert stages["verified"] >= stages["published"]
    assert stages["verified"] >= stages["discarded"]
    assert stages == {
        "discovered": 5,
        "admitted": 5,
        "attempted": 5,
        "verified": 5,
        "applied": 4,
        "discarded": 1,
        "resolved": 2,
        "needs_human": 0,
        "published": 2,
    }

    # A published-only PR is not resolved, so published is not a subset of
    # resolved.
    published_only = build_outcome_funnel(
        findings=[_finding("p1")],
        issues={
            "issues": [
                _issue(
                    "p1",
                    status="pr_opened",
                    history=[
                        {"event": "open"},
                        {"event": "fix_attempted"},
                        {"event": "pr_opened"},
                    ],
                )
            ]
        },
        state={},
        events=[],
    )
    assert published_only["stages"]["published"] == 1
    assert published_only["stages"]["resolved"] == 0
    assert (
        published_only["stages"]["verified"]
        >= published_only["stages"]["published"]
    )

    # A local apply resolves without ever publishing, so resolved is not a
    # subset of published.
    resolved_only = build_outcome_funnel(
        findings=[_finding("r1")],
        issues={
            "issues": [
                _issue(
                    "r1",
                    status="resolved_verified",
                    history=[
                        {"event": "open"},
                        {"event": "fix_attempted"},
                        {"event": "resolved_verified"},
                    ],
                    applied_fix_patch={"patch_name": "local-fix-r1.patch"},
                )
            ]
        },
        state={},
        events=[],
    )
    assert resolved_only["stages"]["resolved"] == 1
    assert resolved_only["stages"]["published"] == 0


def test_discovered_counts_unique_finding_ids_and_excludes_idless_rows():
    findings = [
        _finding("f1", "ruff-b904"),
        _finding("f1", "ruff-b904"),
        {"rule": "ruff-b904"},
        {"finding_id": "", "rule": "ruff-e501"},
        {"finding_id": None},
    ]
    result = build_outcome_funnel(
        findings=findings,
        issues={"issues": []},
        state={},
        events=[],
    )

    assert result["stages"]["discovered"] == 1
    assert result["sources"]["findings.jsonl"] == {
        "present": True,
        "records": 5,
        "skipped": 0,
        "rows_without_id": 3,
    }


def test_malformed_findings_issues_and_records_are_skipped_and_counted():
    findings = [_finding("f1"), "not-a-dict", 42]
    issues = {"issues": [_issue("f1"), "bad-issue", 7]}
    result = build_outcome_funnel(
        findings=findings,
        issues=issues,
        state={},
        events=[],
    )

    assert result["stages"]["discovered"] == 1
    assert result["stages"]["admitted"] == 1
    assert result["sources"]["findings.jsonl"] == {
        "present": True,
        "records": 3,
        "skipped": 2,
        "rows_without_id": 0,
    }
    assert result["sources"]["issues.json"] == {
        "present": True,
        "records": 3,
        "skipped": 2,
    }
    text = render_funnel_text(result)
    assert "Outcome Funnel" in text
    assert "2 skipped" in text

    shape = build_outcome_funnel(
        findings=[_finding("f1")],
        issues={"issues": "not-a-list"},
        state={},
        events=[],
    )
    assert shape["stages"]["discovered"] == 1
    assert shape["stages"]["admitted"] == 0
    assert shape["sources"]["issues.json"] == {
        "present": True,
        "records": 0,
        "skipped": 1,
    }
    assert "Outcome Funnel" in render_funnel_text(shape)


def test_load_outcome_funnel_tolerates_malformed_file_shapes(tmp_path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "findings.jsonl").write_text(
        json.dumps(_finding("f1"))
        + "\n"
        + json.dumps(["not", "a", "dict"])
        + "\n",
        encoding="utf-8",
    )
    (state_dir / "issues.json").write_text(
        json.dumps({"issues": "not-a-list"}), encoding="utf-8"
    )
    result = load_outcome_funnel(state_dir)

    assert result["stages"]["discovered"] == 1
    assert result["stages"]["admitted"] == 0
    assert result["sources"]["findings.jsonl"]["skipped"] == 1
    assert result["sources"]["issues.json"]["skipped"] == 1
    assert "Outcome Funnel" in render_funnel_text(result)


@pytest.mark.parametrize(
    "payload",
    [
        b'{"issues": [{"finding_id": "f1", "path": "a.py", "rule": "ruff-s311", "line": 1",',
        b"\xff\xfe\x00garbage",
    ],
    ids=["truncated-json", "invalid-utf8"],
)
def test_load_outcome_funnel_tolerates_unreadable_issues_json(tmp_path, payload):
    """Truncated JSON and invalid UTF-8 in issues.json degrade to zero issues
    with the file still reported present; the report renders."""
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "findings.jsonl").write_text(json.dumps(_finding("f1")) + "\n", encoding="utf-8")
    (state_dir / "issues.json").write_bytes(payload)
    result = load_outcome_funnel(state_dir)
    assert result["stages"]["discovered"] == 1
    assert result["stages"]["admitted"] == 0
    assert result["sources"]["issues.json"]["present"] is True
    # Unreadable is reported, not mistaken for a valid empty issue set.
    assert result["sources"]["issues.json"]["skipped"] == 1
    assert "Outcome Funnel" in render_funnel_text(result)


def test_suppressed_finding_does_not_reenter_via_applied_event():
    findings = [_finding("f1")]
    issues = {
        "issues": [
            {
                "issue_id": "SUPPRESSED",
                "finding_id": "f1",
                "rule": "ruff-b904",
                "status": "suppressed_cross_cycle",
            }
        ]
    }
    events = [
        {"event": "applied", "finding_ids": ["f1"], "rules": ["ruff-b904"]}
    ]
    result = build_outcome_funnel(
        findings=findings, issues=issues, state={}, events=events
    )

    assert result["stages"]["discovered"] == 1
    assert result["stages"]["admitted"] == 0
    assert result["stages"]["applied"] == 0
    assert result["stages"]["verified"] == 0


def test_suppressed_finding_does_not_reenter_via_created_pr():
    findings = [_finding("f1")]
    issues = {
        "issues": [
            {
                "issue_id": "SUPPRESSED",
                "finding_id": "f1",
                "rule": "ruff-b904",
                "status": "suppressed_cross_cycle",
            }
        ]
    }
    state = {
        "created": [
            {
                "type": "pr",
                "linked_finding_ids": ["f1"],
                "github_pr_number": 3,
                "github_pr_url": "https://example.invalid/pull/3",
            }
        ]
    }
    result = build_outcome_funnel(
        findings=findings, issues=issues, state=state, events=[]
    )

    assert result["stages"]["discovered"] == 1
    assert result["stages"]["admitted"] == 0
    assert result["stages"]["verified"] == 0
    assert result["stages"]["published"] == 0


@pytest.mark.parametrize(
    "filename",
    ["findings.jsonl", "retained_patch_events.jsonl", "state.json"],
)
def test_load_outcome_funnel_tolerates_invalid_utf8_in_any_source(
    tmp_path, filename
):
    """Invalid UTF-8 in any source degrades only that source to empty; the
    funnel renders and the skipped count is reported with present still True."""
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "findings.jsonl").write_text(
        json.dumps(_finding("f1")) + "\n", encoding="utf-8"
    )
    (state_dir / "issues.json").write_text(
        json.dumps({"issues": [_issue("f1")]}), encoding="utf-8"
    )
    (state_dir / "state.json").write_text(
        json.dumps({"created": []}), encoding="utf-8"
    )
    (state_dir / "retained_patch_events.jsonl").write_text(
        "", encoding="utf-8"
    )
    (state_dir / filename).write_bytes(b'\xff\xfe{"bad": ')

    result = load_outcome_funnel(state_dir)

    assert result["sources"][filename]["present"] is True
    assert result["sources"][filename]["records"] == 0
    assert result["sources"][filename]["skipped"] == 1
    text = render_funnel_text(result)
    assert "Outcome Funnel" in text
    assert f"{filename}: present (0 records, 1 skipped)" in text


@pytest.mark.parametrize(
    "payload",
    ['{"created": [{"type": "pr"', "[]"],
    ids=["truncated-json", "non-dict-root"],
)
def test_load_outcome_funnel_reports_corrupt_state_json_as_skipped(tmp_path, payload):
    """A truncated or non-object state.json is skipped and counted, not
    mistaken for a valid empty state the way load_state's default would."""
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "findings.jsonl").write_text(
        json.dumps(_finding("f1")) + "\n", encoding="utf-8"
    )
    (state_dir / "state.json").write_text(payload, encoding="utf-8")
    result = load_outcome_funnel(state_dir)
    source = result["sources"]["state.json"]
    assert source["present"] is True
    assert source["records"] == 0
    assert source["skipped"] == 1
    assert "1 skipped" in render_funnel_text(result)


def test_suppressed_detection_is_case_insensitive():
    findings = [_finding("f1"), _finding("f2"), _finding("f3")]
    issues = {
        "issues": [
            _issue("f1", issue_id=" suppressed ", status="open"),
            _issue("f2", issue_id="QA-2", status="SUPPRESSED_CROSS_CYCLE"),
            _issue("f3", issue_id="QA-3", status="Open"),
        ]
    }
    result = build_outcome_funnel(
        findings=findings, issues=issues, state={}, events=[]
    )

    assert result["stages"]["admitted"] == 1
    assert result["sources"]["issues.json"]["records"] == 3


def test_ratios_only_along_primary_path():
    result = build_outcome_funnel(
        findings=[_finding("f1")],
        issues={"issues": [_issue("f1")]},
        state={},
        events=[],
    )
    primary_pairs = {
        f"{previous}_to_{current}"
        for previous, current in zip(STAGE_ORDER, STAGE_ORDER[1:])
    }
    assert set(result["ratios"]) == primary_pairs
    assert result["ratios"]["discovered_to_admitted"] == 1.0
    assert result["ratios"]["admitted_to_attempted"] == 0.0
    assert result["ratios"]["attempted_to_verified"] is None
    assert all(
        side not in key
        for side in SIDE_STAGES
        for key in result["ratios"]
    )


def _funnel_ws(tmp_path):
    ws = tmp_path / "workspace"
    ws.mkdir()
    repo = tmp_path / "target"
    repo.mkdir()
    state_dir = _register(ws, "funnel-repo", repo)
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "findings.jsonl").write_text(
        json.dumps(_finding("f1")) + "\n", encoding="utf-8"
    )
    return ws, state_dir
