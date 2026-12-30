import errno
import json
import os
import logging
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from bin import cmd_campaign
from bluei.campaigns.executor import CampaignExecutor, campaign_lock
from bluei.campaigns.planner import CampaignPlanner
from bluei.campaigns.recovery import (
    RECOVERY_EVENT,
    CampaignRecoveryError,
    ExcessFindingFixedEvent,
    MissingPhaseEvent,
    _append_recovery_event,
    reconcile_campaign,
)
from bluei.campaigns.state import CampaignStateManager
from bluei.campaigns.types import CampaignStatus, PhaseStatus
from bluei.engine import repair_acceptance
from bluei.engine.models import Finding

REPO_ROOT = Path(__file__).resolve().parent.parent


def _qualified_baseline() -> dict[str, list[str]]:
    return {"baseline-0": [sys.executable, "-c", "pass"]}


def _mock_candidate_closure(monkeypatch) -> None:
    monkeypatch.setattr(
        repair_acceptance,
        "verify_fix_closed",
        lambda *args, **kwargs: SimpleNamespace(is_closed=True),
    )


def _git_worktree(tmp_path: Path, filename: str = "app.py", content: str = "value = 1  \n") -> tuple[Path, Path]:
    worktree = tmp_path / "worktree"
    target = worktree / filename
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    for args in (
        ["git", "init"],
        ["git", "config", "user.email", "bluei@example.invalid"],
        ["git", "config", "user.name", "bluei"],
        ["git", "add", filename],
        ["git", "commit", "-m", "initial"],
    ):
        subprocess.run(args, cwd=worktree, text=True, capture_output=True, check=True)
    return worktree, target


def _make_campaign(
    *,
    filename: str = "app.py",
    count: int = 1,
    rule: str = "type-explicit-any",
) -> object:
    findings = [
        Finding(
            finding_id=f"f-{idx}",
            repo="demo",
            path=filename,
            line=idx,
            rule=rule,
            snippet=f"line {idx}",
            confidence=0.9,
            quick_win=True,
            safe_to_autofix=True,
        )
        for idx in range(1, count + 1)
    ]
    return CampaignPlanner().plan(
        findings,
        repo="demo",
        title="Recovery test campaign",
        target_rules=[rule],
        target_paths=[filename],
    )


def _run_cli(repos_dir: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(Path("bin/bluei.py")),
            "campaign",
            *args,
            "--repo",
            "demo",
            "--state-root",
            str(repos_dir),
        ],
        cwd=REPO_ROOT,
        text=True,
        capture_output=True,
        check=False,
    )


def _create_cli_campaign(
    tmp_path: Path,
    *,
    rule: str = "type-explicit-any",
    filename: str = "src/api/users.ts",
    snippet: str = "let value: any",
) -> tuple[Path, Path, str]:
    repos_dir = tmp_path / "repos"
    state_dir = repos_dir / "demo" / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "findings.jsonl").write_text(
        json.dumps(
            {
                "finding_id": "f-1",
                "repo": "demo",
                "path": filename,
                "line": 1,
                "rule": rule,
                "snippet": snippet,
                "confidence": 0.9,
                "quick_win": True,
                "safe_to_autofix": True,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    save_result = _run_cli(
        repos_dir,
        "plan",
        "--rules",
        rule,
        "--paths",
        filename,
        "--save",
    )
    assert save_result.returncode == 0, save_result.stderr
    campaign_id = save_result.stdout.split("Saved:", 1)[1].splitlines()[0].strip()
    return repos_dir, state_dir / "campaigns" / campaign_id, campaign_id


def _run_live_phase(
    tmp_path: Path,
    monkeypatch,
    *,
    finding_count: int = 1,
    drop_completed_save: bool = False,
    drop_events: set[str] | None = None,
) -> tuple[CampaignStateManager, object, Path, Path]:
    worktree, target = _git_worktree(
        tmp_path,
        filename="app.py",
        content="".join(f"line_{i} = 'bad'\n" for i in range(1, finding_count + 1)),
    )
    campaign = _make_campaign(filename="app.py", count=finding_count)
    store = CampaignStateManager(tmp_path / "campaigns")
    store.save(campaign)
    _mock_candidate_closure(monkeypatch)

    orig_save = store.save
    if drop_completed_save:
        def wrapped_save(obj):
            if any(p.status == PhaseStatus.completed for p in obj.phases) or obj.status == CampaignStatus.completed:
                return None
            return orig_save(obj)

        monkeypatch.setattr(store, "save", wrapped_save)

    if drop_events is not None:
        orig_append = store.append_event

        def wrapped_append(cid, event, payload=None):
            if event in drop_events:
                return None
            return orig_append(cid, event, payload)

        monkeypatch.setattr(store, "append_event", wrapped_append)

    counter = {"n": 0}

    def fix_runner(**kwargs):
        counter["n"] += 1
        lines = target.read_text(encoding="utf-8").splitlines(keepends=True)
        idx = counter["n"] - 1
        lines[idx] = f"line_{counter['n']} = 'good'\n"
        target.write_text("".join(lines), encoding="utf-8")
        return {"status": "success", "method": "unit-test"}

    CampaignExecutor(
        store,
        fix_runner=fix_runner,
        baseline_checks=_qualified_baseline(),
    ).run(
        campaign.campaign_id,
        dry_run=False,
        worktree_path=worktree,
        require_clean_worktree=True,
    )
    return store, campaign, store.campaigns_dir / campaign.campaign_id, worktree


def test_reconcile_clean_planned_campaign_without_events_log(tmp_path: Path) -> None:
    store = CampaignStateManager(tmp_path / "campaigns")
    campaign = _make_campaign()
    store.save(campaign)

    report = reconcile_campaign(store, campaign.campaign_id)

    assert report.is_clean
    assert not report.has_inconsistencies
    assert report.orphan_patches == ()
    assert report.torn_event_lines == 0
    assert report.torn_event_line_numbers == ()
    assert report.missing_phase_events == ()
    assert not (store.campaigns_dir / campaign.campaign_id / "events.jsonl").exists()


def test_reconcile_clean_completed_live_campaign_with_patch(
    tmp_path: Path, monkeypatch
) -> None:
    store, campaign, campaign_dir, _ = _run_live_phase(tmp_path, monkeypatch)
    events_before = (campaign_dir / "events.jsonl").read_text(encoding="utf-8")

    report = reconcile_campaign(store, campaign.campaign_id)

    assert report.is_clean
    assert list((campaign_dir / "patches").glob("campaign-fix-*.patch"))
    assert (campaign_dir / "events.jsonl").read_text(encoding="utf-8") == events_before


def test_reconcile_clean_completed_dry_run_campaign(tmp_path: Path) -> None:
    store = CampaignStateManager(tmp_path / "campaigns")
    campaign = _make_campaign()
    store.save(campaign)
    CampaignExecutor(store).run(campaign.campaign_id, dry_run=True)
    events_before = store.events(campaign.campaign_id)

    report = reconcile_campaign(store, campaign.campaign_id)

    assert report.is_clean
    assert store.events(campaign.campaign_id) == events_before


def test_reconcile_detects_orphan_patch_when_save_dropped_after_publish(
    tmp_path: Path, monkeypatch
) -> None:
    store, campaign, campaign_dir, _ = _run_live_phase(
        tmp_path,
        monkeypatch,
        drop_completed_save=True,
        drop_events={"finding.fixed", "phase.completed", "campaign.completed"},
    )
    patches = sorted((campaign_dir / "patches").glob("campaign-fix-*.patch"))
    assert len(patches) == 1
    patch_bytes = patches[0].read_bytes()
    expected_rel = f"patches/{patches[0].name}"

    report = reconcile_campaign(store, campaign.campaign_id)

    assert report.has_inconsistencies
    assert report.orphan_patches == (expected_rel,)
    assert report.torn_event_lines == 0
    assert report.missing_phase_events == ()
    assert patches[0].exists()
    assert patches[0].read_bytes() == patch_bytes
    events = store.events(campaign.campaign_id)
    recovery_events = [e for e in events if e["event"] == RECOVERY_EVENT]
    assert len(recovery_events) == 1
    assert recovery_events[0]["payload"]["orphan_patches"] == [expected_rel]

    second_report = reconcile_campaign(store, campaign.campaign_id)
    assert second_report == report
    recovery_events_after = [
        e for e in store.events(campaign.campaign_id) if e["event"] == RECOVERY_EVENT
    ]
    assert len(recovery_events_after) == 1


def test_reconcile_does_not_trust_finding_fixed_without_saved_phase_count(
    tmp_path: Path, monkeypatch
) -> None:
    store, campaign, campaign_dir, _ = _run_live_phase(
        tmp_path,
        monkeypatch,
        drop_completed_save=True,
    )
    patches = sorted((campaign_dir / "patches").glob("campaign-fix-*.patch"))
    assert len(patches) == 1
    assert store.load(campaign.campaign_id).findings_fixed == 0

    report = reconcile_campaign(store, campaign.campaign_id)

    assert report.orphan_patches == (f"patches/{patches[0].name}",)
    assert patches[0].exists()


def test_reconcile_flags_symlink_inside_patches_dir(tmp_path: Path) -> None:
    store = CampaignStateManager(tmp_path / "campaigns")
    campaign = _make_campaign()
    store.save(campaign)
    campaign_dir = store.campaigns_dir / campaign.campaign_id
    patches_dir = campaign_dir / "patches"
    patches_dir.mkdir(parents=True)
    link = patches_dir / "stray.patch"
    link.symlink_to(campaign_dir / "missing.patch")

    report = reconcile_campaign(store, campaign.campaign_id)

    assert report.orphan_patches == ("patches/stray.patch",)
    assert link.is_symlink()


def test_reconcile_detects_torn_trailing_event_line_and_preserves_bytes(
    tmp_path: Path, caplog
) -> None:
    store = CampaignStateManager(tmp_path / "campaigns")
    campaign = _make_campaign()
    store.save(campaign)
    CampaignExecutor(store).run(campaign.campaign_id, dry_run=True)

    events_file = store.campaigns_dir / campaign.campaign_id / "events.jsonl"
    raw_lines = events_file.read_bytes().splitlines(keepends=True)
    truncated_last = raw_lines[-1][:20]
    torn_bytes = b"".join(raw_lines[:-1]) + truncated_last
    events_file.write_bytes(torn_bytes)

    with caplog.at_level(logging.WARNING, logger="bluei.campaigns.recovery"):
        report = reconcile_campaign(store, campaign.campaign_id)

    assert report.torn_event_lines == 1
    assert report.torn_event_line_numbers == (len(raw_lines),)
    # The final line in a completed dry-run log is campaign.completed; phase.completed precedes it.
    assert report.missing_phase_events == ()
    assert "unreadable line" in caplog.text

    after_bytes = events_file.read_bytes()
    assert after_bytes.startswith(torn_bytes)
    assert after_bytes[len(torn_bytes) : len(torn_bytes) + 1] == b"\n"
    trailing_record = json.loads(after_bytes[len(torn_bytes) + 1 :].decode("utf-8"))
    assert trailing_record["event"] == RECOVERY_EVENT
    assert trailing_record["payload"]["torn_event_lines"] == 1

    second_report = reconcile_campaign(store, campaign.campaign_id)
    assert second_report == report
    assert events_file.read_bytes() == after_bytes


def test_reconcile_detects_torn_phase_completed_line(tmp_path: Path) -> None:
    store = CampaignStateManager(tmp_path / "campaigns")
    campaign = _make_campaign()
    store.save(campaign)
    CampaignExecutor(store).run(campaign.campaign_id, dry_run=True)

    events_file = store.campaigns_dir / campaign.campaign_id / "events.jsonl"
    raw_lines = [
        line
        for line in events_file.read_bytes().splitlines(keepends=True)
        if json.loads(line.decode("utf-8"))["event"] != "campaign.completed"
    ]
    assert json.loads(raw_lines[-1].decode("utf-8"))["event"] == "phase.completed"
    events_file.write_bytes(b"".join(raw_lines[:-1]) + raw_lines[-1][:20])

    report = reconcile_campaign(store, campaign.campaign_id)

    assert report.torn_event_lines == 1
    assert report.torn_event_line_numbers == (len(raw_lines),)
    assert report.missing_phase_events == (
        MissingPhaseEvent(
            phase_id=campaign.phases[0].phase_id,
            event="phase.completed",
            expected=1,
            observed=0,
        ),
    )


def test_reconcile_detects_non_dict_and_invalid_utf8_event_lines(
    tmp_path: Path, caplog
) -> None:
    store = CampaignStateManager(tmp_path / "campaigns")
    campaign = _make_campaign()
    store.save(campaign)
    events_file = store.campaigns_dir / campaign.campaign_id / "events.jsonl"
    events_file.write_bytes(b"\n[1, 2, 3]\n\"oops\"\n\xff\xfe\n")

    with caplog.at_level(logging.WARNING, logger="bluei.campaigns.recovery"):
        report = reconcile_campaign(store, campaign.campaign_id)

    assert report.torn_event_lines == 3
    assert report.torn_event_line_numbers == (2, 3, 4)
    assert "skipped 3 unreadable line(s)" in caplog.text


def test_reconcile_detects_missing_events_when_event_append_dropped(
    tmp_path: Path, monkeypatch
) -> None:
    store, campaign, campaign_dir, _ = _run_live_phase(
        tmp_path,
        monkeypatch,
        drop_events={"finding.fixed", "phase.completed", "campaign.completed"},
    )
    phase_id = campaign.phases[0].phase_id
    patches = sorted((campaign_dir / "patches").glob("campaign-fix-*.patch"))
    assert len(patches) == 1

    report = reconcile_campaign(store, campaign.campaign_id)

    assert report.has_inconsistencies
    assert report.missing_phase_events == (
        MissingPhaseEvent(phase_id=phase_id, event="finding.fixed", expected=1, observed=0),
        MissingPhaseEvent(phase_id=phase_id, event="phase.completed", expected=1, observed=0),
    )
    assert report.orphan_patches == (f"patches/{patches[0].name}",)
    assert patches[0].exists()
    events = store.events(campaign.campaign_id)
    assert not any(e["event"] in {"finding.fixed", "phase.completed"} for e in events)
    assert [e["event"] for e in events][-1] == RECOVERY_EVENT


def test_reconcile_detects_missing_phase_completed_only(
    tmp_path: Path, monkeypatch
) -> None:
    store, campaign, _, _ = _run_live_phase(
        tmp_path,
        monkeypatch,
        drop_events={"phase.completed"},
    )
    phase_id = campaign.phases[0].phase_id

    report = reconcile_campaign(store, campaign.campaign_id)

    assert report.orphan_patches == ()
    assert report.torn_event_lines == 0
    assert report.missing_phase_events == (
        MissingPhaseEvent(phase_id=phase_id, event="phase.completed", expected=1, observed=0),
    )


def test_reconcile_detects_partial_finding_fixed_events(
    tmp_path: Path, monkeypatch
) -> None:
    store, campaign, campaign_dir, _ = _run_live_phase(
        tmp_path,
        monkeypatch,
        finding_count=2,
    )
    phase_id = campaign.phases[0].phase_id
    events_file = campaign_dir / "events.jsonl"
    kept = []
    dropped_fixed = False
    for line in events_file.read_text(encoding="utf-8").splitlines():
        record = json.loads(line)
        if record["event"] == "finding.fixed" and not dropped_fixed:
            dropped_fixed = True
            continue
        if record["event"] == "phase.completed":
            continue
        kept.append(line)
    events_file.write_text("\n".join(kept) + "\n", encoding="utf-8")

    report = reconcile_campaign(store, campaign.campaign_id)

    assert len(report.orphan_patches) == 1
    assert report.missing_phase_events == (
        MissingPhaseEvent(phase_id=phase_id, event="finding.fixed", expected=2, observed=1),
        MissingPhaseEvent(phase_id=phase_id, event="phase.completed", expected=1, observed=0),
    )


def test_reconcile_detects_missing_phase_completed_on_dry_run_phase(
    tmp_path: Path,
) -> None:
    store = CampaignStateManager(tmp_path / "campaigns")
    campaign = _make_campaign()
    store.save(campaign)
    CampaignExecutor(store).run(campaign.campaign_id, dry_run=True)
    events_file = store.campaigns_dir / campaign.campaign_id / "events.jsonl"
    kept = [
        line
        for line in events_file.read_text(encoding="utf-8").splitlines()
        if json.loads(line)["event"] != "phase.completed"
    ]
    events_file.write_text("\n".join(kept) + "\n", encoding="utf-8")

    report = reconcile_campaign(store, campaign.campaign_id)

    assert report.orphan_patches == ()
    assert report.torn_event_lines == 0
    assert report.missing_phase_events == (
        MissingPhaseEvent(
            phase_id=campaign.phases[0].phase_id,
            event="phase.completed",
            expected=1,
            observed=0,
        ),
    )


def test_reconcile_returns_report_when_recovery_event_append_fails(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    store = CampaignStateManager(tmp_path / "campaigns")
    campaign = _make_campaign()
    store.save(campaign)
    patches_dir = store.campaigns_dir / campaign.campaign_id / "patches"
    patches_dir.mkdir(parents=True)
    (patches_dir / "campaign-fix-orphan.patch").write_text("diff\n", encoding="utf-8")

    # The event is written through one O_NOFOLLOW descriptor; fail that write.
    from bluei.campaigns import recovery as recovery_module

    real_open = recovery_module.os.open

    def fail_open(path, flags, *args, **kwargs):
        if flags & os.O_WRONLY and str(path).endswith("events.jsonl"):
            raise OSError("read-only filesystem")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(recovery_module.os, "open", fail_open)

    with caplog.at_level(logging.WARNING, logger="bluei.campaigns.recovery"):
        report = reconcile_campaign(store, campaign.campaign_id)

    assert report.orphan_patches == ("patches/campaign-fix-orphan.patch",)
    assert "Could not append recovery.identified event" in caplog.text


def test_cli_status_prints_clean_and_inconsistent_recovery_reports(
    tmp_path: Path,
) -> None:
    repos_dir, campaign_dir, campaign_id = _create_cli_campaign(tmp_path)

    clean_status = _run_cli(repos_dir, "status", campaign_id)
    assert clean_status.returncode == 0
    assert "Recovery: clean" in clean_status.stdout

    patches_dir = campaign_dir / "patches"
    patches_dir.mkdir(parents=True)
    orphan = patches_dir / "campaign-fix-orphan.patch"
    orphan.write_text("diff --git a/a b/a\n", encoding="utf-8")
    events_file = campaign_dir / "events.jsonl"
    original_events = events_file.read_bytes()
    torn_bytes = original_events + b'{"event": "phase.comp'
    events_file.write_bytes(torn_bytes)

    dirty_status = _run_cli(repos_dir, "status", campaign_id)
    assert dirty_status.returncode == 0
    assert "Last event: campaign.created" in dirty_status.stdout
    assert "Recovery: inconsistencies found" in dirty_status.stdout
    assert "orphan patch: patches/campaign-fix-orphan.patch" in dirty_status.stdout
    assert "torn event log: 1 invalid line(s)" in dirty_status.stdout
    assert orphan.exists()
    assert events_file.read_bytes() == torn_bytes


def test_cli_status_invalid_utf8_events_is_read_only(tmp_path: Path) -> None:
    repos_dir, campaign_dir, campaign_id = _create_cli_campaign(tmp_path)
    events_file = campaign_dir / "events.jsonl"
    raw_bytes = events_file.read_bytes() + b"\xff\xfe\n"
    events_file.write_bytes(raw_bytes)

    result = _run_cli(repos_dir, "status", campaign_id)

    assert result.returncode == 0
    assert "Last event: (event log unreadable)" in result.stdout
    assert "Recovery: inconsistencies found" in result.stdout
    assert "torn event log: 1 invalid line(s)" in result.stdout
    assert events_file.read_bytes() == raw_bytes


def test_cli_status_prints_real_last_event_not_recovery_identified(
    tmp_path: Path,
) -> None:
    repos_dir, campaign_dir, campaign_id = _create_cli_campaign(tmp_path)
    assert _run_cli(repos_dir, "pause", campaign_id, "--reason", "hold").returncode == 0
    patches_dir = campaign_dir / "patches"
    patches_dir.mkdir(parents=True)
    (patches_dir / "campaign-fix-orphan.patch").write_text("diff\n", encoding="utf-8")
    events_file = campaign_dir / "events.jsonl"
    events_before = events_file.read_bytes()

    result = _run_cli(repos_dir, "status", campaign_id)

    assert result.returncode == 0
    assert "Last event: campaign.paused" in result.stdout
    assert f"Last event: {RECOVERY_EVENT}" not in result.stdout
    assert "orphan patch: patches/campaign-fix-orphan.patch" in result.stdout
    assert events_file.read_bytes() == events_before


def test_cli_status_and_resume_skip_when_campaign_lock_held(tmp_path: Path) -> None:
    repos_dir, campaign_dir, campaign_id = _create_cli_campaign(tmp_path)
    assert _run_cli(repos_dir, "pause", campaign_id, "--reason", "hold").returncode == 0
    patches_dir = campaign_dir / "patches"
    patches_dir.mkdir(parents=True)
    (patches_dir / "campaign-fix-orphan.patch").write_text("diff\n", encoding="utf-8")
    lock_path = campaign_dir / "campaign.lock"
    lock_path.write_text("", encoding="utf-8")
    events_file = campaign_dir / "events.jsonl"
    campaign_file = campaign_dir / "campaign.json"
    events_before = events_file.read_bytes()
    campaign_before = campaign_file.read_bytes()

    status_result = _run_cli(repos_dir, "status", campaign_id)
    assert status_result.returncode == 0
    assert "Recovery: skipped (campaign lock held)" in status_result.stdout
    assert "inconsistencies found" not in status_result.stdout
    assert events_file.read_bytes() == events_before
    assert campaign_file.read_bytes() == campaign_before
    assert lock_path.exists()

    resume_result = _run_cli(repos_dir, "resume", campaign_id)
    assert resume_result.returncode == 2
    assert "Recovery: skipped (campaign lock held)" in resume_result.stderr
    assert events_file.read_bytes() == events_before
    assert campaign_file.read_bytes() == campaign_before
    assert lock_path.exists()


def test_cli_run_dry_run_reconciles_in_executor_with_single_recovery_event(
    tmp_path: Path,
) -> None:
    repos_dir, campaign_dir, campaign_id = _create_cli_campaign(tmp_path)
    patches_dir = campaign_dir / "patches"
    patches_dir.mkdir(parents=True)
    (patches_dir / "campaign-fix-orphan.patch").write_text("diff\n", encoding="utf-8")
    campaign_file = campaign_dir / "campaign.json"
    campaign_before = campaign_file.read_bytes()

    first = _run_cli(repos_dir, "run", campaign_id, "--dry-run")
    second = _run_cli(repos_dir, "run", campaign_id, "--dry-run")

    for res in (first, second):
        assert res.returncode == 2
        assert f"refusing to run campaign '{campaign_id}'" in res.stderr
        assert "patches/campaign-fix-orphan.patch" in res.stderr
    assert not (campaign_dir / "campaign.lock").exists()
    assert campaign_file.read_bytes() == campaign_before
    events = [
        json.loads(line)
        for line in (campaign_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    recovery_events = [e for e in events if e["event"] == RECOVERY_EVENT]
    assert len(recovery_events) == 1
    assert recovery_events[0]["payload"]["orphan_patches"] == [
        "patches/campaign-fix-orphan.patch"
    ]


def test_executor_run_direct_raises_recovery_error_and_releases_lock(
    tmp_path: Path,
) -> None:
    store = CampaignStateManager(tmp_path / "campaigns")
    campaign = _make_campaign()
    store.save(campaign)
    campaign_dir = store.campaigns_dir / campaign.campaign_id
    patches_dir = campaign_dir / "patches"
    patches_dir.mkdir(parents=True)
    (patches_dir / "campaign-fix-orphan.patch").write_text("diff\n", encoding="utf-8")

    with pytest.raises(CampaignRecoveryError) as exc_info:
        CampaignExecutor(store).run(campaign.campaign_id, dry_run=True)

    assert exc_info.value.report.orphan_patches == (
        "patches/campaign-fix-orphan.patch",
    )
    assert not (campaign_dir / "campaign.lock").exists()
    assert store.load(campaign.campaign_id).status == CampaignStatus.planning
    recovery_events = [
        e for e in store.events(campaign.campaign_id) if e["event"] == RECOVERY_EVENT
    ]
    assert len(recovery_events) == 1


@pytest.mark.parametrize(
    "mutation",
    ["missing", "empty", "non_string", "outside", "symlink", "directory"],
)
def test_reconcile_reports_missing_or_invalid_finding_fixed_patch(
    tmp_path: Path, monkeypatch, mutation: str
) -> None:
    store, campaign, campaign_dir, _ = _run_live_phase(tmp_path, monkeypatch)
    events_file = campaign_dir / "events.jsonl"
    outside_patch = tmp_path / "outside.patch"
    outside_patch.write_text("diff\n", encoding="utf-8")
    records = [
        json.loads(line)
        for line in events_file.read_text(encoding="utf-8").splitlines()
    ]
    fixed_record = next(r for r in records if r["event"] == "finding.fixed")
    original_patch = Path(fixed_record["payload"]["patch"])
    assert original_patch.is_file()

    if mutation == "missing":
        original_patch.unlink()
    elif mutation == "empty":
        fixed_record["payload"]["patch"] = ""
    elif mutation == "non_string":
        fixed_record["payload"]["patch"] = 123
    elif mutation == "outside":
        fixed_record["payload"]["patch"] = str(outside_patch)
    elif mutation == "symlink":
        link_path = original_patch.parent / "link.patch"
        link_path.symlink_to(original_patch)
        fixed_record["payload"]["patch"] = str(link_path)
    else:
        dir_path = original_patch.parent / "patch-dir"
        dir_path.mkdir()
        fixed_record["payload"]["patch"] = str(dir_path)

    events_file.write_text(
        "\n".join(json.dumps(r, sort_keys=True) for r in records) + "\n",
        encoding="utf-8",
    )

    report = reconcile_campaign(store, campaign.campaign_id, record_event=False)

    assert report.has_inconsistencies
    assert len(report.missing_patches) == 1
    assert "missing patch:" in "\n".join(report.format_lines())
    assert "missing patch(es)" in report.summary()

    # Exercise CLI status (read-only) and resume (exit 2) against the same state layout.
    repos_dir = tmp_path / "repos"
    cli_store = CampaignStateManager(repos_dir / "demo" / "state" / "campaigns")
    cli_campaign = store.load(campaign.campaign_id)
    cli_campaign.status = CampaignStatus.paused
    cli_store.save(cli_campaign)
    cli_dir = cli_store.campaigns_dir / cli_campaign.campaign_id
    if (campaign_dir / "patches").exists():
        import shutil

        shutil.copytree(campaign_dir / "patches", cli_dir / "patches", symlinks=True)
    cli_events = cli_dir / "events.jsonl"
    cli_events.write_bytes(events_file.read_bytes().replace(
        str(campaign_dir / "patches").encode("utf-8"),
        str(cli_dir / "patches").encode("utf-8"),
    ))
    events_before = cli_events.read_bytes()

    status_result = _run_cli(repos_dir, "status", cli_campaign.campaign_id)
    assert status_result.returncode == 0
    assert "Recovery: inconsistencies found" in status_result.stdout
    assert "missing patch:" in status_result.stdout
    assert cli_events.read_bytes() == events_before

    resume_result = _run_cli(repos_dir, "resume", cli_campaign.campaign_id)
    assert resume_result.returncode == 2
    assert "missing patch:" in resume_result.stderr


def test_reconcile_reports_excess_finding_fixed_events(
    tmp_path: Path, monkeypatch
) -> None:
    store, campaign, campaign_dir, _ = _run_live_phase(tmp_path, monkeypatch)
    phase_id = campaign.phases[0].phase_id
    events_file = campaign_dir / "events.jsonl"
    lines = events_file.read_text(encoding="utf-8").splitlines()
    fixed_line = next(line for line in lines if json.loads(line)["event"] == "finding.fixed")
    lines.append(fixed_line)
    events_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    report = reconcile_campaign(store, campaign.campaign_id)

    assert report.has_inconsistencies
    assert report.excess_finding_fixed_events == (
        ExcessFindingFixedEvent(phase_id=phase_id, expected=1, observed=2),
    )
    assert "excess finding.fixed event(s)" in report.summary()
    assert "excess event:" in "\n".join(report.format_lines())
    recovery_events = [
        e for e in store.events(campaign.campaign_id) if e["event"] == RECOVERY_EVENT
    ]
    assert len(recovery_events) == 1
    assert recovery_events[0]["payload"]["excess_finding_fixed_events"] == [
        {"phase_id": phase_id, "expected": 1, "observed": 2}
    ]


def test_reconcile_torn_middle_line_parses_later_events_and_splits_lf_only(
    tmp_path: Path,
) -> None:
    store = CampaignStateManager(tmp_path / "campaigns")
    campaign = _make_campaign()
    store.save(campaign)
    CampaignExecutor(store).run(campaign.campaign_id, dry_run=True)

    events_file = store.campaigns_dir / campaign.campaign_id / "events.jsonl"
    raw_lines = events_file.read_bytes().split(b"\n")
    raw_lines = [line for line in raw_lines if line]
    phase_completed_idx = next(
        idx
        for idx, line in enumerate(raw_lines)
        if json.loads(line.decode("utf-8"))["event"] == "phase.completed"
    )
    torn_line = b'{"event": "broken"\r{"event": "smuggled"}'
    raw_lines.insert(phase_completed_idx, torn_line)
    raw_lines.append(b'{"a": 1}\x0b{"b": 2}')
    events_file.write_bytes(b"\n".join(raw_lines) + b"\n")

    report = reconcile_campaign(store, campaign.campaign_id)

    assert report.torn_event_lines == 2
    assert report.torn_event_line_numbers == (phase_completed_idx + 1, len(raw_lines))
    assert report.missing_phase_events == ()


def test_reconcile_clean_after_failed_validation_rollback(
    tmp_path: Path, monkeypatch
) -> None:
    worktree, target = _git_worktree(
        tmp_path,
        filename="app.py",
        content="line_1 = 'bad'\n",
    )
    campaign = _make_campaign(filename="app.py", count=1)
    campaign.phases[0].post_phase_checks = [[sys.executable, "-c", "import sys; sys.exit(1)"]]
    store = CampaignStateManager(tmp_path / "campaigns")
    store.save(campaign)
    _mock_candidate_closure(monkeypatch)

    def fix_runner(**kwargs):
        target.write_text("line_1 = 'good'\n", encoding="utf-8")
        return {"status": "success", "method": "unit-test"}

    result = CampaignExecutor(
        store,
        fix_runner=fix_runner,
        baseline_checks=_qualified_baseline(),
    ).run(
        campaign.campaign_id,
        dry_run=False,
        worktree_path=worktree,
        require_clean_worktree=True,
    )

    assert result["status"] == CampaignStatus.paused
    assert result["findings_fixed"] == 0
    assert target.read_text(encoding="utf-8") == "line_1 = 'bad'\n"
    events = store.events(campaign.campaign_id)
    assert any(e["event"] == "phase.rollback.applied" for e in events)

    report = reconcile_campaign(store, campaign.campaign_id)
    assert report.is_clean


def test_cli_unreadable_events_file_exits_1_without_traceback(
    tmp_path: Path,
) -> None:
    repos_dir, campaign_dir, campaign_id = _create_cli_campaign(tmp_path)
    events_file = campaign_dir / "events.jsonl"
    events_file.unlink()
    events_file.mkdir()

    for subargs in (
        ("status", campaign_id),
        ("resume", campaign_id),
        ("run", campaign_id, "--dry-run"),
    ):
        result = _run_cli(repos_dir, *subargs)
        assert result.returncode == 1, f"{subargs}: {result.stderr}"
        assert "bluei: campaign recovery failed:" in result.stderr
        assert "Traceback" not in result.stderr


def test_campaign_lock_release_keeps_a_successors_replacement_lock(tmp_path: Path) -> None:
    """Releasing a lock whose file was replaced must not unlink the successor's."""
    repos_dir, campaign_dir, campaign_id = _create_cli_campaign(tmp_path)
    lock_path = campaign_dir / "campaign.lock"
    with campaign_lock(CampaignStateManager(repos_dir / "demo" / "state" / "campaigns"), campaign_id):
        assert lock_path.exists()
        lock_path.unlink()
        lock_path.write_text("successor\n")
    assert lock_path.exists()
    assert lock_path.read_text() == "successor\n"
    lock_path.unlink()


def test_recovery_append_refuses_a_symlink_swapped_after_the_check(tmp_path: Path, monkeypatch) -> None:
    """A symlink swapped in after the islink check is refused with ELOOP and
    the target is never written through."""
    repos_dir, campaign_dir, campaign_id = _create_cli_campaign(tmp_path)
    events_file = campaign_dir / "events.jsonl"
    target = tmp_path / "target.jsonl"
    target.write_text("keep\n")
    events_file.unlink()
    events_file.symlink_to(target)
    real_islink = os.path.islink
    monkeypatch.setattr(
        os.path, "islink", lambda p: False if Path(p) == events_file else real_islink(p)
    )
    store = CampaignStateManager(repos_dir / "demo" / "state" / "campaigns")
    _append_recovery_event(store, campaign_id, events_file, [], {"k": "v"})
    assert target.read_text() == "keep\n"


def test_reconcile_tolerates_non_string_phase_id_in_torn_event(tmp_path: Path) -> None:
    """A hand-edited ``finding.fixed`` record with a list ``phase_id`` is not a
    reference and must not raise TypeError out of the orphan scan."""
    repos_dir, campaign_dir, campaign_id = _create_cli_campaign(tmp_path)
    patches_dir = campaign_dir / "patches"
    patches_dir.mkdir()
    (patches_dir / "other.patch").write_text("garbage\n")
    with (campaign_dir / "events.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "event": "finding.fixed",
                    "payload": {"phase_id": ["p1"], "finding_id": "f9", "patch": "patches/other.patch"},
                }
            )
            + "\n"
        )
    store = CampaignStateManager(repos_dir / "demo" / "state" / "campaigns")
    report = reconcile_campaign(store, campaign_id, record_event=False)
    assert report.orphan_patches == ("patches/other.patch",)


def test_reconcile_reports_symlink_loop_under_patches_without_raising(tmp_path: Path) -> None:
    repos_dir, campaign_dir, campaign_id = _create_cli_campaign(tmp_path)
    patches_dir = campaign_dir / "patches"
    patches_dir.mkdir()
    loop_a = patches_dir / "loop-a"
    loop_b = patches_dir / "loop-b"
    os.symlink(loop_b, loop_a)
    os.symlink(loop_a, loop_b)
    store = CampaignStateManager(repos_dir / "demo" / "state" / "campaigns")
    report = reconcile_campaign(store, campaign_id, record_event=False)
    assert "patches/loop-a" in report.orphan_patches
    assert "patches/loop-b" in report.orphan_patches
    assert report.has_inconsistencies


def test_reconcile_reports_dangling_patches_symlink(tmp_path: Path) -> None:
    repos_dir, campaign_dir, campaign_id = _create_cli_campaign(tmp_path)
    assert _run_cli(repos_dir, "pause", campaign_id, "--reason", "hold").returncode == 0
    patches_link = campaign_dir / "patches"
    patches_link.symlink_to(campaign_dir / "missing-patches-dir")

    store = CampaignStateManager(repos_dir / "demo" / "state" / "campaigns")
    report = reconcile_campaign(store, campaign_id, record_event=False)
    assert report.orphan_patches == ("patches",)
    assert patches_link.is_symlink()

    status_result = _run_cli(repos_dir, "status", campaign_id)
    assert status_result.returncode == 0
    assert "orphan patch: patches" in status_result.stdout

    resume_result = _run_cli(repos_dir, "resume", campaign_id)
    assert resume_result.returncode == 2
    assert "orphan patch: patches" in resume_result.stderr


@pytest.mark.parametrize("kind", ["orphan_patch", "torn_events", "missing_events"])
def test_cli_resume_and_run_refuse_on_hard_inconsistency(
    tmp_path: Path, kind: str
) -> None:
    repos_dir, campaign_dir, campaign_id = _create_cli_campaign(tmp_path)
    pause_result = _run_cli(repos_dir, "pause", campaign_id, "--reason", "hold")
    assert pause_result.returncode == 0, pause_result.stderr

    campaign_file = campaign_dir / "campaign.json"
    events_file = campaign_dir / "events.jsonl"
    expected_fragment = ""
    if kind == "orphan_patch":
        patches_dir = campaign_dir / "patches"
        patches_dir.mkdir(parents=True)
        orphan = patches_dir / "campaign-fix-orphan.patch"
        orphan.write_text("diff --git a/a b/a\n", encoding="utf-8")
        expected_fragment = "patches/campaign-fix-orphan.patch"
    elif kind == "torn_events":
        events_file.write_bytes(events_file.read_bytes() + b'{"broken":')
        expected_fragment = "torn event log: 1 invalid line(s)"
    else:
        data = json.loads(campaign_file.read_text(encoding="utf-8"))
        data["phases"][0]["status"] = PhaseStatus.completed.value
        data["phases"][0]["findings_fixed"] = 1
        data["findings_fixed"] = 1
        campaign_file.write_text(json.dumps(data, indent=2), encoding="utf-8")
        expected_fragment = "missing finding.fixed"

    resume_result = _run_cli(repos_dir, "resume", campaign_id)
    assert resume_result.returncode == 2
    assert f"refusing to resume campaign '{campaign_id}'" in resume_result.stderr
    assert expected_fragment in resume_result.stderr
    assert json.loads(campaign_file.read_text(encoding="utf-8"))["status"] == "paused"

    run_dry = _run_cli(repos_dir, "run", campaign_id, "--dry-run")
    assert run_dry.returncode == 2
    assert f"refusing to run campaign '{campaign_id}'" in run_dry.stderr
    assert expected_fragment in run_dry.stderr
    assert json.loads(campaign_file.read_text(encoding="utf-8"))["status"] == "paused"

    worktree, target = _git_worktree(tmp_path)
    run_mutate = _run_cli(
        repos_dir,
        "run",
        campaign_id,
        "--allow-mutate",
        "--worktree",
        str(worktree),
    )
    assert run_mutate.returncode == 2
    assert f"refusing to run campaign '{campaign_id}'" in run_mutate.stderr
    assert expected_fragment in run_mutate.stderr
    assert target.read_text(encoding="utf-8") == "value = 1  \n"
    if kind == "orphan_patch":
        assert (campaign_dir / "patches" / "campaign-fix-orphan.patch").exists()


def test_cli_resume_and_run_proceed_when_reconciliation_clean(tmp_path: Path) -> None:
    repos_dir, campaign_dir, campaign_id = _create_cli_campaign(tmp_path)
    assert _run_cli(repos_dir, "pause", campaign_id).returncode == 0

    resume_result = _run_cli(repos_dir, "resume", campaign_id)
    assert resume_result.returncode == 0, resume_result.stderr
    assert f"Resumed: {campaign_id}" in resume_result.stdout

    run_result = _run_cli(repos_dir, "run", campaign_id, "--dry-run")
    assert run_result.returncode == 0, run_result.stderr
    assert "Dry-run complete" in run_result.stdout
    assert "status=completed" in run_result.stdout
    events = [
        json.loads(line)
        for line in (campaign_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert not any(event["event"] == RECOVERY_EVENT for event in events)


def test_cli_resume_refused_when_lock_held_writes_nothing(tmp_path: Path) -> None:
    repos_dir, campaign_dir, campaign_id = _create_cli_campaign(tmp_path)
    assert _run_cli(repos_dir, "pause", campaign_id, "--reason", "hold").returncode == 0
    patches_dir = campaign_dir / "patches"
    patches_dir.mkdir(parents=True)
    (patches_dir / "campaign-fix-orphan.patch").write_text("diff\n", encoding="utf-8")
    events_file = campaign_dir / "events.jsonl"
    campaign_file = campaign_dir / "campaign.json"
    events_before = events_file.read_bytes()
    campaign_before = campaign_file.read_bytes()
    store = CampaignStateManager(repos_dir / "demo" / "state" / "campaigns")
    lock_path = campaign_dir / "campaign.lock"

    with campaign_lock(store, campaign_id):
        assert lock_path.exists()
        resume_result = _run_cli(repos_dir, "resume", campaign_id)
        assert resume_result.returncode == 2
        assert (
            "campaign is already running (lock held); resume refused"
            in resume_result.stderr
        )
        assert events_file.read_bytes() == events_before
        assert campaign_file.read_bytes() == campaign_before
        assert lock_path.exists()

    assert not lock_path.exists()


def test_cli_resume_acquires_and_releases_lock(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    repos_dir, campaign_dir, campaign_id = _create_cli_campaign(tmp_path)
    assert _run_cli(repos_dir, "pause", campaign_id, "--reason", "hold").returncode == 0
    lock_path = campaign_dir / "campaign.lock"
    observed: list[tuple[str, bool]] = []

    import bluei.campaigns.recovery as recovery_mod

    orig_reconcile = recovery_mod.reconcile_campaign
    orig_resume = cmd_campaign._resume_campaign

    def spy_reconcile(*args, **kwargs):
        observed.append(("reconcile", lock_path.exists()))
        return orig_reconcile(*args, **kwargs)

    def spy_resume(*args, **kwargs):
        observed.append(("resume", lock_path.exists()))
        return orig_resume(*args, **kwargs)

    monkeypatch.setattr(recovery_mod, "reconcile_campaign", spy_reconcile)
    monkeypatch.setattr(cmd_campaign, "_resume_campaign", spy_resume)

    rc = cmd_campaign._cmd_campaign(
        ["resume", campaign_id, "--repo", "demo", "--state-root", str(repos_dir)]
    )
    out = capsys.readouterr()

    assert rc == 0, out.err
    assert f"Resumed: {campaign_id}" in out.out
    assert observed == [("reconcile", True), ("resume", True)]
    assert not lock_path.exists()

    # Refusal path must also release the lock.
    assert _run_cli(repos_dir, "pause", campaign_id, "--reason", "hold").returncode == 0
    patches_dir = campaign_dir / "patches"
    patches_dir.mkdir(parents=True)
    (patches_dir / "campaign-fix-orphan.patch").write_text("diff\n", encoding="utf-8")
    observed.clear()

    refused_rc = cmd_campaign._cmd_campaign(
        ["resume", campaign_id, "--repo", "demo", "--state-root", str(repos_dir)]
    )
    refused_out = capsys.readouterr()

    assert refused_rc == 2, refused_out.err
    assert observed == [("reconcile", True)]
    assert not lock_path.exists()


@pytest.mark.parametrize("target_kind", ["live_target", "dangling"])
def test_cli_symlinked_events_log_fails_closed(
    tmp_path: Path, caplog, target_kind: str
) -> None:
    repos_dir, campaign_dir, campaign_id = _create_cli_campaign(tmp_path)
    assert _run_cli(repos_dir, "pause", campaign_id, "--reason", "hold").returncode == 0
    events_file = campaign_dir / "events.jsonl"
    events_file.unlink()
    target = tmp_path / "external-target.jsonl"
    sentinel = b'{"event": "secret.external", "payload": {}}\n'
    if target_kind == "live_target":
        target.write_bytes(sentinel)
    events_file.symlink_to(target)
    campaign_file = campaign_dir / "campaign.json"
    campaign_before = campaign_file.read_bytes()

    store = CampaignStateManager(repos_dir / "demo" / "state" / "campaigns")
    with caplog.at_level(logging.WARNING, logger="bluei.campaigns.recovery"):
        report = reconcile_campaign(store, campaign_id, record_event=True)

    assert report.events_log_symlink is True
    assert report.has_inconsistencies is True
    assert report.event_payload()["events_log_symlink"] is True
    assert "events log is a symlink" in report.summary()
    assert "events log is a symlink" in "\n".join(report.format_lines())
    assert "is a symlink" in caplog.text

    status_result = _run_cli(repos_dir, "status", campaign_id)
    assert status_result.returncode == 0, status_result.stderr
    assert "events log is a symlink" in status_result.stdout
    assert "secret.external" not in status_result.stdout

    resume_result = _run_cli(repos_dir, "resume", campaign_id)
    assert resume_result.returncode == 2
    assert "events log is a symlink" in resume_result.stderr
    assert not (campaign_dir / "campaign.lock").exists()

    run_dry = _run_cli(repos_dir, "run", campaign_id, "--dry-run")
    assert run_dry.returncode == 2
    assert "events log is a symlink" in run_dry.stderr
    assert not (campaign_dir / "campaign.lock").exists()

    worktree, wt_target = _git_worktree(tmp_path)
    run_mutate = _run_cli(
        repos_dir,
        "run",
        campaign_id,
        "--allow-mutate",
        "--worktree",
        str(worktree),
    )
    assert run_mutate.returncode == 2
    assert "events log is a symlink" in run_mutate.stderr
    assert wt_target.read_text(encoding="utf-8") == "value = 1  \n"
    assert not (campaign_dir / "campaign.lock").exists()

    assert events_file.is_symlink()
    assert campaign_file.read_bytes() == campaign_before
    if target_kind == "live_target":
        assert target.read_bytes() == sentinel
    else:
        assert not target.exists()


def test_cli_status_filters_trailing_recovery_identified_event(tmp_path: Path) -> None:
    repos_dir, campaign_dir, campaign_id = _create_cli_campaign(tmp_path)
    assert _run_cli(repos_dir, "pause", campaign_id, "--reason", "hold").returncode == 0
    patches_dir = campaign_dir / "patches"
    patches_dir.mkdir(parents=True)
    (patches_dir / "campaign-fix-orphan.patch").write_text("diff\n", encoding="utf-8")

    # Refused resume appends recovery.identified as the trailing record.
    refused = _run_cli(repos_dir, "resume", campaign_id)
    assert refused.returncode == 2
    events_file = campaign_dir / "events.jsonl"
    records = [
        json.loads(line)
        for line in events_file.read_text(encoding="utf-8").splitlines()
    ]
    assert records[-1]["event"] == RECOVERY_EVENT

    # Append a second trailing recovery.identified record to verify multiple are skipped.
    with events_file.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {
                    "ts": "2026-01-01T00:00:00Z",
                    "event": RECOVERY_EVENT,
                    "payload": {"extra": True},
                },
                sort_keys=True,
            )
            + "\n"
        )
    events_before = events_file.read_bytes()

    status_result = _run_cli(repos_dir, "status", campaign_id)

    assert status_result.returncode == 0, status_result.stderr
    assert "Last event: campaign.paused" in status_result.stdout
    assert f"Last event: {RECOVERY_EVENT}" not in status_result.stdout
    assert "orphan patch: patches/campaign-fix-orphan.patch" in status_result.stdout
    assert events_file.read_bytes() == events_before


def test_cli_run_nonexistent_worktree_not_labelled_recovery(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    repos_dir, _, campaign_id = _create_cli_campaign(tmp_path)
    missing_wt = tmp_path / "does-not-exist-worktree"

    cli_result = _run_cli(
        repos_dir,
        "run",
        campaign_id,
        "--allow-mutate",
        "--worktree",
        str(missing_wt),
    )
    assert cli_result.returncode == 1
    assert "campaign recovery failed" not in cli_result.stderr
    assert "not found." not in cli_result.stderr

    # Exercise the narrowed FileNotFoundError handler directly when campaign.json exists.
    def raise_missing_worktree(self, *args, **kwargs):
        raise FileNotFoundError(errno.ENOENT, "No such file or directory", str(missing_wt))

    monkeypatch.setattr(CampaignExecutor, "run", raise_missing_worktree)
    rc = cmd_campaign._cmd_campaign(
        [
            "run",
            campaign_id,
            "--allow-mutate",
            "--worktree",
            str(missing_wt),
            "--repo",
            "demo",
            "--state-root",
            str(repos_dir),
        ]
    )
    err = capsys.readouterr().err
    assert rc == 1
    assert str(missing_wt) in err
    assert "campaign recovery failed" not in err
    assert "not found." not in err

    # Missing campaign.json itself still reports campaign not found.
    monkeypatch.undo()
    missing_campaign = _run_cli(repos_dir, "run", "no-such-campaign", "--dry-run")
    assert missing_campaign.returncode == 1
    assert "bluei: campaign 'no-such-campaign' not found." in missing_campaign.stderr
