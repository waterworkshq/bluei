"""bluei.engine.state — State, issues, findings persistence and workload reconciliation."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from bluei.engine.constants import (
    DEFAULT_FINDING_COOLDOWN_SECONDS,
    MAX_RECONCILIATION_EVENTS,
)
from bluei.engine.jsonl import append_jsonl
from bluei.engine.reforge import RefactorPhase, RefactorWork
from bluei.engine.models import (
    Finding,
    age_seconds,
    canonical_ruff_rule,
    normalize_column,
    now_iso,
    stable_finding_id,
)
from bluei.engine.utils import run_capture
from bluei.engine.gh import fetch_github_live_counts, get_origin_url

_logger = logging.getLogger(__name__)

MAX_COOLDOWN_SECONDS = 7 * 24 * 60 * 60  # 7 days — cap for exponential backoff


def get_effective_cooldown(
    finding_id: str,
    state: Dict[str, Any],
    base_cooldown_seconds: int,
) -> int:
    """Returns effective cooldown for a finding, accounting for failure history.

    Formula:
      - failure_count == 0 (or absent): base_cooldown_seconds
      - failure_count >= 1: base_cooldown_seconds * (2 ** failure_count)
      - Capped at MAX_COOLDOWN_SECONDS (7 days)

    State is read but NOT mutated by this function.

    Args:
        finding_id: The finding to look up.
        state: The full state dict (from load_state / in-memory).
        base_cooldown_seconds: The flat cooldown configured by the user.

    Returns:
        Effective cooldown in seconds.
    """
    activity = state.get("finding_activity", {})
    entry = activity.get(finding_id, {})
    failure_count = entry.get("failure_count", 0)

    if failure_count == 0:
        return base_cooldown_seconds

    effective = base_cooldown_seconds * (2**failure_count)
    return min(effective, MAX_COOLDOWN_SECONDS)


def load_state(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {
            "open_issues": 0,
            "open_prs": 0,
            "created": [],
            "finding_activity": {},
            "reconciliation_events": [],
        }
    try:
        data = json.loads(path.read_text())
    except json.JSONDecodeError:
        return {
            "open_issues": 0,
            "open_prs": 0,
            "created": [],
            "finding_activity": {},
            "reconciliation_events": [],
        }
    if not isinstance(data, dict):
        data = {}
    data.setdefault("open_issues", 0)
    data.setdefault("open_prs", 0)
    data.setdefault("created", [])
    data.setdefault("finding_activity", {})
    data.setdefault("reconciliation_events", [])
    return data


def save_state(path: Path, state: Dict[str, Any]) -> None:
    from bluei.engine.state_io import atomic_json_write

    atomic_json_write(path, state)


def append_log(path: Path, msg: str) -> None:
    """Append a timestamped log line to a file.

    Used across the engine as the primary structured logging mechanism.
    Each line is formatted as ``[ISO-8601] message`` for downstream parsing.

    Args:
        path: Log file path (parent directories created automatically).
        msg: Log message text.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(f"[{now_iso()}] {msg}\n")


_append_text = append_log


def load_findings_seen(path: Path) -> set[str]:
    if not path.exists():
        return set()
    seen: set[str] = set()
    with path.open("r", encoding="utf-8") as f:
        for raw in f:
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
                fid = obj.get("finding_id")
                if fid:
                    seen.add(str(fid))
            except Exception:
                continue
    return seen


def canonical_markdown_rule(rule: str) -> Optional[str]:
    """Canonical Markdown rule (``md-MDxxx``) or None for non-Markdown rules."""
    if rule.startswith("md-MD") and rule[5:].isdigit():
        return rule
    if rule.startswith("MD") and rule[2:].isdigit():
        return f"md-{rule}"
    return None


def _load_markdown_identities(
    path: Path, aliases: Optional[Dict[str, set[str]]] = None,
) -> Dict[Tuple[str, str, Any, str, str], str]:
    """Map Markdown diagnostic identity -> earliest persisted finding_id.

    Only records whose finding_id equals the hash recomputed from their own
    stored fields participate: a mismatch means the snippet was truncated
    (``description[:200]``) so the full identity material is unrecoverable.
    """
    identities: Dict[Tuple[str, str, Any, str, str], str] = {}
    if not path.exists():
        return identities
    with path.open("r", encoding="utf-8") as f:
        for raw in f:
            try:
                obj = json.loads(raw)
                if not isinstance(obj, dict):
                    continue
                rule = canonical_markdown_rule(str(obj.get("rule") or ""))
                if rule is None:
                    continue
                fid = str(obj.get("finding_id") or "")
                if not fid:
                    continue
                if fid != stable_finding_id(
                    str(obj.get("repo") or ""),
                    str(obj.get("path") or ""),
                    obj.get("line"),
                    str(obj.get("rule") or ""),
                    str(obj.get("snippet") or ""),
                ):
                    continue
                identity = (
                    str(obj.get("repo") or ""),
                    str(obj.get("path") or ""),
                    obj.get("line"),
                    rule,
                    str(obj.get("snippet") or "").strip(),
                )
                first_id = identities.setdefault(identity, fid)
                if aliases is not None:
                    group = aliases.setdefault(first_id, {first_id})
                    group.add(fid)
                    aliases[fid] = group
            except Exception:
                continue
    return identities


def _is_valid_column(value: Any) -> bool:
    return value is None or (
        isinstance(value, int) and not isinstance(value, bool) and value >= 0
    )


def _collect_ruff_identity_groups(
    path: Path, aliases: Optional[Dict[str, set[str]]] = None,
) -> Tuple[
    Dict[tuple, str],
    Dict[tuple, str],
    Dict[Tuple[str, str, Any, str, str], str],
    Dict[Tuple[str, str, Any, str, str], set[int]],
    Dict[Tuple[str, str, Any, str, str], str],
]:
    """Read valid Ruff records from JSONL and partition legacy vs columned history.

    A columnless legacy record is linked to a columned record only when a
    single positive column exists under the same ``(repo, path, line, rule,
    snippet)`` legacy key. When two or more distinct columns share that key,
    the legacy record is recorded in ``ambiguous_legacy`` and kept isolated
    from every column group.

    Same-batch separation of a columnless and a columned finding under one
    legacy key (enforced in ``append_findings``) is intra-batch only; once
    persisted as one columnless record plus exactly one positive column, the
    single-column rule above applies and they form one alias group on the next
    load.
    """
    groups: Dict[Tuple[str, str, Any, str, str], Dict[str, Any]] = {}
    if path.exists():
        with path.open("r", encoding="utf-8") as f:
            for raw in f:
                try:
                    obj = json.loads(raw)
                    if not isinstance(obj, dict):
                        continue
                    rule = canonical_ruff_rule(str(obj.get("rule") or ""))
                    if rule is None:
                        continue
                    fid = str(obj.get("finding_id") or "")
                    if not fid:
                        continue
                    raw_col = obj.get("column")
                    if not _is_valid_column(raw_col):
                        continue
                    col = normalize_column(raw_col)
                    if fid != stable_finding_id(
                        str(obj.get("repo") or ""),
                        str(obj.get("path") or ""),
                        obj.get("line"),
                        str(obj.get("rule") or ""),
                        str(obj.get("snippet") or ""),
                        column=col,
                    ):
                        continue
                    legacy_key = (
                        str(obj.get("repo") or ""),
                        str(obj.get("path") or ""),
                        obj.get("line"),
                        rule,
                        str(obj.get("snippet") or ""),
                    )
                    entry = groups.setdefault(
                        legacy_key,
                        {"first_id": fid, "legacy_ids": [], "by_column": {}},
                    )
                    if col is None:
                        entry["legacy_ids"].append(fid)
                    else:
                        entry["by_column"].setdefault(col, []).append(fid)
                except Exception:
                    continue

    identities: Dict[tuple, str] = {}
    column_identities: Dict[tuple, str] = {}
    legacy_only_ids: Dict[Tuple[str, str, Any, str, str], str] = {}
    history_columns: Dict[Tuple[str, str, Any, str, str], set[int]] = {}
    ambiguous_legacy: Dict[Tuple[str, str, Any, str, str], str] = {}

    def _register_alias_group(fids: List[str]) -> None:
        if aliases is None or not fids:
            return
        first_id = fids[0]
        group = aliases.setdefault(first_id, {first_id})
        for fid in fids:
            group.add(fid)
            aliases[fid] = group

    for legacy_key, entry in groups.items():
        repo, rel_path, line, rule, snippet = legacy_key
        legacy_ids: List[str] = entry["legacy_ids"]
        by_column: Dict[int, List[str]] = entry["by_column"]
        if by_column:
            history_columns[legacy_key] = set(by_column)
        if legacy_ids:
            legacy_only_ids[legacy_key] = legacy_ids[0]
        for col, col_fids in by_column.items():
            column_key = (repo, rel_path, line, col, rule, snippet)
            column_identities[column_key] = col_fids[0]

        if not by_column:
            identities[legacy_key] = legacy_ids[0]
            _register_alias_group(legacy_ids)
        elif len(by_column) == 1:
            only_col, col_fids = next(iter(by_column.items()))
            column_key = (repo, rel_path, line, only_col, rule, snippet)
            if legacy_ids:
                first_id = entry["first_id"]
                identities[legacy_key] = first_id
                identities[column_key] = first_id
                _register_alias_group([first_id, *legacy_ids, *col_fids])
            else:
                identities[column_key] = col_fids[0]
                _register_alias_group(col_fids)
        else:
            for col, col_fids in by_column.items():
                column_key = (repo, rel_path, line, col, rule, snippet)
                identities[column_key] = col_fids[0]
                _register_alias_group(col_fids)
            if legacy_ids:
                ambiguous_legacy[legacy_key] = legacy_ids[0]
                _register_alias_group(legacy_ids)

    return identities, column_identities, legacy_only_ids, history_columns, ambiguous_legacy


def _load_ruff_identities(
    path: Path,
    aliases: Optional[Dict[str, set[str]]] = None,
    ambiguous_legacy: Optional[Dict[Tuple[str, str, Any, str, str], str]] = None,
) -> Dict[tuple, str]:
    """Map Ruff diagnostic identity -> earliest persisted finding_id.

    Same contract as ``_load_markdown_identities``, with the canonical
    (lowercase) rule collapsing case-variant history; only records whose
    finding_id recomputes from their own stored fields participate.
    Snippets compare verbatim (no strip): E501 embeds source line text,
    so a trailing-whitespace difference is ambiguous and must not merge.
    Columnless legacy records only alias a columned identity when a single
    positive column matches the legacy key.

    When ``ambiguous_legacy`` is supplied, it is updated in place with
    ambiguous legacy keys mapped to their earliest columnless ``finding_id``
    in the same pass.
    """
    identities, _, _, _, collected_ambiguous = _collect_ruff_identity_groups(
        path, aliases=aliases
    )
    if ambiguous_legacy is not None:
        ambiguous_legacy.update(collected_ambiguous)
    return identities


def _load_ruff_ambiguous_legacy(path: Path) -> Dict[Tuple[str, str, Any, str, str], str]:
    """Map ambiguous legacy Ruff keys -> earliest columnless finding_id.

    A legacy key is ambiguous when a valid columnless record coexists with
    two or more distinct positive columns sharing ``(repo, path, line,
    canonical_ruff_rule, snippet)``.
    """
    _, _, _, _, ambiguous_legacy = _collect_ruff_identity_groups(path)
    return ambiguous_legacy


def append_findings(path: Path, findings: List[Finding]) -> int:
    seen = load_findings_seen(path)
    md_identities: Optional[Dict[Tuple[str, str, Any, str, str], str]] = None
    ruff_state: Optional[tuple] = None
    batch_ruff_positions: Optional[Dict[Tuple[str, str, Any, str, str], set[Optional[int]]]] = None
    written = 0
    for finding in findings:
        rule = canonical_markdown_rule(str(finding.rule))
        if rule is not None:
            if md_identities is None:
                md_identities = _load_markdown_identities(path)
            identity = (
                str(finding.repo),
                str(finding.path),
                finding.line,
                rule,
                str(finding.snippet).strip(),
            )
            legacy_id = md_identities.get(identity)
            # Alias adoption runs before the seen fast-path so a re-discovered
            # diagnostic adopts the earliest valid ID even if its own current
            # ID was already persisted. Both sides must carry untruncated
            # material (ID recomputes from own fields) before merging.
            if legacy_id and finding.finding_id == stable_finding_id(
                finding.repo, finding.path, finding.line, finding.rule, finding.snippet
            ):
                finding.finding_id = legacy_id
                continue
        ruff_write_key = None
        ruff_legacy_key = None
        ruff_col = None
        ruff_rule = canonical_ruff_rule(str(finding.rule))
        if ruff_rule is not None:
            if ruff_state is None:
                ruff_state = _collect_ruff_identity_groups(path)
                batch_ruff_positions = {}
                for candidate in findings:
                    cand_rule = canonical_ruff_rule(str(candidate.rule))
                    if cand_rule is None or not _is_valid_column(candidate.column):
                        continue
                    cand_col = normalize_column(candidate.column)
                    cand_own_id = stable_finding_id(
                        candidate.repo,
                        candidate.path,
                        candidate.line,
                        candidate.rule,
                        candidate.snippet,
                        column=cand_col,
                    )
                    if candidate.finding_id != cand_own_id:
                        continue
                    cand_legacy_key = (
                        str(candidate.repo),
                        str(candidate.path),
                        candidate.line,
                        cand_rule,
                        str(candidate.snippet),
                    )
                    batch_ruff_positions.setdefault(cand_legacy_key, set()).add(cand_col)
            (
                ruff_identities,
                ruff_column_identities,
                ruff_legacy_only_ids,
                ruff_history_columns,
                _,
            ) = ruff_state
            if _is_valid_column(finding.column):
                col = normalize_column(finding.column)
                legacy_key = (
                    str(finding.repo),
                    str(finding.path),
                    finding.line,
                    ruff_rule,
                    str(finding.snippet),
                )
                own_id = stable_finding_id(
                    finding.repo,
                    finding.path,
                    finding.line,
                    finding.rule,
                    finding.snippet,
                    column=col,
                )
                # Same adoption contract as Markdown; snippet is verbatim so
                # trailing-whitespace (E501) differences stay unmerged.
                if finding.finding_id == own_id:
                    batch_pos = (batch_ruff_positions or {}).get(legacy_key, set())
                    all_positive_cols = ruff_history_columns.get(legacy_key, set()) | {
                        c for c in batch_pos if c is not None
                    }
                    if col is not None:
                        column_key = (
                            str(finding.repo),
                            str(finding.path),
                            finding.line,
                            col,
                            ruff_rule,
                            str(finding.snippet),
                        )
                        ambiguous = len(all_positive_cols) > 1 or None in batch_pos
                        if ambiguous:
                            matched_id = ruff_column_identities.get(column_key)
                            if matched_id:
                                finding.finding_id = matched_id
                                continue
                            ambiguous_id = ruff_legacy_only_ids.get(legacy_key)
                            if ambiguous_id:
                                _logger.warning(
                                    "Ruff legacy alias ambiguous for %s; keeping %s distinct",
                                    ambiguous_id,
                                    finding.finding_id,
                                )
                        else:
                            matched_id = (
                                ruff_identities.get(column_key)
                                or ruff_legacy_only_ids.get(legacy_key)
                                or ruff_column_identities.get(column_key)
                            )
                            if matched_id:
                                finding.finding_id = matched_id
                                continue
                        ruff_write_key = column_key
                        ruff_legacy_key = legacy_key
                        ruff_col = col
                    else:
                        if len(all_positive_cols) > 1:
                            matched_id = ruff_legacy_only_ids.get(legacy_key)
                        else:
                            matched_id = ruff_identities.get(
                                legacy_key
                            ) or ruff_legacy_only_ids.get(legacy_key)
                        if matched_id:
                            finding.finding_id = matched_id
                            continue
                        ruff_write_key = legacy_key
                        ruff_legacy_key = legacy_key
        if finding.finding_id in seen:
            continue
        if finding.discovered_at is None:
            finding.discovered_at = now_iso()
        payload = finding.to_dict()
        append_jsonl(path, payload)
        seen.add(finding.finding_id)
        if ruff_write_key is not None and ruff_state is not None:
            (
                ruff_identities,
                ruff_column_identities,
                ruff_legacy_only_ids,
                ruff_history_columns,
                _,
            ) = ruff_state
            if ruff_col is not None and ruff_legacy_key is not None:
                ruff_column_identities.setdefault(ruff_write_key, finding.finding_id)
                ruff_history_columns.setdefault(ruff_legacy_key, set()).add(ruff_col)
                batch_pos = (batch_ruff_positions or {}).get(ruff_legacy_key, set())
                if len(ruff_history_columns[ruff_legacy_key]) == 1 and None not in batch_pos:
                    ruff_identities.setdefault(ruff_write_key, finding.finding_id)
            elif ruff_legacy_key is not None:
                ruff_legacy_only_ids.setdefault(ruff_legacy_key, finding.finding_id)
        written += 1
    return written


def load_issues(path: Path) -> Dict[str, Any]:
    """Re-export from issue_lifecycle — kept for backward compat."""
    from bluei.engine.issue_lifecycle import load_issues as _impl

    return _impl(path)


def save_issues(path: Path, data: Dict[str, Any]) -> None:
    """Re-export from issue_lifecycle — kept for backward compat."""
    from bluei.engine.issue_lifecycle import save_issues as _impl

    _impl(path, data)


# Statuses that indicate an issue is NOT actionable (blocked/escalated/resolved)
from bluei.engine.issue_lifecycle import NON_ACTIONABLE_ISSUE_STATUSES  # noqa: E402, F401


def count_actionable_issues(issues_data: Dict[str, Any]) -> int:
    """Re-export from issue_lifecycle — kept for backward compat."""
    from bluei.engine.issue_lifecycle import count_actionable_issues as _impl

    return _impl(issues_data)


def guard_open_issues(open_issues: int, cap: int) -> tuple[bool, str]:
    """Re-export from issue_lifecycle — kept for backward compat."""
    from bluei.engine.issue_lifecycle import guard_open_issues as _impl

    return _impl(open_issues, cap)


def guard_open_prs(open_prs: int, cap: int) -> tuple[bool, str]:
    if open_prs >= cap:
        return False, f"guard-block: open prs={open_prs} meets/exceeds PR cap={cap}"
    return True, f"guard-pass: open prs={open_prs} below PR cap={cap}"


def record_reconciliation_event(
    state: Dict[str, Any],
    log_file: Path,
    before_issues: int,
    before_prs: int,
    after_issues: int,
    after_prs: int,
    reason: str,
) -> Dict[str, Any]:
    event = {
        "timestamp": now_iso(),
        "reason": reason,
        "before": {
            "open_issues": before_issues,
            "open_prs": before_prs,
        },
        "after": {
            "open_issues": after_issues,
            "open_prs": after_prs,
        },
    }
    events = state.setdefault("reconciliation_events", [])
    events.append(event)
    if len(events) > MAX_RECONCILIATION_EVENTS:
        del events[:-MAX_RECONCILIATION_EVENTS]
    _append_text(
        log_file,
        "reconcile: "
        f"reason={reason} "
        f"before_open_issues={before_issues} before_open_prs={before_prs} "
        f"after_open_issues={after_issues} after_open_prs={after_prs}",
    )
    return event


def reconcile_open_workload(
    repo_path: Path,
    state: Dict[str, Any],
    log_file: Path,
    simulate_open_issues: Optional[int],
    simulate_open_prs: Optional[int],
) -> tuple[int, int, Dict[str, Any]]:
    before_issues = int(state.get("open_issues", 0))
    before_prs = int(state.get("open_prs", 0))
    after_issues = before_issues
    after_prs = before_prs
    reason = "state-counters"

    origin_url = get_origin_url(repo_path)
    live_counts, live_reason = fetch_github_live_counts(repo_path)
    if live_counts is not None:
        after_issues = int(live_counts["open_issues"])
        after_prs = int(live_counts["open_prs"])
        reason = live_reason
    elif "github.com" in origin_url:
        reason = live_reason
    else:
        if simulate_open_issues is not None:
            after_issues = int(simulate_open_issues)
            reason = "cli-simulated-open-workload"
        if simulate_open_prs is not None:
            after_prs = int(simulate_open_prs)
            reason = "cli-simulated-open-workload"

    state["open_issues"] = after_issues
    state["open_prs"] = after_prs
    event = record_reconciliation_event(
        state=state,
        log_file=log_file,
        before_issues=before_issues,
        before_prs=before_prs,
        after_issues=after_issues,
        after_prs=after_prs,
        reason=reason,
    )
    return after_issues, after_prs, event


def mark_finding_activity(
    state: Dict[str, Any],
    finding_ids: List[str],
    action: str,
    failure_count: Optional[int] = None,
    last_error: Optional[str] = None,
) -> None:
    """Record an activity event for one or more findings.

    Args:
        state: The full state dict (mutated in-place).
        finding_ids: Finding IDs to record activity for.
        action: Human-readable action label (e.g. 'fix-attempt', 'fix-succeeded').
        failure_count: Optional. If provided, stores the failure count on the
            finding's activity entry, enabling exponential backoff cooldown.
        last_error: Optional. If provided, stores the last error string.
    """
    if not finding_ids:
        return
    activity = state.setdefault("finding_activity", {})
    ts = now_iso()
    for finding_id in finding_ids:
        entry = activity.setdefault(
            finding_id,
            {
                "last_action": action,
                "last_action_at": ts,
            },
        )
        entry["last_action"] = action
        entry["last_action_at"] = ts
        if failure_count is not None:
            entry["failure_count"] = failure_count
        if last_error is not None:
            entry["last_error"] = last_error


def filter_findings_by_cooldown(
    findings: List[Finding],
    state: Dict[str, Any],
    cooldown_seconds: int,
    log_file: Path,
    aliases: Optional[Dict[str, set[str]]] = None,
) -> tuple[List[Finding], List[Finding]]:
    allowed: List[Finding] = []
    suppressed: List[Finding] = []
    activity = state.setdefault("finding_activity", {})
    now = datetime.now(timezone.utc)

    for finding in findings:
        ids = (aliases or {}).get(finding.finding_id, {finding.finding_id})
        blocked = []
        for fid in ids:
            entry = activity.get(fid, {})
            elapsed = age_seconds(entry.get("last_action_at"), reference=now)
            cooldown = get_effective_cooldown(fid, state, cooldown_seconds)
            if elapsed is not None and elapsed < cooldown:
                blocked.append((cooldown - elapsed, fid))
        fid = max(blocked)[1] if blocked else finding.finding_id
        entry = activity.get(fid, {})
        last_action_at = entry.get("last_action_at")
        effective_cooldown = get_effective_cooldown(fid, state, cooldown_seconds)
        elapsed = age_seconds(last_action_at, reference=now)
        if elapsed is not None and elapsed < effective_cooldown:
            remaining = effective_cooldown - elapsed
            failure_count = entry.get("failure_count", 0)
            _append_text(
                log_file,
                "cooldown-suppress: "
                f"finding_id={finding.finding_id} "
                f"last_action={entry.get('last_action', 'unknown')} "
                f"last_action_at={last_action_at} "
                f"effective_cooldown={effective_cooldown} "
                f"remaining_seconds={remaining} "
                f"failure_count={failure_count}",
            )
            suppressed.append(finding)
            continue
        allowed.append(finding)

    return allowed, suppressed


def load_finding_record(
    finding_id: str, findings_file: Path
) -> Optional[Dict[str, Any]]:
    """Load a single finding record by finding_id from a JSONL file.

    Returns the dict representation of the finding, or None if not found.
    Does NOT reconstruct a Finding object — returns raw dict for efficiency.
    Handles malformed lines gracefully.
    """
    if not findings_file.exists():
        return None
    with findings_file.open("r", encoding="utf-8") as f:
        for raw in f:
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
                if obj.get("finding_id") == finding_id:
                    return obj
            except Exception:
                continue
    return None


def update_finding_record(
    finding_id: str, findings_file: Path, updates: Dict[str, Any]
) -> bool:
    """Patch a finding record's extra fields in-place in a JSONL file.

    Reads all records, replaces the matching one, rewrites the file.
    Returns True if found and updated, False if not found.
    Malformed lines are preserved as raw strings on rewrite.
    """
    if not findings_file.exists():
        return False

    records: List[Any] = []  # List[Dict] or str (raw malformed lines)
    found = False
    with findings_file.open("r", encoding="utf-8") as f:
        for raw in f:
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
                if obj.get("finding_id") == finding_id:
                    obj.update(updates)
                    found = True
                records.append(obj)
            except Exception:
                # Malformed line — preserve as raw string
                records.append(raw)

    if not found:
        return False

    findings_file.parent.mkdir(parents=True, exist_ok=True)
    findings_file.write_text("", encoding="utf-8")
    for item in records:
        if isinstance(item, str):
            with findings_file.open("a", encoding="utf-8") as f:
                f.write(item + "\n")
        else:
            append_jsonl(findings_file, item)
    return True


def increment_fix_attempt(
    finding_id: str,
    findings_file: Path,
    error: Optional[str],
) -> None:
    """Increment fix_attempts, set last_fix_at, last_fix_error on a finding record.

    Called after every fix attempt (both success and failure) in apply_claude_fix.
    On success, caller also calls update_finding_record with fix_success=True.
    Handles missing files, missing records, and missing fields gracefully.
    """
    record = load_finding_record(finding_id, findings_file)
    current_attempts = record.get("fix_attempts", 0) if record else 0

    updates: Dict[str, Any] = {
        "fix_attempts": current_attempts + 1,
        "last_fix_at": now_iso(),
    }
    if error is not None:
        # Truncate long errors to prevent unbounded field growth
        updates["last_fix_error"] = error[:500] if len(error) > 500 else error

    update_finding_record(finding_id, findings_file, updates)


def load_refactor_work(finding_id: str, findings_file: Path) -> Optional[RefactorWork]:
    """Load persisted RefactorWork for a finding from the findings JSONL file."""
    record = load_finding_record(finding_id, findings_file)
    if not record:
        return None
    raw = record.get("refactor_work")
    if not isinstance(raw, dict):
        return None
    try:
        return RefactorWork(
            finding_id=raw.get("finding_id", finding_id),
            phase=RefactorPhase(raw.get("phase", RefactorPhase.PLANNING.value)),
            planned_targets=list(raw.get("planned_targets", [])),
            original_line_count=int(raw.get("original_line_count", 0) or 0),
            target_lines_per_file=int(raw.get("target_lines_per_file", 0) or 0),
            written_files=set(raw.get("written_files", [])),
            baseline_fingerprint=str(raw.get("baseline_fingerprint", "")),
            needs_human_review=bool(raw.get("needs_human_review", False)),
            review_outcome=raw.get("review_outcome"),
        )
    except Exception:
        return None


def save_refactor_work(
    finding_id: str, findings_file: Path, refactor_work: RefactorWork
) -> bool:
    """Persist RefactorWork under the finding record in the findings JSONL file."""
    payload = {
        "refactor_work": {
            "finding_id": refactor_work.finding_id,
            "phase": refactor_work.phase.value,
            "planned_targets": list(refactor_work.planned_targets),
            "original_line_count": refactor_work.original_line_count,
            "target_lines_per_file": refactor_work.target_lines_per_file,
            "written_files": sorted(refactor_work.written_files),
            "baseline_fingerprint": refactor_work.baseline_fingerprint,
            "needs_human_review": refactor_work.needs_human_review,
            "review_outcome": refactor_work.review_outcome,
        },
        "refactor_phase": refactor_work.phase.value,
    }
    return update_finding_record(finding_id, findings_file, payload)


def get_pending_refactor_work(findings_file: Path) -> List[Dict[str, Any]]:
    """Return finding records with refactor work still awaiting completion."""
    if not findings_file.exists():
        return []

    pending: List[Dict[str, Any]] = []
    with findings_file.open("r", encoding="utf-8") as f:
        for raw in f:
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except Exception:
                continue
            refactor_work = obj.get("refactor_work")
            if not isinstance(refactor_work, dict):
                continue
            phase = str(refactor_work.get("phase", ""))
            if phase in (RefactorPhase.DONE.value, RefactorPhase.ABORTED.value):
                continue
            pending.append(obj)
    return pending


# ────────────────────────────────────────────────────────────────
# Batch PR state persistence (Phase 1)
# ────────────────────────────────────────────────────────────────


def load_batches(path: Path) -> List[Dict[str, Any]]:
    """Load batch records from a JSONL file.

    Returns an empty list if the file does not exist or is empty.
    Malformed lines are silently skipped.
    """
    if not path.exists():
        return []
    batches: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as f:
        for raw in f:
            raw = raw.strip()
            if not raw:
                continue
            try:
                batches.append(json.loads(raw))
            except Exception:
                continue
    return batches


def save_batch_record(path: Path, record: Dict[str, Any]) -> None:
    """Append a single batch record to the JSONL file.

    Creates parent directories if they don't exist.
    """
    append_jsonl(path, record)


def update_batch_record(path: Path, batch_id: str, updates: Dict[str, Any]) -> bool:
    """Rewrite the batches file with an updated record.

    Reads all records, updates the matching one, rewrites the file.
    Returns True if a record was found and updated, False otherwise.
    Malformed lines are silently skipped (not preserved).
    """
    if not path.exists():
        return False

    records: List[Dict[str, Any]] = []
    found = False
    with path.open("r", encoding="utf-8") as f:
        for raw in f:
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
                if obj.get("batch_id") == batch_id:
                    obj.update(updates)
                    found = True
                records.append(obj)
            except Exception:
                continue

    if not found:
        return False

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")
    for record in records:
        append_jsonl(path, record)
    return True


def repair_state(path: Path) -> bool:
    """Try to load state.json. If corrupted or missing, write a fresh default state.

    Returns True if repair was needed (state was corrupted or missing),
    False if the state was clean and loadable.
    """
    _default_state: Dict[str, Any] = {
        "open_issues": 0,
        "open_prs": 0,
        "created": [],
        "finding_activity": {},
        "reconciliation_events": [],
    }

    if not path.exists():
        save_state(path, _default_state)
        return True

    try:
        text = path.read_text(encoding="utf-8").strip()
        if not text:
            save_state(path, _default_state)
            return True

        data = json.loads(text)
        if not isinstance(data, dict):
            save_state(path, _default_state)
            return True

        # State loaded cleanly — no repair needed
        return False

    except (json.JSONDecodeError, Exception):
        logging.warning("state.json corrupted at %s — resetting to defaults", path)
        save_state(path, _default_state)
        return True
