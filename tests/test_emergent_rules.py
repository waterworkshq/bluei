import ast
import importlib.util
import json
import re
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from bluei.app.emergent_rules import (
    DetectionPattern,
    DetectionType,
    EmergentRule,
    EmergentRuleStatus,
    EmergentRuleStore,
    ShadowRuleMatch,
    _iter_structural_subtrees,
    _negative_corpus_rate,
    extract_detection_ast,
    extract_detection_regex,
    measure_false_positives,
    propose_rules_from_fix_patterns,
    propose_rules_from_findings,
    discover_active_rule_findings,
    scan_shadow_rules,
)
from bluei.engine.models import Finding
from bluei.engine.pattern_store import FixPattern
from bluei.engine.structural_hash import compute_structural_hash


def _days_ago(n: int) -> str:
    """ISO-8601 UTC timestamp ``n`` days before now — drift-proof for staleness tests."""
    return (datetime.now(timezone.utc) - timedelta(days=n)).isoformat()


def _rule(
    rule_id: str, status: EmergentRuleStatus = EmergentRuleStatus.PROPOSED, **kw
) -> EmergentRule:
    defaults = {
        "header": f"Test rule {rule_id}",
        "detection_pattern": DetectionPattern(search_pattern=rule_id),
        "language": "python",
        "category": "lint",
    }
    defaults.update(kw)
    return EmergentRule(rule_id=rule_id, status=status, **defaults)


def _finding(
    finding_id: str,
    rule: str,
    path: str = "src/api/users.py",
    snippet: str = "missing typed dict",
) -> Finding:
    return Finding(
        finding_id=finding_id,
        repo="demo",
        path=path,
        line=10,
        rule=rule,
        snippet=snippet,
        confidence=0.85,
        quick_win=False,
        safe_to_autofix=False,
    )


def test_emergent_rule_store_creates_and_updates_proposals_from_findings(
    tmp_path,
) -> None:
    store = EmergentRuleStore(tmp_path / "emergent_rules.json")

    result = store.observe_findings(
        [_finding("f-1", "llm-typed-dict"), _finding("f-2", "llm-typed-dict")],
        run_id="run-1",
        min_observations=2,
    )

    assert result["created"] == 1
    assert result["updated"] == 0
    rules = store.load()
    assert len(rules) == 1
    assert rules[0].status == EmergentRuleStatus.PROPOSED
    assert rules[0].observation_count == 2
    assert rules[0].evidence_runs == ["run-1"]
    assert rules[0].source_finding_ids == ["f-1", "f-2"]
    assert rules[0].detection_pattern.search_pattern == "llm-typed-dict"
    assert rules[0].detection_pattern.file_glob == "src/api/**"

    result = store.observe_findings(
        [_finding("f-3", "llm-typed-dict")],
        run_id="run-2",
        min_observations=1,
    )

    assert result["created"] == 0
    assert result["updated"] == 1
    reloaded = store.load()
    assert len(reloaded) == 1
    assert reloaded[0].observation_count == 3
    assert reloaded[0].evidence_runs == ["run-1", "run-2"]
    assert reloaded[0].source_finding_ids == ["f-1", "f-2", "f-3"]


def test_emergent_rule_store_ignores_existing_catalog_rules_and_low_evidence(
    tmp_path,
) -> None:
    store = EmergentRuleStore(tmp_path / "emergent_rules.json")

    result = store.observe_findings(
        [
            _finding("f-1", "type-explicit-any"),
            _finding("f-2", "llm-one-off"),
        ],
        run_id="run-1",
        existing_rule_ids={"type-explicit-any"},
        min_observations=2,
    )

    assert result == {"created": 0, "updated": 0, "skipped": 2}
    assert store.load() == []


def test_emergent_rules_round_trip_is_backward_compatible(tmp_path) -> None:
    path = tmp_path / "emergent_rules.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "rules": [
                    {
                        "rule_id": "er-abc",
                        "header": "Old rule",
                        "detection_pattern": {
                            "detection_type": "text_pattern",
                            "search_pattern": "old-rule",
                        },
                        "language": "python",
                        "category": "lint",
                        "status": "proposed",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    rules = EmergentRuleStore(path).load()

    assert len(rules) == 1
    assert rules[0].rule_id == "er-abc"
    assert rules[0].observation_count == 0
    assert rules[0].detection_pattern.file_glob == "**/*"


def test_propose_rules_from_findings_groups_by_rule_and_directory() -> None:
    proposals = propose_rules_from_findings(
        [
            _finding("f-1", "llm-typed-dict", "src/api/users.py"),
            _finding("f-2", "llm-typed-dict", "src/api/orders.py"),
            _finding("f-3", "llm-typed-dict", "src/ui/app.py"),
        ],
        run_id="run-1",
        min_observations=2,
    )

    assert len(proposals) == 1
    assert proposals[0].detection_pattern.file_glob == "src/api/**"
    assert proposals[0].observation_count == 2


def test_emergent_rule_store_validates_proposals_to_candidate_or_rejected(
    tmp_path,
) -> None:
    store = EmergentRuleStore(tmp_path / "emergent_rules.json")
    store.observe_findings(
        [
            _finding("f-1", "llm-typed-dict"),
            _finding("f-2", "llm-typed-dict"),
            _finding("f-3", "llm-style", "src/ui/app.py"),
            _finding("f-4", "llm-style", "src/ui/nav.py"),
        ],
        run_id="run-1",
        min_observations=2,
    )

    result = store.validate_proposals(existing_rule_ids={"llm-style"})

    assert result == {"candidate": 1, "rejected": 1, "unchanged": 0}
    rules = sorted(store.load(), key=lambda rule: rule.detection_pattern.search_pattern)
    assert rules[0].detection_pattern.search_pattern == "llm-style"
    assert rules[0].status == EmergentRuleStatus.REJECTED
    assert rules[0].rejected_reason == "covered_by_existing_rule"
    assert rules[1].detection_pattern.search_pattern == "llm-typed-dict"
    assert rules[1].status == EmergentRuleStatus.CANDIDATE


def test_emergent_rule_store_records_shadow_runs_and_promotes_safe_rule(
    tmp_path,
) -> None:
    store = EmergentRuleStore(tmp_path / "emergent_rules.json")
    store.observe_findings(
        [_finding("f-1", "llm-typed-dict"), _finding("f-2", "llm-typed-dict")],
        run_id="run-1",
        min_observations=2,
    )
    store.validate_proposals()
    rule = store.load()[0]

    rule.negative_examples = ["value = 42"]
    store.save([rule])

    first = store.record_shadow_run(
        rule.rule_id,
        matches=4,
        false_positives=0,
        min_shadow_runs=2,
        max_false_positive_rate=0.2,
    )
    assert first["status"] == "tentative"

    second = store.record_shadow_run(
        rule.rule_id,
        matches=5,
        false_positives=1,
        min_shadow_runs=2,
        max_false_positive_rate=0.2,
    )

    assert second["status"] == "active"
    reloaded = store.load()[0]
    assert reloaded.status == EmergentRuleStatus.ACTIVE
    assert reloaded.shadow_runs == 2
    assert reloaded.shadow_findings == 9
    assert reloaded.false_positive_count == 1
    assert reloaded.false_positive_rate == 1 / 9


def test_emergent_rule_store_rejects_noisy_shadow_rule(tmp_path) -> None:
    store = EmergentRuleStore(tmp_path / "emergent_rules.json")
    store.observe_findings(
        [_finding("f-1", "llm-style"), _finding("f-2", "llm-style")],
        run_id="run-1",
        min_observations=2,
    )
    store.validate_proposals()
    rule = store.load()[0]

    result = store.record_shadow_run(
        rule.rule_id,
        matches=5,
        false_positives=3,
        min_shadow_runs=1,
        max_false_positive_rate=0.2,
    )

    assert result["status"] == "rejected"
    reloaded = store.load()[0]
    assert reloaded.status == EmergentRuleStatus.REJECTED
    assert reloaded.rejected_reason == "shadow_false_positive_rate"


def test_record_shadow_run_zero_findings_stays_tentative(tmp_path) -> None:
    """A rule that never matched anything must not promote to ACTIVE.

    With zero shadow findings there is no positive evidence at all, so the
    promotion gate additionally requires ``shadow_findings > 0``. A
    zero-evidence rule stays TENTATIVE; operators can still force-promote
    via ``promote_rule``.
    """
    store = EmergentRuleStore(tmp_path / "emergent_rules.json")
    store.save([_rule("er-quiet", status=EmergentRuleStatus.TENTATIVE)])

    for _ in range(3):
        result = store.record_shadow_run(
            "er-quiet",
            matches=0,
            false_positives=0,
            min_shadow_runs=3,
            max_false_positive_rate=0.2,
        )

    assert result["status"] == "tentative"
    reloaded = store.load()[0]
    assert reloaded.status == EmergentRuleStatus.TENTATIVE
    assert reloaded.shadow_runs == 3
    assert reloaded.shadow_findings == 0


def test_record_shadow_run_promotes_with_real_findings(tmp_path) -> None:
    """Positive shadow evidence (findings > 0, zero FPs) still promotes ACTIVE."""
    store = EmergentRuleStore(tmp_path / "emergent_rules.json")
    store.save([_rule("er-live", status=EmergentRuleStatus.TENTATIVE,
                      negative_examples=["value = 42"])])

    for _ in range(3):
        result = store.record_shadow_run(
            "er-live",
            matches=2,
            false_positives=0,
            min_shadow_runs=3,
            max_false_positive_rate=0.2,
        )

    assert result["status"] == "active"
    assert store.load()[0].status == EmergentRuleStatus.ACTIVE


def test_propose_rules_from_fix_patterns_uses_successful_reuse_as_evidence() -> None:
    proposals = propose_rules_from_fix_patterns(
        [
            FixPattern(
                pattern_id="fp-1",
                rule="broad-except",
                language="python",
                file_path="src/api/users.py",
                before_snippet="except:",
                after_snippet="except Exception:",
                diff_patch="-except:\n+except Exception:",
                confidence=0.9,
                success_count=4,
                source_finding_ids=["f-1", "f-2"],
            ),
            FixPattern(
                pattern_id="fp-2",
                rule="broad-except",
                language="python",
                file_path="src/api/orders.py",
                before_snippet="except:",
                after_snippet="except Exception:",
                diff_patch="-except:\n+except Exception:",
                confidence=0.8,
                success_count=3,
                source_finding_ids=["f-3"],
            ),
            FixPattern(
                pattern_id="fp-low",
                rule="rename-var",
                language="python",
                file_path="src/ui/app.py",
                before_snippet="x = 1",
                after_snippet="count = 1",
                diff_patch="-x\n+count",
                confidence=0.9,
                success_count=1,
            ),
        ],
        run_id="patterns-1",
        min_success_count=3,
    )

    assert len(proposals) == 1
    proposal = proposals[0]
    assert proposal.detection_pattern.search_pattern == "broad-except"
    assert proposal.detection_pattern.file_glob == "src/api/**"
    assert proposal.observation_count == 7
    assert proposal.source_finding_ids == ["f-1", "f-2", "f-3"]
    assert "fix patterns" in proposal.notes


def test_emergent_rule_store_observes_fix_patterns(tmp_path) -> None:
    store = EmergentRuleStore(tmp_path / "emergent_rules.json")

    result = store.observe_fix_patterns(
        [
            FixPattern(
                pattern_id="fp-1",
                rule="broad-except",
                language="python",
                file_path="src/api/users.py",
                before_snippet="except:",
                after_snippet="except Exception:",
                diff_patch="-except:\n+except Exception:",
                confidence=0.9,
                success_count=5,
                source_finding_ids=["f-1"],
            )
        ],
        run_id="patterns-1",
        min_success_count=5,
    )

    assert result == {"created": 1, "updated": 0, "skipped": 0}
    rule = store.load()[0]
    assert rule.detection_pattern.search_pattern == "broad-except"
    assert rule.observation_count == 5


def test_scan_shadow_rules_finds_text_matches_with_relative_paths(tmp_path) -> None:
    worktree = tmp_path / "repo"
    target = worktree / "src" / "api" / "users.py"
    target.parent.mkdir(parents=True)
    target.write_text(
        "def handle():\n    # llm-typed-dict should be promoted\n", encoding="utf-8"
    )
    (worktree / "src" / "ui").mkdir(parents=True)
    (worktree / "src" / "ui" / "app.py").write_text(
        "# llm-typed-dict outside glob\n", encoding="utf-8"
    )

    matches = scan_shadow_rules(
        [
            EmergentRule(
                rule_id="er-shadow",
                header="Repeated type pattern",
                detection_pattern=DetectionPattern(
                    search_pattern="llm-typed-dict",
                    file_glob="src/api/**",
                ),
                language="python",
                category="type",
                status=EmergentRuleStatus.TENTATIVE,
            )
        ],
        worktree,
    )

    assert len(matches) == 1
    assert matches[0].rule_id == "er-shadow"
    assert matches[0].path == "src/api/users.py"
    assert matches[0].line == 2
    assert matches[0].snippet == "# llm-typed-dict should be promoted"
    assert matches[0].status == EmergentRuleStatus.TENTATIVE


def test_scan_shadow_rules_skips_non_shadowable_rules_and_empty_patterns(
    tmp_path,
) -> None:
    worktree = tmp_path / "repo"
    target = worktree / "src" / "api" / "users.py"
    target.parent.mkdir(parents=True)
    target.write_text("llm-typed-dict\n", encoding="utf-8")

    matches = scan_shadow_rules(
        [
            EmergentRule(
                rule_id="er-proposed",
                header="Proposed",
                detection_pattern=DetectionPattern(search_pattern="llm-typed-dict"),
                language="python",
                category="type",
                status=EmergentRuleStatus.PROPOSED,
            ),
            EmergentRule(
                rule_id="er-rejected",
                header="Rejected",
                detection_pattern=DetectionPattern(search_pattern="llm-typed-dict"),
                language="python",
                category="type",
                status=EmergentRuleStatus.REJECTED,
            ),
            EmergentRule(
                rule_id="er-empty",
                header="Empty",
                detection_pattern=DetectionPattern(search_pattern=""),
                language="python",
                category="type",
                status=EmergentRuleStatus.TENTATIVE,
            ),
        ],
        worktree,
    )

    assert matches == []


def test_emergent_rule_store_rejects_and_retires_rules(tmp_path) -> None:
    store = EmergentRuleStore(tmp_path / "emergent_rules.json")
    store.observe_findings(
        [_finding("f-1", "llm-typed-dict"), _finding("f-2", "llm-typed-dict")],
        run_id="run-1",
        min_observations=2,
    )
    rule_id = store.load()[0].rule_id

    rejected = store.reject_rule(rule_id, reason="too_noisy")

    assert rejected == {"status": "rejected", "updated": True}
    rule = store.load()[0]
    assert rule.status == EmergentRuleStatus.REJECTED
    assert rule.rejected_reason == "too_noisy"

    retired = store.retire_rule(rule_id, reason="superseded")

    assert retired == {"status": "retired", "updated": True}
    reloaded = store.load()[0]
    assert reloaded.status == EmergentRuleStatus.RETIRED
    assert reloaded.rejected_reason == "superseded"
    assert reloaded.retired_at is not None


def test_discover_active_rule_findings_converts_only_active_matches(tmp_path) -> None:
    worktree = tmp_path / "repo"
    target = worktree / "src" / "api" / "users.py"
    target.parent.mkdir(parents=True)
    target.write_text("def handle():\n    llm-typed-dict\n", encoding="utf-8")

    active = EmergentRule(
        rule_id="er-active",
        header="Repeated typed dict",
        detection_pattern=DetectionPattern(
            search_pattern="llm-typed-dict",
            file_glob="src/api/**",
        ),
        language="python",
        category="type",
        status=EmergentRuleStatus.ACTIVE,
        confidence=0.82,
        severity_default="low",
    )
    candidate = EmergentRule(
        rule_id="er-candidate",
        header="Candidate typed dict",
        detection_pattern=DetectionPattern(
            search_pattern="llm-typed-dict",
            file_glob="src/api/**",
        ),
        language="python",
        category="type",
        status=EmergentRuleStatus.CANDIDATE,
    )

    findings = discover_active_rule_findings(
        [active, candidate], worktree, repo_name="demo"
    )

    assert len(findings) == 1
    assert findings[0].finding_id.startswith("erf-")
    assert (
        findings[0].finding_id
        == discover_active_rule_findings(
            [active],
            worktree,
            repo_name="demo",
        )[0].finding_id
    )
    assert findings[0].repo == "demo"
    assert findings[0].path == "src/api/users.py"
    assert findings[0].line == 2
    assert findings[0].rule == "emergent:er-active"
    assert findings[0].snippet == "llm-typed-dict"
    assert findings[0].confidence == 0.82
    assert findings[0].severity == "low"
    assert findings[0].category == "type"
    assert findings[0].quick_win is False
    assert findings[0].safe_to_autofix is False


def test_approve_rule_transitions_to_active(tmp_path) -> None:
    store = EmergentRuleStore(tmp_path / "emergent_rules.json")
    for status in (
        EmergentRuleStatus.PROPOSED,
        EmergentRuleStatus.CANDIDATE,
        EmergentRuleStatus.TENTATIVE,
    ):
        store.save([_rule("er-test", status=status)])
        result = store.approve_rule("er-test")
        assert result["updated"] is True
        assert result["status"] == "active"
        rule = store.load()[0]
        assert rule.status == EmergentRuleStatus.ACTIVE
        assert rule.activated_at is not None


def test_approve_rejected_rule_fails(tmp_path) -> None:
    store = EmergentRuleStore(tmp_path / "emergent_rules.json")
    store.save([_rule("er-test", status=EmergentRuleStatus.REJECTED)])
    result = store.approve_rule("er-test")
    assert result["updated"] is False


def test_approve_retired_rule_fails(tmp_path) -> None:
    store = EmergentRuleStore(tmp_path / "emergent_rules.json")
    store.save([_rule("er-test", status=EmergentRuleStatus.RETIRED)])
    result = store.approve_rule("er-test")
    assert result["updated"] is False


def test_promote_rule_active_to_retired(tmp_path) -> None:
    store = EmergentRuleStore(tmp_path / "emergent_rules.json")
    store.save([_rule("er-test", status=EmergentRuleStatus.ACTIVE)])
    result = store.promote_rule("er-test")
    assert result["promoted"] is True
    rule = store.load()[0]
    assert rule.status == EmergentRuleStatus.RETIRED
    assert rule.retired_at is not None


def test_promote_rule_writes_plugin_yaml(tmp_path) -> None:
    store = EmergentRuleStore(tmp_path / "emergent_rules.json")
    store.save(
        [_rule("er-test", status=EmergentRuleStatus.ACTIVE, observation_count=10,
               negative_examples=["value = 42"])]
    )
    plugin_dir = tmp_path / "plugin"
    plugin_dir.mkdir()
    result = store.promote_rule("er-test", plugin_dir=plugin_dir)
    assert result["promoted"] is True
    assert result["plugin_written"] is True
    import yaml

    manifest = yaml.safe_load((plugin_dir / "plugin.yaml").read_text())
    rules = manifest["discovery"]["rules"]
    assert len(rules) == 1
    assert rules[0]["id"] == "er-test"
    assert rules[0]["promoted_from"] == "emergent"


def test_promote_rule_from_proposed_fails(tmp_path) -> None:
    store = EmergentRuleStore(tmp_path / "emergent_rules.json")
    store.save([_rule("er-test", status=EmergentRuleStatus.PROPOSED)])
    result = store.promote_rule("er-test")
    assert result["promoted"] is False


def test_retire_stale_rules_removes_old_active(tmp_path) -> None:
    store = EmergentRuleStore(tmp_path / "emergent_rules.json")
    store.save(
        [
            _rule(
                "er-old",
                status=EmergentRuleStatus.ACTIVE,
                updated_at=_days_ago(200),
            ),
            _rule(
                "er-recent",
                status=EmergentRuleStatus.ACTIVE,
                updated_at=_days_ago(5),
            ),
        ]
    )
    result = store.retire_stale_rules(active_days=60)
    assert result["retired"] >= 1
    rules = store.load()
    old = next(r for r in rules if r.rule_id == "er-old")
    recent = next(r for r in rules if r.rule_id == "er-recent")
    assert old.status == EmergentRuleStatus.RETIRED
    assert recent.status == EmergentRuleStatus.ACTIVE


def test_retire_stale_rules_caps_at_max_active(tmp_path) -> None:
    store = EmergentRuleStore(tmp_path / "emergent_rules.json")
    rules = [
        _rule(
            f"er-{i}",
            status=EmergentRuleStatus.ACTIVE,
            updated_at=_days_ago(5),
        )
        for i in range(5)
    ]
    store.save(rules)
    result = store.retire_stale_rules(max_active=2)
    assert result["retired"] == 3
    active = [r for r in store.load() if r.status == EmergentRuleStatus.ACTIVE]
    assert len(active) == 2


def test_retire_stale_proposed_rules(tmp_path) -> None:
    store = EmergentRuleStore(tmp_path / "emergent_rules.json")
    store.save(
        [
            _rule(
                "er-stale-proposed",
                status=EmergentRuleStatus.PROPOSED,
                updated_at=_days_ago(200),
            ),
            _rule(
                "er-fresh-proposed",
                status=EmergentRuleStatus.PROPOSED,
                updated_at=_days_ago(5),
            ),
        ]
    )
    result = store.retire_stale_rules(proposed_days=30)
    assert result["retired"] >= 1
    rules = store.load()
    stale = next(r for r in rules if r.rule_id == "er-stale-proposed")
    fresh = next(r for r in rules if r.rule_id == "er-fresh-proposed")
    assert stale.status == EmergentRuleStatus.RETIRED
    assert fresh.status == EmergentRuleStatus.PROPOSED


def test_retire_stale_rules_handles_naive_timestamps(tmp_path) -> None:
    """Timezone-naive ``updated_at`` strings must not crash the age math.

    ``datetime.fromisoformat`` happily parses offset-less timestamps while
    ``now`` is tz-aware; without normalization the subtraction raises
    TypeError outside the try block. Naive values are normalized to UTC
    (same pattern as ``_check_staleness`` in pattern_confidence.py).
    """
    naive_recent = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    store = EmergentRuleStore(tmp_path / "emergent_rules.json")
    store.save(
        [
            _rule(
                "er-naive-old",
                status=EmergentRuleStatus.ACTIVE,
                updated_at="2026-01-01T00:00:00",
            ),
            _rule(
                "er-naive-recent",
                status=EmergentRuleStatus.ACTIVE,
                updated_at=naive_recent,
            ),
        ]
    )
    result = store.retire_stale_rules(active_days=60)
    assert result["retired"] == 1
    rules = store.load()
    old = next(r for r in rules if r.rule_id == "er-naive-old")
    recent = next(r for r in rules if r.rule_id == "er-naive-recent")
    assert old.status == EmergentRuleStatus.RETIRED
    assert recent.status == EmergentRuleStatus.ACTIVE


# ── Tests extracted from test_phase5_modules_remaining.py ──


class TestEmergentRulesObserveFixPatternsUpdate:
    """observe_fix_patterns updates an existing rule when pattern matches."""

    def test_observe_fix_patterns_updates_existing_rule(self, tmp_path):
        store = EmergentRuleStore(tmp_path / "rules.json")
        pattern1 = MagicMock()
        pattern1.pattern_id = "fp-1"
        pattern1.rule = "broad-except"
        pattern1.language = "python"
        pattern1.file_path = "src/api/users.py"
        pattern1.confidence = 0.9
        pattern1.success_count = 5
        pattern1.source_finding_ids = ["f-1"]
        store.observe_fix_patterns([pattern1], run_id="run-1", min_success_count=5)
        pattern2 = MagicMock()
        pattern2.pattern_id = "fp-2"
        pattern2.rule = "broad-except"
        pattern2.language = "python"
        pattern2.file_path = "src/api/orders.py"
        pattern2.confidence = 0.85
        pattern2.success_count = 6
        pattern2.source_finding_ids = ["f-2"]
        result = store.observe_fix_patterns(
            [pattern2], run_id="run-2", min_success_count=5
        )
        assert result["created"] == 0
        assert result["updated"] == 1


class TestEmergentRulesValidateUnchanged:
    """validate_proposals counts non-proposed rules as unchanged."""

    def test_validate_proposals_counts_non_proposed_as_unchanged(self, tmp_path):
        store = EmergentRuleStore(tmp_path / "rules.json")
        store.save(
            [
                _rule("er-candidate", status=EmergentRuleStatus.CANDIDATE),
                _rule("er-active", status=EmergentRuleStatus.ACTIVE),
            ]
        )
        result = store.validate_proposals()
        assert result["unchanged"] == 2
        assert result["candidate"] == 0
        assert result["rejected"] == 0


class TestEmergentRulesRecordShadowRun:
    """record_shadow_run transitions and edge cases."""

    def test_record_shadow_run_candidate_to_tentative(self, tmp_path):
        store = EmergentRuleStore(tmp_path / "rules.json")
        store.save([_rule("er-test", status=EmergentRuleStatus.CANDIDATE)])
        result = store.record_shadow_run(
            "er-test", matches=3, false_positives=0, min_shadow_runs=5
        )
        assert result["status"] == "tentative"
        assert result["updated"] is True
        assert result["shadow_runs"] == 1

    def test_record_shadow_run_non_tentative_returns_not_updated(self, tmp_path):
        store = EmergentRuleStore(tmp_path / "rules.json")
        store.save([_rule("er-test", status=EmergentRuleStatus.ACTIVE)])
        result = store.record_shadow_run("er-test", matches=3, false_positives=0)
        assert result["updated"] is False
        assert result["status"] == "active"

    def test_record_shadow_run_raises_for_missing_rule(self, tmp_path):
        store = EmergentRuleStore(tmp_path / "rules.json")
        with pytest.raises(KeyError):
            store.record_shadow_run("er-nonexistent", matches=1, false_positives=0)


class TestEmergentRulesRejectRaises:
    """reject_rule raises for missing rule."""

    def test_reject_rule_raises_for_missing(self, tmp_path):
        store = EmergentRuleStore(tmp_path / "rules.json")

        with pytest.raises(KeyError):
            store.reject_rule("er-nonexistent")


class TestEmergentRulesApproveEdgeCases:
    """approve_rule edge cases."""

    def test_approve_rule_raises_for_missing(self, tmp_path):
        store = EmergentRuleStore(tmp_path / "rules.json")

        with pytest.raises(KeyError):
            store.approve_rule("er-nonexistent")

    def test_approve_active_rule_returns_not_updated(self, tmp_path):
        store = EmergentRuleStore(tmp_path / "rules.json")
        store.save([_rule("er-test", status=EmergentRuleStatus.ACTIVE)])
        result = store.approve_rule("er-test")
        assert result["updated"] is False
        assert "cannot approve" in result["reason"]


class TestEmergentRulesRetireRaises:
    """retire_rule raises for missing rule."""

    def test_retire_rule_raises_for_missing(self, tmp_path):
        store = EmergentRuleStore(tmp_path / "rules.json")

        with pytest.raises(KeyError):
            store.retire_rule("er-nonexistent")


class TestEmergentRulesPromoteEdgeCases:
    """promote_rule edge cases."""

    def test_promote_rule_raises_for_missing(self, tmp_path):
        store = EmergentRuleStore(tmp_path / "rules.json")

        with pytest.raises(KeyError):
            store.promote_rule("er-nonexistent")

    def test_promote_rule_handles_corrupt_plugin_yaml(self, tmp_path):
        store = EmergentRuleStore(tmp_path / "rules.json")
        store.save([_rule("er-test", status=EmergentRuleStatus.ACTIVE,
                          negative_examples=["value = 42"])])
        plugin_dir = tmp_path / "plugin"
        plugin_dir.mkdir()
        (plugin_dir / "plugin.yaml").write_text("key: value\n", encoding="utf-8")
        with patch("yaml.safe_load", side_effect=Exception("yaml broke")):
            result = store.promote_rule("er-test", plugin_dir=plugin_dir)
        assert result["promoted"] is True
        assert result["plugin_written"] is True


class TestEmergentRulesRetireStaleBadDate:
    """retire_stale_rules handles unparseable date strings."""

    def test_retire_stale_rules_handles_bad_date(self, tmp_path):
        store = EmergentRuleStore(tmp_path / "rules.json")
        store.save(
            [
                _rule(
                    "er-bad-date",
                    status=EmergentRuleStatus.ACTIVE,
                    updated_at="not-a-date",
                ),
            ]
        )
        result = store.retire_stale_rules(active_days=60)
        assert result["retired"] == 0


class TestScanShadowRulesEdgeCases:
    """scan_shadow_rules edge cases."""

    def test_scan_shadow_skips_structural_detection_type(self, tmp_path):
        worktree = tmp_path / "repo"
        (worktree / "src").mkdir(parents=True)
        (worktree / "src" / "a.py").write_text("TODO\n", encoding="utf-8")
        rule = EmergentRule(
            rule_id="er-struct",
            header="Structural",
            detection_pattern=DetectionPattern(
                detection_type=DetectionType.STRUCTURAL,
                search_pattern="TODO",
            ),
            language="python",
            category="lint",
            status=EmergentRuleStatus.TENTATIVE,
        )
        assert scan_shadow_rules([rule], worktree) == []

    def test_scan_shadow_skips_non_file_paths(self, tmp_path):
        worktree = tmp_path / "repo"
        (worktree / "src").mkdir(parents=True)
        rule = EmergentRule(
            rule_id="er-dir",
            header="Dir match",
            detection_pattern=DetectionPattern(
                search_pattern="anything",
                file_glob="**/*",
            ),
            language="python",
            category="lint",
            status=EmergentRuleStatus.ACTIVE,
        )
        with patch.object(__import__("pathlib").Path, "is_file", return_value=False):
            matches = scan_shadow_rules([rule], worktree)
        assert matches == []

    def test_scan_shadow_handles_oserror(self, tmp_path):
        worktree = tmp_path / "repo"
        (worktree / "src").mkdir(parents=True)
        target = worktree / "src" / "a.py"
        target.write_text("needle_here\n", encoding="utf-8")
        rule = EmergentRule(
            rule_id="er-ose",
            header="OSError",
            detection_pattern=DetectionPattern(search_pattern="needle_here"),
            language="python",
            category="lint",
            status=EmergentRuleStatus.ACTIVE,
        )
        with patch.object(
            __import__("pathlib").Path, "read_text", side_effect=OSError("nope")
        ):
            matches = scan_shadow_rules([rule], worktree)
        assert matches == []


class TestDiscoverActiveRuleFindingsNoRule:
    """discover_active_rule_findings skips matches whose rule_id is not in the active list."""

    def test_discover_skips_when_rule_not_found(self, tmp_path):
        worktree = tmp_path / "repo"
        (worktree / "src").mkdir(parents=True)
        (worktree / "src" / "a.py").write_text("findme\n", encoding="utf-8")
        other_rule = EmergentRule(
            rule_id="er-other",
            header="Other",
            detection_pattern=DetectionPattern(search_pattern="findme"),
            language="python",
            category="lint",
            status=EmergentRuleStatus.ACTIVE,
        )
        with patch(
            "bluei.app.emergent_rules.scan_shadow_rules",
            return_value=[
                ShadowRuleMatch(
                    rule_id="er-missing",
                    path="src/a.py",
                    line=1,
                    snippet="findme",
                    status=EmergentRuleStatus.ACTIVE,
                )
            ],
        ):
            findings = discover_active_rule_findings(
                [other_rule], worktree, repo_name="demo"
            )
        assert findings == []


class TestProposeFixPatternsLowConfidence:
    """propose_rules_from_fix_patterns skips low-confidence patterns."""

    def test_propose_fix_patterns_skips_low_confidence(self):
        pattern = MagicMock()
        pattern.success_count = 10
        pattern.confidence = 0.3
        pattern.rule = "test-rule"
        pattern.file_path = "src/a.py"
        pattern.source_finding_ids = []
        result = propose_rules_from_fix_patterns(
            [pattern], run_id="r1", min_success_count=5
        )
        assert result == []


class TestShadowRuleMatchToDict:
    """ShadowRuleMatch.to_dict() produces the expected shape."""

    def test_shadow_rule_match_to_dict(self):
        match = ShadowRuleMatch(
            rule_id="er-abc",
            path="src/a.py",
            line=5,
            snippet="code here",
            status=EmergentRuleStatus.TENTATIVE,
        )
        d = match.to_dict()
        assert d["rule_id"] == "er-abc"
        assert d["status"] == "tentative"
        assert d["source"] == "emergent-shadow"
        assert d["line"] == 5
        assert d["snippet"] == "code here"


class TestEmergentRulesLoopContinues:
    """Multi-rule operations find the correct target after skipping others."""

    def test_record_shadow_run_finds_rule_after_skip(self, tmp_path):
        store = EmergentRuleStore(tmp_path / "rules.json")
        store.save(
            [
                _rule("er-first", status=EmergentRuleStatus.PROPOSED),
                _rule("er-second", status=EmergentRuleStatus.CANDIDATE),
            ]
        )
        result = store.record_shadow_run(
            "er-second", matches=1, false_positives=0, min_shadow_runs=5
        )
        assert result["status"] == "tentative"
        assert result["updated"] is True

    def test_reject_rule_finds_after_skip(self, tmp_path):
        store = EmergentRuleStore(tmp_path / "rules.json")
        store.save(
            [
                _rule("er-first", status=EmergentRuleStatus.PROPOSED),
                _rule("er-second", status=EmergentRuleStatus.PROPOSED),
            ]
        )
        result = store.reject_rule("er-second")
        assert result["updated"] is True
        rules = store.load()
        assert rules[1].status == EmergentRuleStatus.REJECTED

    def test_approve_rule_finds_after_skip(self, tmp_path):
        store = EmergentRuleStore(tmp_path / "rules.json")
        store.save(
            [
                _rule("er-first", status=EmergentRuleStatus.PROPOSED),
                _rule("er-second", status=EmergentRuleStatus.CANDIDATE),
            ]
        )
        result = store.approve_rule("er-second")
        assert result["updated"] is True
        assert result["status"] == "active"

    def test_retire_rule_finds_after_skip(self, tmp_path):
        store = EmergentRuleStore(tmp_path / "rules.json")
        store.save(
            [
                _rule("er-first", status=EmergentRuleStatus.ACTIVE),
                _rule("er-second", status=EmergentRuleStatus.ACTIVE),
            ]
        )
        result = store.retire_rule("er-second")
        assert result["updated"] is True
        rules = store.load()
        assert rules[1].status == EmergentRuleStatus.RETIRED

    def test_observe_findings_with_skipped_entries(self, tmp_path):
        store = EmergentRuleStore(tmp_path / "rules.json")
        findings = [_finding(f"f-{i}", "some-rule") for i in range(6)]
        result = store.observe_findings(findings, run_id="run-1", min_observations=5)
        assert result["created"] == 1
        assert result["skipped"] == 0


# ── Slice 5 (ADR-0021): detection extraction + evidence hardening ──


class TestExtractDetectionRegex:
    """AC-P3-1: extract_detection_regex behavior."""

    def test_abstracts_python_call_into_regex(self):
        regex = extract_detection_regex('raise ValueError("bad")', "python")
        assert regex
        assert r"\w+" in regex
        assert re.search(regex, "raise CustomError(custom_msg)")
        assert not re.search(regex, 'return ValueError("bad")')

    def test_returns_empty_on_unparseable_python(self):
        assert extract_detection_regex("not valid python !!!", "python") == ""

    def test_returns_empty_on_empty_snippet(self):
        assert extract_detection_regex("", "python") == ""
        assert extract_detection_regex("   ", "python") == ""

    def test_non_python_uses_lowercase_identifier_regex(self):
        regex = extract_detection_regex("foo.bar(x)", "go")
        assert regex
        assert r"\w+" in regex


class TestScanShadowRulesRegexBranch:
    """AC-P3-2: scan_shadow_rules dispatches on detection_type."""

    def test_regex_pattern_uses_re_search(self, tmp_path):
        import re as _re

        worktree = tmp_path / "repo"
        (worktree / "src").mkdir(parents=True)
        (worktree / "src" / "a.py").write_text(
            "raise CustomError(custom_msg)\nreturn ValueError('bad')\n",
            encoding="utf-8",
        )
        rule = EmergentRule(
            rule_id="er-regex",
            header="Regex",
            detection_pattern=DetectionPattern(
                detection_type=DetectionType.REGEX_PATTERN,
                search_pattern=r"raise (\w+)\((\w+)\)",
                file_glob="**/*",
            ),
            language="python",
            category="lint",
            status=EmergentRuleStatus.TENTATIVE,
        )
        matches = scan_shadow_rules([rule], worktree)
        assert len(matches) == 1
        assert matches[0].line == 1
        assert matches[0].rule_id == "er-regex"

    def test_text_pattern_still_substring(self, tmp_path):
        worktree = tmp_path / "repo"
        (worktree / "src").mkdir(parents=True)
        (worktree / "src" / "a.py").write_text("shell=True\n", encoding="utf-8")
        rule = EmergentRule(
            rule_id="er-text",
            header="Text",
            detection_pattern=DetectionPattern(
                detection_type=DetectionType.TEXT_PATTERN,
                search_pattern="shell=True",
            ),
            language="python",
            category="lint",
            status=EmergentRuleStatus.ACTIVE,
        )
        matches = scan_shadow_rules([rule], worktree)
        assert len(matches) == 1

    def test_structural_still_skipped(self, tmp_path):
        worktree = tmp_path / "repo"
        (worktree / "src").mkdir(parents=True)
        (worktree / "src" / "a.py").write_text("TODO\n", encoding="utf-8")
        rule = EmergentRule(
            rule_id="er-struct",
            header="Structural",
            detection_pattern=DetectionPattern(
                detection_type=DetectionType.STRUCTURAL,
                search_pattern="TODO",
            ),
            language="python",
            category="lint",
            status=EmergentRuleStatus.TENTATIVE,
        )
        assert scan_shadow_rules([rule], worktree) == []

    def test_invalid_regex_is_skipped(self, tmp_path):
        worktree = tmp_path / "repo"
        (worktree / "src").mkdir(parents=True)
        (worktree / "src" / "a.py").write_text("anything\n", encoding="utf-8")
        rule = EmergentRule(
            rule_id="er-bad",
            header="Bad regex",
            detection_pattern=DetectionPattern(
                detection_type=DetectionType.REGEX_PATTERN,
                search_pattern="(unbalanced",
            ),
            language="python",
            category="lint",
            status=EmergentRuleStatus.TENTATIVE,
        )
        assert scan_shadow_rules([rule], worktree) == []


class TestProposeRulesFromFindingsRegex:
    """AC-P3-3 (alpha.4): regex proposal for parseable snippets.

    Superseded for Python by AC-P4-3 (alpha.5 Slice 1): parseable Python
    snippets now produce STRUCTURAL (AST-first). The TEXT fallback for
    unparseable snippets (AC-P3-3 text half) still holds, and non-Python
    languages still use the regex path.
    """

    def test_propose_uses_structural_when_python_snippet_parses(self):
        findings = [
            _finding(
                f"f-{i}",
                "ruff-b904",
                path=f"src/api/m{i}.py",
                snippet='raise ValueError("bad")',
            )
            for i in range(3)
        ]
        proposals = propose_rules_from_findings(
            findings, run_id="r1", min_observations=2
        )
        assert len(proposals) == 1
        pattern = proposals[0].detection_pattern
        # alpha.5: AST-first → STRUCTURAL with a populated ast_pattern blob.
        assert pattern.detection_type == DetectionType.STRUCTURAL
        assert pattern.ast_pattern is not None
        assert pattern.search_pattern == ""

    def test_propose_falls_back_to_text_when_unparseable(self):
        findings = [
            _finding(
                f"f-{i}",
                "llm-style",
                path=f"src/api/m{i}.py",
                snippet="not valid python !!!",
            )
            for i in range(3)
        ]
        proposals = propose_rules_from_findings(
            findings, run_id="r1", min_observations=2
        )
        assert len(proposals) == 1
        pattern = proposals[0].detection_pattern
        assert pattern.detection_type == DetectionType.TEXT_PATTERN
        assert pattern.search_pattern == "llm-style"


class TestMeasureFalsePositives:
    """AC-P3-4: measure_false_positives counts rule-owned negative matches."""

    def test_regex_rule_counts_matches(self):
        rule = EmergentRule(
            rule_id="er-fp",
            header="FP",
            detection_pattern=DetectionPattern(
                detection_type=DetectionType.REGEX_PATTERN,
                search_pattern=r"raise (\w+)\((\w+)\)",
            ),
            language="python",
            category="lint",
            negative_examples=[
                "raise CustomError(custom_msg)",  # match
                "return ValueError('bad')",  # no match
                "raise OtherError(detail)",  # match
            ],
        )
        assert measure_false_positives(rule) == 2

    def test_text_rule_uses_substring(self):
        rule = EmergentRule(
            rule_id="er-fp-text",
            header="FP text",
            detection_pattern=DetectionPattern(
                detection_type=DetectionType.TEXT_PATTERN,
                search_pattern="shell=True",
            ),
            language="python",
            category="lint",
            negative_examples=[
                "subprocess.run(cmd, shell=True)",  # match
                "x = 1",  # no match
            ],
        )
        assert measure_false_positives(rule) == 1

    def test_structural_returns_zero(self):
        rule = EmergentRule(
            rule_id="er-fp-struct",
            header="FP struct",
            detection_pattern=DetectionPattern(
                detection_type=DetectionType.STRUCTURAL,
                search_pattern="TODO",
            ),
            language="python",
            category="lint",
            negative_examples=["TODO", "TODO"],
        )
        assert measure_false_positives(rule) == 0

    def test_empty_negatives_returns_zero(self):
        rule = EmergentRule(
            rule_id="er-fp-empty",
            header="FP empty",
            detection_pattern=DetectionPattern(
                detection_type=DetectionType.REGEX_PATTERN,
                search_pattern=r"foo",
            ),
            language="python",
            category="lint",
        )
        assert measure_false_positives(rule) == 0


class TestRecordShadowRunWithMeasuredFPs:
    """AC-P3-5: record_shadow_run with measured FPs drives the FP-rate gate."""

    def test_measured_fps_reject_noisy_rule(self, tmp_path):
        store = EmergentRuleStore(tmp_path / "rules.json")
        store.save(
            [
                EmergentRule(
                    rule_id="er-noisy",
                    header="Noisy",
                    detection_pattern=DetectionPattern(
                        detection_type=DetectionType.REGEX_PATTERN,
                        search_pattern=r"print\(",
                    ),
                    language="python",
                    category="lint",
                    status=EmergentRuleStatus.CANDIDATE,
                    negative_examples=[
                        "print('debug')",
                        "print('trace')",
                        "print('info')",
                    ],
                )
            ]
        )
        rule = store.load()[0]
        measured = measure_false_positives(rule)
        assert measured == 3
        result = store.record_shadow_run(
            rule.rule_id,
            matches=5,
            false_positives=measured,
            min_shadow_runs=1,
            max_false_positive_rate=0.2,
        )
        assert result["status"] == "rejected"
        reloaded = store.load()[0]
        assert reloaded.false_positive_count == 3
        assert reloaded.false_positive_rate == 1.0


class TestNegativeCorpusRateStructural:
    """Structural negatives feed the shadow activation gate like text/regex."""

    @staticmethod
    def _structural_rule(
        *,
        rule_id: str = "er-neg-struct",
        negative_examples=None,
        status: EmergentRuleStatus = EmergentRuleStatus.CANDIDATE,
    ) -> EmergentRule:
        blob = extract_detection_ast('raise ValueError("x")', "python")
        assert blob is not None
        return EmergentRule(
            rule_id=rule_id,
            header="Structural negatives",
            detection_pattern=DetectionPattern(
                detection_type=DetectionType.STRUCTURAL,
                search_pattern="",
                file_glob="src/**/*.py",
                ast_pattern=blob,
            ),
            language="python",
            category="lint",
            status=status,
            negative_examples=negative_examples or [],
        )

    def test_structural_clean_negatives_get_zero_rate_and_activate(self, tmp_path):
        store = EmergentRuleStore(tmp_path / "rules.json")
        rule = self._structural_rule(negative_examples=['return "ok"', "x = 1"])
        assert _negative_corpus_rate(rule) == 0.0
        store.save([rule])

        result = store.record_shadow_run(
            rule.rule_id,
            matches=2,
            false_positives=0,
            min_shadow_runs=1,
            max_false_positive_rate=0.2,
        )

        assert result["status"] == "active"
        assert result["false_positive_rate"] == 0.0
        reloaded = store.load()[0]
        assert reloaded.status == EmergentRuleStatus.ACTIVE
        assert reloaded.false_positive_rate == 0.0

    def test_structural_rule_the_matcher_cannot_evaluate_yields_no_evidence(self):
        """Mirror the shadow scanner's preconditions: without an ast blob, or for
        a non-python rule, the negative rate is absent — never a clean 0.0."""
        rule = self._structural_rule(negative_examples=['return "ok"'])
        assert _negative_corpus_rate(
            replace(rule, detection_pattern=replace(rule.detection_pattern, ast_pattern=""))
        ) is None
        assert _negative_corpus_rate(replace(rule, language="javascript")) is None

    def test_structural_unusable_blob_gets_no_evidence_and_gate_stays_unsatisfied(
        self, tmp_path
    ):
        """A corrupt or hash-less blob cannot be evaluated: no evidence, never 0.0."""
        base = self._structural_rule(negative_examples=['return "ok"'])
        malformed = replace(
            base,
            rule_id="er-neg-struct-malformed",
            detection_pattern=replace(base.detection_pattern, ast_pattern="{"),
        )
        empty_object = replace(
            base,
            rule_id="er-neg-struct-empty",
            detection_pattern=replace(base.detection_pattern, ast_pattern="{}"),
        )
        no_hash = replace(
            base,
            rule_id="er-neg-struct-no-hash",
            detection_pattern=replace(
                base.detection_pattern,
                ast_pattern=json.dumps({"canonical_snippet": "pass"}),
            ),
        )
        assert _negative_corpus_rate(malformed) is None
        assert _negative_corpus_rate(empty_object) is None
        assert _negative_corpus_rate(no_hash) is None

        store = EmergentRuleStore(tmp_path / "rules.json")
        store.save([malformed])
        result = store.record_shadow_run(
            malformed.rule_id,
            matches=2,
            false_positives=0,
            min_shadow_runs=1,
            max_false_positive_rate=0.2,
        )

        assert result["status"] == "tentative"
        assert result["false_positive_rate"] is None

    def test_structural_matching_negatives_produce_expected_rate(self, tmp_path):
        store = EmergentRuleStore(tmp_path / "rules.json")
        rule = self._structural_rule(
            negative_examples=[
                'raise SomeError("msg")',
                'return "ok"',
                'raise ValueError("y")',
            ]
        )
        assert _negative_corpus_rate(rule) == pytest.approx(2 / 3)
        store.save([rule])

        result = store.record_shadow_run(
            rule.rule_id,
            matches=3,
            false_positives=0,
            min_shadow_runs=1,
            max_false_positive_rate=0.2,
        )

        assert result["status"] == "rejected"
        assert result["false_positive_rate"] == pytest.approx(2 / 3)

    def test_structural_negative_embedding_matching_statement_is_counted(self):
        """A negative embedding a violating statement counts, matching the
        shadow scanner's statement-subtree granularity."""
        rule = self._structural_rule(
            rule_id="er-neg-struct-embed",
            negative_examples=[
                'def f():\n    raise SomeError("msg")\n    return "ok"',
            ],
        )
        assert _negative_corpus_rate(rule) == 1.0

    def test_structural_multi_statement_negative_without_matching_subtree_is_zero(self):
        rule = self._structural_rule(
            rule_id="er-neg-struct-multi",
            negative_examples=[
                'def f():\n    x = 1\n    return "ok"',
                'if ready:\n    y = 2',
            ],
        )
        assert _negative_corpus_rate(rule) == 0.0

    def test_structural_negative_matching_only_via_fuzzy_subtree_is_counted(self):
        rule = self._structural_rule(
            rule_id="er-neg-struct-fuzzy",
            negative_examples=[
                'def f():\n    raise ValueError("x", 1)',
            ],
        )
        blob = json.loads(rule.detection_pattern.ast_pattern)
        assert blob["hash"] != compute_structural_hash(
            'raise ValueError("x", 1)', "python"
        )
        assert _negative_corpus_rate(rule) == 1.0

    def test_structural_subtree_negative_rate_stays_in_unit_interval(self):
        rule = self._structural_rule(
            rule_id="er-neg-struct-unit",
            negative_examples=[
                'def f():\n    raise SomeError("msg")',
                'raise ValueError("y")',
                'def g():\n    return "ok"',
            ],
        )
        rate = _negative_corpus_rate(rule)
        assert rate == pytest.approx(2 / 3)
        assert 0.0 <= rate <= 1.0

    def test_structural_empty_negatives_get_none_and_gate_stays_unsatisfied(
        self, tmp_path
    ):
        empty_rule = self._structural_rule(negative_examples=[])
        blank_rule = self._structural_rule(
            rule_id="er-neg-struct-blank", negative_examples=["   "]
        )
        assert _negative_corpus_rate(empty_rule) is None
        assert _negative_corpus_rate(blank_rule) is None

        store = EmergentRuleStore(tmp_path / "rules.json")
        store.save([empty_rule])
        result = store.record_shadow_run(
            empty_rule.rule_id,
            matches=2,
            false_positives=0,
            min_shadow_runs=1,
            max_false_positive_rate=0.2,
        )

        assert result["status"] == "tentative"
        assert result["false_positive_rate"] is None

    def test_structural_malformed_negative_gets_no_evidence_and_gate_stays_unsatisfied(
        self, tmp_path
    ):
        rule = self._structural_rule(
            negative_examples=['raise SomeError("msg")', "def broken(:"]
        )
        assert _negative_corpus_rate(rule) is None

        store = EmergentRuleStore(tmp_path / "rules.json")
        store.save([rule])
        result = store.record_shadow_run(
            rule.rule_id,
            matches=2,
            false_positives=0,
            min_shadow_runs=1,
            max_false_positive_rate=0.2,
        )

        assert result["status"] == "tentative"
        assert result["false_positive_rate"] is None

    def test_structural_unscorable_negative_is_no_evidence_not_clean(
        self, tmp_path, monkeypatch
    ):
        """A negative the hasher cannot evaluate (RecursionError on deep input)
        must not be swallowed as a clean example: no evidence, gate unsatisfied."""
        from bluei.app import emergent_rules as er

        rule = self._structural_rule(
            negative_examples=['raise SomeError("msg")', "value = compute(1)"]
        )
        real_hash = er.compute_structural_hash
        seen = {"n": 0}

        def flaky_hash(snippet, language):
            seen["n"] += 1
            if "compute(1)" in snippet:
                raise RecursionError("too deep")
            return real_hash(snippet, language)

        monkeypatch.setattr(er, "compute_structural_hash", flaky_hash)
        assert er._measure_structural_fps(rule) is None
        assert _negative_corpus_rate(rule) is None
        assert er.measure_false_positives(rule) is None

        # The CLI passes the unscorable measurement through as None; with the
        # corpus also unscorable the gate has no negative evidence at all.
        store = EmergentRuleStore(tmp_path / "rules.json")
        store.save([rule])
        result = store.record_shadow_run(
            rule.rule_id,
            matches=2,
            false_positives=None,
            min_shadow_runs=1,
            max_false_positive_rate=0.2,
        )
        assert result["status"] == "tentative"
        assert result["false_positive_rate"] is None

    def test_structural_definite_match_wins_over_unscorable_sibling_subtree(
        self, monkeypatch
    ):
        """An unscorable subtree must not hide a definite match later in the
        same negative: the example is a false positive, not 'no evidence'."""
        from bluei.app import emergent_rules as er

        rule = self._structural_rule(
            negative_examples=['value = compute(1)\nraise ValueError("x")']
        )
        real_hash = er.compute_structural_hash

        def flaky_hash(snippet, language):
            if "compute(1)" in snippet:
                raise RecursionError("too deep")
            return real_hash(snippet, language)

        monkeypatch.setattr(er, "compute_structural_hash", flaky_hash)
        assert er._measure_structural_fps(rule) == 1
        assert _negative_corpus_rate(rule) == 1.0

    def test_text_and_regex_rates_unchanged(self):
        text_rule = EmergentRule(
            rule_id="er-text-rate",
            header="Text rate",
            detection_pattern=DetectionPattern(
                detection_type=DetectionType.TEXT_PATTERN,
                search_pattern="needle",
            ),
            language="python",
            category="lint",
            negative_examples=["has needle", "clean"],
        )
        regex_rule = EmergentRule(
            rule_id="er-regex-rate",
            header="Regex rate",
            detection_pattern=DetectionPattern(
                detection_type=DetectionType.REGEX_PATTERN,
                search_pattern=r"foo\d+",
            ),
            language="python",
            category="lint",
            negative_examples=["foo1", "foo2", "bar"],
        )
        bad_regex_rule = EmergentRule(
            rule_id="er-bad-regex",
            header="Bad regex",
            detection_pattern=DetectionPattern(
                detection_type=DetectionType.REGEX_PATTERN,
                search_pattern=r"(",
            ),
            language="python",
            category="lint",
            negative_examples=["bar"],
        )

        assert _negative_corpus_rate(text_rule) == 0.5
        assert _negative_corpus_rate(regex_rule) == pytest.approx(2 / 3)
        assert _negative_corpus_rate(bad_regex_rule) is None


class TestNegativeExamplesRoundTrip:
    """AC-P3-6: negative_examples round-trip + backward compat."""

    def test_round_trip(self, tmp_path):
        store = EmergentRuleStore(tmp_path / "rules.json")
        store.save(
            [
                EmergentRule(
                    rule_id="er-neg",
                    header="Neg",
                    detection_pattern=DetectionPattern(search_pattern="x"),
                    language="python",
                    category="lint",
                    negative_examples=["a", "b"],
                )
            ]
        )
        loaded = store.load()[0]
        assert loaded.negative_examples == ["a", "b"]

    def test_old_rule_loads_with_empty_negatives(self, tmp_path):
        path = tmp_path / "rules.json"
        path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "rules": [
                        {
                            "rule_id": "er-old",
                            "header": "Old",
                            "detection_pattern": {
                                "detection_type": "text_pattern",
                                "search_pattern": "old",
                            },
                            "language": "python",
                            "category": "lint",
                            "status": "proposed",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        rules = EmergentRuleStore(path).load()
        assert rules[0].negative_examples == []


# ── Defensive fixes: RecursionError-tolerant structural scanning ──


# A flat operator chain — ast.parse() of this text raises RecursionError
# (verified: the parser recurses once per BinOp level; 20000 >> sys limit).
_DEEP_CHAIN = "+".join(["1"] * 20000)

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_graduated_pack():
    """Import plugins/graduated-eslint/plugin.py (not an installed package)."""
    plugin_file = _REPO_ROOT / "plugins" / "graduated-eslint" / "plugin.py"
    spec = importlib.util.spec_from_file_location("graduated_eslint_pack", plugin_file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestStructuralScanRecursionSafety:
    """Deep/flat sources must skip cleanly instead of raising RecursionError."""

    def test_scan_shadow_rules_deep_chain_returns_empty(self, tmp_path):
        worktree = tmp_path / "repo"
        worktree.mkdir()
        (worktree / "deep.py").write_text(_DEEP_CHAIN, encoding="utf-8")
        rule = EmergentRule(
            rule_id="er-deep",
            header="Deep chain",
            detection_pattern=DetectionPattern(
                detection_type=DetectionType.STRUCTURAL,
                search_pattern="",
                ast_pattern=json.dumps({"hash": "deadbeef"}),
                file_glob="**/*.py",
            ),
            language="python",
            category="lint",
            status=EmergentRuleStatus.TENTATIVE,
        )
        # Pre-fix: ast.parse raised RecursionError out of _scan_structural.
        assert scan_shadow_rules([rule], worktree) == []

    def test_extract_detection_regex_deep_chain_returns_empty(self):
        # Pre-fix: RecursionError out of the identifier-extraction ast.parse.
        assert extract_detection_regex(_DEEP_CHAIN, "python") == ""

    def test_extract_detection_ast_deep_chain_returns_none(self):
        # Pre-fix: RecursionError out of the snippet-validity ast.parse.
        assert extract_detection_ast(_DEEP_CHAIN, "python") is None

    def test_graduated_plugin_structural_scan_deep_chain_skips(
        self, tmp_path, monkeypatch
    ):
        pack = _load_graduated_pack()
        # The committed pack ships as a regex detector; point its structural
        # branch at a .py worktree so the plugin's own ast.parse site runs.
        monkeypatch.setattr(pack, "_DETECTION_TYPE", "structural")
        monkeypatch.setattr(pack, "_AST_BLOB", json.dumps({"hash": "deadbeef"}))
        monkeypatch.setattr(pack, "_FILE_GLOB", "**/*.py")
        worktree = tmp_path / "repo"
        worktree.mkdir()
        (worktree / "deep.py").write_text(_DEEP_CHAIN, encoding="utf-8")
        assert pack.Plugin().discover(worktree, {}) == []


class TestStructuralWalkerDepthCap:
    """_iter_structural_subtrees bounds nesting on constructed deep ASTs.

    The cap (128) exceeds the tokenizer's ~100-level indent maximum, so it is
    a no-op on any parseable source — verified by the shallow-tree control.
    """

    @staticmethod
    def _nested_function_tree(depth: int) -> ast.Module:
        """Build ``depth``-deep nested FunctionDefs WITHOUT source text."""

        def fn(name: str, body: list) -> ast.FunctionDef:
            return ast.FunctionDef(
                name=name,
                args=ast.arguments(
                    posonlyargs=[],
                    args=[],
                    kwonlyargs=[],
                    kw_defaults=[],
                    defaults=[],
                ),
                body=body,
                decorator_list=[],
            )

        node = fn("f0", [ast.Expr(value=ast.Constant(value="leaf"))])
        for i in range(1, depth):
            node = fn(f"f{i}", [node])
        return ast.Module(body=[node], type_ignores=[])

    def test_deep_tree_is_truncated_not_recursed(self):
        tree = self._nested_function_tree(200)
        subtrees = _iter_structural_subtrees(tree)
        assert isinstance(subtrees, list)
        # Every statement is a container except the 200-deep leaf Expr, which
        # sits beyond the 128-level cap → never emitted.
        assert subtrees == []

    def test_shallow_tree_unaffected_by_cap(self):
        tree = self._nested_function_tree(3)
        subtrees = _iter_structural_subtrees(tree)
        assert len(subtrees) == 1
        assert isinstance(subtrees[0], ast.Expr)


if __name__ == "__main__":
    import pytest

    pytest.main([__file__, "-v"])
