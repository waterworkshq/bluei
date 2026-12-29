"""Read-then-report crash recovery reconciliation for campaign state.

Detects inconsistencies left by crashes across multi-artifact writes
(published patches, campaign.json, and events.jsonl):

- Patch files under ``patches/`` not referenced by any ``finding.fixed`` event
  for a phase with saved ``findings_fixed > 0`` (including symlinks and a
  non-directory or dangling ``patches/`` path).
- Missing or invalid ``patch`` references on ``finding.fixed`` events for
  phases with saved ``findings_fixed > 0`` (empty/non-string, missing,
  non-regular, or resolving outside ``patches/``).
- A symlinked ``events.jsonl`` (live or dangling; never read or written through).
- Torn or invalid lines in ``events.jsonl`` (split on ``\\n`` only; counted
  and warned, never silently dropped or rewritten).
- Phases recorded fixed or completed in ``campaign.json`` whose
  corresponding ``finding.fixed`` / ``phase.completed`` events are missing.
- Phases whose observed ``finding.fixed`` events exceed ``phase.findings_fixed``.

Reconciliation fails closed and is reversible: orphan patches are reported
(never deleted or moved), missing events are never invented, the campaign
record stays authoritative, and when ``record_event=True`` a
``recovery.identified`` event is appended when inconsistencies are detected
(deduplicated against the latest recorded ``recovery.identified`` payload).
"""

from __future__ import annotations

import json
import logging
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional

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
class ExcessFindingFixedEvent:
    """A phase with more finding.fixed events than recorded in campaign.json."""

    phase_id: str
    expected: int
    observed: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "phase_id": self.phase_id,
            "expected": self.expected,
            "observed": self.observed,
        }


@dataclass(frozen=True)
class RecoveryReport:
    """Findings from reconciling one persisted campaign directory."""

    campaign_id: str
    events_log_symlink: bool = False
    orphan_patches: tuple[str, ...] = ()
    missing_patches: tuple[str, ...] = ()
    torn_event_lines: int = 0
    torn_event_line_numbers: tuple[int, ...] = ()
    missing_phase_events: tuple[MissingPhaseEvent, ...] = ()
    excess_finding_fixed_events: tuple[ExcessFindingFixedEvent, ...] = ()

    @property
    def has_inconsistencies(self) -> bool:
        return bool(
            self.events_log_symlink
            or self.orphan_patches
            or self.missing_patches
            or self.torn_event_lines
            or self.missing_phase_events
            or self.excess_finding_fixed_events
        )

    @property
    def is_clean(self) -> bool:
        return not self.has_inconsistencies

    def event_payload(self) -> Dict[str, Any]:
        return {
            "events_log_symlink": self.events_log_symlink,
            "orphan_patches": list(self.orphan_patches),
            "missing_patches": list(self.missing_patches),
            "torn_event_lines": self.torn_event_lines,
            "torn_event_line_numbers": list(self.torn_event_line_numbers),
            "missing_phase_events": [
                item.to_dict() for item in self.missing_phase_events
            ],
            "excess_finding_fixed_events": [
                item.to_dict() for item in self.excess_finding_fixed_events
            ],
        }

    def summary(self) -> str:
        if self.is_clean:
            return "clean"
        parts: list[str] = []
        if self.events_log_symlink:
            parts.append("events log is a symlink")
        if self.orphan_patches:
            parts.append(f"{len(self.orphan_patches)} orphan patch(es)")
        if self.missing_patches:
            parts.append(f"{len(self.missing_patches)} missing patch(es)")
        if self.torn_event_lines:
            parts.append(f"{self.torn_event_lines} torn event line(s)")
        if self.missing_phase_events:
            parts.append(f"{len(self.missing_phase_events)} missing phase event(s)")
        if self.excess_finding_fixed_events:
            parts.append(
                f"{len(self.excess_finding_fixed_events)} excess finding.fixed event(s)"
            )
        return ", ".join(parts)

    def format_lines(self) -> list[str]:
        if self.is_clean:
            return ["Recovery: clean"]
        lines = [f"Recovery: inconsistencies found ({self.summary()})"]
        if self.events_log_symlink:
            lines.append("  - events log is a symlink")
        for patch in self.orphan_patches:
            lines.append(f"  - orphan patch: {patch}")
        for patch in self.missing_patches:
            lines.append(f"  - missing patch: {patch}")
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
        for excess in self.excess_finding_fixed_events:
            lines.append(
                f"  - excess event: phase {excess.phase_id} has excess "
                f"finding.fixed (observed {excess.observed}, "
                f"expected {excess.expected})"
            )
        return lines


class CampaignRecoveryError(RuntimeError):
    """Raised when startup reconciliation finds inconsistencies or cannot run.

    ``report`` is the recovery report for inconsistencies; ``error`` carries
    the reason when the campaign state could not be read at all.
    """

    def __init__(self, report: Optional[RecoveryReport], error: Optional[str] = None):
        self.report = report
        self.error = error
        if report is not None:
            message = f"refusing to run campaign '{report.campaign_id}': {report.summary()}"
        else:
            message = f"campaign recovery failed: {error}"
        super().__init__(message)


def _read_events(
    events_file: Path,
) -> tuple[list[Dict[str, Any]], int, tuple[int, ...], bool]:
    """Read campaign events JSONL, counting and warning on unreadable lines.

    Mirrors ``bluei.engine.governance._read_trail``: blank lines are ignored,
    unreadable or non-dict lines are counted instead of silently dropped, and
    the file is never rewritten. Reads raw bytes and splits on ``b"\\n"`` only
    so torn multibyte UTF-8 sequences are counted rather than raising and
    embedded control characters do not fabricate line breaks. Fails closed on
    a symlinked ``events.jsonl`` (live or dangling) without reading through it.
    """
    if os.path.islink(events_file):
        _logger.warning(
            "campaign event log %s is a symlink; refusing to read through it",
            events_file,
        )
        return [], 0, (), True
    if not os.path.lexists(events_file):
        return [], 0, (), False
    raw = events_file.read_bytes()
    records: list[Dict[str, Any]] = []
    invalid_line_numbers: list[int] = []
    for line_no, raw_line in enumerate(raw.split(b"\n"), start=1):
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
    return records, len(invalid_line_numbers), tuple(invalid_line_numbers), False


def _find_orphan_patches(
    campaign_dir: Path,
    saved_fixed_phase_ids: set[str],
    events: list[Dict[str, Any]],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    patches_dir = campaign_dir / "patches"
    patches_lexists = os.path.lexists(patches_dir)
    patches_is_real_dir = (
        patches_lexists and not patches_dir.is_symlink() and patches_dir.is_dir()
    )
    patches_root = patches_dir.resolve() if patches_is_real_dir else None

    referenced: set[Path] = set()
    missing: list[str] = []
    for record in events:
        if record.get("event") != "finding.fixed":
            continue
        payload = record.get("payload")
        if not isinstance(payload, dict):
            continue
        phase_id = payload.get("phase_id")
        # A torn or hand-edited record may carry any JSON type here; only a
        # string can name a saved phase, anything else is not a reference.
        if not isinstance(phase_id, str) or phase_id not in saved_fixed_phase_ids:
            continue
        finding_id = payload.get("finding_id")
        finding_label = (
            finding_id if isinstance(finding_id, str) and finding_id else "unknown"
        )
        patch_ref = payload.get("patch")
        if not isinstance(patch_ref, str) or not patch_ref:
            missing.append(
                f"{phase_id}/{finding_label}: missing or empty patch reference"
            )
            continue
        if not patches_is_real_dir or patches_root is None:
            if patches_lexists:
                missing.append(
                    f"{patch_ref} (patches directory is not a regular directory)"
                )
            else:
                missing.append(f"{patch_ref} (missing)")
            continue
        try:
            ref_path = Path(patch_ref)
            if not ref_path.is_absolute():
                ref_path = campaign_dir / ref_path
            resolved = ref_path.resolve()
        except (OSError, ValueError):
            missing.append(f"{patch_ref} (invalid patch path)")
            continue
        if not resolved.is_relative_to(patches_root):
            missing.append(f"{patch_ref} (outside patches/)")
            continue
        try:
            st = ref_path.lstat()
        except FileNotFoundError:
            missing.append(f"{patch_ref} (missing)")
            continue
        except (OSError, ValueError):
            missing.append(f"{patch_ref} (unreadable)")
            continue
        if not stat.S_ISREG(st.st_mode):
            missing.append(f"{patch_ref} (not a regular file)")
            continue
        referenced.add(resolved)

    orphans: list[str] = []
    if patches_lexists and not patches_is_real_dir:
        orphans.append(patches_dir.relative_to(campaign_dir).as_posix())
    elif patches_is_real_dir:
        for entry in sorted(patches_dir.rglob("*")):
            if not (entry.is_file() or entry.is_symlink()):
                continue
            try:
                unresolved = entry.resolve() not in referenced
            except (OSError, RuntimeError):
                # Symlink loops surface as RuntimeError: an entry whose
                # location cannot be resolved is not a referenced patch.
                unresolved = True
            if entry.is_symlink() or unresolved:
                orphans.append(entry.relative_to(campaign_dir).as_posix())
    return tuple(orphans), tuple(missing)


def _find_missing_phase_events(
    campaign: Any,
    events: list[Dict[str, Any]],
) -> tuple[tuple[MissingPhaseEvent, ...], tuple[ExcessFindingFixedEvent, ...]]:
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
    excess: list[ExcessFindingFixedEvent] = []
    for phase in campaign.phases:
        observed_fixed = fixed_counts.get(phase.phase_id, 0)
        if phase.findings_fixed > 0 and observed_fixed < phase.findings_fixed:
            missing.append(
                MissingPhaseEvent(
                    phase_id=phase.phase_id,
                    event="finding.fixed",
                    expected=phase.findings_fixed,
                    observed=observed_fixed,
                )
            )
        elif observed_fixed > phase.findings_fixed:
            excess.append(
                ExcessFindingFixedEvent(
                    phase_id=phase.phase_id,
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
    return tuple(missing), tuple(excess)


def _append_recovery_event(
    store: CampaignStateManager,
    campaign_id: str,
    events_file: Path,
    events: list[Dict[str, Any]],
    payload: Dict[str, Any],
) -> None:
    if os.path.islink(events_file):
        _logger.warning(
            "Could not append %s event for campaign %s: %s is a symlink",
            RECOVERY_EVENT,
            campaign_id,
            events_file,
        )
        return

    latest_recovery = None
    for record in reversed(events):
        if record.get("event") == RECOVERY_EVENT:
            latest_recovery = record
            break
    if latest_recovery is not None and latest_recovery.get("payload") == payload:
        return

    try:
        no_follow = getattr(os, "O_NOFOLLOW", 0)
        needs_newline = False
        if os.path.lexists(events_file):
            rfd = os.open(str(events_file), os.O_RDONLY | no_follow)
            with os.fdopen(rfd, "rb") as handle:
                if os.fstat(handle.fileno()).st_size > 0:
                    handle.seek(-1, os.SEEK_END)
                    needs_newline = handle.read(1) != b"\n"
        record = {
            "ts": now_iso(),
            "event": RECOVERY_EVENT,
            "payload": payload,
        }
        # Both branches write through one O_NOFOLLOW descriptor so a symlink
        # swapped in after the islink check is refused (ELOOP), never followed.
        # A leading newline boundary keeps the event valid JSONL when the
        # file ends on a torn line, without rewriting any existing byte.
        events_file.parent.mkdir(parents=True, exist_ok=True)
        wfd = os.open(
            str(events_file),
            os.O_WRONLY | os.O_APPEND | os.O_CREAT | no_follow,
            0o644,
        )
        with os.fdopen(wfd, "a", encoding="utf-8") as handle:
            handle.write(
                ("\n" if needs_newline else "") + json.dumps(record, sort_keys=True) + "\n"
            )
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
    record_event: bool = True,
) -> RecoveryReport:
    """Inspect persisted artifacts for a campaign and report inconsistencies.

    Leaves patch files, torn event lines, and ``campaign.json`` intact. When
    ``record_event`` is True and any inconsistency is found, appends a
    ``recovery.identified`` event (unless the latest ``recovery.identified``
    event already matches).
    """
    campaign = store.load(campaign_id)
    campaign_dir = store.campaigns_dir / campaign_id
    events_file = campaign_dir / "events.jsonl"
    events, torn_count, torn_line_numbers, events_log_symlink = _read_events(
        events_file
    )
    saved_fixed_phase_ids = {
        phase.phase_id for phase in campaign.phases if phase.findings_fixed > 0
    }
    orphan_patches, missing_patches = _find_orphan_patches(
        campaign_dir, saved_fixed_phase_ids, events
    )
    missing_phase_events, excess_finding_fixed_events = _find_missing_phase_events(
        campaign, events
    )
    report = RecoveryReport(
        campaign_id=campaign_id,
        events_log_symlink=events_log_symlink,
        orphan_patches=orphan_patches,
        missing_patches=missing_patches,
        torn_event_lines=torn_count,
        torn_event_line_numbers=torn_line_numbers,
        missing_phase_events=missing_phase_events,
        excess_finding_fixed_events=excess_finding_fixed_events,
    )
    if report.has_inconsistencies and record_event:
        _append_recovery_event(
            store, campaign_id, events_file, events, report.event_payload()
        )
    return report
