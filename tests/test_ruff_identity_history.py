"""Ruff case-variant rule ids (ruff-B904 vs ruff-b904) must share history.

Identity collapses on the canonical lowercase rule so re-discovered
diagnostics adopt the earliest persisted finding_id. Truncated snippets
(>200 chars share a prefix) never merge: adoption requires the
finding_id to recompute from the record's own stored fields. Snippets
compare verbatim — a trailing-whitespace difference (E501 messages embed
source line text) is ambiguous and must not merge records.
"""

import json

from bluei.engine.models import Finding, now_iso, stable_finding_id
from bluei.engine.state import _load_ruff_identities, append_findings

REPO = "/tmp/example-repo"
PATH = "src/app.py"
MSG = "Within an `except` clause, use `raise ... from err` to preserve traceback"
LONG_A = "tail " * 50 + "AAAA"
LONG_B = "tail " * 50 + "BBBB"  # identical first 200 chars, distinct full text


def _legacy_id(line: int, rule: str = "ruff-B904", msg: str = MSG) -> str:
    return stable_finding_id(REPO, PATH, line, rule, msg)


def _legacy_record(line: int, rule: str = "ruff-B904", msg: str = MSG) -> dict:
    return {
        "finding_id": _legacy_id(line, rule, msg),
        "repo": REPO,
        "path": PATH,
        "line": line,
        "rule": rule,
        "snippet": msg[:200],
        "confidence": 0.88,
        "quick_win": True,
        "safe_to_autofix": True,
        "severity": "medium",
        "category": "",
        "discovered_at": "2026-10-01T00:00:00+00:00",
    }


def _current_finding(line: int, msg: str = MSG, snippet: str | None = None) -> Finding:
    rule = "ruff-b904"
    return Finding(
        finding_id=stable_finding_id(REPO, PATH, line, rule, msg),
        repo=REPO,
        path=PATH,
        line=line,
        rule=rule,
        snippet=(msg[:200] if snippet is None else snippet),
        confidence=0.88,
        quick_win=True,
        safe_to_autofix=True,
        severity="medium",
        category="",
        discovered_at=now_iso(),
    )


def _write_jsonl(path, records) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(r, sort_keys=True) + "\n" for r in records),
        encoding="utf-8",
    )


def test_append_adopts_legacy_case_variant_id_and_preserves_jsonl(tmp_path):
    findings_file = tmp_path / "repos" / "demo" / "state" / "findings.jsonl"
    _write_jsonl(findings_file, [_legacy_record(3)])
    before = findings_file.read_text(encoding="utf-8")

    f3, f4 = _current_finding(3), _current_finding(4)
    assert append_findings(findings_file, [f3, f4]) == 1  # 3 adopted, 4 new
    assert f3.finding_id == _legacy_id(3)
    lines = findings_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2 and lines[0] == before.splitlines()[0]


def test_mixed_case_history_adopts_earliest_before_seen(tmp_path):
    findings_file = tmp_path / "findings.jsonl"
    canonical = _legacy_record(3)
    canonical["rule"] = "ruff-b904"
    canonical["finding_id"] = _legacy_id(3, "ruff-b904")
    _write_jsonl(findings_file, [_legacy_record(3), canonical])

    finding = _current_finding(3)  # own ID already persisted (in seen)
    assert append_findings(findings_file, [finding]) == 0
    assert finding.finding_id == _legacy_id(3)  # adopted before seen fast-path


def test_truncated_snippets_never_merge(tmp_path):
    findings_file = tmp_path / "findings.jsonl"
    _write_jsonl(findings_file, [_legacy_record(3, msg=LONG_A)])

    finding = _current_finding(3, msg=LONG_B)  # distinct full-hash ID
    own_id = finding.finding_id
    assert append_findings(findings_file, [finding]) == 1
    assert finding.finding_id == own_id  # not adopted; distinct ID preserved


def test_malformed_and_unhashable_records_skipped(tmp_path):
    findings_file = tmp_path / "findings.jsonl"
    findings_file.parent.mkdir(parents=True, exist_ok=True)
    bad_record = _legacy_record(3)
    bad_record["line"] = [3]  # unhashable identity component
    findings_file.write_text(
        json.dumps(_legacy_record(3))
        + "\nnot json\n"
        + json.dumps([1, 2])
        + "\n"
        + json.dumps(bad_record)
        + "\n"
        + json.dumps({**_legacy_record(4), "finding_id": ""})
        + "\n"
        + json.dumps({**_legacy_record(5), "rule": "bluei-internal"})
        + "\n"
        + json.dumps({**_legacy_record(6), "rule": "ruff-x1"})
        + "\n"
        + json.dumps({**_legacy_record(7), "rule": "md-MD009"})
        + "\n",
        encoding="utf-8",
    )

    identities = _load_ruff_identities(findings_file)
    assert set(identities.values()) == {_legacy_id(3)}  # only the valid record

    finding = _current_finding(4)
    assert append_findings(findings_file, [finding]) == 1
    assert finding.finding_id == _legacy_id(4, "ruff-b904")


def test_aliases_group_all_historical_ids(tmp_path):
    findings_file = tmp_path / "findings.jsonl"
    canonical = _legacy_record(3)
    canonical["rule"] = "ruff-b904"
    canonical["finding_id"] = _legacy_id(3, "ruff-b904")
    _write_jsonl(findings_file, [_legacy_record(3), canonical])

    aliases: dict[str, set[str]] = {}
    identities = _load_ruff_identities(findings_file, aliases=aliases)
    early = _legacy_id(3)
    late = _legacy_id(3, "ruff-b904")
    assert identities[list(identities)[0]] == early  # earliest wins
    assert aliases[early] == {early, late}  # every historical id in one group
    assert aliases[late] is aliases[early]  # same group object


def test_intra_batch_duplicate_appended_once(tmp_path):
    findings_file = tmp_path / "findings.jsonl"
    first, dup = _current_finding(3), _current_finding(3)
    assert append_findings(findings_file, [first, dup]) == 1
    assert len(findings_file.read_text(encoding="utf-8").splitlines()) == 1
    # and a later batch with the now-persisted id still writes nothing
    assert append_findings(findings_file, [_current_finding(3)]) == 0


def test_intra_batch_case_variant_appended_once(tmp_path):
    from dataclasses import replace

    findings_file = tmp_path / "findings.jsonl"
    upper = replace(_current_finding(3), rule="ruff-B904",
                    finding_id=_legacy_id(3, "ruff-B904"))
    lower = _current_finding(3)
    assert append_findings(findings_file, [upper, lower]) == 1
    assert len(findings_file.read_text(encoding="utf-8").splitlines()) == 1


def test_trailing_whitespace_snippet_difference_does_not_merge(tmp_path):
    findings_file = tmp_path / "findings.jsonl"
    _write_jsonl(findings_file, [_legacy_record(3)])  # snippet without tail ws

    # Same case-variant identity but snippet carries trailing whitespace:
    # ambiguous (E501 embeds source text) — must NOT adopt the legacy id.
    finding = _current_finding(3, snippet=MSG[:200] + " ")
    own_id = finding.finding_id
    assert append_findings(findings_file, [finding]) == 1
    assert finding.finding_id == own_id
    assert len(findings_file.read_text(encoding="utf-8").splitlines()) == 2


def _column_finding(line: int, column: int, rule: str = "ruff-s311", msg: str = MSG) -> Finding:
    return Finding(
        finding_id=stable_finding_id(REPO, PATH, line, rule, msg, column=column),
        repo=REPO,
        path=PATH,
        line=line,
        column=column,
        rule=rule,
        snippet=msg[:200],
        confidence=0.88,
        quick_win=False,
        safe_to_autofix=False,
        severity="medium",
        category="lint",
        discovered_at=now_iso(),
    )


def test_legacy_columnless_record_ambiguous_for_two_columns(tmp_path):
    from bluei.engine.state import _load_ruff_ambiguous_legacy

    findings_file = tmp_path / "findings.jsonl"
    legacy = _legacy_record(2, rule="ruff-s311")
    _write_jsonl(findings_file, [legacy])
    before_line = findings_file.read_text(encoding="utf-8").splitlines()[0]

    f_col1 = _column_finding(2, 1, rule="ruff-s311")
    f_col18 = _column_finding(2, 18, rule="ruff-s311")
    id1, id18 = f_col1.finding_id, f_col18.finding_id
    assert id1 != id18 != legacy["finding_id"]

    # Ambiguous legacy record: neither new position adopts it; both persist.
    assert append_findings(findings_file, [f_col1, f_col18]) == 2
    assert f_col1.finding_id == id1
    assert f_col18.finding_id == id18
    lines = findings_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3 and lines[0] == before_line

    # Re-loading keeps all three groups isolated and flags the legacy key.
    aliases: dict[str, set[str]] = {}
    _load_ruff_identities(findings_file, aliases=aliases)
    assert aliases[legacy["finding_id"]] == {legacy["finding_id"]}
    assert aliases[id1] == {id1}
    assert aliases[id18] == {id18}
    ambiguous = _load_ruff_ambiguous_legacy(findings_file)
    assert ambiguous == {(REPO, PATH, 2, "ruff-s311", MSG[:200]): legacy["finding_id"]}

    # Subsequent append still keeps both distinct without claiming legacy.
    again1 = _column_finding(2, 1, rule="ruff-s311")
    again18 = _column_finding(2, 18, rule="ruff-s311")
    assert append_findings(findings_file, [again1, again18]) == 0
    assert again1.finding_id == id1
    assert again18.finding_id == id18


def test_single_position_adopts_legacy_columnless_record(tmp_path):
    from bluei.engine.state import _load_ruff_ambiguous_legacy

    findings_file = tmp_path / "findings.jsonl"
    legacy = _legacy_record(2, rule="ruff-S311")
    _write_jsonl(findings_file, [legacy])

    only = _column_finding(2, 1, rule="ruff-s311")
    assert append_findings(findings_file, [only]) == 0
    assert only.finding_id == legacy["finding_id"]
    assert _load_ruff_ambiguous_legacy(findings_file) == {}


def test_existing_single_column_plus_legacy_becomes_ambiguous_with_second_column(tmp_path):
    from bluei.engine.state import _load_ruff_ambiguous_legacy

    findings_file = tmp_path / "findings.jsonl"
    legacy = _legacy_record(2, rule="ruff-s311")
    col1 = _column_finding(2, 1, rule="ruff-s311")
    col1_id = col1.finding_id
    _write_jsonl(findings_file, [legacy, col1.to_dict()])

    # Unambiguous single-column history still adopts earliest (legacy).
    single = _column_finding(2, 1, rule="ruff-s311")
    assert append_findings(findings_file, [single]) == 0
    assert single.finding_id == legacy["finding_id"]

    # Second column arriving alongside col1 makes legacy ambiguous for both.
    fresh1 = _column_finding(2, 1, rule="ruff-s311")
    fresh18 = _column_finding(2, 18, rule="ruff-s311")
    col18_id = fresh18.finding_id
    assert append_findings(findings_file, [fresh1, fresh18]) == 1
    assert fresh1.finding_id == col1_id
    assert fresh18.finding_id == col18_id
    assert _load_ruff_ambiguous_legacy(findings_file) == {
        (REPO, PATH, 2, "ruff-s311", MSG[:200]): legacy["finding_id"]
    }


def test_existing_single_column_plus_legacy_refuses_new_solo_second_column(tmp_path):
    findings_file = tmp_path / "findings.jsonl"
    legacy = _legacy_record(2, rule="ruff-s311")
    col1 = _column_finding(2, 1, rule="ruff-s311")
    _write_jsonl(findings_file, [legacy, col1.to_dict()])

    only_col18 = _column_finding(2, 18, rule="ruff-s311")
    col18_id = only_col18.finding_id
    assert append_findings(findings_file, [only_col18]) == 1
    assert only_col18.finding_id == col18_id


def test_columnless_and_columned_same_batch_do_not_merge(tmp_path):
    findings_file = tmp_path / "findings.jsonl"
    legacy = _legacy_record(2, rule="ruff-S311")
    _write_jsonl(findings_file, [legacy])

    col_none = _current_finding(2, msg=MSG)
    col_none.rule = "ruff-s311"
    col_none.finding_id = stable_finding_id(REPO, PATH, 2, "ruff-s311", MSG)
    col1 = _column_finding(2, 1, rule="ruff-s311")
    col1_id = col1.finding_id

    assert append_findings(findings_file, [col_none, col1]) == 1
    assert col_none.finding_id == legacy["finding_id"]
    assert col1.finding_id == col1_id


def test_columnless_and_columned_same_batch_reload_as_one_group(tmp_path):
    findings_file = tmp_path / "findings.jsonl"
    col_none = _current_finding(2, msg=MSG)
    col_none.rule = "ruff-s311"
    col_none.finding_id = stable_finding_id(REPO, PATH, 2, "ruff-s311", MSG)
    col1 = _column_finding(2, 1, rule="ruff-s311")
    col0_id, col1_id = col_none.finding_id, col1.finding_id
    assert col0_id != col1_id

    # Intra-batch separation keeps both persisted separately on write.
    assert append_findings(findings_file, [col_none, col1]) == 2
    assert col_none.finding_id == col0_id
    assert col1.finding_id == col1_id

    # Once persisted as one columnless + one positive column, reload merges
    # them into a single alias group with no ambiguity entry.
    aliases: dict[str, set[str]] = {}
    ambiguous: dict[tuple, str] = {}
    identities = _load_ruff_identities(
        findings_file, aliases=aliases, ambiguous_legacy=ambiguous
    )
    assert aliases[col0_id] == {col0_id, col1_id}
    assert aliases[col1_id] is aliases[col0_id]
    assert ambiguous == {}
    assert identities[(REPO, PATH, 2, "ruff-s311", MSG[:200])] == col0_id
    assert identities[(REPO, PATH, 2, 1, "ruff-s311", MSG[:200])] == col0_id


def test_intra_batch_columns_distinct_and_same_column_case_variants_merge(tmp_path):
    findings_file = tmp_path / "findings.jsonl"
    upper_col1 = _column_finding(2, 1, rule="ruff-B904")
    lower_col1 = _column_finding(2, 1, rule="ruff-b904")
    lower_col18 = _column_finding(2, 18, rule="ruff-b904")
    upper_id, col18_id = upper_col1.finding_id, lower_col18.finding_id

    assert append_findings(findings_file, [upper_col1, lower_col1, lower_col18]) == 2
    assert lower_col1.finding_id == upper_id
    assert lower_col18.finding_id == col18_id


def test_invalid_column_records_skipped_and_zero_matches_columnless(tmp_path):
    findings_file = tmp_path / "findings.jsonl"
    findings_file.parent.mkdir(parents=True, exist_ok=True)
    zero_id = stable_finding_id(REPO, PATH, 3, "ruff-b904", MSG, column=0)
    assert zero_id == _legacy_id(3, "ruff-b904")
    bad_records = [
        {**_legacy_record(3), "column": True},
        {**_legacy_record(3), "column": -1},
        {**_legacy_record(3), "column": "1"},
        {**_legacy_record(3), "column": [1]},
        {**_legacy_record(3), "column": 5},  # hash mismatch with columnless id
    ]
    valid_zero = {**_legacy_record(4, rule="ruff-b904"), "column": 0}
    findings_file.write_text(
        "".join(json.dumps(r) + "\n" for r in [*bad_records, valid_zero]),
        encoding="utf-8",
    )
    identities = _load_ruff_identities(findings_file)
    assert identities == {(REPO, PATH, 4, "ruff-b904", MSG[:200]): valid_zero["finding_id"]}
