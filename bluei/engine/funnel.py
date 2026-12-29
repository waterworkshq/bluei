"""Read-only outcome funnel over existing per-repository state.

Every stage is backed by a field a real writer already records under
``repos/<name>/state/``; this module only loads and counts, never writes.
Missing files contribute zero and are reported explicitly in ``sources``.

Stage counts are cumulative: a key stays counted in every stage it ever
reached, even if the issue was later reopened. ``discarded`` and
``needs_human`` are side exits and carry no conversion ratios. The
``state.json`` source count is the number of top-level ``created[]`` entries.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

from bluei.engine.jsonl import read_jsonl
from bluei.engine.state import load_issues, load_state

# Primary path: each stage counts keys that ever reached it. Ratios only
# follow this path.
STAGE_ORDER = (
    "discovered",
    "admitted",
    "attempted",
    "verified",
    "applied",
    "resolved",
    "published",
)

# Side exits: counted in ``stages`` but no conversion ratios into or out of
# them.
SIDE_EXITS = ("discarded", "needs_human")

BY_RULE_STAGES = ("attempted", "verified", "applied", "discarded", "resolved")

SOURCE_FILES = (
    "findings.jsonl",
    "issues.json",
    "state.json",
    "retained_patch_events.jsonl",
)

# Written verbatim by pr_cycle (local/selected retention) and batch_pr (local
# batch retention) via set_issue_status(issue, "open", ...).
RETAINED_DETAIL_PREFIX = "candidate patch verified"


def _finding_key(finding_id: Any) -> Optional[str]:
    if finding_id is None or str(finding_id) == "":
        return None
    return f"finding:{finding_id}"


def _issue_key(issue: Dict[str, Any], index: int) -> str:
    """Key an issue by its finding when present, else by its own issue id.

    Events and finding activity use ``finding:<finding_id>`` keys, so they can
    join an issue only when the issue carries a ``finding_id``; an issue with
    no ``finding_id`` is keyed ``issue:<id>`` and never joined to events.
    """
    key = _finding_key(issue.get("finding_id"))
    if key:
        return key
    issue_id = issue.get("issue_id") or issue.get("id")
    if issue_id is not None and str(issue_id) != "":
        return f"issue:{issue_id}"
    return f"issue:row-{index}"


def _is_suppressed(issue: Dict[str, Any]) -> bool:
    return (
        str(issue.get("issue_id") or "") == "SUPPRESSED"
        or str(issue.get("status") or "") == "suppressed_cross_cycle"
    )


def _history_entries(issue: Dict[str, Any]) -> List[Dict[str, Any]]:
    history = issue.get("history")
    if not isinstance(history, list):
        return []
    return [entry for entry in history if isinstance(entry, dict)]


def _has_history_event(issue: Dict[str, Any], event_name: str) -> bool:
    return any(
        str(entry.get("event") or "").lower() == event_name
        for entry in _history_entries(issue)
    )


def _has_history_prefix(issue: Dict[str, Any], prefix: str) -> bool:
    return any(
        str(entry.get("event") or "").lower().startswith(prefix)
        for entry in _history_entries(issue)
    )


def _is_retained(issue: Dict[str, Any]) -> bool:
    if issue.get("verified_fix_patch") or issue.get("selected_fix_patch"):
        return True
    if issue.get("applied_fix_patch"):
        return True
    if issue.get("discarded_fix_patches"):
        return True
    for entry in _history_entries(issue):
        if str(entry.get("detail") or "").startswith(RETAINED_DETAIL_PREFIX):
            return True
    return False


def _is_published(issue: Dict[str, Any]) -> bool:
    github = issue.get("github")
    if isinstance(github, dict) and (github.get("pr_number") or github.get("pr_url")):
        return True
    return _has_history_event(issue, "pr_opened") or (
        str(issue.get("status") or "").lower() == "pr_opened"
    )


def _list_records(value: Any) -> List[Dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def build_outcome_funnel(
    *,
    findings: Optional[List[Dict[str, Any]]] = None,
    issues: Optional[Dict[str, Any]] = None,
    state: Optional[Dict[str, Any]] = None,
    events: Optional[List[Dict[str, Any]]] = None,
    sources: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Build the funnel from already-loaded state records (pure)."""
    findings_present = findings is not None
    issues_present = issues is not None
    state_present = state is not None
    events_present = events is not None

    finding_rows = _list_records(findings)
    issue_records = _list_records(
        issues.get("issues", []) if isinstance(issues, dict) else []
    )
    state_data = state if isinstance(state, dict) else {}
    event_rows = _list_records(events)
    created_records = _list_records(state_data.get("created", []))

    admitted_keys: set[str] = set()
    issue_key_by_index: Dict[int, str] = {}
    issue_rule_by_key: Dict[str, str] = {}
    finding_rule: Dict[str, str] = {}
    for row in finding_rows:
        fid = row.get("finding_id")
        rule = row.get("rule")
        if fid and rule and str(fid) not in finding_rule:
            finding_rule[str(fid)] = str(rule)

    for index, issue in enumerate(issue_records):
        if _is_suppressed(issue):
            continue
        key = _issue_key(issue, index)
        admitted_keys.add(key)
        issue_key_by_index[index] = key
        rule = issue.get("rule")
        if rule:
            issue_rule_by_key[key] = str(rule)
        elif issue.get("finding_id") and str(issue["finding_id"]) in finding_rule:
            issue_rule_by_key[key] = finding_rule[str(issue["finding_id"])]

    attempted: set[str] = set()
    verified: set[str] = set()
    applied: set[str] = set()
    discarded: set[str] = set()
    resolved: set[str] = set()
    needs_human: set[str] = set()
    published: set[str] = set()

    for issue_index, issue in enumerate(issue_records):
        if _is_suppressed(issue):
            continue
        key = issue_key_by_index[issue_index]
        status = str(issue.get("status") or "").lower()
        if _has_history_event(issue, "fix_attempted"):
            attempted.add(key)
        if (
            _is_retained(issue)
            or _has_history_event(issue, "resolved_verified")
            or status in ("resolved_verified", "resolved_merged")
        ):
            verified.add(key)
        github = issue.get("github")
        pr_number = github.get("pr_number") if isinstance(github, dict) else None
        if (
            issue.get("applied_fix_patch")
            or _has_history_event(issue, "pr_opened")
            or (pr_number is not None and pr_number != "")
        ):
            applied.add(key)
        if issue.get("discarded_fix_patches"):
            discarded.add(key)
        if status.startswith("resolved_") or _has_history_prefix(issue, "resolved_"):
            resolved.add(key)
        if status.startswith("needs-human") or _has_history_prefix(
            issue, "needs-human"
        ):
            needs_human.add(key)
        if _is_published(issue):
            published.add(key)

    # Solo retention also writes finding_activity action="patch-verified".
    activity = state_data.get("finding_activity")
    if isinstance(activity, dict):
        for finding_id, entry in activity.items():
            if not isinstance(entry, dict):
                continue
            if str(entry.get("last_action") or "").lower() == "patch-verified":
                key = _finding_key(finding_id)
                if key:
                    verified.add(key)

    event_rule_hint: Dict[str, str] = {}
    for event in event_rows:
        event_name = str(event.get("event") or "").lower()
        if event_name not in ("applied", "discarded"):
            continue
        raw_ids = event.get("finding_ids")
        if isinstance(raw_ids, (str, int)):
            raw_ids = [raw_ids]
        if not isinstance(raw_ids, list):
            continue
        rules = event.get("rules")
        hint = None
        if isinstance(rules, list) and len(rules) == 1 and rules[0]:
            hint = str(rules[0])
        target = applied if event_name == "applied" else discarded
        for finding_id in raw_ids:
            key = _finding_key(finding_id)
            if not key:
                continue
            target.add(key)
            if hint and key not in event_rule_hint:
                event_rule_hint[key] = hint

    # state.json created entries written by _finalize_pr_for_issue for live PRs.
    for entry in created_records:
        is_pr = (
            str(entry.get("type") or "") == "pr"
            or entry.get("github_pr_number") is not None
            or bool(entry.get("github_pr_url"))
        )
        if not is_pr:
            continue
        raw_ids = entry.get("linked_finding_ids")
        if not isinstance(raw_ids, list):
            continue
        for finding_id in raw_ids:
            key = _finding_key(finding_id)
            if key:
                published.add(key)

    # A verified patch implies an attempt, including batch-local retention
    # which records the pointer without a ``fix_attempted`` history event.
    attempted |= verified

    def rule_for_key(key: str) -> str:
        if key in issue_rule_by_key:
            return issue_rule_by_key[key]
        if key.startswith("finding:"):
            fid = key.split(":", 1)[1]
            if fid in finding_rule:
                return finding_rule[fid]
            if key in event_rule_hint:
                return event_rule_hint[key]
        return "unknown"

    by_rule_counts: Dict[str, Dict[str, int]] = {}
    for stage_name, keys in (
        ("attempted", attempted),
        ("verified", verified),
        ("applied", applied),
        ("discarded", discarded),
        ("resolved", resolved),
    ):
        for key in keys:
            rule = rule_for_key(key)
            bucket = by_rule_counts.setdefault(
                rule, {stage: 0 for stage in BY_RULE_STAGES}
            )
            bucket[stage_name] += 1
    by_rule = {
        rule: by_rule_counts[rule]
        for rule in sorted(by_rule_counts)
        if any(by_rule_counts[rule][stage] for stage in BY_RULE_STAGES)
    }

    stages = {
        "discovered": len(finding_rows),
        "admitted": len(admitted_keys),
        "attempted": len(attempted),
        "verified": len(verified),
        "applied": len(applied),
        "discarded": len(discarded),
        "resolved": len(resolved),
        "needs_human": len(needs_human),
        "published": len(published),
    }

    ratios: Dict[str, Optional[float]] = {}
    for previous, current in zip(STAGE_ORDER, STAGE_ORDER[1:]):
        denominator = stages[previous]
        ratios[f"{previous}_to_{current}"] = (
            stages[current] / denominator if denominator > 0 else None
        )

    if sources is None:
        sources = {
            "findings.jsonl": {
                "present": findings_present,
                "records": len(finding_rows),
            },
            "issues.json": {
                "present": issues_present,
                "records": len(issue_records),
            },
            "state.json": {
                "present": state_present,
                "records": len(created_records),
            },
            "retained_patch_events.jsonl": {
                "present": events_present,
                "records": len(event_rows),
            },
        }

    return {
        "stages": stages,
        "ratios": ratios,
        "by_rule": by_rule,
        "sources": sources,
    }


def load_outcome_funnel(state_dir: Path) -> Dict[str, Any]:
    """Load the per-repository state files and build the funnel."""
    state_dir = Path(state_dir)
    findings_path = state_dir / "findings.jsonl"
    issues_path = state_dir / "issues.json"
    state_path = state_dir / "state.json"
    events_path = state_dir / "retained_patch_events.jsonl"

    findings_present = findings_path.is_file()
    issues_present = issues_path.is_file()
    state_present = state_path.is_file()
    events_present = events_path.is_file()

    findings = read_jsonl(findings_path, dicts_only=True) if findings_present else []
    issues = load_issues(issues_path) if issues_present else {"issues": []}
    state = load_state(state_path) if state_present else {}
    events = read_jsonl(events_path, dicts_only=True) if events_present else []

    issue_count = len(issues.get("issues", [])) if isinstance(issues, dict) else 0
    created = state.get("created", []) if isinstance(state, dict) else []
    sources = {
        "findings.jsonl": {"present": findings_present, "records": len(findings)},
        "issues.json": {"present": issues_present, "records": issue_count},
        "state.json": {
            "present": state_present,
            "records": len(created) if isinstance(created, list) else 0,
        },
        "retained_patch_events.jsonl": {
            "present": events_present,
            "records": len(events),
        },
    }
    return build_outcome_funnel(
        findings=findings,
        issues=issues,
        state=state,
        events=events,
        sources=sources,
    )


def render_funnel_text(funnel: Dict[str, Any]) -> str:
    """Render the funnel as a deterministic plain-text table."""
    stages = funnel.get("stages", {})
    ratios = funnel.get("ratios", {})
    by_rule = funnel.get("by_rule", {})
    sources = funnel.get("sources", {})

    lines = [
        "Outcome Funnel",
        "==============",
        "",
        f"{'Stage':<14}{'Count':>8}  {'Conversion':>12}",
        "-" * 36,
    ]
    previous: Optional[str] = None
    for stage_name in STAGE_ORDER:
        conversion = "—"
        if previous is not None:
            ratio = ratios.get(f"{previous}_to_{stage_name}")
            if ratio is not None:
                conversion = f"{ratio * 100:.1f}%"
        lines.append(
            f"{stage_name:<14}{int(stages.get(stage_name, 0)):>8}  {conversion:>12}"
        )
        previous = stage_name
    for stage_name in SIDE_EXITS:
        lines.append(
            f"{stage_name:<14}{int(stages.get(stage_name, 0)):>8}  {'side exit':>12}"
        )

    lines.extend(["", "By rule:"])
    if by_rule:
        lines.append(
            f"  {'Rule':<28}{'attempted':>10}{'verified':>10}"
            f"{'applied':>9}{'discarded':>10}{'resolved':>9}"
        )
        for rule in sorted(by_rule):
            counts = by_rule[rule]
            lines.append(
                f"  {rule:<28}"
                f"{int(counts.get('attempted', 0)):>10}"
                f"{int(counts.get('verified', 0)):>10}"
                f"{int(counts.get('applied', 0)):>9}"
                f"{int(counts.get('discarded', 0)):>10}"
                f"{int(counts.get('resolved', 0)):>9}"
            )
    else:
        lines.append("  (none)")

    lines.extend(["", "Sources:"])
    for filename in SOURCE_FILES:
        entry = sources.get(filename) or {}
        state_label = "present" if entry.get("present") else "missing"
        lines.append(
            f"  {filename}: {state_label} ({int(entry.get('records', 0))} records)"
        )
    return "\n".join(lines)
