"""Emergent rule proposal primitives.

This module records repeated finding patterns that may become rules later.
Detection helpers are shadow-only: they collect evidence but do not affect
health scores, suppress findings, or activate rules.
"""

from __future__ import annotations

import logging
import ast
import hashlib
import json
import re
from collections import defaultdict
from dataclasses import asdict, dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from bluei.engine.governance import format_asset_ref, is_governance_active
from bluei.engine.models import Finding, now_iso
from bluei.engine.report import _infer_category, infer_language_from_path
from bluei.engine.structural_hash import (
    compute_structural_hash,
    extract_node_sequence,
    extract_operator_sequence,
    fuzzy_structural_match,
    get_fuzzy_threshold,
)
from .state import _atomic_json_write

_logger = logging.getLogger(__name__)


class EmergentRuleStatus(str, Enum):
    PROPOSED = "proposed"
    CANDIDATE = "candidate"
    TENTATIVE = "tentative"
    ACTIVE = "active"
    REJECTED = "rejected"
    RETIRED = "retired"


class DetectionType(str, Enum):
    TEXT_PATTERN = "text_pattern"
    REGEX_PATTERN = "regex_pattern"
    STRUCTURAL = "structural"
    COMPOSITE = "composite"


@dataclass
class DetectionPattern:
    detection_type: DetectionType = DetectionType.TEXT_PATTERN
    search_pattern: str = ""
    file_glob: str = "**/*"
    context_lines: int = 2
    ast_pattern: str | None = None
    composite_signals: List[str] = field(default_factory=list)
    composite_logic: str = "all"

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["detection_type"] = self.detection_type.value
        return data

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "DetectionPattern":
        payload = dict(data)
        payload.setdefault("detection_type", DetectionType.TEXT_PATTERN.value)
        payload.setdefault("file_glob", "**/*")
        payload.setdefault("context_lines", 2)
        payload.setdefault("ast_pattern", None)
        payload.setdefault("composite_signals", [])
        payload.setdefault("composite_logic", "all")
        payload["detection_type"] = DetectionType(payload["detection_type"])
        return cls(**payload)


@dataclass
class EmergentRule:
    rule_id: str
    header: str
    detection_pattern: DetectionPattern
    language: str
    category: str
    status: EmergentRuleStatus = EmergentRuleStatus.PROPOSED
    evidence_runs: List[str] = field(default_factory=list)
    source_finding_ids: List[str] = field(default_factory=list)
    observation_count: int = 0
    false_positive_rate: float | None = None
    shadow_runs: int = 0
    shadow_findings: int = 0
    false_positive_count: int = 0
    confidence: float = 0.0
    severity_default: str = "low"
    max_severity: str = "medium"
    can_suppress: bool = False
    component_override: str | None = None
    weight_multiplier: float = 0.5
    created_at: str | None = None
    updated_at: str | None = None
    activated_at: str | None = None
    retired_at: str | None = None
    rejected_reason: str | None = None
    notes: str = ""
    negative_examples: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["status"] = self.status.value
        data["detection_pattern"] = self.detection_pattern.to_dict()
        return data

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "EmergentRule":
        payload = dict(data)
        payload["detection_pattern"] = DetectionPattern.from_dict(
            payload.get("detection_pattern", {})
        )
        payload["status"] = EmergentRuleStatus(payload.get("status", "proposed"))
        payload.setdefault("evidence_runs", [])
        payload.setdefault("source_finding_ids", [])
        payload.setdefault("observation_count", 0)
        payload.setdefault("false_positive_rate", None)
        payload.setdefault("shadow_runs", 0)
        payload.setdefault("shadow_findings", 0)
        payload.setdefault("false_positive_count", 0)
        payload.setdefault("confidence", 0.0)
        payload.setdefault("severity_default", "low")
        payload.setdefault("max_severity", "medium")
        payload.setdefault("can_suppress", False)
        payload.setdefault("component_override", None)
        payload.setdefault("weight_multiplier", 0.5)
        payload.setdefault("created_at", None)
        payload.setdefault("updated_at", None)
        payload.setdefault("activated_at", None)
        payload.setdefault("retired_at", None)
        payload.setdefault("rejected_reason", None)
        payload.setdefault("notes", "")
        payload.setdefault("negative_examples", [])
        return cls(**payload)


@dataclass
class ShadowRuleMatch:
    rule_id: str
    path: str
    line: int
    snippet: str
    status: EmergentRuleStatus

    def to_dict(self) -> Dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "path": self.path,
            "line": self.line,
            "snippet": self.snippet,
            "status": self.status.value,
            "source": "emergent-shadow",
        }


class EmergentRuleStore:
    """Persistent store for emergent rules backed by a JSON file.

    Manages the lifecycle of rules from proposal through shadow validation
    to activation, retirement, or rejection.
    """

    def __init__(self, path: Path):
        self.path = Path(path)

    def load(self) -> List[EmergentRule]:
        """Load all rules from the backing JSON file.

        Returns:
            List of EmergentRule instances (empty list if file is missing).
        """
        if not self.path.exists():
            return []
        with self.path.open(encoding="utf-8") as handle:
            payload = json.load(handle)
        return [EmergentRule.from_dict(rule) for rule in payload.get("rules", [])]

    def save(self, rules: List[EmergentRule]) -> None:
        """Persist rules to disk along with summary counts.

        Args:
            rules: Complete list of rules to serialize.
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        proposed_count = sum(
            1 for rule in rules if rule.status == EmergentRuleStatus.PROPOSED
        )
        active_count = sum(
            1 for rule in rules if rule.status == EmergentRuleStatus.ACTIVE
        )
        _atomic_json_write(
            self.path,
            {
                "version": 1,
                "updated_at": now_iso(),
                "rules": [rule.to_dict() for rule in rules],
                "proposed_count": proposed_count,
                "active_count": active_count,
            },
        )

    def observe_findings(
        self,
        findings: List[Finding],
        *,
        run_id: str,
        min_observations: int = 5,
        existing_rule_ids: set[str] | None = None,
    ) -> Dict[str, int]:
        """Match findings against known patterns and create or update rule proposals.

        Args:
            findings: Findings from a single scan run.
            run_id: Identifier of the originating run.
            min_observations: Minimum finding repetitions to propose a rule.
            existing_rule_ids: Rule IDs already covered by plugins; matching
                findings are skipped.

        Returns:
            Dict with keys ``created``, ``updated``, and ``skipped`` counts.
        """
        existing_rule_ids = existing_rule_ids or set()
        rules = self.load()
        by_key = {
            _proposal_key(
                rule.detection_pattern.search_pattern, rule.detection_pattern.file_glob
            ): rule
            for rule in rules
        }
        created = 0
        updated = 0
        skipped = 0
        proposals = propose_rules_from_findings(
            findings,
            run_id=run_id,
            min_observations=min_observations,
            existing_rule_ids=existing_rule_ids,
        )
        proposed_keys = {
            _proposal_key(
                rule.detection_pattern.search_pattern, rule.detection_pattern.file_glob
            )
            for rule in proposals
        }
        for rule in proposals:
            key = _proposal_key(
                rule.detection_pattern.search_pattern,
                rule.detection_pattern.file_glob,
            )
            existing = by_key.get(key)
            if existing is None:
                rules.append(rule)
                by_key[key] = rule
                created += 1
            else:
                _merge_observation(existing, rule, run_id)
                updated += 1
        for finding in findings:
            key = _proposal_key(finding.rule, _directory_glob(finding.path))
            if finding.rule in existing_rule_ids or key not in proposed_keys:
                skipped += 1
        self.save(rules)
        return {"created": created, "updated": updated, "skipped": skipped}

    def observe_fix_patterns(
        self,
        patterns: List[Any],
        *,
        run_id: str,
        min_success_count: int = 5,
    ) -> Dict[str, int]:
        """Create or update rules from repeated successful fix patterns.

        Args:
            patterns: Fix pattern objects with ``success_count`` and
                ``confidence`` attributes.
            run_id: Identifier of the originating run.
            min_success_count: Minimum successful applications to propose a rule.

        Returns:
            Dict with keys ``created``, ``updated``, and ``skipped`` counts.
        """
        rules = self.load()
        by_key = {
            _proposal_key(
                rule.detection_pattern.search_pattern, rule.detection_pattern.file_glob
            ): rule
            for rule in rules
        }
        created = 0
        updated = 0
        proposals = propose_rules_from_fix_patterns(
            patterns,
            run_id=run_id,
            min_success_count=min_success_count,
        )
        for rule in proposals:
            key = _proposal_key(
                rule.detection_pattern.search_pattern,
                rule.detection_pattern.file_glob,
            )
            existing = by_key.get(key)
            if existing is None:
                rules.append(rule)
                by_key[key] = rule
                created += 1
            else:
                _merge_observation(existing, rule, run_id)
                updated += 1
        skipped = max(0, len(patterns) - len(proposals))
        self.save(rules)
        return {"created": created, "updated": updated, "skipped": skipped}

    def validate_proposals(
        self,
        *,
        existing_rule_ids: set[str] | None = None,
    ) -> Dict[str, int]:
        """Promote PROPOSED rules to CANDIDATE or reject those covered by existing plugins.

        Args:
            existing_rule_ids: Set of rule IDs already handled by plugins;
                matching proposals are rejected.

        Returns:
            Dict with keys ``candidate``, ``rejected``, and ``unchanged`` counts.
        """
        existing_rule_ids = existing_rule_ids or set()
        candidate = 0
        rejected = 0
        unchanged = 0
        rules = self.load()
        for rule in rules:
            if rule.status != EmergentRuleStatus.PROPOSED:
                unchanged += 1
                continue
            if rule.detection_pattern.search_pattern in existing_rule_ids:
                rule.status = EmergentRuleStatus.REJECTED
                rule.rejected_reason = "covered_by_existing_rule"
                rule.updated_at = now_iso()
                rejected += 1
                continue
            rule.status = EmergentRuleStatus.CANDIDATE
            rule.rejected_reason = None
            rule.updated_at = now_iso()
            candidate += 1
        self.save(rules)
        return {"candidate": candidate, "rejected": rejected, "unchanged": unchanged}

    def record_shadow_run(
        self,
        rule_id: str,
        *,
        matches: int,
        false_positives: int | None,
        min_shadow_runs: int = 3,
        max_false_positive_rate: float = 0.2,
    ) -> Dict[str, Any]:
        """Record the result of a shadow validation run for a single rule.

        Transitions CANDIDATE → TENTATIVE on first call.  After enough shadow
        runs the rule is promoted to ACTIVE or rejected based on false-positive
        rate.

        Args:
            rule_id: ID of the rule to update.
            matches: Number of shadow matches found this run.
            false_positives: Number of confirmed false positives this run.
            min_shadow_runs: Runs required before promotion/rejection decision.
            max_false_positive_rate: Threshold above which the rule is rejected.

        Returns:
            Dict with ``status``, ``updated``, ``shadow_runs``, and
            ``false_positive_rate``.

        Raises:
            KeyError: If ``rule_id`` is not found in the store.
        """
        rules = self.load()
        for rule in rules:
            if rule.rule_id != rule_id:
                continue
            if rule.status == EmergentRuleStatus.CANDIDATE:
                rule.status = EmergentRuleStatus.TENTATIVE
            if rule.status != EmergentRuleStatus.TENTATIVE:
                return {"status": rule.status.value, "updated": False}
            rule.shadow_runs += 1
            rule.shadow_findings += max(0, matches)
            negative_result = _negative_corpus_rate(rule)
            # Preserve the existing reported-false-positive veto even when the
            # corpus is unavailable. Only the corpus can qualify promotion.
            rule.false_positive_count += max(0, false_positives or 0)
            reported_rate = rule.false_positive_count / max(1, rule.shadow_findings)
            rule.false_positive_rate = (
                max(reported_rate, negative_result) if negative_result is not None
                else reported_rate if rule.false_positive_count else None
            )
            if (
                rule.shadow_runs >= min_shadow_runs
                and rule.shadow_findings > 0
                and negative_result is not None
                and rule.false_positive_rate <= max_false_positive_rate
            ):
                rule.status = EmergentRuleStatus.ACTIVE
                rule.activated_at = now_iso()
            elif (
                rule.shadow_runs >= min_shadow_runs
                and max(reported_rate, negative_result or 0.0) > max_false_positive_rate
            ):
                rule.status = EmergentRuleStatus.REJECTED
                rule.rejected_reason = "shadow_false_positive_rate"
            rule.updated_at = now_iso()
            self.save(rules)
            return {
                "status": rule.status.value,
                "updated": True,
                "shadow_runs": rule.shadow_runs,
                "false_positive_rate": rule.false_positive_rate,
            }
        raise KeyError(rule_id)

    def reject_rule(self, rule_id: str, *, reason: str = "manual") -> Dict[str, Any]:
        """Manually reject a rule.

        Args:
            rule_id: ID of the rule to reject.
            reason: Human-readable rejection reason.

        Returns:
            Dict with ``status`` and ``updated`` flag.

        Raises:
            KeyError: If ``rule_id`` is not found.
        """
        rules = self.load()
        for rule in rules:
            if rule.rule_id != rule_id:
                continue
            rule.status = EmergentRuleStatus.REJECTED
            rule.rejected_reason = reason
            rule.updated_at = now_iso()
            self.save(rules)
            return {"status": rule.status.value, "updated": True}
        raise KeyError(rule_id)

    def approve_rule(self, rule_id: str) -> Dict[str, Any]:
        """Manually activate a rule, bypassing shadow validation.

        Args:
            rule_id: ID of the rule to approve.

        Returns:
            Dict with ``status`` and ``updated`` flag.  Includes ``reason``
            if the current status does not allow approval.

        Raises:
            KeyError: If ``rule_id`` is not found.
        """
        rules = self.load()
        for rule in rules:
            if rule.rule_id != rule_id:
                continue
            if rule.status not in (
                EmergentRuleStatus.PROPOSED,
                EmergentRuleStatus.CANDIDATE,
                EmergentRuleStatus.TENTATIVE,
            ):
                return {
                    "status": rule.status.value,
                    "updated": False,
                    "reason": f"cannot approve from {rule.status.value}",
                }
            rule.status = EmergentRuleStatus.ACTIVE
            rule.activated_at = now_iso()
            rule.updated_at = now_iso()
            self.save(rules)
            return {"status": rule.status.value, "updated": True}
        raise KeyError(rule_id)

    def retire_rule(self, rule_id: str, *, reason: str = "manual") -> Dict[str, Any]:
        """Retire an active rule so it no longer produces findings.

        Args:
            rule_id: ID of the rule to retire.
            reason: Human-readable retirement reason.

        Returns:
            Dict with ``status`` and ``updated`` flag.

        Raises:
            KeyError: If ``rule_id`` is not found.
        """
        rules = self.load()
        for rule in rules:
            if rule.rule_id != rule_id:
                continue
            rule.status = EmergentRuleStatus.RETIRED
            rule.rejected_reason = reason
            rule.retired_at = now_iso()
            rule.updated_at = now_iso()
            self.save(rules)
            return {"status": rule.status.value, "updated": True}
        raise KeyError(rule_id)

    def promote_rule(
        self, rule_id: str, plugin_dir: Optional[Path] = None
    ) -> Dict[str, Any]:
        """Retire an emergent rule and optionally write it into a plugin manifest.

        Args:
            rule_id: ID of the rule to promote.
            plugin_dir: Directory containing ``plugin.yaml``; if provided the
                rule is appended to the manifest's discovery rules.

        Returns:
            Dict with ``promoted``, ``rule_id``, ``plugin_written``, and
            optional ``reason`` or ``plugin_dir``.

        Raises:
            KeyError: If ``rule_id`` is not found.
        """
        import yaml

        rules = self.load()
        target = None
        for r in rules:
            if r.rule_id == rule_id:
                target = r
                break
        if target is None:
            raise KeyError(rule_id)
        if target.status.value not in ("active", "tentative"):
            return {
                "promoted": False,
                "reason": f"cannot promote from {target.status.value}",
            }
        rate = _negative_corpus_rate(target)
        if plugin_dir is not None and (rate is None or rate > 0.2):
            return {"promoted": False, "reason": "known-clean negative evidence is missing or failed"}

        target.status = EmergentRuleStatus.RETIRED
        target.retired_at = now_iso()
        target.updated_at = now_iso()
        self.save(rules)

        if plugin_dir is None:
            return {
                "promoted": True,
                "rule_id": rule_id,
                "plugin_written": False,
                "reason": "no plugin_dir",
            }

        plugin_yaml = plugin_dir / "plugin.yaml"
        manifest = {}
        if plugin_yaml.exists():
            try:
                with open(plugin_yaml) as f:
                    manifest = yaml.safe_load(f) or {}
            except Exception:
                manifest = {}

        discovery = manifest.setdefault("discovery", {})
        rules_list = discovery.setdefault("rules", [])
        new_entry = {
            "id": target.rule_id,
            "category": "lint",
            "confidence": 0.85,
            "autofix": False,
            "promoted_from": "emergent",
            "evidence_count": target.observation_count,
        }
        rules_list.append(new_entry)

        tmp_path = plugin_yaml.with_suffix(".yaml.tmp")
        with open(tmp_path, "w") as f:
            yaml.dump(manifest, f, default_flow_style=False)
        tmp_path.replace(plugin_yaml)

        return {
            "promoted": True,
            "rule_id": rule_id,
            "plugin_written": True,
            "plugin_dir": str(plugin_dir),
        }

    def retire_stale_rules(
        self, *, active_days: int = 60, proposed_days: int = 30, max_active: int = 50
    ) -> Dict[str, int]:
        """Retire rules that have exceeded their age or count limits.

        Args:
            active_days: Days after which an ACTIVE rule is retired.
            proposed_days: Days after which a PROPOSED rule is retired.
            max_active: Cap on concurrent ACTIVE rules; oldest are retired first.

        Returns:
            Dict with ``retired`` count.
        """
        from datetime import datetime, timedelta, timezone

        rules = self.load()
        now = datetime.now(timezone.utc)
        retired = 0

        for rule in rules:
            updated = rule.updated_at or rule.created_at or now.isoformat()
            try:
                updated_dt = datetime.fromisoformat(updated)
            except (ValueError, TypeError):
                continue
            if updated_dt.tzinfo is None:
                updated_dt = updated_dt.replace(tzinfo=timezone.utc)
            age_days = (now - updated_dt).days
            if rule.status == EmergentRuleStatus.ACTIVE and age_days > active_days:
                rule.status = EmergentRuleStatus.RETIRED
                rule.retired_at = now.isoformat()
                rule.updated_at = now.isoformat()
                retired += 1
                continue
            if rule.status == EmergentRuleStatus.PROPOSED and age_days > proposed_days:
                rule.status = EmergentRuleStatus.RETIRED
                rule.retired_at = now.isoformat()
                rule.updated_at = now.isoformat()
                retired += 1

        active_count = sum(1 for r in rules if r.status == EmergentRuleStatus.ACTIVE)
        if active_count > max_active:
            active_rules = [r for r in rules if r.status == EmergentRuleStatus.ACTIVE]
            active_rules.sort(key=lambda r: r.updated_at or "", reverse=True)
            for rule in active_rules[max_active:]:
                rule.status = EmergentRuleStatus.RETIRED
                rule.retired_at = now.isoformat()
                rule.updated_at = now.isoformat()
                retired += 1

        self.save(rules)
        return {"retired": retired}


def scan_shadow_rules(
    rules: Iterable[EmergentRule],
    worktree: Path,
) -> List[ShadowRuleMatch]:
    """Scan a worktree for matches against candidate/tentative/active rules.

    Only TEXT_PATTERN rules are scanned; structural and composite types are
    skipped.

    Args:
        rules: Emergent rules to evaluate.
        worktree: Root directory of the repository to scan.

    Returns:
        List of ShadowRuleMatch instances for every matching line.
    """
    root = Path(worktree)
    matches: List[ShadowRuleMatch] = []
    shadowable_statuses = {
        EmergentRuleStatus.CANDIDATE,
        EmergentRuleStatus.TENTATIVE,
        EmergentRuleStatus.ACTIVE,
    }
    regex_cache: dict[str, "re.Pattern[str]"] = {}
    for rule in rules:
        pattern = rule.detection_pattern
        if rule.status not in shadowable_statuses:
            continue
        detection_type = pattern.detection_type
        if detection_type not in (
            DetectionType.TEXT_PATTERN,
            DetectionType.REGEX_PATTERN,
            DetectionType.STRUCTURAL,
        ):
            continue
        if detection_type == DetectionType.STRUCTURAL:
            if rule.language != "python":
                continue
            ast_blob = pattern.ast_pattern
            if not ast_blob:
                continue
            for path in _iter_shadow_files(root, pattern.file_glob):
                if not path.is_file():
                    continue
                try:
                    text = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                matches.extend(_scan_structural(rule, ast_blob, path, text, root))
            continue
        needle = pattern.search_pattern.strip()
        if not needle:
            continue
        compiled = None
        if detection_type == DetectionType.REGEX_PATTERN:
            compiled = regex_cache.get(rule.rule_id)
            if compiled is None:
                try:
                    compiled = re.compile(needle)
                except re.error:
                    continue
                regex_cache[rule.rule_id] = compiled
        for path in _iter_shadow_files(root, pattern.file_glob):
            if not path.is_file():
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            relative_path = path.relative_to(root).as_posix()
            for index, line in enumerate(text.splitlines(), start=1):
                if compiled is not None:
                    if not compiled.search(line):
                        continue
                elif needle not in line:
                    continue
                matches.append(
                    ShadowRuleMatch(
                        rule_id=rule.rule_id,
                        path=relative_path,
                        line=index,
                        snippet=line.strip(),
                        status=rule.status,
                    )
                )
    return matches


_STRUCTURAL_SUBTREE_CAP = 200
# Depth cap for the structural-subtree walker: 128 exceeds the tokenizer's
# ~100-level indent maximum, so any input that parses has shallower nesting —
# the cap is provably a no-op on parseable source and only bounds the walker
# when handed a programmatically-constructed (never-parsed) deep AST.
_STRUCTURAL_DEPTH_CAP = 128


def _iter_structural_subtrees(tree: ast.AST) -> List[ast.AST]:
    """Yield statement-boundary subtrees for STRUCTURAL matching.

    Walks statements at module level and inside function/class bodies — the
    granularity of typical finding snippets (a single ``raise``/``return``/
    call line). Container nodes (FunctionDef/ClassDef) are descended into but
    NOT emitted themselves, so a function wrapping a violation does not
    double-match alongside its body. Bounded by ``_STRUCTURAL_SUBTREE_CAP``
    per file (DESIGN 4.6) and ``_STRUCTURAL_DEPTH_CAP`` nesting levels.
    """
    subtrees: List[ast.AST] = []
    container_kinds = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)

    def _walk_body(body: list, depth: int = 0) -> None:
        if depth > _STRUCTURAL_DEPTH_CAP:
            return
        for node in body:
            if len(subtrees) >= _STRUCTURAL_SUBTREE_CAP:
                _logger.debug(
                    "structural scan: subtree cap (%d) reached; skipping remainder",
                    _STRUCTURAL_SUBTREE_CAP,
                )
                return
            if isinstance(node, container_kinds):
                _walk_body(list(getattr(node, "body", [])), depth + 1)
                continue
            subtrees.append(node)

    _walk_body(list(getattr(tree, "body", [])))
    return subtrees


def _scan_structural(
    rule: EmergentRule,
    ast_blob: str,
    path: Path,
    text: str,
    root: Path,
) -> List[ShadowRuleMatch]:
    """Match a Python STRUCTURAL rule against the AST of one file.

    Parses the rule's ``ast_pattern`` JSON blob (DESIGN 4.1) and emits a
    :class:`ShadowRuleMatch` for each subtree whose structural hash equals the
    blob's ``hash`` OR whose fuzzy similarity to ``canonical_snippet`` clears
    ``get_fuzzy_threshold(rule.rule_id)``. Mirrors the Pattern-replay lookup.
    """
    try:
        blob = json.loads(ast_blob)
    except (ValueError, TypeError):
        return []
    if not isinstance(blob, dict):
        return []
    target_hash = blob.get("hash")
    canonical = blob.get("canonical_snippet") or ""
    if not target_hash:
        return []
    threshold = get_fuzzy_threshold(rule.rule_id)
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return []
    relative_path = path.relative_to(root).as_posix()
    matches: List[ShadowRuleMatch] = []
    for subtree in _iter_structural_subtrees(tree):
        try:
            snippet_src = ast.get_source_segment(text, subtree) or ""
        except Exception:
            snippet_src = ""
        if not snippet_src.strip():
            continue
        try:
            sub_hash = compute_structural_hash(snippet_src, "python")
        except Exception:
            # RecursionError on deep-but-parseable input; skip this subtree.
            continue
        is_match = sub_hash == target_hash
        if not is_match and canonical:
            try:
                score = fuzzy_structural_match(snippet_src, canonical, "python")
            except Exception:
                score = 0.0
            is_match = score >= threshold
        if not is_match:
            continue
        lineno = getattr(subtree, "lineno", 1) or 1
        matches.append(
            ShadowRuleMatch(
                rule_id=rule.rule_id,
                path=relative_path,
                line=lineno,
                snippet=snippet_src.strip(),
                status=rule.status,
            )
        )
    return matches


def _negative_corpus_rate(rule: EmergentRule) -> float | None:
    """Distinguish measured zero from absent or unsupported evidence."""
    examples = list(dict.fromkeys(s for s in rule.negative_examples if isinstance(s, str) and s.strip()))
    pattern = rule.detection_pattern
    if pattern.detection_type == DetectionType.STRUCTURAL:
        # Mirror the shadow scanner's own preconditions (python + ast blob):
        # a matcher that cannot evaluate yields no evidence, never a clean 0.0.
        if not examples or rule.language != "python":
            return None
        if _usable_structural_blob(pattern.ast_pattern) is None:
            return None
        for example in examples:
            try:
                ast.parse(example)
            except (SyntaxError, ValueError, RecursionError):
                # Unparseable negatives cannot be scored; return no evidence
                # rather than understating the risk.
                return None
        measured = _measure_structural_fps(replace(rule, negative_examples=examples))
        return None if measured is None else measured / len(examples)
    if not examples or not pattern.search_pattern.strip():
        return None
    if pattern.detection_type == DetectionType.TEXT_PATTERN:
        matches = sum(any(pattern.search_pattern.strip() in line for line in s.splitlines()) for s in examples)
    elif pattern.detection_type == DetectionType.REGEX_PATTERN:
        try:
            regex = re.compile(pattern.search_pattern.strip())
        except re.error:
            return None
        matches = sum(any(regex.search(line) for line in s.splitlines()) for s in examples)
    else:
        return None
    return matches / len(examples)


def measure_false_positives(rule: EmergentRule) -> Optional[int]:
    """Count how many of the rule's own negative examples match its pattern.

    Runs the rule's detection pattern against ``rule.negative_examples`` and
    returns the number of matches. Used to feed evidence-driven false-positive
    rates into ``record_shadow_run``.

    Args:
        rule: Emergent rule whose negatives should be evaluated.

    Returns:
        Count of ``negative_examples`` that the pattern matches, or ``None``
        when a STRUCTURAL rule has a negative example that cannot be scored.
    """
    detection_type = rule.detection_pattern.detection_type
    if detection_type == DetectionType.STRUCTURAL:
        return _measure_structural_fps(rule)
    if detection_type not in (
        DetectionType.TEXT_PATTERN,
        DetectionType.REGEX_PATTERN,
    ):
        return 0
    needle = rule.detection_pattern.search_pattern.strip()
    if not needle:
        return 0
    compiled = None
    if detection_type == DetectionType.REGEX_PATTERN:
        try:
            compiled = re.compile(needle)
        except re.error:
            return 0
    count = 0
    for example in rule.negative_examples:
        if compiled is not None:
            if compiled.search(example):
                count += 1
        elif needle in example:
            count += 1
    return count


def _usable_structural_blob(ast_pattern: str | None) -> dict | None:
    """Return the parsed ast blob when it is usable, else ``None``.

    A structural matcher can only evaluate a JSON object carrying a truthy
    ``hash``; invalid JSON, non-objects, and hash-less objects are unusable.
    """
    if not ast_pattern:
        return None
    try:
        blob = json.loads(ast_pattern)
    except (ValueError, TypeError):
        return None
    if not isinstance(blob, dict) or not blob.get("hash"):
        return None
    return blob


def _measure_structural_fps(rule: EmergentRule) -> Optional[int]:
    """Count STRUCTURAL matches among ``rule.negative_examples``.

    Mirrors :func:`_scan_structural`'s match logic: for Python rules each
    negative example is parsed and every statement-boundary subtree is
    tested, and the example counts once as a false positive if any subtree's
    structural hash equals the blob's ``hash`` OR its fuzzy similarity to
    ``canonical_snippet`` clears the rule's threshold. Non-Python rules keep
    the whole-example hash/fuzzy comparison. Malformed blobs count zero
    (AC-P4-4 — no crash). Returns ``None`` when an example cannot be scored
    at all (hashing or fuzzy matching raised): that is no evidence, not a
    clean example.
    """
    blob = _usable_structural_blob(rule.detection_pattern.ast_pattern)
    if blob is None:
        return 0
    target_hash = blob["hash"]
    canonical = blob.get("canonical_snippet") or ""
    language = rule.language or blob.get("language") or "python"
    threshold = get_fuzzy_threshold(rule.rule_id)

    def _matches(snippet: str) -> Optional[bool]:
        try:
            sub_hash = compute_structural_hash(snippet, language)
        except Exception:
            return None
        if sub_hash == target_hash:
            return True
        if canonical:
            try:
                score = fuzzy_structural_match(snippet, canonical, language)
            except Exception:
                return None
            if score >= threshold:
                return True
        return False

    if language != "python":
        count = 0
        for example in rule.negative_examples:
            if not example or not example.strip():
                continue
            matched = _matches(example)
            if matched is None:
                return None
            count += int(matched)
        return count
    count = 0
    for example in rule.negative_examples:
        if not example or not example.strip():
            continue
        try:
            tree = ast.parse(example)
        except (SyntaxError, ValueError, RecursionError):
            matched = _matches(example)
            if matched is None:
                return None
            count += int(matched)
            continue
        matched = False
        unscorable = False
        for subtree in _iter_structural_subtrees(tree):
            try:
                snippet_src = ast.get_source_segment(example, subtree) or ""
            except Exception:
                snippet_src = ""
            if not snippet_src.strip():
                continue
            hit = _matches(snippet_src)
            if hit is None:
                unscorable = True
            elif hit:
                # A definite match anywhere makes the example a false
                # positive even if another subtree could not be scored.
                matched = True
                break
        if matched:
            count += 1
        elif unscorable:
            return None
    return count


def discover_active_rule_findings(
    rules: Iterable[EmergentRule],
    worktree: Path,
    *,
    repo_name: str,
    governance_state: Optional[Dict[str, str]] = None,
) -> List[Finding]:
    """Convert active emergent rule matches into proper Finding objects.

    Args:
        rules: Emergent rules (only ACTIVE ones are considered).
        worktree: Repository root to scan.
        repo_name: Repository identifier for the produced findings.
        governance_state: Projected Governance State overlay (ADR-0008).
            Rules whose asset_ref is PAUSED/RETIRED are filtered out.
            Defaults to empty (all ACTIVE rules pass — no-op).

    Returns:
        List of Finding instances, one per active-rule match.
    """
    gs = governance_state or {}
    active_rules = [
        rule
        for rule in rules
        if rule.status == EmergentRuleStatus.ACTIVE
        and is_governance_active(format_asset_ref("emergent_rule", rule.rule_id), gs)
    ]
    findings: List[Finding] = []
    for match in scan_shadow_rules(active_rules, worktree):
        rule = next(
            (
                candidate
                for candidate in active_rules
                if candidate.rule_id == match.rule_id
            ),
            None,
        )
        if rule is None:
            continue
        findings.append(
            Finding(
                finding_id=_emergent_finding_id(repo_name, match),
                repo=repo_name,
                path=match.path,
                line=match.line,
                rule=f"emergent:{rule.rule_id}",
                snippet=match.snippet,
                confidence=rule.confidence or 0.5,
                quick_win=False,
                safe_to_autofix=False,
                discovered_at=now_iso(),
                severity=rule.severity_default,
                category=rule.category,
            )
        )
    return findings


def _iter_shadow_files(root: Path, file_glob: str) -> List[Path]:
    globs = [file_glob or "**/*"]
    if file_glob.endswith("/**"):
        globs.append(f"{file_glob}/*")
    files: dict[str, Path] = {}
    for glob_pattern in globs:
        for path in root.glob(glob_pattern):
            if path.is_file():
                files[path.as_posix()] = path
    return [files[key] for key in sorted(files)]


def propose_rules_from_findings(
    findings: List[Finding],
    *,
    run_id: str,
    min_observations: int = 5,
    existing_rule_ids: set[str] | None = None,
) -> List[EmergentRule]:
    """Group findings by rule + directory and propose emergent rules for repeated patterns.

    Args:
        findings: Findings from a scan run.
        run_id: Identifier of the originating run.
        min_observations: Minimum group size to produce a proposal.
        existing_rule_ids: Rule IDs already covered; matching findings are
            excluded from grouping.

    Returns:
        List of proposed EmergentRule instances (status is PROPOSED).
    """
    existing_rule_ids = existing_rule_ids or set()
    groups: dict[tuple[str, str], list[Finding]] = defaultdict(list)
    for finding in findings:
        if finding.rule in existing_rule_ids:
            continue
        groups[(finding.rule, _directory_glob(finding.path))].append(finding)

    now = now_iso()
    proposals: List[EmergentRule] = []
    for (rule, file_glob), grouped in sorted(groups.items()):
        if len(grouped) < min_observations:
            continue
        finding_ids = [finding.finding_id for finding in grouped]
        snippet = grouped[0].snippet or ""
        if not isinstance(snippet, str):
            snippet = ""
        language = infer_language_from_path(grouped[0].path)
        ast_blob = (
            extract_detection_ast(snippet, language) if language == "python" else None
        )
        if ast_blob:
            detection_type = DetectionType.STRUCTURAL
            search_pattern = ""
        else:
            regex_pattern = extract_detection_regex(snippet, language)
            if regex_pattern:
                detection_type = DetectionType.REGEX_PATTERN
                search_pattern = regex_pattern
            else:
                detection_type = DetectionType.TEXT_PATTERN
                search_pattern = rule
        proposals.append(
            EmergentRule(
                rule_id=_emergent_rule_id(rule, file_glob),
                header=f"Repeated {rule} findings in {file_glob}",
                detection_pattern=DetectionPattern(
                    detection_type=detection_type,
                    search_pattern=search_pattern,
                    file_glob=file_glob,
                    ast_pattern=ast_blob,
                ),
                language=language,
                category=_infer_category(rule),
                status=EmergentRuleStatus.PROPOSED,
                evidence_runs=[run_id],
                source_finding_ids=finding_ids,
                observation_count=len(grouped),
                confidence=min(0.95, 0.4 + (len(grouped) * 0.05)),
                created_at=now,
                updated_at=now,
                notes="Proposed from repeated findings; shadow validation required before activation.",
            )
        )
    return proposals


def propose_rules_from_fix_patterns(
    patterns: Iterable[Any],
    *,
    run_id: str,
    min_success_count: int = 5,
) -> List[EmergentRule]:
    """Group successful fix patterns by rule + directory and propose emergent rules.

    Args:
        patterns: Objects with ``success_count``, ``confidence``, ``rule``,
            and ``file_path`` attributes.
        run_id: Identifier of the originating run.
        min_success_count: Minimum successful applications required.

    Returns:
        List of proposed EmergentRule instances (status is PROPOSED).
    """
    groups: dict[tuple[str, str], list[Any]] = defaultdict(list)
    for pattern in patterns:
        if int(getattr(pattern, "success_count", 0) or 0) < min_success_count:
            continue
        if float(getattr(pattern, "confidence", 0.0) or 0.0) < 0.5:
            continue
        groups[
            (
                str(getattr(pattern, "rule", "")),
                _directory_glob(str(getattr(pattern, "file_path", ""))),
            )
        ].append(pattern)

    now = now_iso()
    proposals: List[EmergentRule] = []
    for (rule, file_glob), grouped in sorted(groups.items()):
        source_finding_ids: list[str] = []
        observation_count = 0
        for pattern in grouped:
            observation_count += int(getattr(pattern, "success_count", 0) or 0)
            for finding_id in getattr(pattern, "source_finding_ids", []) or []:
                if finding_id and finding_id not in source_finding_ids:
                    source_finding_ids.append(finding_id)
        language = str(getattr(grouped[0], "language", "all") or "all")
        snippet = getattr(grouped[0], "before_snippet", "") or ""
        if not isinstance(snippet, str):
            snippet = ""
        ast_blob = (
            extract_detection_ast(snippet, language) if language == "python" else None
        )
        if ast_blob:
            detection_type = DetectionType.STRUCTURAL
            search_pattern = ""
        else:
            regex_pattern = extract_detection_regex(snippet, language)
            if regex_pattern:
                detection_type = DetectionType.REGEX_PATTERN
                search_pattern = regex_pattern
            else:
                detection_type = DetectionType.TEXT_PATTERN
                search_pattern = rule
        proposals.append(
            EmergentRule(
                rule_id=_emergent_rule_id(f"fix-pattern:{rule}", file_glob),
                header=f"Repeated successful {rule} fix patterns in {file_glob}",
                detection_pattern=DetectionPattern(
                    detection_type=detection_type,
                    search_pattern=search_pattern,
                    file_glob=file_glob,
                    ast_pattern=ast_blob,
                ),
                language=language,
                category=_infer_category(rule),
                status=EmergentRuleStatus.PROPOSED,
                evidence_runs=[run_id],
                source_finding_ids=source_finding_ids,
                observation_count=observation_count,
                confidence=min(0.95, 0.45 + (observation_count * 0.04)),
                created_at=now,
                updated_at=now,
                notes="Proposed from repeated successful fix patterns; shadow validation required.",
            )
        )
    return proposals


def _merge_observation(
    existing: EmergentRule, incoming: EmergentRule, run_id: str
) -> None:
    """Merge an incoming proposal's evidence and counts into an existing rule."""
    existing.observation_count += incoming.observation_count
    for evidence_run in incoming.evidence_runs or [run_id]:
        if evidence_run not in existing.evidence_runs:
            existing.evidence_runs.append(evidence_run)
    for finding_id in incoming.source_finding_ids:
        if finding_id not in existing.source_finding_ids:
            existing.source_finding_ids.append(finding_id)
    existing.confidence = min(0.95, 0.4 + (existing.observation_count * 0.05))
    existing.updated_at = now_iso()


def _proposal_key(rule: str, file_glob: str) -> tuple[str, str]:
    return (rule.strip().lower(), file_glob.strip().lower())


def _emergent_rule_id(rule: str, file_glob: str) -> str:
    digest = hashlib.sha256(f"{rule}:{file_glob}".encode("utf-8")).hexdigest()[:12]
    return f"er-{digest}"


def _emergent_finding_id(repo_name: str, match: ShadowRuleMatch) -> str:
    digest = hashlib.sha256(
        f"{repo_name}:{match.rule_id}:{match.path}:{match.line}:{match.snippet}".encode(
            "utf-8"
        )
    ).hexdigest()[:12]
    return f"erf-{digest}"


def _directory_glob(path: str) -> str:
    normalized = str(path).replace("\\", "/").strip("/")
    parts = [part for part in normalized.split("/") if part]
    if len(parts) <= 1:
        return "**/*"
    return "/".join(parts[:-1]) + "/**"


_PYTHON_SKIP_NAMES = {"True", "False", "None", "self", "cls"}
_IDENT_RE = re.compile(r"\b[a-z_][a-z0-9_]*\b")
_TOKEN_RE = re.compile(r'"[^"]*"|\'[^\']*\'|[A-Za-z_]\w*|[^"\'A-Za-z_]+|[^"\'A-Za-z_]')
_STRING_IDENT_RE = re.compile(r"^[A-Za-z_]\w*$")


def extract_detection_regex(snippet: str, language: str) -> str:
    r"""Build a detection regex from a code snippet by abstracting identifiers.

    Identifier occurrences are replaced with ``(\w+)`` capture groups; string
    literals whose contents look like identifiers are likewise abstracted; all
    other text is ``re.escape``-d. For Python, identifiers are extracted via
    ``ast.parse`` (skipping builtins and ``self``/``cls``); for other languages
    a case-sensitive lowercase identifier regex is used.

    Args:
        snippet: Source code snippet to generalize.
        language: Language hint (e.g. ``"python"`` selects the AST path).

    Returns:
        Regex string, or ``""`` on parse failure or empty input.
    """
    if not snippet or not snippet.strip():
        return ""
    identifiers: set[str] = set()
    is_python = bool(language) and language.lower() == "python"
    if is_python:
        try:
            tree = ast.parse(snippet)
        except (SyntaxError, ValueError, RecursionError):
            return ""
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id not in _PYTHON_SKIP_NAMES:
                identifiers.add(node.id)
    else:
        for match in _IDENT_RE.finditer(snippet):
            name = match.group(0)
            if name not in _PYTHON_SKIP_NAMES:
                identifiers.add(name)
    if not identifiers:
        return ""
    parts: list[str] = []
    found = False
    for match in _TOKEN_RE.finditer(snippet):
        tok = match.group(0)
        first = tok[0]
        if (first.isalpha() or first == "_") and tok in identifiers:
            parts.append(r"(\w+)")
            found = True
        elif first in ("'", '"') and _STRING_IDENT_RE.match(tok[1:-1]):
            parts.append(r"(\w+)")
            found = True
        else:
            parts.append(re.escape(tok))
    if not found:
        return ""
    return "".join(parts)


def extract_detection_ast(snippet: str, language: str) -> Optional[str]:
    """Compute a structural fingerprint from a Python violation snippet.

    Mirrors :func:`extract_detection_regex` but emits a JSON structural
    fingerprint (DESIGN 4.1) usable as ``DetectionPattern.ast_pattern`` rather
    than a regex. The fingerprint is shape-invariant:
    ``compute_structural_hash`` normalizes identifier names AND literal values,
    so same-shape renames match (``raise ValueError("x")`` ≡
    ``raise CustomError("y")`` — both ``Name(Constant)``), while a different
    argument shape does not (``raise CustomError(custom_msg)`` — ``Name(Name)``).
    The fuzzy fallback can still catch near-shapes.

    Args:
        snippet: Source code snippet to fingerprint.
        language: Language hint; only ``"python"`` is supported in Phase 1.

    Returns:
        JSON string blob (``{hash, nodes, operators, canonical_snippet,
        language}``), or ``None`` for non-Python / empty / unparseable snippets.
    """
    if not snippet or not snippet.strip():
        return None
    is_python = bool(language) and language.lower() == "python"
    if not is_python:
        return None
    try:
        ast.parse(snippet)
    except (SyntaxError, ValueError, RecursionError):
        return None
    try:
        blob = {
            "hash": compute_structural_hash(snippet, "python"),
            "nodes": extract_node_sequence(snippet, "python"),
            "operators": extract_operator_sequence(snippet, "python"),
            "canonical_snippet": snippet,
            "language": "python",
        }
    except Exception:
        # Parsing succeeded but hashing/extracting recursed too deep
        # (deep-but-parseable input); treat as unfingerprintable.
        return None
    return json.dumps(blob)


# NOTE: ``_infer_language(path)`` and ``_infer_category(rule)`` were previously
# defined locally here as duplicates of ``bluei.engine.report``. They have been
# consolidated: language-from-path now lives in
# ``bluei.engine.report.infer_language_from_path`` and category inference uses
# ``bluei.engine.report._infer_category`` (which is regex-based and richer than
# the old substring heuristic). Both are imported at the top of this module.
