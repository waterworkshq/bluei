"""Read-then-report crash recovery reconciliation for campaign state.

Detects inconsistencies left by crashes across multi-artifact writes
(published patches, campaign.json, and events.jsonl):

- Patch files under ``patches/`` not referenced by any saved fixed finding.
- Torn or invalid lines in ``events.jsonl`` (counted and warned, never
  silently dropped or rewritten).
- Phases recorded fixed or completed in ``campaign.json`` whose
  corresponding ``finding.fixed`` / ``phase.completed`` events are missing.

Reconciliation fails closed and is reversible: orphan patches are reported
(never deleted or moved), missing events are never invented, the campaign
record stays authoritative, and a ``recovery.identified`` event is appended
when inconsistencies are detected (deduplicated against the latest recorded
``recovery.identified`` payload).
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict

from .state import CampaignStateManager
from .types import PhaseStatus
from bluei.common.models import now_iso

_logger = logging.getLogger(__name__)

RECOVERY_EVENT = "recovery.identified"


@dataclass(frozen=True)
class MissingPhaseEvent:
    """A phase event expected from campaign.json but absent in events.jsonl."""

    phase_id: str
    event: str
    expected: int
    observed: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "phase_id": self.phase_id,
            "event": self.event,
            "expected": self.expected,
            "observed": self.observed,
        }


@dataclass(frozen=True)
class RecoveryReport:
    """Findings from reconciling one persisted campaign directory."""

    campaign_id: str
    orphan_patches: tuple[str, ...] = ()
    torn_event_lines: int = 0
    torn_event_line_numbers: tuple[int, ...] = ()
    missing_phase_events: tuple[MissingPhaseEvent, ...] = ()

    @property
    def has_inconsistencies(self) -> bool:
        return bool(
            self.orphan_patches
            or self.torn_event_lines
            or self.missing_phase_events
        )

    @property
    def is_clean(self) -> bool:
        return not self.has_inconsistencies

    def to_dict(self) -> Dict[str, Any]:
        return {
            "campaign_id": self.campaign_id,
            "clean": self.is_clean,
            "orphan_patches": list(self.orphan_patches),
            "torn_event_lines": self.torn_event_lines,
            "torn_event_line_numbers": list(self.torn_event_line_numbers),
            "missing_phase_events": [
                item.to_dict() for item in self.missing_phase_events
            ],
        }

    def event_payload(self) -> Dict[str, Any]:
        return {
            "orphan_patches": list(self.orphan_patches),
            "torn_event_lines": self.torn_event_lines,
            "torn_event_line_numbers": list(self.torn_event_line_numbers),
            "missing_phase_events": [
                item.to_dict() for item in self.missing_phase_events
            ],
        }

    def summary(self) -> str:
        if self.is_clean:
            return "clean"
        parts: list[str] = []
        if self.orphan_patches:
            parts.append(f"{len(self.orphan_patches)} orphan patch(es)")
        if self.torn_event_lines:
            parts.append(f"{self.torn_event_lines} torn event line(s)")
        if self.missing_phase_events:
            parts.append(f"{len(self.missing_phase_events)} missing phase event(s)")
        return ", ".join(parts)

    def format_lines(self) -> list[str]:
        if self.is_clean:
            return ["Recovery: clean"]
        lines = [f"Recovery: inconsistencies found ({self.summary()})"]
        for patch in self.orphan_patches:
            lines.append(f"  - orphan patch: {patch}")
        if self.torn_event_lines:
            line_refs = ", ".join(str(num) for num in self.torn_event_line_numbers)
            lines.append(
                f"  - torn event log: {self.torn_event_lines} invalid line(s) "
                f"(line {line_refs})"
            )
        for missing in self.missing_phase_events:
            lines.append(
                f"  - missing event: phase {missing.phase_id} missing "
                f"{missing.event} (observed {missing.observed}, "
                f"expected {missing.expected})"
            )
        return lines


def _read_events(
    events_file: Path,
) -> tuple[list[Dict[str, Any]], int, tuple[int, ...]]:
    """Read campaign events JSONL, counting and warning on unreadable lines.

    Mirrors ``bluei.engine.governance._read_trail``: blank lines are ignored,
    unreadable or non-dict lines are counted instead of silently dropped, and
    the file is never rewritten. Reads raw bytes so a torn multibyte UTF-8
    sequence is counted rather than raising. An OSError reading an existing
    file propagates so reconciliation fails closed.
    """
    if not events_file.exists():
        return [], 0, ()
    raw = events_file.read_bytes()
    records: list[Dict[str, Any]] = []
    invalid_line_numbers: list[int] = []
    for line_no, raw_line in enumerate(raw.splitlines(), start=1):
        if not raw_line.strip():
            continue
        try:
            text = raw_line.decode("utf-8")
            rec = json.loads(text)
        except (UnicodeDecodeError, ValueError):
            invalid_line_numbers.append(line_no)
            continue
        if not isinstance(rec, dict):
            invalid_line_numbers.append(line_no)
            continue
        records.append(rec)
    if invalid_line_numbers:
        _logger.warning(
            "campaign event log %s: skipped %d unreadable line(s) (line %s) — "
            "events in the skipped portion are NOT applied",
            events_file,
            len(invalid_line_numbers),
            ", ".join(str(n) for n in invalid_line_numbers),
        )
    return records, len(invalid_line_numbers), tuple(invalid_line_numbers)


def _find_orphan_patches(
    campaign_dir: Path,
    saved_fixed_phase_ids: set[str],
    events: list[Dict[str, Any]],
) -> tuple[str, ...]:
    patches_dir = campaign_dir / "patches"
    if not patches_dir.exists():
        return ()
    referenced: set[Path] = set()
    for record in events:
        if record.get("event") != "finding.fixed":
            continue
        payload = record.get("payload")
        if not isinstance(payload, dict):
            continue
        if payload.get("phase_id") not in saved_fixed_phase_ids:
            continue
        patch_ref = payload.get("patch")
        if not isinstance(patch_ref, str) or not patch_ref:
            continue
        ref_path = Path(patch_ref)
        if not ref_path.is_absolute():
            ref_path = campaign_dir / ref_path
        referenced.add(ref_path.resolve())

    orphans: list[str] = []
    for entry in sorted(patches_dir.rglob("*")):
        if not (entry.is_file() or entry.is_symlink()):
            continue
        if entry.is_symlink() or entry.resolve() not in referenced:
            orphans.append(entry.relative_to(campaign_dir).as_posix())
    return tuple(orphans)


def _find_missing_phase_events(
    campaign: Any,
    events: list[Dict[str, Any]],
) -> tuple[MissingPhaseEvent, ...]:
    fixed_counts: Dict[str, int] = {}
    completed_counts: Dict[str, int] = {}
    for record in events:
        event_name = record.get("event")
        if event_name not in {"finding.fixed", "phase.completed"}:
            continue
        payload = record.get("payload")
        if not isinstance(payload, dict):
            continue
        phase_id = payload.get("phase_id")
        if not isinstance(phase_id, str) or not phase_id:
            continue
        if event_name == "finding.fixed":
            fixed_counts[phase_id] = fixed_counts.get(phase_id, 0) + 1
        else:
            completed_counts[phase_id] = completed_counts.get(phase_id, 0) + 1

    missing: list[MissingPhaseEvent] = []
    for phase in campaign.phases:
        if phase.findings_fixed > 0:
            observed_fixed = fixed_counts.get(phase.phase_id, 0)
            if observed_fixed < phase.findings_fixed:
                missing.append(
                    MissingPhaseEvent(
                        phase_id=phase.phase_id,
                        event="finding.fixed",
                        expected=phase.findings_fixed,
                        observed=observed_fixed,
                    )
                )
        if phase.status == PhaseStatus.completed:
            observed_completed = completed_counts.get(phase.phase_id, 0)
            if observed_completed == 0:
                missing.append(
                    MissingPhaseEvent(
                        phase_id=phase.phase_id,
                        event="phase.completed",
                        expected=1,
                        observed=0,
                    )
                )
    return tuple(missing)


def _append_recovery_event(
    store: CampaignStateManager,
    campaign_id: str,
    events_file: Path,
    events: list[Dict[str, Any]],
    payload: Dict[str, Any],
) -> None:
    latest_recovery = None
    for record in reversed(events):
        if record.get("event") == RECOVERY_EVENT:
            latest_recovery = record
            break
    if latest_recovery is not None and latest_recovery.get("payload") == payload:
        return

    try:
        needs_newline = False
        if events_file.exists() and events_file.stat().st_size > 0:
            with events_file.open("rb") as handle:
                handle.seek(-1, os.SEEK_END)
                needs_newline = handle.read(1) != b"\n"
        if not needs_newline:
            store.append_event(campaign_id, RECOVERY_EVENT, payload)
            return
        # Prefix a newline boundary without rewriting existing bytes so the
        # recovery event lands as valid JSONL instead of fusing onto a torn line.
        record = {
            "ts": now_iso(),
            "event": RECOVERY_EVENT,
            "payload": payload,
        }
        events_file.parent.mkdir(parents=True, exist_ok=True)
        with events_file.open("a", encoding="utf-8") as handle:
            handle.write("\n" + json.dumps(record, sort_keys=True) + "\n")
    except OSError:
        _logger.warning(
            "Could not append %s event for campaign %s",
            RECOVERY_EVENT,
            campaign_id,
            exc_info=True,
        )


def reconcile_campaign(
    store: CampaignStateManager,
    campaign_id: str,
) -> RecoveryReport:
    """Inspect persisted artifacts for a campaign and report inconsistencies.

    Leaves patch files, torn event lines, and ``campaign.json`` intact. When
    any inconsistency is found, appends a ``recovery.identified`` event
    (unless the latest ``recovery.identified`` event already matches).
    """
    campaign = store.load(campaign_id)
    campaign_dir = store.campaigns_dir / campaign_id
    events_file = campaign_dir / "events.jsonl"
    events, torn_count, torn_line_numbers = _read_events(events_file)
    saved_fixed_phase_ids = {
        phase.phase_id for phase in campaign.phases if phase.findings_fixed > 0
    }
    orphan_patches = _find_orphan_patches(
        campaign_dir, saved_fixed_phase_ids, events
    )
    missing_phase_events = _find_missing_phase_events(campaign, events)
    report = RecoveryReport(
        campaign_id=campaign_id,
        orphan_patches=orphan_patches,
        torn_event_lines=torn_count,
        torn_event_line_numbers=torn_line_numbers,
        missing_phase_events=missing_phase_events,
    )
    if report.has_inconsistencies:
        _append_recovery_event(
            store, campaign_id, events_file, events, report.event_payload()
        )
    return report
