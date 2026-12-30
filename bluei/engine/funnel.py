"""Read-only outcome funnel over existing per-repository state.

Every stage is backed by a field a real writer already records under
``repos/<name>/state/``; this module only loads and counts, never writes.
Missing files contribute zero and are reported explicitly in ``sources``.

Stage counts are cumulative and nested: membership in a later stage implies
every earlier one. A key stays counted in every stage it ever reached, even if
the issue was later reopened, and keys known only from ledger events or
``created[]`` PR entries are closed into every preceding stage. The primary
path is ``discovered → admitted → attempted → verified → applied → resolved``;
``published`` ("reached a PR"), ``discarded`` and ``needs_human`` are side
stages that are counted and rendered but carry no conversion ratio into or out
of them. ``published`` is not downstream of ``resolved``: an in-flight
``pr_opened`` PR is published but not resolved, while a local
``bluei patches apply`` resolves without ever publishing. A suppressed finding
was discovered; contradictory later evidence for it is ignored. The
``discovered`` stage counts unique non-empty finding ids from
``findings.jsonl``; rows without a usable id are reported as
``rows_without_id`` and excluded from the stage. Malformed rows and records are
skipped and counted in ``skipped`` rather than aborting the funnel. The
``state.json`` source count is the number of top-level ``created[]`` entries.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from bluei.engine.jsonl import read_jsonl

# Primary path: each stage counts keys that ever reached it. Ratios only
# follow this path.
STAGE_ORDER = (
    "discovered",
    "admitted",
    "attempted",
    "verified",
    "applied",
    "resolved",
)

# Side stages: counted in ``stages`` and rendered, but no conversion ratios
# into or out of them. ``published`` means "reached a PR"; it is not a step
# after ``resolved`` (an in-flight PR is published but not resolved, and a
# local apply resolves without publishing).
SIDE_STAGES = ("published", "discarded", "needs_human")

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
        str(issue.get("issue_id") or "").strip().upper() == "SUPPRESSED"
        or str(issue.get("status") or "").strip().lower()
        == "suppressed_cross_cycle"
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

    findings_skipped = 0
    findings_rows_without_id = 0
    if isinstance(findings, list):
        raw_finding_rows: List[Any] = findings
    elif findings is None:
        raw_finding_rows = []
    else:
        raw_finding_rows = []
        findings_skipped += 1

    finding_rows: List[Dict[str, Any]] = []
    discovered: set[str] = set()
    for row in raw_finding_rows:
        if not isinstance(row, dict):
            findings_skipped += 1
            continue
        finding_rows.append(row)
        key = _finding_key(row.get("finding_id"))
        if key is None:
            findings_rows_without_id += 1
        else:
            discovered.add(key)

    issues_skipped = 0
    if issues is None:
        raw_issue_rows: List[Any] = []
    elif isinstance(issues, dict):
        value = issues.get("issues", [])
        if isinstance(value, list):
            raw_issue_rows = value
        else:
            raw_issue_rows = []
            issues_skipped += 1
    else:
        raw_issue_rows = []
        issues_skipped += 1

    issue_records: List[Dict[str, Any]] = []
    for item in raw_issue_rows:
        if not isinstance(item, dict):
            issues_skipped += 1
            continue
        issue_records.append(item)

    state_data = state if isinstance(state, dict) else {}
    created_value = state_data.get("created", [])
    raw_created_rows = created_value if isinstance(created_value, list) else []
    created_records = _list_records(created_value)
    raw_event_rows = events if isinstance(events, list) else []
    event_rows = _list_records(events)

    admitted_keys: set[str] = set()
    suppressed_keys: set[str] = set()
    issue_key_by_index: Dict[int, str] = {}
    issue_rule_by_key: Dict[str, str] = {}
    finding_rule: Dict[str, str] = {}
    for row in finding_rows:
        fid = row.get("finding_id")
        rule = row.get("rule")
        if fid and rule and str(fid) not in finding_rule:
            finding_rule[str(fid)] = str(rule)

    for issue in issue_records:
        if not _is_suppressed(issue):
            continue
        finding_key = _finding_key(issue.get("finding_id"))
        if finding_key:
            suppressed_keys.add(finding_key)
        issue_id = issue.get("issue_id") or issue.get("id")
        if issue_id is not None and str(issue_id) != "":
            suppressed_keys.add(f"issue:{issue_id}")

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

    # Cumulative closure: membership in a later stage implies every earlier
    # one. Resolved/discarded/published evidence propagates backwards in
    # dependency order, so keys known only from ledger events or ``created[]``
    # PR entries join every preceding stage too. ``published`` is a side
    # stage: it joins ``verified`` (and thus the stages before it) but not
    # ``applied`` or ``resolved``.
    applied |= resolved
    verified |= applied | discarded | published
    attempted |= verified
    admitted_keys |= attempted

    # A suppressed finding was discovered; contradictory later evidence for
    # it (ledger events, ``created[]`` PR entries) is ignored and must not
    # re-enter a stage through the closure.
    for keys in (
        admitted_keys,
        attempted,
        verified,
        applied,
        discarded,
        resolved,
        needs_human,
        published,
    ):
        keys -= suppressed_keys
    discovered |= admitted_keys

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
        "discovered": len(discovered),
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

    source_report: Dict[str, Dict[str, Any]] = {
        "findings.jsonl": {
            "present": findings_present,
            "records": len(raw_finding_rows),
            "skipped": findings_skipped,
            "rows_without_id": findings_rows_without_id,
        },
        "issues.json": {
            "present": issues_present,
            "records": len(raw_issue_rows),
            "skipped": issues_skipped,
        },
        "state.json": {
            "present": state_present,
            "records": len(raw_created_rows),
        },
        "retained_patch_events.jsonl": {
            "present": events_present,
            "records": len(raw_event_rows),
        },
    }
    if isinstance(sources, dict):
        for filename, entry in sources.items():
            if filename not in source_report or not isinstance(entry, dict):
                continue
            if "present" in entry:
                source_report[filename]["present"] = bool(entry["present"])
            if entry.get("skipped"):
                source_report[filename]["skipped"] = (
                    int(source_report[filename].get("skipped", 0))
                    + int(entry["skipped"])
                )

    return {
        "stages": stages,
        "ratios": ratios,
        "by_rule": by_rule,
        "sources": source_report,
    }


def _load_issues_raw(path: Path) -> Any:
    """Read issues.json without normalizing shape; the funnel counts skips."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        # ValueError covers JSONDecodeError and UnicodeDecodeError. A file
        # that cannot be read is reported as skipped, never as a valid
        # empty issue set.
        return {"issues": None}
    return data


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

    # An unreadable source (including invalid UTF-8) degrades to empty and is
    # reported as skipped; it never aborts the funnel.
    source_skips: Dict[str, int] = {}
    if findings_present:
        try:
            findings = read_jsonl(findings_path, dicts_only=False)
        except (OSError, ValueError):
            findings = []
            source_skips["findings.jsonl"] = 1
    else:
        findings = None

    issues = _load_issues_raw(issues_path) if issues_present else None

    if state_present:
        # Read raw: load_state swallows corrupt JSON as an empty default, which
        # would make a truncated state.json indistinguishable from a valid one.
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
            if not isinstance(state, dict):
                raise ValueError("state.json is not a JSON object")
        except (OSError, ValueError):
            state = None
            source_skips["state.json"] = 1
    else:
        state = None

    if events_present:
        try:
            events = read_jsonl(events_path, dicts_only=False)
        except (OSError, ValueError):
            events = []
            source_skips["retained_patch_events.jsonl"] = 1
    else:
        events = None

    return build_outcome_funnel(
        findings=findings,
        issues=issues,
        state=state,
        events=events,
        sources={
            filename: {"present": True, "skipped": skipped}
            for filename, skipped in source_skips.items()
        }
        or None,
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
    for stage_name in SIDE_STAGES:
        lines.append(
            f"{stage_name:<14}{int(stages.get(stage_name, 0)):>8}  {'side stage':>12}"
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
        extras: List[str] = []
        if entry.get("rows_without_id"):
            extras.append(f"{int(entry.get('rows_without_id', 0))} without id")
        if entry.get("skipped"):
            extras.append(f"{int(entry.get('skipped', 0))} skipped")
        suffix = f", {', '.join(extras)}" if extras else ""
        lines.append(
            f"  {filename}: {state_label} "
            f"({int(entry.get('records', 0))} records{suffix})"
        )
    return "\n".join(lines)
